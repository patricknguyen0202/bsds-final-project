package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/game"
)

// Games is the DynamoDB implementation of game.Store: the quiz and game
// reads, and the writes W3 (claim), W4 (start) and W5 (finish) from
// docs/data-storage-spec.md.
type Games struct {
	db     *dynamodb.Client
	tables Tables
	now    func() time.Time
}

var _ game.Store = (*Games)(nil)

// NewGames builds a store on a client from newClient.
func NewGames(ctx context.Context, tables Tables) (*Games, error) {
	db, err := newClient(ctx)
	if err != nil {
		return nil, err
	}
	return &Games{db: db, tables: tables, now: time.Now}, nil
}

type gameItem struct {
	Pin           string `dynamodbav:"pin"`
	GameID        string `dynamodbav:"gameId"`
	QuizID        string `dynamodbav:"quizId"`
	ServerID      string `dynamodbav:"serverId"`
	Status        string `dynamodbav:"status"`
	HostTokenHash string `dynamodbav:"hostTokenHash"`
	MaxPlayers    int    `dynamodbav:"maxPlayers"`
	ReservedSlots int    `dynamodbav:"reservedSlots"`
}

// GetGame reads Games[pin] with a strongly consistent read.
func (s *Games) GetGame(ctx context.Context, pin string) (game.GameRow, error) {
	out, err := s.db.GetItem(ctx, &dynamodb.GetItemInput{
		TableName:      aws.String(s.tables.Games),
		Key:            map[string]types.AttributeValue{"pin": strVal(pin)},
		ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		return game.GameRow{}, fmt.Errorf("get game: %w", err)
	}
	if len(out.Item) == 0 {
		return game.GameRow{}, game.ErrNotFound
	}
	var it gameItem
	if err := attributevalue.UnmarshalMap(out.Item, &it); err != nil {
		return game.GameRow{}, fmt.Errorf("decode game: %w", err)
	}
	return game.GameRow(it), nil
}

type questionItem struct {
	Text         string   `dynamodbav:"text"`
	Options      []string `dynamodbav:"options"`
	CorrectIndex int      `dynamodbav:"correctIndex"`
	TimeLimitSec int      `dynamodbav:"timeLimitSec"`
}

type quizItem struct {
	QuizID    string         `dynamodbav:"quizId"`
	Title     string         `dynamodbav:"title"`
	Questions []questionItem `dynamodbav:"questions"`
}

// GetQuiz reads Quizzes[quizID].
func (s *Games) GetQuiz(ctx context.Context, quizID string) (game.Quiz, error) {
	out, err := s.db.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: aws.String(s.tables.Quizzes),
		Key:       map[string]types.AttributeValue{"quizId": strVal(quizID)},
	})
	if err != nil {
		return game.Quiz{}, fmt.Errorf("get quiz: %w", err)
	}
	if len(out.Item) == 0 {
		return game.Quiz{}, game.ErrNotFound
	}
	var it quizItem
	if err := attributevalue.UnmarshalMap(out.Item, &it); err != nil {
		return game.Quiz{}, fmt.Errorf("decode quiz: %w", err)
	}
	q := game.Quiz{ID: it.QuizID, Title: it.Title}
	for _, qi := range it.Questions {
		q.Questions = append(q.Questions, game.Question{
			Text: qi.Text, Options: qi.Options, CorrectIndex: qi.CorrectIndex, TimeLimitMs: qi.TimeLimitSec * 1000,
		})
	}
	return q, nil
}

// Claim is W3: CREATED to LOBBY, only for a game placed on this server.
func (s *Games) Claim(ctx context.Context, pin, serverID string) error {
	_, err := s.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(s.tables.Games),
		Key:                      map[string]types.AttributeValue{"pin": strVal(pin)},
		UpdateExpression:         aws.String("SET #st = :lobby"),
		ConditionExpression:      aws.String("serverId = :me AND #st = :created"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":lobby": strVal(game.StatusLobby), ":created": strVal(game.StatusCreated), ":me": strVal(serverID),
		},
	})
	return mapError(err)
}

// Start is W4: the game turns PLAYING and its reservation shrinks from max to n.
func (s *Games) Start(ctx context.Context, pin, serverID string, max, n int) error {
	delta := max - n
	_, err := s.db.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{
		TransactItems: []types.TransactWriteItem{
			{Update: &types.Update{
				TableName:                aws.String(s.tables.Games),
				Key:                      map[string]types.AttributeValue{"pin": strVal(pin)},
				UpdateExpression:         aws.String("SET #st = :playing, reservedSlots = :n"),
				ConditionExpression:      aws.String("serverId = :me AND #st = :lobby AND reservedSlots = :max"),
				ExpressionAttributeNames: map[string]string{"#st": "status"},
				ExpressionAttributeValues: map[string]types.AttributeValue{
					":playing": strVal(game.StatusPlaying), ":lobby": strVal(game.StatusLobby),
					":me": strVal(serverID), ":n": numVal(int64(n)), ":max": numVal(int64(max)),
				},
			}},
			{Update: &types.Update{
				TableName:                 aws.String(s.tables.Servers),
				Key:                       map[string]types.AttributeValue{"serverId": strVal(serverID)},
				UpdateExpression:          aws.String("SET reserved = reserved - :delta"),
				ConditionExpression:       aws.String("reserved >= :delta"),
				ExpressionAttributeValues: map[string]types.AttributeValue{":delta": numVal(int64(delta))},
			}},
		},
	})
	return mapError(err)
}

type resultItem struct {
	GameID   string `dynamodbav:"gameId"`
	Position int    `dynamodbav:"position"`
	Rank     int    `dynamodbav:"rank"`
	Username string `dynamodbav:"username"`
	Score    int    `dynamodbav:"score"`
	TTL      int64  `dynamodbav:"ttl"`
}

// Finish writes the Results rows, then W5: the game turns terminal and its
// held slots go back to the server, in one transaction. Writing the rows
// first means an ENDED game always has results. The rows are deterministic,
// so a retry rewrites the same data.
func (s *Games) Finish(ctx context.Context, in game.FinishInput) error {
	now := s.now()
	ttl := now.Add(time.Duration(in.TTLSec) * time.Second).Unix()

	if err := s.writeResults(ctx, in, ttl); err != nil {
		return err
	}

	from := make([]string, len(in.From))
	values := map[string]types.AttributeValue{
		":terminal": strVal(in.Terminal), ":now": numVal(now.Unix()), ":pc": numVal(int64(in.PlayerCount)),
		":zero": numVal(0), ":ttl": numVal(ttl), ":me": strVal(in.ServerID), ":held": numVal(int64(in.Held)),
	}
	names := ""
	for i, st := range in.From {
		key := fmt.Sprintf(":from%d", i)
		values[key] = strVal(st)
		from[i] = key
		if i > 0 {
			names += ", "
		}
		names += key
	}
	_, err := s.db.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{
		TransactItems: []types.TransactWriteItem{
			{Update: &types.Update{
				TableName: aws.String(s.tables.Games),
				Key:       map[string]types.AttributeValue{"pin": strVal(in.Pin)},
				UpdateExpression: aws.String(
					"SET #st = :terminal, endedAt = :now, playerCount = :pc, reservedSlots = :zero, #ttl = :ttl"),
				ConditionExpression: aws.String(
					"serverId = :me AND #st IN (" + names + ") AND reservedSlots = :held"),
				ExpressionAttributeNames:  map[string]string{"#st": "status", "#ttl": "ttl"},
				ExpressionAttributeValues: values,
			}},
			{Update: &types.Update{
				TableName:                 aws.String(s.tables.Servers),
				Key:                       map[string]types.AttributeValue{"serverId": strVal(in.ServerID)},
				UpdateExpression:          aws.String("SET reserved = reserved - :held"),
				ConditionExpression:       aws.String("reserved >= :held"),
				ExpressionAttributeValues: map[string]types.AttributeValue{":held": numVal(int64(in.Held))},
			}},
		},
	})
	return mapError(err)
}

func (s *Games) writeResults(ctx context.Context, in game.FinishInput, ttl int64) error {
	requests := make([]types.WriteRequest, 0, len(in.Results))
	for _, r := range in.Results {
		item, err := attributevalue.MarshalMap(resultItem{
			GameID: in.GameID, Position: r.Position, Rank: r.Rank, Username: r.Username, Score: r.Score, TTL: ttl,
		})
		if err != nil {
			return err
		}
		requests = append(requests, types.WriteRequest{PutRequest: &types.PutRequest{Item: item}})
	}
	for len(requests) > 0 {
		batch := requests[:min(25, len(requests))]
		requests = requests[len(batch):]
		pending := map[string][]types.WriteRequest{s.tables.Results: batch}
		for try := 0; len(pending) > 0; try++ {
			if try > 5 {
				return errors.New("results write: unprocessed items after retries")
			}
			out, err := s.db.BatchWriteItem(ctx, &dynamodb.BatchWriteItemInput{RequestItems: pending})
			if err != nil {
				return fmt.Errorf("write results: %w", err)
			}
			pending = out.UnprocessedItems
			if len(pending) > 0 {
				time.Sleep(time.Duration(50<<try) * time.Millisecond)
			}
		}
	}
	return nil
}

// mapError turns DynamoDB's condition and transaction errors into the game
// package's errors. A cancelled transaction names the reason for each action.
func mapError(err error) error {
	if err == nil {
		return nil
	}
	var failed *types.ConditionalCheckFailedException
	if errors.As(err, &failed) {
		return game.ErrConditionFailed
	}
	var cancelled *types.TransactionCanceledException
	if errors.As(err, &cancelled) {
		conflict := false
		for _, r := range cancelled.CancellationReasons {
			switch aws.ToString(r.Code) {
			case "ConditionalCheckFailed":
				return game.ErrConditionFailed
			case "TransactionConflict":
				conflict = true
			}
		}
		if conflict {
			return game.ErrConflict
		}
	}
	return err
}

func strVal(s string) types.AttributeValue { return &types.AttributeValueMemberS{Value: s} }

func numVal(n int64) types.AttributeValue { return numberValue(n) }
