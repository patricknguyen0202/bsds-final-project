package fleet

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strconv"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// Game status values (spec: Games table).
const (
	gameCreated = "CREATED"
	gameLobby   = "LOBBY"
	gamePlaying = "PLAYING"
	gameFailed  = "FAILED"
	gameExpired = "EXPIRED"

	serverIDIndex        = "ServerIdIndex"
	statusCreatedAtIndex = "StatusCreatedAtIndex"

	// A game's row is kept for 7 days after it reaches a terminal status.
	terminalTTL = 7 * 24 * time.Hour
)

// Tables names the tables the Fleet Manager touches.
type Tables struct {
	Servers string
	Games   string
}

// TablesFromEnv reads SERVERS_TABLE and GAMES_TABLE (default Servers, Games),
// the same variables the game server uses.
func TablesFromEnv() Tables {
	t := Tables{Servers: "Servers", Games: "Games"}
	if v := os.Getenv("SERVERS_TABLE"); v != "" {
		t.Servers = v
	}
	if v := os.Getenv("GAMES_TABLE"); v != "" {
		t.Games = v
	}
	return t
}

// DynamoStore implements Store with the conditional writes from
// docs/data-storage-spec.md.
type DynamoStore struct {
	db     *dynamodb.Client
	tables Tables
}

// NewDynamoStore returns a Store backed by db.
func NewDynamoStore(db *dynamodb.Client, tables Tables) *DynamoStore {
	return &DynamoStore{db: db, tables: tables}
}

type serverRow struct {
	ServerID    string `dynamodbav:"serverId"`
	Status      string `dynamodbav:"status"`
	Capacity    int    `dynamodbav:"capacity"`
	Reserved    int    `dynamodbav:"reserved"`
	HeartbeatAt int64  `dynamodbav:"heartbeatAt"`
	EmptySince  int64  `dynamodbav:"emptySince"` // absent reads as 0
}

// ListServers scans Servers with a strongly consistent read. The table has a
// handful of rows.
func (d *DynamoStore) ListServers(ctx context.Context) ([]Server, error) {
	pager := dynamodb.NewScanPaginator(d.db, &dynamodb.ScanInput{
		TableName:      aws.String(d.tables.Servers),
		ConsistentRead: aws.Bool(true),
	})
	var out []Server
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return nil, err
		}
		var rows []serverRow
		if err := attributevalue.UnmarshalListOfMaps(page.Items, &rows); err != nil {
			return nil, err
		}
		for _, row := range rows {
			out = append(out, Server{
				ID: row.ServerID, Status: row.Status, Capacity: row.Capacity, Reserved: row.Reserved,
				HeartbeatAt: row.HeartbeatAt, EmptySince: row.EmptySince,
			})
		}
	}
	return out, nil
}

type gameRow struct {
	Pin           string `dynamodbav:"pin"`
	ServerID      string `dynamodbav:"serverId"`
	ReservedSlots int    `dynamodbav:"reservedSlots"`
}

// ExpireUnclaimed is W5 for the Fleet Manager: CREATED games older than the
// cutoff become EXPIRED and their slots go back to the server, in one
// transaction. StatusCreatedAtIndex is eventually consistent; the conditions
// re-check the base table, so a stale index row is harmless.
func (d *DynamoStore) ExpireUnclaimed(ctx context.Context, createdBefore, now int64) (int, error) {
	pager := dynamodb.NewQueryPaginator(d.db, &dynamodb.QueryInput{
		TableName:                aws.String(d.tables.Games),
		IndexName:                aws.String(statusCreatedAtIndex),
		KeyConditionExpression:   aws.String("#st = :created AND createdAt <= :before"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":created": str(gameCreated),
			":before":  num(createdBefore),
		},
	})
	expired := 0
	var errs []error
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return expired, errors.Join(append(errs, err)...)
		}
		var games []gameRow
		if err := attributevalue.UnmarshalListOfMaps(page.Items, &games); err != nil {
			return expired, errors.Join(append(errs, err)...)
		}
		for _, g := range games {
			ok, err := d.expireGame(ctx, g, now)
			if err != nil {
				errs = append(errs, fmt.Errorf("game %s: %w", g.Pin, err))
			}
			if ok {
				expired++
			}
		}
	}
	return expired, errors.Join(errs...)
}

func (d *DynamoStore) expireGame(ctx context.Context, g gameRow, now int64) (bool, error) {
	gameUpdate := &types.Update{
		TableName: aws.String(d.tables.Games),
		Key:       map[string]types.AttributeValue{"pin": str(g.Pin)},
		UpdateExpression: aws.String("SET #st = :expired, endedAt = :now, playerCount = :zero, " +
			"reservedSlots = :zero, #ttl = :ttl"),
		ConditionExpression:      aws.String("serverId = :sid AND #st = :created AND reservedSlots = :held"),
		ExpressionAttributeNames: map[string]string{"#st": "status", "#ttl": "ttl"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":expired": str(gameExpired),
			":created": str(gameCreated),
			":now":     num(now),
			":zero":    num(0),
			":ttl":     num(now + int64(terminalTTL/time.Second)),
			":sid":     str(g.ServerID),
			":held":    num(int64(g.ReservedSlots)),
		},
	}
	_, err := d.db.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{
		TransactItems: []types.TransactWriteItem{
			{Update: gameUpdate},
			{Update: &types.Update{
				TableName:                 aws.String(d.tables.Servers),
				Key:                       map[string]types.AttributeValue{"serverId": str(g.ServerID)},
				UpdateExpression:          aws.String("SET reserved = reserved - :held"),
				ConditionExpression:       aws.String("reserved >= :held"),
				ExpressionAttributeValues: map[string]types.AttributeValue{":held": num(int64(g.ReservedSlots))},
			}},
		},
	})
	if err == nil {
		return true, nil
	}
	var canceled *types.TransactionCanceledException
	if !errors.As(err, &canceled) {
		return false, err
	}
	game, server := reasonCode(canceled, 0), reasonCode(canceled, 1)
	switch {
	case game == "ConditionalCheckFailed":
		return false, nil // claimed or closed meanwhile: nothing to release
	case game == "TransactionConflict" || server == "TransactionConflict":
		return false, err // someone is writing the same rows; next run retries
	case server == "ConditionalCheckFailed":
		// The server row is gone (or its reserved count is already lower).
		// Nothing to give back, but the game must still close.
		_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
			TableName:                 gameUpdate.TableName,
			Key:                       gameUpdate.Key,
			UpdateExpression:          gameUpdate.UpdateExpression,
			ConditionExpression:       gameUpdate.ConditionExpression,
			ExpressionAttributeNames:  gameUpdate.ExpressionAttributeNames,
			ExpressionAttributeValues: gameUpdate.ExpressionAttributeValues,
		})
		if isConditionFailed(err) {
			return false, nil
		}
		return err == nil, err
	}
	return false, err
}

// MarkDead is W7a.
func (d *DynamoStore) MarkDead(ctx context.Context, serverID string, heartbeatBefore int64) (bool, error) {
	_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(d.tables.Servers),
		Key:                      map[string]types.AttributeValue{"serverId": str(serverID)},
		UpdateExpression:         aws.String("SET #st = :dead"),
		ConditionExpression:      aws.String("#st IN (:active, :draining) AND heartbeatAt < :cutoff"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":dead":     str(StatusDead),
			":active":   str(StatusActive),
			":draining": str(StatusDraining),
			":cutoff":   num(heartbeatBefore),
		},
	})
	return conditional(err)
}

// FailGames runs the games-only fail write (W7b) for each open game of the
// server, found through ServerIdIndex. There is no Servers decrement: the row
// is DEAD and is deleted or overwritten later.
func (d *DynamoStore) FailGames(ctx context.Context, serverID string, now int64) (int, error) {
	pager := dynamodb.NewQueryPaginator(d.db, &dynamodb.QueryInput{
		TableName:                aws.String(d.tables.Games),
		IndexName:                aws.String(serverIDIndex),
		KeyConditionExpression:   aws.String("serverId = :sid"),
		FilterExpression:         aws.String("#st IN (:created, :lobby, :playing)"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":sid":     str(serverID),
			":created": str(gameCreated),
			":lobby":   str(gameLobby),
			":playing": str(gamePlaying),
		},
	})
	failed := 0
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return failed, err
		}
		for _, item := range page.Items {
			pin, ok := item["pin"].(*types.AttributeValueMemberS)
			if !ok {
				continue
			}
			_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
				TableName:                aws.String(d.tables.Games),
				Key:                      map[string]types.AttributeValue{"pin": str(pin.Value)},
				UpdateExpression:         aws.String("SET #st = :failed, endedAt = :now, reservedSlots = :zero, #ttl = :ttl"),
				ConditionExpression:      aws.String("serverId = :sid AND #st IN (:created, :lobby, :playing)"),
				ExpressionAttributeNames: map[string]string{"#st": "status", "#ttl": "ttl"},
				ExpressionAttributeValues: map[string]types.AttributeValue{
					":failed":  str(gameFailed),
					":now":     num(now),
					":zero":    num(0),
					":ttl":     num(now + int64(terminalTTL/time.Second)),
					":sid":     str(serverID),
					":created": str(gameCreated),
					":lobby":   str(gameLobby),
					":playing": str(gamePlaying),
				},
			})
			done, err := conditional(err)
			if err != nil {
				return failed, fmt.Errorf("game %s: %w", pin.Value, err)
			}
			if done {
				failed++
			}
		}
	}
	return failed, nil
}

// MarkEmpty sets emptySince on an ACTIVE server with no reservations (W6).
// The Directory's reserve write (W1) removes it again.
func (d *DynamoStore) MarkEmpty(ctx context.Context, serverID string, now int64) (bool, error) {
	_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(d.tables.Servers),
		Key:                      map[string]types.AttributeValue{"serverId": str(serverID)},
		UpdateExpression:         aws.String("SET emptySince = :now"),
		ConditionExpression:      aws.String("#st = :active AND reserved = :zero AND attribute_not_exists(emptySince)"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":now":    num(now),
			":active": str(StatusActive),
			":zero":   num(0),
		},
	})
	return conditional(err)
}

// Drain is the DRAINING transition (W6). The Directory's reserve requires
// ACTIVE and this requires reserved = 0 on the same item, so a game is never
// placed on a server being removed.
func (d *DynamoStore) Drain(ctx context.Context, serverID string, emptyBefore int64) (bool, error) {
	_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(d.tables.Servers),
		Key:                      map[string]types.AttributeValue{"serverId": str(serverID)},
		UpdateExpression:         aws.String("SET #st = :draining"),
		ConditionExpression:      aws.String("#st = :active AND reserved = :zero AND emptySince <= :cutoff"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":draining": str(StatusDraining),
			":active":   str(StatusActive),
			":zero":     num(0),
			":cutoff":   num(emptyBefore),
		},
	})
	return conditional(err)
}

// DeleteServer removes a DRAINING or DEAD row. The game server's heartbeat
// (W8) then fails its attribute_exists condition and the process shuts down.
func (d *DynamoStore) DeleteServer(ctx context.Context, serverID, status string) error {
	cond := "#st = :st"
	values := map[string]types.AttributeValue{":st": str(status)}
	if status == StatusDraining {
		cond += " AND reserved = :zero"
		values[":zero"] = num(0)
	}
	_, err := d.db.DeleteItem(ctx, &dynamodb.DeleteItemInput{
		TableName:                 aws.String(d.tables.Servers),
		Key:                       map[string]types.AttributeValue{"serverId": str(serverID)},
		ConditionExpression:       aws.String(cond),
		ExpressionAttributeNames:  map[string]string{"#st": "status"},
		ExpressionAttributeValues: values,
	})
	_, err = conditional(err)
	return err
}

// conditional turns a write error into (applied, err): a failed condition is
// (false, nil).
func conditional(err error) (bool, error) {
	if err == nil {
		return true, nil
	}
	if isConditionFailed(err) {
		return false, nil
	}
	return false, err
}

func isConditionFailed(err error) bool {
	var failed *types.ConditionalCheckFailedException
	return errors.As(err, &failed)
}

func reasonCode(e *types.TransactionCanceledException, i int) string {
	if i < len(e.CancellationReasons) && e.CancellationReasons[i].Code != nil {
		return *e.CancellationReasons[i].Code
	}
	return ""
}

func str(s string) types.AttributeValue { return &types.AttributeValueMemberS{Value: s} }

func num(n int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: strconv.FormatInt(n, 10)}
}
