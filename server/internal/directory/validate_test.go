package directory

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-lambda-go/events"
)

// testConfig is ConfigFromEnv with only the required variable set, so tests
// run with the spec defaults.
func testConfig(t *testing.T) Config {
	t.Helper()
	t.Setenv("FLEET_MANAGER_FUNCTION", "quiz-fleet-manager")
	c, err := ConfigFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	return c
}

// event builds an API Gateway HTTP API request (payload format 2.0).
func event(route string, path, query map[string]string, body string) events.APIGatewayV2HTTPRequest {
	return events.APIGatewayV2HTTPRequest{RouteKey: route, PathParameters: path, QueryStringParameters: query, Body: body}
}

// TestValidation sends invalid input to every route. Store and Fleet are nil,
// so any AWS call would panic and Handle would answer 500, failing the 400
// check: validation runs before any AWS call.
func TestValidation(t *testing.T) {
	h := &Handler{Config: testConfig(t), Now: time.Now, Log: io.Discard}
	long := strings.Repeat("q", 65)
	token := func(s string) string { return base64.RawURLEncoding.EncodeToString([]byte(s)) }
	quizzes := func(k, v string) events.APIGatewayV2HTTPRequest {
		return event(routeListQuizzes, nil, map[string]string{k: v}, "")
	}
	create := func(body string) events.APIGatewayV2HTTPRequest { return event(routeCreateGame, nil, nil, body) }
	maxPlayers := func(v string) events.APIGatewayV2HTTPRequest { return create(`{"quizId":"q1","maxPlayers":` + v + `}`) }
	game := func(pin string) events.APIGatewayV2HTTPRequest {
		return event(routeGetGame, map[string]string{"pin": pin}, nil, "")
	}
	results := func(pin, limit string) events.APIGatewayV2HTTPRequest {
		return event(routeGetResults, map[string]string{"pin": pin}, map[string]string{"limit": limit}, "")
	}

	cases := []struct {
		name  string
		req   events.APIGatewayV2HTTPRequest
		field string
	}{
		{"quizzes limit 0", quizzes("limit", "0"), "limit"},
		{"quizzes limit 101", quizzes("limit", "101"), "limit"},
		{"quizzes limit abc", quizzes("limit", "abc"), "limit"},
		{"quizzes limit 10abc", quizzes("limit", "10abc"), "limit"},
		{"token not base64", quizzes("nextToken", "not base64!"), "nextToken"},
		{"token array", quizzes("nextToken", token(`[]`)), "nextToken"},
		{"token other key", quizzes("nextToken", token(`{"x":{"S":"a"}}`)), "nextToken"},
		{"token number key", quizzes("nextToken", token(`{"quizId":{"N":"1"}}`)), "nextToken"},
		{"quiz id 65 chars", event(routeGetQuiz, map[string]string{"quizId": long}, nil, ""), "quizId"},
		{"create empty body", create(""), "body"},
		{"create array", create(`[]`), "body"},
		{"create bad json", create(`{bad`), "body"},
		{"create null", create(`null`), "body"},
		{"create trailing data", create(`{"quizId":"q1"}}`), "body"},
		{"create no quizId", create(`{}`), "quizId"},
		{"create empty quizId", create(`{"quizId":""}`), "quizId"},
		{"create number quizId", create(`{"quizId":5}`), "quizId"},
		{"create quizId 65 chars", create(`{"quizId":"` + long + `"}`), "quizId"},
		{"maxPlayers 0", maxPlayers(`0`), "maxPlayers"},
		{"maxPlayers 30001", maxPlayers(`30001`), "maxPlayers"},
		{"maxPlayers true", maxPlayers(`true`), "maxPlayers"},
		{"maxPlayers 400.0", maxPlayers(`400.0`), "maxPlayers"},
		{"maxPlayers 4e2", maxPlayers(`4e2`), "maxPlayers"},
		{"maxPlayers string", maxPlayers(`"400"`), "maxPlayers"},
		{"maxPlayers null", maxPlayers(`null`), "maxPlayers"},
		{"game pin 5 digits", game("12345"), "pin"},
		{"game pin 7 digits", game("1234567"), "pin"},
		{"game pin letter", game("12a456"), "pin"},
		{"results bad pin", results("12345", ""), "pin"},
		{"results limit 0", results("123456", "0"), "limit"},
		{"results limit 101", results("123456", "101"), "limit"},
		{"results pin before limit", results("12a456", "0"), "pin"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			resp, err := h.Handle(context.Background(), c.req)
			if err != nil {
				t.Fatal(err)
			}
			var body apiError
			if err := json.Unmarshal([]byte(resp.Body), &body); err != nil {
				t.Fatalf("body %q: %v", resp.Body, err)
			}
			if resp.StatusCode != 400 || body.Code != codeValidation || !strings.Contains(body.Message, c.field) ||
				resp.Headers["Content-Type"] != "application/json" {
				t.Errorf("got %d %q %+v, want 400 application/json %s naming %s",
					resp.StatusCode, resp.Headers["Content-Type"], body, codeValidation, c.field)
			}
		})
	}
}
