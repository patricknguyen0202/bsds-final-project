package fleet

import (
	"context"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// These tests need DynamoDB Local, like internal/store:
//
//	docker run -d --rm --name ddb-local -p 8000:8000 amazon/dynamodb-local
//	AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local \
//	  AWS_SECRET_ACCESS_KEY=local go test ./internal/fleet
//
// Without AWS_ENDPOINT_URL they are skipped, so they never touch a real account.

func newTestStore(t *testing.T) *DynamoStore {
	t.Helper()
	if os.Getenv("AWS_ENDPOINT_URL") == "" {
		t.Skip("set AWS_ENDPOINT_URL to a DynamoDB Local endpoint to run")
	}
	ctx := context.Background()
	cfg, err := config.LoadDefaultConfig(ctx, config.WithDefaultRegion("us-east-1"))
	if err != nil {
		t.Fatal(err)
	}
	suffix := "fleet-" + strings.ReplaceAll(strings.ToLower(t.Name()), "/", "-")
	d := NewDynamoStore(dynamodb.NewFromConfig(cfg), Tables{Servers: "Servers-" + suffix, Games: "Games-" + suffix})

	s := func(name string) types.AttributeDefinition {
		return types.AttributeDefinition{AttributeName: aws.String(name), AttributeType: types.ScalarAttributeTypeS}
	}
	n := func(name string) types.AttributeDefinition {
		return types.AttributeDefinition{AttributeName: aws.String(name), AttributeType: types.ScalarAttributeTypeN}
	}
	key := func(name string, kt types.KeyType) types.KeySchemaElement {
		return types.KeySchemaElement{AttributeName: aws.String(name), KeyType: kt}
	}
	// Mirrors infra/dynamodb/tables.tf.
	if _, err := d.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:            aws.String(d.tables.Servers),
		BillingMode:          types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{s("serverId")},
		KeySchema:            []types.KeySchemaElement{key("serverId", types.KeyTypeHash)},
	}); err != nil {
		t.Fatalf("create servers table: %v", err)
	}
	if _, err := d.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:            aws.String(d.tables.Games),
		BillingMode:          types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{s("pin"), s("serverId"), s("status"), n("createdAt")},
		KeySchema:            []types.KeySchemaElement{key("pin", types.KeyTypeHash)},
		GlobalSecondaryIndexes: []types.GlobalSecondaryIndex{{
			IndexName:  aws.String(serverIDIndex),
			KeySchema:  []types.KeySchemaElement{key("serverId", types.KeyTypeHash), key("createdAt", types.KeyTypeRange)},
			Projection: &types.Projection{ProjectionType: types.ProjectionTypeAll},
		}, {
			IndexName:  aws.String(statusCreatedAtIndex),
			KeySchema:  []types.KeySchemaElement{key("status", types.KeyTypeHash), key("createdAt", types.KeyTypeRange)},
			Projection: &types.Projection{ProjectionType: types.ProjectionTypeAll},
		}},
	}); err != nil {
		t.Fatalf("create games table: %v", err)
	}
	t.Cleanup(func() {
		_, _ = d.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(d.tables.Servers)})
		_, _ = d.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(d.tables.Games)})
	})
	return d
}

func put(t *testing.T, d *DynamoStore, table string, item map[string]any) {
	t.Helper()
	av, err := attributevalue.MarshalMap(item)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := d.db.PutItem(context.Background(), &dynamodb.PutItemInput{TableName: aws.String(table), Item: av}); err != nil {
		t.Fatal(err)
	}
}

func putServer(t *testing.T, d *DynamoStore, id, status string, reserved int, heartbeatAt int64) {
	put(t, d, d.tables.Servers, map[string]any{
		"serverId": id, "status": status, "capacity": 32000, "reserved": reserved, "heartbeatAt": heartbeatAt,
	})
}

func putGame(t *testing.T, d *DynamoStore, pin, serverID, status string, reserved int, createdAt int64) {
	put(t, d, d.tables.Games, map[string]any{
		"pin": pin, "serverId": serverID, "status": status, "maxPlayers": reserved,
		"reservedSlots": reserved, "createdAt": createdAt,
	})
}

func get(t *testing.T, d *DynamoStore, table, keyName, key string) map[string]any {
	t.Helper()
	out, err := d.db.GetItem(context.Background(), &dynamodb.GetItemInput{
		TableName: aws.String(table), ConsistentRead: aws.Bool(true),
		Key: map[string]types.AttributeValue{keyName: str(key)},
	})
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := attributevalue.UnmarshalMap(out.Item, &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func server(t *testing.T, d *DynamoStore, id string) map[string]any {
	return get(t, d, d.tables.Servers, "serverId", id)
}

func game(t *testing.T, d *DynamoStore, pin string) map[string]any {
	return get(t, d, d.tables.Games, "pin", pin)
}

// numAttr reads a number attribute (unmarshalled as float64).
func numAttr(m map[string]any, name string) int64 {
	f, _ := m[name].(float64)
	return int64(f)
}

func TestExpireUnclaimedReleasesSlots(t *testing.T) {
	d := newTestStore(t)
	ctx := context.Background()
	putServer(t, d, "i-a", StatusActive, 1700, now.Unix())
	putGame(t, d, "100001", "i-a", "CREATED", 1000, ago(11*time.Minute)) // expires
	putGame(t, d, "100002", "i-a", "CREATED", 500, ago(time.Minute))     // too new
	putGame(t, d, "100003", "i-a", "LOBBY", 200, ago(time.Hour))         // claimed

	n, err := d.ExpireUnclaimed(ctx, ago(10*time.Minute), now.Unix())
	if err != nil || n != 1 {
		t.Fatalf("ExpireUnclaimed = %d, %v; want 1, nil", n, err)
	}
	g := game(t, d, "100001")
	if g["status"] != "EXPIRED" || numAttr(g, "reservedSlots") != 0 || numAttr(g, "endedAt") != now.Unix() ||
		numAttr(g, "ttl") != now.Add(terminalTTL).Unix() || numAttr(g, "playerCount") != 0 {
		t.Errorf("expired game = %v", g)
	}
	if got := numAttr(server(t, d, "i-a"), "reserved"); got != 700 {
		t.Errorf("server reserved = %d, want 700 (1700 - 1000)", got)
	}
	if game(t, d, "100002")["status"] != "CREATED" || game(t, d, "100003")["status"] != "LOBBY" {
		t.Error("expired a game it should not have")
	}

	// A second run finds nothing to do and releases nothing twice.
	n, err = d.ExpireUnclaimed(ctx, ago(10*time.Minute), now.Unix())
	if err != nil || n != 0 {
		t.Fatalf("second ExpireUnclaimed = %d, %v", n, err)
	}
	if got := numAttr(server(t, d, "i-a"), "reserved"); got != 700 {
		t.Errorf("server reserved = %d after a second run, want 700", got)
	}
}

func TestExpireUnclaimedWithoutServerRow(t *testing.T) {
	d := newTestStore(t)
	putGame(t, d, "100001", "i-gone", "CREATED", 1000, ago(time.Hour))
	n, err := d.ExpireUnclaimed(context.Background(), ago(10*time.Minute), now.Unix())
	if err != nil || n != 1 {
		t.Fatalf("ExpireUnclaimed = %d, %v; want 1, nil", n, err)
	}
	if g := game(t, d, "100001"); g["status"] != "EXPIRED" {
		t.Errorf("status = %v, want EXPIRED", g["status"])
	}
}

func TestMarkDeadOnlyWhenStale(t *testing.T) {
	d := newTestStore(t)
	ctx := context.Background()
	putServer(t, d, "i-fresh", StatusActive, 0, ago(10*time.Second))
	putServer(t, d, "i-stale", StatusActive, 0, ago(2*time.Minute))
	cutoff := ago(time.Minute)

	if ok, err := d.MarkDead(ctx, "i-fresh", cutoff); ok || err != nil {
		t.Fatalf("fresh server: %v, %v", ok, err)
	}
	if ok, err := d.MarkDead(ctx, "i-stale", cutoff); !ok || err != nil {
		t.Fatalf("stale server: %v, %v", ok, err)
	}
	if server(t, d, "i-stale")["status"] != StatusDead {
		t.Error("not DEAD")
	}
	if ok, _ := d.MarkDead(ctx, "i-stale", cutoff); ok {
		t.Error("marked dead twice")
	}
	if ok, err := d.MarkDead(ctx, "i-missing", cutoff); ok || err != nil {
		t.Errorf("missing row: %v, %v", ok, err)
	}
}

func TestFailGamesOnlyOpenGamesOfServer(t *testing.T) {
	d := newTestStore(t)
	putGame(t, d, "100001", "i-dead", "CREATED", 10, 1)
	putGame(t, d, "100002", "i-dead", "LOBBY", 20, 2)
	putGame(t, d, "100003", "i-dead", "PLAYING", 30, 3)
	putGame(t, d, "100004", "i-dead", "ENDED", 0, 4)
	putGame(t, d, "100005", "i-other", "PLAYING", 40, 5)

	n, err := d.FailGames(context.Background(), "i-dead", now.Unix())
	if err != nil || n != 3 {
		t.Fatalf("FailGames = %d, %v; want 3", n, err)
	}
	for _, pin := range []string{"100001", "100002", "100003"} {
		if g := game(t, d, pin); g["status"] != "FAILED" || numAttr(g, "reservedSlots") != 0 {
			t.Errorf("game %s = %v", pin, g)
		}
	}
	if game(t, d, "100004")["status"] != "ENDED" || game(t, d, "100005")["status"] != "PLAYING" {
		t.Error("touched a game it should not have")
	}
}

func TestMarkEmptyThenDrain(t *testing.T) {
	d := newTestStore(t)
	ctx := context.Background()
	putServer(t, d, "i-a", StatusActive, 0, now.Unix())
	putServer(t, d, "i-busy", StatusActive, 100, now.Unix())

	if ok, err := d.MarkEmpty(ctx, "i-a", ago(time.Hour)); !ok || err != nil {
		t.Fatalf("MarkEmpty: %v, %v", ok, err)
	}
	if ok, _ := d.MarkEmpty(ctx, "i-a", now.Unix()); ok {
		t.Error("MarkEmpty overwrote an existing emptySince")
	}
	if ok, _ := d.MarkEmpty(ctx, "i-busy", now.Unix()); ok {
		t.Error("marked a busy server empty")
	}

	if ok, _ := d.Drain(ctx, "i-a", ago(2*time.Hour)); ok {
		t.Error("drained before the grace period")
	}
	if ok, err := d.Drain(ctx, "i-a", ago(10*time.Minute)); !ok || err != nil {
		t.Fatalf("Drain: %v, %v", ok, err)
	}
	if server(t, d, "i-a")["status"] != StatusDraining {
		t.Error("not DRAINING")
	}
	if ok, _ := d.Drain(ctx, "i-busy", now.Unix()); ok {
		t.Error("drained a busy server")
	}
}

// The Directory's reserve (W1) removes emptySince and requires ACTIVE; Drain
// requires reserved = 0. Whichever lands first, the other fails.
func TestDrainLosesToReserve(t *testing.T) {
	d := newTestStore(t)
	ctx := context.Background()
	putServer(t, d, "i-a", StatusActive, 0, now.Unix())
	if _, err := d.MarkEmpty(ctx, "i-a", ago(time.Hour)); err != nil {
		t.Fatal(err)
	}
	_, err := d.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                aws.String(d.tables.Servers),
		Key:                      map[string]types.AttributeValue{"serverId": str("i-a")},
		UpdateExpression:         aws.String("SET reserved = reserved + :n REMOVE emptySince"),
		ConditionExpression:      aws.String("#st = :active"),
		ExpressionAttributeNames: map[string]string{"#st": "status"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":n": num(1000), ":active": str(StatusActive),
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := d.Drain(ctx, "i-a", now.Unix()); ok || err != nil {
		t.Fatalf("Drain after a reserve = %v, %v; want false, nil", ok, err)
	}
}

func TestDeleteServerChecksStatus(t *testing.T) {
	d := newTestStore(t)
	ctx := context.Background()
	putServer(t, d, "i-drained", StatusDraining, 0, now.Unix())
	putServer(t, d, "i-active", StatusActive, 0, now.Unix())

	if err := d.DeleteServer(ctx, "i-drained", StatusDraining); err != nil {
		t.Fatal(err)
	}
	if len(server(t, d, "i-drained")) != 0 {
		t.Error("drained row still there")
	}
	if err := d.DeleteServer(ctx, "i-active", StatusDraining); err != nil {
		t.Fatal(err)
	}
	if len(server(t, d, "i-active")) == 0 {
		t.Error("deleted an ACTIVE row")
	}
}

func TestListServers(t *testing.T) {
	d := newTestStore(t)
	putServer(t, d, "i-a", StatusActive, 5, 42)
	got, err := d.ListServers(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := Server{ID: "i-a", Status: StatusActive, Capacity: 32000, Reserved: 5, HeartbeatAt: 42}
	if len(got) != 1 || got[0] != want {
		t.Fatalf("ListServers = %+v, want [%+v]", got, want)
	}
}

// A full Run against DynamoDB Local: a dead server's games fail, an old
// unclaimed game is released, and the invariant reserved = sum of open
// reservedSlots holds afterwards.
func TestRunOnDynamoDBLocal(t *testing.T) {
	d := newTestStore(t)
	putServer(t, d, "i-dead", StatusActive, 300, ago(5*time.Minute))
	putGame(t, d, "200001", "i-dead", "PLAYING", 300, 1)
	putServer(t, d, "i-a", StatusActive, 1500, now.Unix())
	putGame(t, d, "200002", "i-a", "CREATED", 1000, ago(time.Hour))
	putGame(t, d, "200003", "i-a", "LOBBY", 500, ago(time.Hour))

	sc := &fakeScaler{group: group("i-dead", "i-a")}
	m := &Manager{Store: d, Scaler: sc, Config: DefaultConfig(), Now: func() time.Time { return now }}
	r, err := m.Run(context.Background())
	if err != nil || len(r.Errors) > 0 {
		t.Fatalf("Run: %v %v", err, r.Errors)
	}
	if r.ExpiredGames != 1 || r.FailedGames != 1 {
		t.Errorf("report = %+v", r)
	}
	if game(t, d, "200001")["status"] != "FAILED" || game(t, d, "200002")["status"] != "EXPIRED" {
		t.Error("wrong game states")
	}
	if got := numAttr(server(t, d, "i-a"), "reserved"); got != 500 {
		t.Errorf("i-a reserved = %d, want 500 (only the LOBBY game)", got)
	}
	// i-a still holds a game, the dead one is being replaced: no scale change.
	if len(sc.setDesired) != 0 || len(sc.terminated) != 1 {
		t.Errorf("set %v, terminated %v", sc.setDesired, sc.terminated)
	}
}
