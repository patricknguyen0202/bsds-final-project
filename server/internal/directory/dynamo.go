package directory

import (
	"context"
	"errors"
	"fmt"
	"strconv"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// quizProjection leaves out questions, so the answers are never returned.
const quizProjection = "quizId, title, questionCount, defaultTimeLimitSec"

// DynamoStore is the DynamoDB implementation of Store.
type DynamoStore struct {
	db                               *dynamodb.Client
	servers, games, quizzes, results string
}

// NewDynamoStore uses the table names in cfg.
func NewDynamoStore(db *dynamodb.Client, cfg Config) *DynamoStore {
	return &DynamoStore{db: db, servers: cfg.ServersTable, games: cfg.GamesTable, quizzes: cfg.QuizzesTable, results: cfg.ResultsTable}
}

// ListQuizzes scans one page of Quizzes.
func (d *DynamoStore) ListQuizzes(ctx context.Context, limit int, start map[string]string) ([]QuizSummary, map[string]string, error) {
	in := &dynamodb.ScanInput{
		TableName:            aws.String(d.quizzes),
		Limit:                aws.Int32(int32(limit)),
		ProjectionExpression: aws.String(quizProjection),
	}
	if start != nil {
		in.ExclusiveStartKey = map[string]types.AttributeValue{"quizId": str(start["quizId"])}
	}
	out, err := d.db.Scan(ctx, in)
	if err != nil {
		return nil, nil, fmt.Errorf("scan quizzes: %w", err)
	}
	var quizzes []QuizSummary
	if err := attributevalue.UnmarshalListOfMaps(out.Items, &quizzes); err != nil {
		return nil, nil, fmt.Errorf("decode quizzes: %w", err)
	}
	var next map[string]string
	if id, ok := out.LastEvaluatedKey["quizId"].(*types.AttributeValueMemberS); ok {
		next = map[string]string{"quizId": id.Value}
	}
	return quizzes, next, nil
}

// GetQuiz reads one quiz without its questions.
func (d *DynamoStore) GetQuiz(ctx context.Context, quizID string) (QuizSummary, bool, error) {
	var q QuizSummary
	ok, err := d.getItem(ctx, &dynamodb.GetItemInput{
		TableName:            aws.String(d.quizzes),
		Key:                  map[string]types.AttributeValue{"quizId": str(quizID)},
		ProjectionExpression: aws.String(quizProjection),
	}, &q)
	return q, ok, err
}

// QuizExists reads only the key of Quizzes[quizID].
func (d *DynamoStore) QuizExists(ctx context.Context, quizID string) (bool, error) {
	return d.getItem(ctx, &dynamodb.GetItemInput{
		TableName:            aws.String(d.quizzes),
		Key:                  map[string]types.AttributeValue{"quizId": str(quizID)},
		ProjectionExpression: aws.String("quizId"),
	}, &QuizSummary{})
}

// ScanServers reads every Servers row, strongly consistent so placement sees
// the latest reservations.
func (d *DynamoStore) ScanServers(ctx context.Context) ([]Server, error) {
	var servers []Server
	p := dynamodb.NewScanPaginator(d.db, &dynamodb.ScanInput{TableName: aws.String(d.servers), ConsistentRead: aws.Bool(true)})
	for p.HasMorePages() {
		page, err := p.NextPage(ctx)
		if err != nil {
			return nil, fmt.Errorf("scan servers: %w", err)
		}
		var rows []Server
		if err := attributevalue.UnmarshalListOfMaps(page.Items, &rows); err != nil {
			return nil, fmt.Errorf("decode servers: %w", err)
		}
		servers = append(servers, rows...)
	}
	return servers, nil
}

// CreateGame is W1: one transaction that reserves g.MaxPlayers slots on s and
// puts g. Conditions cannot do arithmetic, so the reserve checks
// reserved <= capacity - n, computed here from s; capacity never changes.
func (d *DynamoStore) CreateGame(ctx context.Context, s Server, g Game, cutoff int64) error {
	item, err := attributevalue.MarshalMap(g)
	if err != nil {
		return fmt.Errorf("encode game %s: %w", g.Pin, err)
	}
	n := int64(g.MaxPlayers)
	_, err = d.db.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{TransactItems: []types.TransactWriteItem{
		{Update: &types.Update{
			TableName:                aws.String(d.servers),
			Key:                      map[string]types.AttributeValue{"serverId": str(s.ServerID)},
			UpdateExpression:         aws.String("SET reserved = reserved + :n REMOVE emptySince"),
			ConditionExpression:      aws.String("#st = :active AND heartbeatAt >= :cutoff AND reserved <= :maxBefore"),
			ExpressionAttributeNames: map[string]string{"#st": "status"},
			ExpressionAttributeValues: map[string]types.AttributeValue{
				":n": num(n), ":active": str(statusActive), ":cutoff": num(cutoff), ":maxBefore": num(int64(s.Capacity) - n),
			},
		}},
		{Put: &types.Put{
			TableName:           aws.String(d.games),
			Item:                item,
			ConditionExpression: aws.String("attribute_not_exists(pin)"),
		}},
	}})
	var canceled *types.TransactionCanceledException
	if errors.As(err, &canceled) {
		return cancellationError(canceled)
	}
	if err != nil {
		return fmt.Errorf("W1 for game %s on server %s: %w", g.Pin, s.ServerID, err)
	}
	return nil
}

// cancellationError maps W1's CancellationReasons (0: the Servers update,
// 1: the Games put) to the errors the retry loop acts on. A conflict on
// either item wins, and a failed server condition wins over a taken PIN,
// since moving to the next server also draws a new PIN.
func cancellationError(e *types.TransactionCanceledException) error {
	code := func(i int) string {
		if i < len(e.CancellationReasons) {
			return aws.ToString(e.CancellationReasons[i].Code)
		}
		return ""
	}
	switch {
	case code(0) == "TransactionConflict" || code(1) == "TransactionConflict":
		return ErrTxConflict
	case code(0) == "ConditionalCheckFailed":
		return ErrServerRejected
	case code(1) == "ConditionalCheckFailed":
		return ErrPinTaken
	}
	return fmt.Errorf("W1 cancelled: %w", e)
}

// GetGame reads the attributes both game routes need, strongly consistent so
// a game the host just created is visible at once.
func (d *DynamoStore) GetGame(ctx context.Context, pin string) (Game, bool, error) {
	var g Game
	ok, err := d.getItem(ctx, &dynamodb.GetItemInput{
		TableName:                aws.String(d.games),
		Key:                      map[string]types.AttributeValue{"pin": str(pin)},
		ConsistentRead:           aws.Bool(true),
		ProjectionExpression:     aws.String("pin, gameId, quizId, wsUrl, #st, endedAt, playerCount"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
	}, &g)
	return g, ok, err
}

// TopResults queries positions 1 to limit. position is a reserved word, hence
// #pos; there is no projection, so rank never needs an alias.
func (d *DynamoStore) TopResults(ctx context.Context, gameID string, limit int) ([]ResultRow, error) {
	out, err := d.db.Query(ctx, &dynamodb.QueryInput{
		TableName:                aws.String(d.results),
		KeyConditionExpression:   aws.String("gameId = :g AND #pos BETWEEN :one AND :limit"),
		ExpressionAttributeNames: map[string]string{"#pos": "position"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":g": str(gameID), ":one": num(1), ":limit": num(int64(limit)),
		},
		ScanIndexForward: aws.Bool(true),
		Limit:            aws.Int32(int32(limit)),
	})
	if err != nil {
		return nil, fmt.Errorf("query results of game %s: %w", gameID, err)
	}
	var rows []ResultRow
	if err := attributevalue.UnmarshalListOfMaps(out.Items, &rows); err != nil {
		return nil, fmt.Errorf("decode results of game %s: %w", gameID, err)
	}
	return rows, nil
}

// getItem runs in and decodes the item into out. It reports false when there
// is no item.
func (d *DynamoStore) getItem(ctx context.Context, in *dynamodb.GetItemInput, out any) (bool, error) {
	res, err := d.db.GetItem(ctx, in)
	if err != nil {
		return false, fmt.Errorf("get from %s: %w", *in.TableName, err)
	}
	if res.Item == nil {
		return false, nil
	}
	if err := attributevalue.UnmarshalMap(res.Item, out); err != nil {
		return false, fmt.Errorf("decode item from %s: %w", *in.TableName, err)
	}
	return true, nil
}

func str(s string) types.AttributeValue { return &types.AttributeValueMemberS{Value: s} }

func num(n int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: strconv.FormatInt(n, 10)}
}
