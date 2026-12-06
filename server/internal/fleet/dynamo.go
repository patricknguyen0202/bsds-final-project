package fleet

import (
	"context"
	"errors"
	"math/rand/v2"
	"os"
	"strconv"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

const (
	gameFailed  = "FAILED"
	gameExpired = "EXPIRED"
)

// Tables names the tables and indexes the Fleet Manager touches.
type Tables struct {
	Servers       string
	Games         string
	ByServerIndex string
	ByStatusIndex string
}

// TablesFromEnv reads SERVERS_TABLE, GAMES_TABLE, GAMES_BY_SERVER_INDEX and
// GAMES_BY_STATUS_INDEX, with the defaults from infra/dynamodb.
func TablesFromEnv() Tables {
	get := func(name, def string) string {
		if v := os.Getenv(name); v != "" {
			return v
		}
		return def
	}
	return Tables{
		Servers:       get("SERVERS_TABLE", "Servers"),
		Games:         get("GAMES_TABLE", "Games"),
		ByServerIndex: get("GAMES_BY_SERVER_INDEX", "ServerIdIndex"),
		ByStatusIndex: get("GAMES_BY_STATUS_INDEX", "StatusCreatedAtIndex"),
	}
}

// DynamoStore implements Store with the conditional writes from
// docs/data-storage-spec.md.
type DynamoStore struct {
	db     *dynamodb.Client
	tables Tables
	// conflictBackoff is the wait before a TransactionConflict retry.
	conflictBackoff func() time.Duration
}

// NewDynamoStore returns a Store backed by db.
func NewDynamoStore(db *dynamodb.Client, tables Tables) *DynamoStore {
	return &DynamoStore{db: db, tables: tables, conflictBackoff: func() time.Duration {
		return time.Duration(25+rand.IntN(76)) * time.Millisecond // 25-100 ms jitter (spec)
	}}
}

type serverRow struct {
	ServerID    string `dynamodbav:"serverId"`
	Status      string `dynamodbav:"status"`
	Capacity    int    `dynamodbav:"capacity"`
	Reserved    int    `dynamodbav:"reserved"`
	HeartbeatAt int64  `dynamodbav:"heartbeatAt"`
	EmptySince  int64  `dynamodbav:"emptySince"` // absent reads as 0
}

type gameRow struct {
	Pin           string `dynamodbav:"pin"`
	ServerID      string `dynamodbav:"serverId"`
	Status        string `dynamodbav:"status"`
	ReservedSlots int    `dynamodbav:"reservedSlots"`
	CreatedAt     int64  `dynamodbav:"createdAt"`
}

func (g gameRow) game() Game {
	return Game{Pin: g.Pin, ServerID: g.ServerID, Status: g.Status, ReservedSlots: g.ReservedSlots, CreatedAt: g.CreatedAt}
}

// ListServers scans Servers with a strongly consistent read, all pages.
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

// UnclaimedGames queries the status index: status = CREATED AND createdAt <=
// createdBefore.
func (d *DynamoStore) UnclaimedGames(ctx context.Context, createdBefore int64) ([]Game, error) {
	return d.queryGames(ctx, &dynamodb.QueryInput{
		TableName:                aws.String(d.tables.Games),
		IndexName:                aws.String(d.tables.ByStatusIndex),
		KeyConditionExpression:   aws.String("#st = :created AND createdAt <= :before"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":created": str(GameCreated),
			":before":  num(createdBefore),
		},
	})
}

// OpenGames queries the server index for the server's CREATED, LOBBY and
// PLAYING games.
func (d *DynamoStore) OpenGames(ctx context.Context, serverID string) ([]Game, error) {
	return d.queryGames(ctx, &dynamodb.QueryInput{
		TableName:                aws.String(d.tables.Games),
		IndexName:                aws.String(d.tables.ByServerIndex),
		KeyConditionExpression:   aws.String("serverId = :sid"),
		FilterExpression:         aws.String("#st IN (:created, :lobby, :playing)"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":sid":     str(serverID),
			":created": str(GameCreated),
			":lobby":   str(GameLobby),
			":playing": str(GamePlaying),
		},
	})
}

func (d *DynamoStore) queryGames(ctx context.Context, in *dynamodb.QueryInput) ([]Game, error) {
	pager := dynamodb.NewQueryPaginator(d.db, in)
	var out []Game
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return nil, err
		}
		var rows []gameRow
		if err := attributevalue.UnmarshalListOfMaps(page.Items, &rows); err != nil {
			return nil, err
		}
		for _, row := range rows {
			out = append(out, row.game())
		}
	}
	return out, nil
}

// GetGame reads Games[pin] with a strongly consistent read.
func (d *DynamoStore) GetGame(ctx context.Context, pin string) (Game, bool, error) {
	out, err := d.db.GetItem(ctx, &dynamodb.GetItemInput{
		TableName:      aws.String(d.tables.Games),
		Key:            map[string]types.AttributeValue{"pin": str(pin)},
		ConsistentRead: aws.Bool(true),
	})
	if err != nil || len(out.Item) == 0 {
		return Game{}, false, err
	}
	var row gameRow
	if err := attributevalue.UnmarshalMap(out.Item, &row); err != nil {
		return Game{}, false, err
	}
	return row.game(), true, nil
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

// FailGame is the games-only fail write (W7b). There is no Servers
// decrement: the server row is DEAD and is deleted or overwritten later.
func (d *DynamoStore) FailGame(ctx context.Context, pin, serverID string, now, ttl int64) (bool, error) {
	_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(d.tables.Games),
		Key:                      map[string]types.AttributeValue{"pin": str(pin)},
		UpdateExpression:         aws.String("SET #st = :failed, endedAt = :now, reservedSlots = :zero, #ttl = :ttl"),
		ConditionExpression:      aws.String("serverId = :sid AND #st IN (:created, :lobby, :playing)"),
		ExpressionAttributeNames: map[string]string{"#st": "status", "#ttl": "ttl"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":failed":  str(gameFailed),
			":now":     num(now),
			":zero":    num(0),
			":ttl":     num(ttl),
			":sid":     str(serverID),
			":created": str(GameCreated),
			":lobby":   str(GameLobby),
			":playing": str(GamePlaying),
		},
	})
	return conditional(err)
}

// ExpireGame is W5 for the Fleet Manager: the game becomes EXPIRED and its
// slots go back to the server, in one transaction. A Games condition failure
// means the host claimed it (or it closed): applied=false, no retry. A
// TransactionConflict is retried up to 3 times.
func (d *DynamoStore) ExpireGame(ctx context.Context, g Game, now, ttl int64) (bool, error) {
	held := num(int64(g.ReservedSlots))
	in := &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
		{Update: &types.Update{
			TableName: aws.String(d.tables.Games),
			Key:       map[string]types.AttributeValue{"pin": str(g.Pin)},
			UpdateExpression: aws.String("SET #st = :expired, endedAt = :now, playerCount = :zero, " +
				"reservedSlots = :zero, #ttl = :ttl"),
			ConditionExpression:      aws.String("serverId = :sid AND #st = :created AND reservedSlots = :held"),
			ExpressionAttributeNames: map[string]string{"#st": "status", "#ttl": "ttl"},
			ExpressionAttributeValues: map[string]types.AttributeValue{
				":expired": str(gameExpired),
				":created": str(GameCreated),
				":now":     num(now),
				":zero":    num(0),
				":ttl":     num(ttl),
				":sid":     str(g.ServerID),
				":held":    held,
			},
		}},
		{Update: &types.Update{
			TableName:                 aws.String(d.tables.Servers),
			Key:                       map[string]types.AttributeValue{"serverId": str(g.ServerID)},
			UpdateExpression:          aws.String("SET reserved = reserved - :held"),
			ConditionExpression:       aws.String("reserved >= :held"),
			ExpressionAttributeValues: map[string]types.AttributeValue{":held": held},
		}},
	}}

	for attempt := 0; ; attempt++ {
		_, err := d.db.TransactWriteItems(ctx, in)
		if err == nil {
			return true, nil
		}
		var canceled *types.TransactionCanceledException
		if !errors.As(err, &canceled) {
			return false, err
		}
		gameCode, serverCode := reasonCode(canceled, 0), reasonCode(canceled, 1)
		switch {
		case gameCode == "ConditionalCheckFailed":
			return false, nil // claimed or closed at the last moment
		case (gameCode == "TransactionConflict" || serverCode == "TransactionConflict") && attempt < 3:
			select {
			case <-time.After(d.conflictBackoff()):
			case <-ctx.Done():
				return false, ctx.Err()
			}
		default:
			// Includes a Servers condition failure: the server row is gone or
			// its count is off. Reported; step 1 handles dead servers.
			return false, err
		}
	}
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

// DeleteServer removes a DRAINING (with reserved = 0) or DEAD row. The game
// server's heartbeat (W8) then fails its attribute_exists condition and the
// process shuts down.
func (d *DynamoStore) DeleteServer(ctx context.Context, serverID, status string) (bool, error) {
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
	return conditional(err)
}

// conditional turns a write error into (applied, err): a failed condition is
// (false, nil).
func conditional(err error) (bool, error) {
	if err == nil {
		return true, nil
	}
	var failed *types.ConditionalCheckFailedException
	if errors.As(err, &failed) {
		return false, nil
	}
	return false, err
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
