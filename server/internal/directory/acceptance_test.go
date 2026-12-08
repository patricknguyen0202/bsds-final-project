package directory

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-lambda-go/events"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/google/uuid"
)

// These tests need DynamoDB Local:
//
//	docker run -d --rm --name ddb-local -p 8000:8000 amazon/dynamodb-local
//	AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local \
//	  AWS_SECRET_ACCESS_KEY=local go test ./internal/directory
//
// Without AWS_ENDPOINT_URL they are skipped, so they never touch a real account.

var fixedNow = time.Unix(1_800_000_000, 0) // 2027-01-15T08:00:00Z

// local is a Handler wired to its own DynamoDB Local tables.
type local struct {
	t     *testing.T
	db    *dynamodb.Client
	h     *Handler
	fleet *fakeFleet
}

// newLocal creates the four tables, named after the test, with the keys of
// infra/dynamodb/tables.tf. The Directory uses none of the Games indexes.
func newLocal(t *testing.T) *local {
	t.Helper()
	if os.Getenv("AWS_ENDPOINT_URL") == "" {
		t.Skip("set AWS_ENDPOINT_URL to a DynamoDB Local endpoint to run")
	}
	ctx := context.Background()
	awsCfg, err := config.LoadDefaultConfig(ctx, config.WithDefaultRegion("us-east-1"))
	if err != nil {
		t.Fatal(err)
	}
	db := dynamodb.NewFromConfig(awsCfg)
	cfg := testConfig(t)
	suffix := "-" + strings.ReplaceAll(strings.ToLower(t.Name()), "/", "-")
	cfg.ServersTable += suffix
	cfg.GamesTable += suffix
	cfg.QuizzesTable += suffix
	cfg.ResultsTable += suffix

	for _, tb := range []struct{ name, hash, sort string }{
		{cfg.ServersTable, "serverId", ""},
		{cfg.GamesTable, "pin", ""},
		{cfg.QuizzesTable, "quizId", ""},
		{cfg.ResultsTable, "gameId", "position"},
	} {
		in := &dynamodb.CreateTableInput{
			TableName:            aws.String(tb.name),
			BillingMode:          types.BillingModePayPerRequest,
			AttributeDefinitions: []types.AttributeDefinition{{AttributeName: aws.String(tb.hash), AttributeType: types.ScalarAttributeTypeS}},
			KeySchema:            []types.KeySchemaElement{{AttributeName: aws.String(tb.hash), KeyType: types.KeyTypeHash}},
		}
		if tb.sort != "" {
			in.AttributeDefinitions = append(in.AttributeDefinitions, types.AttributeDefinition{AttributeName: aws.String(tb.sort), AttributeType: types.ScalarAttributeTypeN})
			in.KeySchema = append(in.KeySchema, types.KeySchemaElement{AttributeName: aws.String(tb.sort), KeyType: types.KeyTypeRange})
		}
		if _, err := db.CreateTable(ctx, in); err != nil {
			t.Fatalf("create table %s: %v", tb.name, err)
		}
		t.Cleanup(func() { _, _ = db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: in.TableName}) })
	}
	fleet := &fakeFleet{}
	return &local{t: t, db: db, fleet: fleet, h: &Handler{
		Store:  NewDynamoStore(db, cfg),
		Fleet:  fleet,
		Config: cfg,
		Now:    func() time.Time { return fixedNow },
		NewPin: NewPin,
		Sleep:  time.Sleep,
		Log:    io.Discard,
	}}
}

// put writes item, marshalled with its dynamodbav tags, into table.
func (l *local) put(table string, item any) {
	l.t.Helper()
	av, err := attributevalue.MarshalMap(item)
	if err != nil {
		l.t.Fatal(err)
	}
	if _, err := l.db.PutItem(context.Background(), &dynamodb.PutItemInput{TableName: aws.String(table), Item: av}); err != nil {
		l.t.Fatal(err)
	}
}

// putGame seeds a Games row on server s1.
func (l *local) putGame(pin, status string) {
	l.put(l.h.Config.GamesTable, Game{
		Pin: pin, GameID: "game-" + pin, QuizID: "q1", ServerID: "s1", WsURL: "ws://10.0.0.1:8080/ws",
		Status: status, MaxPlayers: 10, ReservedSlots: 10, HostTokenHash: "00", CreatedAt: fixedNow.Unix(),
	})
}

// putQuiz seeds a 1-question quiz titled "Quiz <id>".
func (l *local) putQuiz(id string) {
	l.put(l.h.Config.QuizzesTable, map[string]any{
		"quizId": id, "title": "Quiz " + id, "questionCount": 1, "defaultTimeLimitSec": 20,
		"questions": []map[string]any{{"text": "2+2?", "options": []string{"1", "2", "3", "4"}, "correctIndex": 3, "timeLimitSec": 20}},
	})
}

// putServer seeds a Servers row at ws://<id>:8080 whose heartbeat is ageSec
// old. An empty server also gets emptySince, as the Fleet Manager sets it.
func (l *local) putServer(id, status string, capacity, reserved int, ageSec int64) {
	item := map[string]any{
		"serverId": id, "address": "ws://" + id + ":8080", "status": status,
		"capacity": capacity, "reserved": reserved, "heartbeatAt": fixedNow.Unix() - ageSec,
	}
	if reserved == 0 {
		item["emptySince"] = fixedNow.Unix() - 120
	}
	l.put(l.h.Config.ServersTable, item)
}

// item reads one item, decoded into a map (numbers become float64).
func (l *local) item(table, keyName, key string) map[string]any {
	l.t.Helper()
	out, err := l.db.GetItem(context.Background(), &dynamodb.GetItemInput{
		TableName: aws.String(table), Key: map[string]types.AttributeValue{keyName: str(key)}, ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		l.t.Fatal(err)
	}
	var m map[string]any
	if err := attributevalue.UnmarshalMap(out.Item, &m); err != nil {
		l.t.Fatal(err)
	}
	return m
}

// games returns every Games row.
func (l *local) games() []Game {
	l.t.Helper()
	out, err := l.db.Scan(context.Background(), &dynamodb.ScanInput{TableName: aws.String(l.h.Config.GamesTable), ConsistentRead: aws.Bool(true)})
	if err != nil {
		l.t.Fatal(err)
	}
	var games []Game
	if err := attributevalue.UnmarshalListOfMaps(out.Items, &games); err != nil {
		l.t.Fatal(err)
	}
	return games
}

// gameCreated is api.yaml GameCreated.
type gameCreated struct {
	Pin, GameID, WsURL, HostToken, QuizID, Status, ClaimBy string
	MaxPlayers                                             int
}

// post creates a game of quiz q1 for maxPlayers and decodes the body into out.
func (l *local) post(maxPlayers int, out any) events.APIGatewayV2HTTPResponse {
	l.t.Helper()
	return l.call(event(routeCreateGame, nil, nil, fmt.Sprintf(`{"quizId":"q1","maxPlayers":%d}`, maxPlayers)), out)
}

// call sends req through Handle and decodes the body into out.
func (l *local) call(req events.APIGatewayV2HTTPRequest, out any) events.APIGatewayV2HTTPResponse {
	l.t.Helper()
	resp, err := l.h.Handle(context.Background(), req)
	if err != nil {
		l.t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(resp.Body), out); err != nil {
		l.t.Fatalf("body %q: %v", resp.Body, err)
	}
	return resp
}

func TestGetGameByStatus(t *testing.T) {
	l := newLocal(t)
	cases := []struct {
		pin, status string
		code        int
	}{
		{"100001", statusCreated, 200}, {"100002", statusLobby, 200}, {"100003", statusPlaying, 200},
		{"100004", statusEnded, 410}, {"100005", statusFailed, 410}, {"100006", statusExpired, 410},
	}
	for _, c := range cases {
		l.putGame(c.pin, c.status)
	}
	for _, c := range cases {
		want := map[string]any{"pin": c.pin, "status": c.status}
		if c.code == 200 {
			want["wsUrl"] = "ws://10.0.0.1:8080/ws"
			want["joinable"] = c.status == statusLobby
		} else {
			want["message"] = goneMessage[c.status]
		}
		var got map[string]any
		resp := l.call(event(routeGetGame, map[string]string{"pin": c.pin}, nil, ""), &got)
		if resp.StatusCode != c.code || !reflect.DeepEqual(got, want) {
			t.Errorf("%s: got %d %v, want %d %v", c.status, resp.StatusCode, got, c.code, want)
		}
	}
	if got := goneMessage[statusFailed]; got != "The game server hosting this game failed." {
		t.Errorf("FAILED message %q", got)
	}

	var e apiError
	resp := l.call(event(routeGetGame, map[string]string{"pin": "999999"}, nil, ""), &e)
	if resp.StatusCode != 404 || e != (apiError{Code: codeNotFound, Message: "Game 999999 not found"}) {
		t.Errorf("missing pin: got %d %+v", resp.StatusCode, e)
	}
}

func TestGetGameResults(t *testing.T) {
	l := newLocal(t)
	results := func(pin, limit string) events.APIGatewayV2HTTPRequest {
		return event(routeGetResults, map[string]string{"pin": pin}, map[string]string{"limit": limit}, "")
	}

	l.putGame("200001", statusPlaying)
	var e apiError
	resp := l.call(results("200001", ""), &e)
	if resp.StatusCode != 409 || e != (apiError{Code: codeNotFinished, Message: "Game 200001 is still PLAYING."}) {
		t.Errorf("PLAYING: got %d %+v", resp.StatusCode, e)
	}

	l.putGame("200002", statusFailed)
	var gone map[string]any
	if resp := l.call(results("200002", ""), &gone); resp.StatusCode != 410 || gone["status"] != statusFailed {
		t.Errorf("FAILED: got %d %v", resp.StatusCode, gone)
	}

	// An ENDED game with 15 rows. Pairs of players tie, so ranks go 1, 1, 3, 3, 5, ...
	endedAt, players := fixedNow.Unix(), 15
	for _, pin := range []string{"200003", "200004"} {
		l.put(l.h.Config.GamesTable, Game{
			Pin: pin, GameID: "game-" + pin, QuizID: "q1", ServerID: "s1", Status: statusEnded,
			EndedAt: &endedAt, PlayerCount: &players,
		})
	}
	var all []ResultRow
	for pos := 1; pos <= players; pos++ {
		row := ResultRow{Rank: pos - (pos-1)%2, Username: fmt.Sprintf("player%02d", pos), Score: 1000 - 10*((pos-1)/2)}
		all = append(all, row)
		l.put(l.h.Config.ResultsTable, struct {
			GameID   string `dynamodbav:"gameId"`
			Position int    `dynamodbav:"position"`
			ResultRow
		}{"game-200003", pos, row})
	}

	type finalResults struct {
		Pin, GameID, QuizID, EndedAt string
		PlayerCount                  int
		Leaderboard                  []ResultRow
	}
	for _, c := range []struct {
		pin, limit string
		want       []ResultRow
	}{
		{"200003", "", all[:10]},
		{"200003", "3", all[:3]},
		{"200004", "", []ResultRow{}}, // ENDED with no rows
	} {
		var got finalResults
		resp := l.call(results(c.pin, c.limit), &got)
		want := finalResults{c.pin, "game-" + c.pin, "q1", "2027-01-15T08:00:00Z", players, c.want}
		if resp.StatusCode != 200 || !reflect.DeepEqual(got, want) {
			t.Errorf("ENDED %s limit %q: got %d %+v, want %+v", c.pin, c.limit, resp.StatusCode, got, want)
		}
	}
}

func TestQuizzes(t *testing.T) {
	l := newLocal(t)
	list := func(query map[string]string) events.APIGatewayV2HTTPRequest {
		return event(routeListQuizzes, nil, query, "")
	}

	resp, err := l.h.Handle(context.Background(), list(nil))
	if err != nil || resp.StatusCode != 200 || resp.Body != `{"quizzes":[],"nextToken":null}` {
		t.Errorf("empty table: got %d %s %v", resp.StatusCode, resp.Body, err)
	}

	l.putQuiz("q1")
	l.putQuiz("q2")
	type page struct {
		Quizzes   []QuizSummary
		NextToken *string
	}
	var first, second page
	l.call(list(map[string]string{"limit": "1"}), &first)
	if len(first.Quizzes) != 1 || first.NextToken == nil {
		t.Fatalf("first page: %+v", first)
	}
	l.call(list(map[string]string{"limit": "1", "nextToken": *first.NextToken}), &second)
	if len(second.Quizzes) != 1 || second.Quizzes[0].QuizID == first.Quizzes[0].QuizID {
		t.Errorf("second page: %+v after %+v", second, first)
	}

	var quiz map[string]any
	resp = l.call(event(routeGetQuiz, map[string]string{"quizId": "q1"}, nil, ""), &quiz)
	want := map[string]any{"quizId": "q1", "title": "Quiz q1", "questionCount": 1.0, "defaultTimeLimitSec": 20.0}
	if resp.StatusCode != 200 || !reflect.DeepEqual(quiz, want) {
		t.Errorf("get quiz: got %d %v, want %v", resp.StatusCode, quiz, want)
	}

	var e apiError
	resp = l.call(event(routeGetQuiz, map[string]string{"quizId": "nope"}, nil, ""), &e)
	if resp.StatusCode != 404 || e != (apiError{Code: codeNotFound, Message: "Quiz nope not found"}) {
		t.Errorf("missing quiz: got %d %+v", resp.StatusCode, e)
	}
}

func TestCreateGameUnknownQuiz(t *testing.T) {
	l := newLocal(t)
	l.putServer("a", statusActive, 1000, 0, 0)
	var e apiError
	resp := l.call(event(routeCreateGame, nil, nil, `{"quizId":"nope"}`), &e)
	if resp.StatusCode != 404 || e != (apiError{Code: codeNotFound, Message: "Quiz nope not found"}) {
		t.Errorf("got %d %+v, want 404", resp.StatusCode, e)
	}
	if g := l.games(); len(g) != 0 || l.item(l.h.Config.ServersTable, "serverId", "a")["reserved"] != 0.0 {
		t.Errorf("wrote games %+v or reserved slots", g)
	}
}

func TestCreateGameBestFit(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("a", statusActive, 1000, 500, 0)   // 500 free
	l.putServer("b", statusActive, 32000, 1000, 0) // 31,000 free
	for _, c := range []struct {
		maxPlayers int
		wsURL      string
	}{{400, "ws://a:8080/ws"}, {1000, "ws://b:8080/ws"}} {
		var got gameCreated
		if resp := l.post(c.maxPlayers, &got); resp.StatusCode != 201 || got.WsURL != c.wsURL {
			t.Errorf("maxPlayers %d: got %d %s, want 201 on %s", c.maxPlayers, resp.StatusCode, got.WsURL, c.wsURL)
		}
	}
}

func TestCreateGameSkipsStaleAndDraining(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("stale", statusActive, 30000, 0, 40)
	l.putServer("draining", "DRAINING", 30000, 0, 0)
	var e apiError
	if resp := l.post(10, &e); resp.StatusCode != 503 {
		t.Errorf("stale and draining only: got %d %+v, want 503", resp.StatusCode, e)
	}
	l.putServer("small", statusActive, 100, 50, 0)
	var got gameCreated
	if resp := l.post(10, &got); resp.StatusCode != 201 || got.WsURL != "ws://small:8080/ws" {
		t.Errorf("with a fresh server: got %d %s, want 201 on small", resp.StatusCode, got.WsURL)
	}
}

func TestCreateGamePinCollision(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("a", statusActive, 1000, 100, 0)
	l.putGame("123456", statusCreated)
	pins := []string{"123456", "654321"}
	l.h.NewPin = func() string { p := pins[0]; pins = pins[1:]; return p }
	var got gameCreated
	if resp := l.post(10, &got); resp.StatusCode != 201 || got.Pin != "654321" {
		t.Errorf("got %d %+v, want 201 with PIN 654321", resp.StatusCode, got)
	}
	if old := l.item(l.h.Config.GamesTable, "pin", "123456"); old["gameId"] != "game-123456" || old["serverId"] != "s1" {
		t.Errorf("the old game changed: %v", old)
	}
	if r := l.item(l.h.Config.ServersTable, "serverId", "a")["reserved"]; r != 110.0 {
		t.Errorf("reserved %v, want 110 (one reservation)", r)
	}
}

func TestCreateGameSpare(t *testing.T) {
	t.Run("last empty server", func(t *testing.T) {
		l := newLocal(t)
		l.putQuiz("q1")
		l.putServer("busy", statusActive, 100, 95, 0) // too full for 10
		l.putServer("empty", statusActive, 1000, 0, 0)
		var got gameCreated
		resp := l.post(10, &got)
		c := l.fleet.calls
		if resp.StatusCode != 201 || got.WsURL != "ws://empty:8080/ws" || len(c) != 1 || c[0].reason != "SPARE_USED" || *c[0].pin != got.Pin {
			t.Errorf("got %d %+v, fleet calls %+v, want 201 on empty and one SPARE_USED", resp.StatusCode, got, c)
		}
	})
	t.Run("another empty server left", func(t *testing.T) {
		l := newLocal(t)
		l.putQuiz("q1")
		l.putServer("e1", statusActive, 1000, 0, 0)
		l.putServer("e2", statusActive, 1000, 0, 0)
		var got gameCreated
		if resp := l.post(10, &got); resp.StatusCode != 201 || len(l.fleet.calls) != 0 {
			t.Errorf("got %d, fleet calls %+v, want 201 and no notify", resp.StatusCode, l.fleet.calls)
		}
	})
}

func TestCreateGameNoCapacity(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("full", statusActive, 100, 95, 0)
	var e apiError
	resp := l.post(1000, &e)
	want := apiError{codeNoCapacity, "No game server has 1000 free slots. Capacity is starting; retry shortly.", 60}
	if resp.StatusCode != 503 || resp.Headers["Retry-After"] != "60" || e != want {
		t.Errorf("got %d %v %+v, want 503 %+v with Retry-After 60", resp.StatusCode, resp.Headers, e, want)
	}
	if c := l.fleet.calls; len(c) != 1 || c[0] != (fleetCall{"NO_CAPACITY", nil}) {
		t.Errorf("fleet calls %+v, want one NO_CAPACITY with no pin", c)
	}
	if g := l.games(); len(g) != 0 || l.item(l.h.Config.ServersTable, "serverId", "full")["reserved"] != 95.0 {
		t.Errorf("wrote games %+v or reserved slots", g)
	}
}

func TestCreateGameWritesW1(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("a", statusActive, 2000, 0, 0)
	var got gameCreated
	resp := l.post(400, &got)
	want := gameCreated{
		Pin: got.Pin, GameID: got.GameID, WsURL: "ws://a:8080/ws", HostToken: got.HostToken, QuizID: "q1",
		Status: statusCreated, ClaimBy: "2027-01-15T08:10:00Z", MaxPlayers: 400,
	}
	if resp.StatusCode != 201 || got != want || resp.Headers["Location"] != "/games/"+got.Pin {
		t.Errorf("got %d %v %+v, want 201 %+v", resp.StatusCode, resp.Headers, got, want)
	}
	if id, err := uuid.Parse(got.GameID); err != nil || id.Version() != 4 || len(got.HostToken) != 22 || !pinPattern.MatchString(got.Pin) {
		t.Errorf("gameId %q, hostToken %q or pin %q malformed", got.GameID, got.HostToken, got.Pin)
	}

	hash := sha256.Sum256([]byte(got.HostToken))
	wantItem := map[string]any{
		"pin": got.Pin, "gameId": got.GameID, "quizId": "q1", "serverId": "a", "wsUrl": "ws://a:8080/ws",
		"status": statusCreated, "maxPlayers": 400.0, "reservedSlots": 400.0,
		"hostTokenHash": hex.EncodeToString(hash[:]), "createdAt": float64(fixedNow.Unix()),
	}
	if item := l.item(l.h.Config.GamesTable, "pin", got.Pin); !reflect.DeepEqual(item, wantItem) {
		t.Errorf("Games item %v, want %v", item, wantItem)
	}
	server := l.item(l.h.Config.ServersTable, "serverId", "a")
	if _, ok := server["emptySince"]; ok || server["reserved"] != 400.0 {
		t.Errorf("server %v, want reserved 400 and no emptySince", server)
	}
}

// lockedBuffer collects log lines written by concurrent requests.
type lockedBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (w *lockedBuffer) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.b.Write(p)
}

// TestCreateGameConcurrent sends 50 requests at once to one server with room
// for 10. The W1 condition must let exactly 10 through, and the server's
// reserved must equal the slots its games hold. CI runs it with -race.
func TestCreateGameConcurrent(t *testing.T) {
	l := newLocal(t)
	l.putQuiz("q1")
	l.putServer("a", statusActive, 10, 0, 0)
	var logs lockedBuffer
	l.h.Log = &logs

	codes := make([]int, 50)
	var wg sync.WaitGroup
	for i := range codes {
		wg.Add(1)
		go func() {
			defer wg.Done()
			resp, err := l.h.Handle(context.Background(), event(routeCreateGame, nil, nil, `{"quizId":"q1","maxPlayers":1}`))
			if err != nil {
				t.Error(err)
			}
			codes[i] = resp.StatusCode
		}()
	}
	wg.Wait()

	count := map[int]int{}
	for _, c := range codes {
		count[c]++
	}
	sum := 0
	for _, g := range l.games() {
		sum += g.ReservedSlots
	}
	reserved := l.item(l.h.Config.ServersTable, "serverId", "a")["reserved"]
	if count[201] != 10 || count[503] != 40 || reserved != 10.0 || sum != 10 {
		t.Errorf("got %v, reserved %v, sum of reservedSlots %d; want 10 x 201, 40 x 503, 10 and 10\nlog lines:\n%s",
			count, reserved, sum, logs.b.String())
	}
}
