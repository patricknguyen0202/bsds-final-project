package store

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/game"
)

// These tests need DynamoDB Local (see registry_test.go) and are skipped
// without AWS_ENDPOINT_URL.

const (
	testServer = "i-0abc"
	testPin    = "482193"
)

// newTestGames builds a Games store on the four tables, with the Servers row
// of a server that holds 1000 reserved slots.
func newTestGames(t *testing.T) (*Games, *Registry) {
	t.Helper()
	r := newTestRegistry(t) // creates Servers and Games
	ctx := context.Background()
	r.tables.Quizzes = "Quizzes-" + t.Name()
	r.tables.Results = "Results-" + t.Name()

	_, err := r.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:   aws.String(r.tables.Quizzes),
		BillingMode: types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{
			{AttributeName: aws.String("quizId"), AttributeType: types.ScalarAttributeTypeS}},
		KeySchema: []types.KeySchemaElement{{AttributeName: aws.String("quizId"), KeyType: types.KeyTypeHash}},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, err = r.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:   aws.String(r.tables.Results),
		BillingMode: types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{
			{AttributeName: aws.String("gameId"), AttributeType: types.ScalarAttributeTypeS},
			{AttributeName: aws.String("position"), AttributeType: types.ScalarAttributeTypeN}},
		KeySchema: []types.KeySchemaElement{
			{AttributeName: aws.String("gameId"), KeyType: types.KeyTypeHash},
			{AttributeName: aws.String("position"), KeyType: types.KeyTypeRange}},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_, _ = r.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(r.tables.Quizzes)})
		_, _ = r.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(r.tables.Results)})
	})

	// The server holds the 1000 slots of the game placed on it.
	if err := r.Register(ctx, info); err != nil {
		t.Fatal(err)
	}
	_, err = r.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                 aws.String(r.tables.Servers),
		Key:                       map[string]types.AttributeValue{"serverId": strVal(info.ServerID)},
		UpdateExpression:          aws.String("SET reserved = :r"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":r": numVal(1000)},
	})
	if err != nil {
		t.Fatal(err)
	}
	return &Games{db: r.db, tables: r.tables, now: func() time.Time { return fixedNow }}, r
}

// putCreatedGame inserts the Games item the Directory writes (W1).
func putCreatedGame(t *testing.T, r *Registry) {
	t.Helper()
	_, err := r.db.PutItem(context.Background(), &dynamodb.PutItemInput{
		TableName: aws.String(r.tables.Games),
		Item: map[string]types.AttributeValue{
			"pin": strVal(testPin), "gameId": strVal("g-1"), "quizId": strVal("quiz-1"),
			"serverId": strVal(info.ServerID), "status": strVal("CREATED"), "hostTokenHash": strVal("abc123"),
			"maxPlayers": numVal(1000), "reservedSlots": numVal(1000), "createdAt": numVal(1),
		},
	})
	if err != nil {
		t.Fatal(err)
	}
}

func serverReserved(t *testing.T, r *Registry) string {
	t.Helper()
	return num(getItem(t, r, r.tables.Servers, "serverId", info.ServerID), "reserved")
}

func TestGetGameAndQuiz(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)

	row, err := g.GetGame(ctx, testPin)
	if err != nil {
		t.Fatal(err)
	}
	want := game.GameRow{Pin: testPin, GameID: "g-1", QuizID: "quiz-1", ServerID: info.ServerID,
		Status: "CREATED", HostTokenHash: "abc123", MaxPlayers: 1000, ReservedSlots: 1000}
	if row != want {
		t.Errorf("GetGame = %+v, want %+v", row, want)
	}
	if _, err := g.GetGame(ctx, "000000"); !errors.Is(err, game.ErrNotFound) {
		t.Errorf("unknown pin: err = %v, want ErrNotFound", err)
	}

	_, err = r.db.PutItem(ctx, &dynamodb.PutItemInput{TableName: aws.String(r.tables.Quizzes), Item: map[string]types.AttributeValue{
		"quizId": strVal("quiz-1"), "title": strVal("Basics"),
		"questions": &types.AttributeValueMemberL{Value: []types.AttributeValue{
			&types.AttributeValueMemberM{Value: map[string]types.AttributeValue{
				"text": strVal("Q?"), "correctIndex": numVal(2), "timeLimitSec": numVal(20),
				"options": &types.AttributeValueMemberL{Value: []types.AttributeValue{strVal("a"), strVal("b"), strVal("c"), strVal("d")}},
			}},
		}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	quiz, err := g.GetQuiz(ctx, "quiz-1")
	if err != nil {
		t.Fatal(err)
	}
	if quiz.Title != "Basics" || len(quiz.Questions) != 1 {
		t.Fatalf("quiz = %+v", quiz)
	}
	q := quiz.Questions[0]
	if q.Text != "Q?" || q.CorrectIndex != 2 || q.TimeLimitMs != 20000 || len(q.Options) != 4 || q.Options[3] != "d" {
		t.Errorf("question = %+v", q)
	}
	if _, err := g.GetQuiz(ctx, "missing"); !errors.Is(err, game.ErrNotFound) {
		t.Errorf("unknown quiz: err = %v, want ErrNotFound", err)
	}
}

func TestClaimMovesCreatedToLobbyOnce(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)

	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}
	if got := str(getItem(t, r, r.tables.Games, "pin", testPin), "status"); got != "LOBBY" {
		t.Errorf("status = %s, want LOBBY", got)
	}
	if err := g.Claim(ctx, testPin, info.ServerID); !errors.Is(err, game.ErrConditionFailed) {
		t.Errorf("second claim: err = %v, want ErrConditionFailed", err)
	}
}

func TestClaimRefusesAnotherServer(t *testing.T) {
	g, r := newTestGames(t)
	putCreatedGame(t, r)
	if err := g.Claim(context.Background(), testPin, "i-other"); !errors.Is(err, game.ErrConditionFailed) {
		t.Errorf("err = %v, want ErrConditionFailed", err)
	}
	if got := str(getItem(t, r, r.tables.Games, "pin", testPin), "status"); got != "CREATED" {
		t.Errorf("status = %s, want CREATED", got)
	}
}

func TestStartShrinksReservationOnce(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)
	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}

	if err := g.Start(ctx, testPin, info.ServerID, 1000, 40); err != nil {
		t.Fatal(err)
	}
	row := getItem(t, r, r.tables.Games, "pin", testPin)
	if str(row, "status") != "PLAYING" || num(row, "reservedSlots") != "40" {
		t.Errorf("game after start: %v", row)
	}
	if got := serverReserved(t, r); got != "40" {
		t.Errorf("server reserved = %s, want 40 (1000 - 960)", got)
	}

	// A retry must not subtract again.
	if err := g.Start(ctx, testPin, info.ServerID, 1000, 40); !errors.Is(err, game.ErrConditionFailed) {
		t.Errorf("second start: err = %v, want ErrConditionFailed", err)
	}
	if got := serverReserved(t, r); got != "40" {
		t.Errorf("server reserved after retry = %s, want 40", got)
	}
}

func TestFinishWritesResultsAndReleasesSlotsOnce(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)
	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}
	if err := g.Start(ctx, testPin, info.ServerID, 1000, 3); err != nil {
		t.Fatal(err)
	}

	in := game.FinishInput{
		Pin: testPin, GameID: "g-1", ServerID: info.ServerID, Terminal: "ENDED",
		From: []string{"LOBBY", "PLAYING"}, PlayerCount: 3, Held: 3, TTLSec: 3600,
		Results: []game.ResultRow{{Position: 1, Rank: 1, Username: "bob", Score: 1750},
			{Position: 2, Rank: 2, Username: "alice", Score: 975}, {Position: 3, Rank: 2, Username: "dan", Score: 975}},
	}
	if err := g.Finish(ctx, in); err != nil {
		t.Fatal(err)
	}

	row := getItem(t, r, r.tables.Games, "pin", testPin)
	if str(row, "status") != "ENDED" || num(row, "playerCount") != "3" || num(row, "reservedSlots") != "0" ||
		num(row, "endedAt") != fmt.Sprint(fixedNow.Unix()) || num(row, "ttl") != fmt.Sprint(fixedNow.Unix()+3600) {
		t.Errorf("game after finish: %v", row)
	}
	if got := serverReserved(t, r); got != "0" {
		t.Errorf("server reserved = %s, want 0 (the game's 3 slots released)", got)
	}

	out, err := r.db.Query(ctx, &dynamodb.QueryInput{
		TableName:                 aws.String(r.tables.Results),
		KeyConditionExpression:    aws.String("gameId = :g"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":g": strVal("g-1")},
		ConsistentRead:            aws.Bool(true),
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(out.Items) != 3 {
		t.Fatalf("results rows = %d, want 3", len(out.Items))
	}
	first, third := out.Items[0], out.Items[2]
	if str(first, "username") != "bob" || num(first, "rank") != "1" || num(first, "score") != "1750" ||
		num(first, "position") != "1" || num(first, "ttl") != fmt.Sprint(fixedNow.Unix()+3600) {
		t.Errorf("first row = %v", first)
	}
	if str(third, "username") != "dan" || num(third, "rank") != "2" || num(third, "position") != "3" {
		t.Errorf("tied third row = %v (tied players must both be kept)", third)
	}

	// A second close (the Fleet Manager racing the game server) releases nothing more.
	if err := g.Finish(ctx, in); !errors.Is(err, game.ErrConditionFailed) {
		t.Errorf("second finish: err = %v, want ErrConditionFailed", err)
	}
	if got := serverReserved(t, r); got != "0" {
		t.Errorf("server reserved after second finish = %s, want 0", got)
	}
}

func TestFinishFromLobbyReleasesTheWholeReservation(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)
	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}

	// The host ended the game before start: W4 never ran, 1000 slots are held.
	err := g.Finish(ctx, game.FinishInput{
		Pin: testPin, GameID: "g-1", ServerID: info.ServerID, Terminal: "ENDED",
		From: []string{"LOBBY", "PLAYING"}, PlayerCount: 0, Held: 1000, TTLSec: 60,
	})
	if err != nil {
		t.Fatal(err)
	}
	if got := serverReserved(t, r); got != "0" {
		t.Errorf("server reserved = %s, want 0", got)
	}
}

func TestFinishWithWrongHeldChangesNothing(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)
	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}
	// The game holds 1000 slots, but the caller thinks it holds 3.
	err := g.Finish(ctx, game.FinishInput{
		Pin: testPin, GameID: "g-1", ServerID: info.ServerID, Terminal: "ENDED",
		From: []string{"LOBBY"}, Held: 3, TTLSec: 60,
	})
	if !errors.Is(err, game.ErrConditionFailed) {
		t.Fatalf("err = %v, want ErrConditionFailed", err)
	}
	if got := str(getItem(t, r, r.tables.Games, "pin", testPin), "status"); got != "LOBBY" {
		t.Errorf("status = %s, want LOBBY", got)
	}
	if got := serverReserved(t, r); got != "1000" {
		t.Errorf("server reserved = %s, want 1000", got)
	}
}

func TestWriteResultsBatchesOfMoreThan25(t *testing.T) {
	g, r := newTestGames(t)
	ctx := context.Background()
	putCreatedGame(t, r)
	if err := g.Claim(ctx, testPin, info.ServerID); err != nil {
		t.Fatal(err)
	}
	var rows []game.ResultRow
	for i := 1; i <= 60; i++ {
		rows = append(rows, game.ResultRow{Position: i, Rank: i, Username: fmt.Sprintf("p%02d", i), Score: 1000 - i})
	}
	err := g.Finish(ctx, game.FinishInput{Pin: testPin, GameID: "g-1", ServerID: info.ServerID, Terminal: "ENDED",
		From: []string{"LOBBY"}, PlayerCount: 60, Held: 1000, Results: rows, TTLSec: 60})
	if err != nil {
		t.Fatal(err)
	}
	out, err := r.db.Query(ctx, &dynamodb.QueryInput{
		TableName: aws.String(r.tables.Results), KeyConditionExpression: aws.String("gameId = :g"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":g": strVal("g-1")},
		Select:                    types.SelectCount, ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		t.Fatal(err)
	}
	if out.Count != 60 {
		t.Errorf("results rows = %d, want 60", out.Count)
	}
}
