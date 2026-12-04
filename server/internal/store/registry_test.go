package store

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/feature/dynamodb/attributevalue"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/lifecycle"
)

// These tests need DynamoDB Local:
//
//	docker run -d --rm --name ddb-local -p 8000:8000 amazon/dynamodb-local
//	AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local \
//	  AWS_SECRET_ACCESS_KEY=local go test ./internal/store
//
// Without AWS_ENDPOINT_URL they are skipped, so they never touch a real account.

var fixedNow = time.Unix(1_800_000_000, 0)

func newTestRegistry(t *testing.T) *Registry {
	t.Helper()
	if os.Getenv("AWS_ENDPOINT_URL") == "" {
		t.Skip("set AWS_ENDPOINT_URL to a DynamoDB Local endpoint to run")
	}
	suffix := strings.ReplaceAll(strings.ToLower(t.Name()), "/", "-")
	reg, err := NewRegistry(context.Background(), Tables{
		Servers: "Servers-" + suffix,
		Games:   "Games-" + suffix,
	})
	if err != nil {
		t.Fatal(err)
	}
	reg.now = func() time.Time { return fixedNow }
	createTables(t, reg)
	return reg
}

// createTables mirrors infra/dynamodb/tables.tf for the two tables the registry uses.
func createTables(t *testing.T, r *Registry) {
	t.Helper()
	ctx := context.Background()
	s := func(name string) types.AttributeDefinition {
		return types.AttributeDefinition{AttributeName: aws.String(name), AttributeType: types.ScalarAttributeTypeS}
	}
	n := func(name string) types.AttributeDefinition {
		return types.AttributeDefinition{AttributeName: aws.String(name), AttributeType: types.ScalarAttributeTypeN}
	}
	key := func(name string, kt types.KeyType) types.KeySchemaElement {
		return types.KeySchemaElement{AttributeName: aws.String(name), KeyType: kt}
	}
	_, err := r.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:            aws.String(r.tables.Servers),
		BillingMode:          types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{s("serverId")},
		KeySchema:            []types.KeySchemaElement{key("serverId", types.KeyTypeHash)},
	})
	if err != nil {
		t.Fatalf("create servers table: %v", err)
	}
	_, err = r.db.CreateTable(ctx, &dynamodb.CreateTableInput{
		TableName:            aws.String(r.tables.Games),
		BillingMode:          types.BillingModePayPerRequest,
		AttributeDefinitions: []types.AttributeDefinition{s("pin"), s("serverId"), s("status"), n("createdAt")},
		KeySchema:            []types.KeySchemaElement{key("pin", types.KeyTypeHash)},
		GlobalSecondaryIndexes: []types.GlobalSecondaryIndex{{
			IndexName:  aws.String("ServerIdIndex"),
			KeySchema:  []types.KeySchemaElement{key("serverId", types.KeyTypeHash), key("createdAt", types.KeyTypeRange)},
			Projection: &types.Projection{ProjectionType: types.ProjectionTypeAll},
		}, {
			IndexName:  aws.String("StatusCreatedAtIndex"),
			KeySchema:  []types.KeySchemaElement{key("status", types.KeyTypeHash), key("createdAt", types.KeyTypeRange)},
			Projection: &types.Projection{ProjectionType: types.ProjectionTypeAll},
		}},
	})
	if err != nil {
		t.Fatalf("create games table: %v", err)
	}
	t.Cleanup(func() {
		_, _ = r.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(r.tables.Servers)})
		_, _ = r.db.DeleteTable(ctx, &dynamodb.DeleteTableInput{TableName: aws.String(r.tables.Games)})
	})
}

func putGame(t *testing.T, r *Registry, pin, serverID, status string, reserved int) {
	t.Helper()
	item, err := attributevalue.MarshalMap(map[string]any{
		"pin": pin, "serverId": serverID, "status": status,
		"createdAt": 1, "maxPlayers": reserved, "reservedSlots": reserved,
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := r.db.PutItem(context.Background(), &dynamodb.PutItemInput{
		TableName: aws.String(r.tables.Games), Item: item,
	}); err != nil {
		t.Fatal(err)
	}
}

func getItem(t *testing.T, r *Registry, table, keyName, keyValue string) map[string]types.AttributeValue {
	t.Helper()
	out, err := r.db.GetItem(context.Background(), &dynamodb.GetItemInput{
		TableName:      aws.String(table),
		Key:            map[string]types.AttributeValue{keyName: &types.AttributeValueMemberS{Value: keyValue}},
		ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		t.Fatal(err)
	}
	return out.Item
}

func str(item map[string]types.AttributeValue, name string) string {
	if v, ok := item[name].(*types.AttributeValueMemberS); ok {
		return v.Value
	}
	return ""
}

func num(item map[string]types.AttributeValue, name string) string {
	if v, ok := item[name].(*types.AttributeValueMemberN); ok {
		return v.Value
	}
	return ""
}

var info = lifecycle.ServerInfo{
	ServerID: "i-0abc", Address: "ws://3.91.20.14:8080", AZ: "us-east-1a",
	Capacity: 32000, Version: "v3",
}

func TestRegisterWritesServerRow(t *testing.T) {
	r := newTestRegistry(t)
	if err := r.Register(context.Background(), info); err != nil {
		t.Fatal(err)
	}
	row := getItem(t, r, r.tables.Servers, "serverId", info.ServerID)
	for name, want := range map[string]string{"address": info.Address, "az": info.AZ, "status": "ACTIVE", "version": "v3"} {
		if got := str(row, name); got != want {
			t.Errorf("%s = %q, want %q", name, got, want)
		}
	}
	for name, want := range map[string]string{"capacity": "32000", "reserved": "0", "heartbeatAt": fmt.Sprint(fixedNow.Unix())} {
		if got := num(row, name); got != want {
			t.Errorf("%s = %q, want %q", name, got, want)
		}
	}
}

func TestRegisterOverwritesOldRow(t *testing.T) {
	r := newTestRegistry(t)
	ctx := context.Background()
	if err := r.Register(ctx, info); err != nil {
		t.Fatal(err)
	}
	// The old process had reserved slots; a restart must reset them.
	_, err := r.db.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName:                 aws.String(r.tables.Servers),
		Key:                       map[string]types.AttributeValue{"serverId": &types.AttributeValueMemberS{Value: info.ServerID}},
		UpdateExpression:          aws.String("SET reserved = :r, emptySince = :e"),
		ExpressionAttributeValues: map[string]types.AttributeValue{":r": numberValue(500), ":e": numberValue(5)},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := r.Register(ctx, info); err != nil {
		t.Fatal(err)
	}
	row := getItem(t, r, r.tables.Servers, "serverId", info.ServerID)
	if got := num(row, "reserved"); got != "0" {
		t.Errorf("reserved = %s after re-register, want 0", got)
	}
	if _, ok := row["emptySince"]; ok {
		t.Error("emptySince survived re-register; the put should replace the whole row")
	}
}

func TestRegisterFailsOnlyThisServersActiveGames(t *testing.T) {
	r := newTestRegistry(t)
	putGame(t, r, "100001", info.ServerID, "CREATED", 1000)
	putGame(t, r, "100002", info.ServerID, "LOBBY", 500)
	putGame(t, r, "100003", info.ServerID, "PLAYING", 200)
	putGame(t, r, "100004", info.ServerID, "ENDED", 0) // already finished: untouched
	putGame(t, r, "100005", "i-other", "PLAYING", 300) // another server: untouched

	if err := r.Register(context.Background(), info); err != nil {
		t.Fatal(err)
	}

	for _, pin := range []string{"100001", "100002", "100003"} {
		g := getItem(t, r, r.tables.Games, "pin", pin)
		if str(g, "status") != "FAILED" {
			t.Errorf("game %s status = %s, want FAILED", pin, str(g, "status"))
		}
		if num(g, "reservedSlots") != "0" {
			t.Errorf("game %s reservedSlots = %s, want 0", pin, num(g, "reservedSlots"))
		}
		if num(g, "endedAt") != fmt.Sprint(fixedNow.Unix()) {
			t.Errorf("game %s endedAt = %s", pin, num(g, "endedAt"))
		}
		if want := fmt.Sprint(fixedNow.Add(terminalTTL).Unix()); num(g, "ttl") != want {
			t.Errorf("game %s ttl = %s, want %s", pin, num(g, "ttl"), want)
		}
	}
	if g := getItem(t, r, r.tables.Games, "pin", "100004"); str(g, "status") != "ENDED" || num(g, "ttl") != "" {
		t.Errorf("ended game was modified: %v", g)
	}
	if g := getItem(t, r, r.tables.Games, "pin", "100005"); str(g, "status") != "PLAYING" {
		t.Errorf("other server's game was modified: status %s", str(g, "status"))
	}
}

func TestHeartbeatUpdatesRow(t *testing.T) {
	r := newTestRegistry(t)
	ctx := context.Background()
	if err := r.Register(ctx, info); err != nil {
		t.Fatal(err)
	}
	later := fixedNow.Add(10 * time.Second)
	r.now = func() time.Time { return later }
	if err := r.Heartbeat(ctx, info.ServerID, 1234, 2); err != nil {
		t.Fatal(err)
	}
	row := getItem(t, r, r.tables.Servers, "serverId", info.ServerID)
	for name, want := range map[string]string{"heartbeatAt": fmt.Sprint(later.Unix()), "connected": "1234", "gameCount": "2"} {
		if got := num(row, name); got != want {
			t.Errorf("%s = %s, want %s", name, got, want)
		}
	}
	if str(row, "status") != "ACTIVE" || num(row, "capacity") != "32000" {
		t.Error("heartbeat changed fields it should not touch")
	}
}

func TestHeartbeatWithoutRowDoesNotCreateIt(t *testing.T) {
	r := newTestRegistry(t)
	err := r.Heartbeat(context.Background(), "i-gone", 1, 1)
	if !errors.Is(err, lifecycle.ErrNotRegistered) {
		t.Fatalf("err = %v, want ErrNotRegistered", err)
	}
	if row := getItem(t, r, r.tables.Servers, "serverId", "i-gone"); len(row) != 0 {
		t.Errorf("heartbeat created a row: %v", row)
	}
}
