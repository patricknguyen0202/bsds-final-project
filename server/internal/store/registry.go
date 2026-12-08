// Package store holds the game server's DynamoDB writes. Registry implements
// lifecycle.Registry: W2 (registration) and W8 (heartbeat) from
// docs/data-storage-spec.md.
package store

import (
	"context"
	"errors"
	"fmt"
	"os"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/lifecycle"
)

const (
	// Game and server status values (spec: Games and Servers tables).
	statusActive  = "ACTIVE"
	statusFailed  = "FAILED"
	statusCreated = "CREATED"
	statusLobby   = "LOBBY"
	statusPlaying = "PLAYING"

	serverIDIndex = "ServerIdIndex"

	// A game's row is kept for 7 days after it reaches a terminal status.
	terminalTTL = 7 * 24 * time.Hour
)

// Tables names the DynamoDB tables the game server uses. The registry needs
// Servers and Games; gameplay also needs Quizzes and Results.
type Tables struct {
	Servers string
	Games   string
	Quizzes string
	Results string
}

// TablesFromEnv reads SERVERS_TABLE, GAMES_TABLE, QUIZZES_TABLE and
// RESULTS_TABLE (defaults Servers, Games, Quizzes, Results).
func TablesFromEnv() Tables {
	pick := func(env, def string) string {
		if v := os.Getenv(env); v != "" {
			return v
		}
		return def
	}
	return Tables{
		Servers: pick("SERVERS_TABLE", "Servers"),
		Games:   pick("GAMES_TABLE", "Games"),
		Quizzes: pick("QUIZZES_TABLE", "Quizzes"),
		Results: pick("RESULTS_TABLE", "Results"),
	}
}

// newClient builds a DynamoDB client from the standard AWS environment
// (region, credentials, and AWS_ENDPOINT_URL for DynamoDB Local). The region
// defaults to us-east-1, the region used by api.yaml.
func newClient(ctx context.Context) (*dynamodb.Client, error) {
	cfg, err := config.LoadDefaultConfig(ctx, config.WithDefaultRegion("us-east-1"))
	if err != nil {
		return nil, fmt.Errorf("load aws config: %w", err)
	}
	return dynamodb.NewFromConfig(cfg), nil
}

// Registry is the DynamoDB implementation of lifecycle.Registry.
type Registry struct {
	db     *dynamodb.Client
	tables Tables
	now    func() time.Time
}

// NewRegistry builds a registry on a client from newClient.
func NewRegistry(ctx context.Context, tables Tables) (*Registry, error) {
	db, err := newClient(ctx)
	if err != nil {
		return nil, err
	}
	return &Registry{db: db, tables: tables, now: time.Now}, nil
}

// serverRow is the Servers item written at startup.
type serverRow struct {
	ServerID    string `dynamodbav:"serverId"`
	Address     string `dynamodbav:"address"`
	AZ          string `dynamodbav:"az"`
	Status      string `dynamodbav:"status"`
	Capacity    int    `dynamodbav:"capacity"`
	Reserved    int    `dynamodbav:"reserved"`
	Version     string `dynamodbav:"version"`
	HeartbeatAt int64  `dynamodbav:"heartbeatAt"`
	Connected   int    `dynamodbav:"connected"`
	GameCount   int    `dynamodbav:"gameCount"`
}

// Register is W2. It first fails this server's old games, so nothing placed
// after the new row exists is touched, then puts the Servers row. The put has
// no condition on purpose: a restarted process must overwrite its old row.
func (r *Registry) Register(ctx context.Context, info lifecycle.ServerInfo) error {
	if err := r.failOldGames(ctx, info.ServerID); err != nil {
		return fmt.Errorf("fail old games: %w", err)
	}

	item, err := attributevalue.MarshalMap(serverRow{
		ServerID:    info.ServerID,
		Address:     info.Address,
		AZ:          info.AZ,
		Status:      statusActive,
		Capacity:    info.Capacity,
		Reserved:    0,
		Version:     info.Version,
		HeartbeatAt: r.now().Unix(),
	})
	if err != nil {
		return err
	}
	_, err = r.db.PutItem(ctx, &dynamodb.PutItemInput{
		TableName: aws.String(r.tables.Servers),
		Item:      item,
	})
	if err != nil {
		return fmt.Errorf("put server row: %w", err)
	}
	return nil
}

// Heartbeat is W8: SET heartbeatAt, connected, gameCount, with the condition
// attribute_exists(serverId) so a late heartbeat cannot re-create a row the
// Fleet Manager removed.
func (r *Registry) Heartbeat(ctx context.Context, serverID string, connected, gameCount int) error {
	_, err := r.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName: aws.String(r.tables.Servers),
		Key: map[string]types.AttributeValue{
			"serverId": &types.AttributeValueMemberS{Value: serverID},
		},
		UpdateExpression:    aws.String("SET heartbeatAt = :now, connected = :c, gameCount = :g"),
		ConditionExpression: aws.String("attribute_exists(serverId)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":now": numberValue(r.now().Unix()),
			":c":   numberValue(int64(connected)),
			":g":   numberValue(int64(gameCount)),
		},
	})
	var failed *types.ConditionalCheckFailedException
	if errors.As(err, &failed) {
		return lifecycle.ErrNotRegistered
	}
	return err
}

// failOldGames queries ServerIdIndex for this server's games still in CREATED,
// LOBBY or PLAYING and fails each one (W7b). The index is eventually
// consistent, so a game can be missed or already closed; the conditional write
// on the base table makes both harmless.
func (r *Registry) failOldGames(ctx context.Context, serverID string) error {
	pager := dynamodb.NewQueryPaginator(r.db, &dynamodb.QueryInput{
		TableName:                aws.String(r.tables.Games),
		IndexName:                aws.String(serverIDIndex),
		KeyConditionExpression:   aws.String("serverId = :sid"),
		FilterExpression:         aws.String("#st IN (:created, :lobby, :playing)"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":sid":     &types.AttributeValueMemberS{Value: serverID},
			":created": &types.AttributeValueMemberS{Value: statusCreated},
			":lobby":   &types.AttributeValueMemberS{Value: statusLobby},
			":playing": &types.AttributeValueMemberS{Value: statusPlaying},
		},
	})
	for pager.HasMorePages() {
		page, err := pager.NextPage(ctx)
		if err != nil {
			return err
		}
		for _, game := range page.Items {
			pin, ok := game["pin"].(*types.AttributeValueMemberS)
			if !ok {
				continue
			}
			if err := r.failGame(ctx, pin.Value, serverID); err != nil {
				return fmt.Errorf("game %s: %w", pin.Value, err)
			}
		}
	}
	return nil
}

// failGame is the games-only fail write (W7b). There is no Servers decrement:
// the old server row is about to be overwritten.
func (r *Registry) failGame(ctx context.Context, pin, serverID string) error {
	now := r.now()
	_, err := r.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName: aws.String(r.tables.Games),
		Key: map[string]types.AttributeValue{
			"pin": &types.AttributeValueMemberS{Value: pin},
		},
		UpdateExpression:    aws.String("SET #st = :failed, endedAt = :now, reservedSlots = :zero, #ttl = :ttl"),
		ConditionExpression: aws.String("serverId = :sid AND #st IN (:created, :lobby, :playing)"),
		ExpressionAttributeNames: map[string]string{
			"#st":  "status",
			"#ttl": "ttl",
		},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":failed":  &types.AttributeValueMemberS{Value: statusFailed},
			":now":     numberValue(now.Unix()),
			":zero":    numberValue(0),
			":ttl":     numberValue(now.Add(terminalTTL).Unix()),
			":sid":     &types.AttributeValueMemberS{Value: serverID},
			":created": &types.AttributeValueMemberS{Value: statusCreated},
			":lobby":   &types.AttributeValueMemberS{Value: statusLobby},
			":playing": &types.AttributeValueMemberS{Value: statusPlaying},
		},
	})
	var closed *types.ConditionalCheckFailedException
	if errors.As(err, &closed) {
		return nil // already terminal, or moved to another server
	}
	return err
}

func numberValue(n int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: fmt.Sprintf("%d", n)}
}
