// Command directorylocal runs the Directory (the handler of cmd/directory,
// unchanged) as a plain HTTP server, so the frontend and the system tests can
// use it on a laptop with DynamoDB Local instead of API Gateway and Lambda.
//
//	AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local \
//	  PORT=3000 go run ./cmd/directorylocal
//
// Environment: PORT (default 3000), AWS_ENDPOINT_URL (DynamoDB Local), and the
// Directory's own settings (SERVERS_TABLE, GAMES_TABLE, QUIZZES_TABLE,
// RESULTS_TABLE, HEARTBEAT_FRESH_SEC, CLAIM_TIMEOUT_SEC, MAX_PLAYERS_LIMIT,
// DEFAULT_MAX_PLAYERS, NO_CAPACITY_RETRY_AFTER_SEC). FLEET_MANAGER_FUNCTION is
// not needed: there is no Fleet Manager locally, so a call to it is only logged.
//
// Differences from the deployed API: no stage throttle (so no 429 from API
// Gateway), and a request that matches none of the five routes gets a 404
// {"message":"Not Found"} like API Gateway's.
package main

import (
	"context"
	"io"
	"log"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/aws/aws-lambda-go/events"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/directory"
)

// The five routes. A route key is also a Go 1.22 ServeMux pattern, so the
// same string selects the handler's route and extracts its path parameters.
var routes = []string{
	"GET /quizzes",
	"GET /quizzes/{quizId}",
	"POST /games",
	"GET /games/{pin}",
	"GET /games/{pin}/results",
}

const maxBodyBytes = 1 << 20

func main() {
	if os.Getenv("FLEET_MANAGER_FUNCTION") == "" {
		_ = os.Setenv("FLEET_MANAGER_FUNCTION", "local-fleet-manager") // required by the config, unused here
	}
	cfg, err := directory.ConfigFromEnv()
	if err != nil {
		log.Fatal(err)
	}
	awsCfg, err := config.LoadDefaultConfig(context.Background(), config.WithDefaultRegion("us-east-1"))
	if err != nil {
		log.Fatalf("load aws config: %v", err)
	}
	if os.Getenv("AWS_ENDPOINT_URL") == "" {
		log.Print("warning: AWS_ENDPOINT_URL is not set, so this uses real DynamoDB, not DynamoDB Local")
	}
	h := &directory.Handler{
		Store:  directory.NewDynamoStore(dynamodb.NewFromConfig(awsCfg), cfg),
		Fleet:  logFleet{},
		Config: cfg,
		Now:    time.Now,
		NewPin: directory.NewPin,
		Sleep:  time.Sleep,
		Log:    os.Stdout,
	}
	addr := ":" + envStr("PORT", "3000")
	log.Printf("directory (local) listening on %s", addr)
	log.Fatal(http.ListenAndServe(addr, newServer(h)))
}

// logFleet stands in for the Fleet Manager Lambda.
type logFleet struct{}

func (logFleet) Notify(_ context.Context, reason string, pin *string) error {
	p := "none"
	if pin != nil {
		p = *pin
	}
	log.Printf("fleet manager would be invoked: reason=%s pin=%s", reason, p)
	return nil
}

var pathParam = regexp.MustCompile(`\{(\w+)\}`)

// newServer turns HTTP requests into the API Gateway v2 events the handler
// expects, and its responses back into HTTP.
func newServer(h *directory.Handler) http.Handler {
	mux := http.NewServeMux()
	for _, route := range routes {
		names := pathParam.FindAllStringSubmatch(route, -1)
		mux.HandleFunc(route, func(w http.ResponseWriter, r *http.Request) {
			body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
			if err != nil {
				writeJSON(w, http.StatusBadRequest, `{"error":"VALIDATION_ERROR","message":"request body is too large"}`)
				return
			}
			req := events.APIGatewayV2HTTPRequest{
				RouteKey:              route,
				RawPath:               r.URL.Path,
				RawQueryString:        r.URL.RawQuery,
				Headers:               map[string]string{},
				QueryStringParameters: map[string]string{},
				PathParameters:        map[string]string{},
				Body:                  string(body),
			}
			req.RequestContext.HTTP.Method = r.Method
			req.RequestContext.HTTP.Path = r.URL.Path
			for k, v := range r.Header {
				req.Headers[strings.ToLower(k)] = strings.Join(v, ",")
			}
			for k, v := range r.URL.Query() {
				req.QueryStringParameters[k] = strings.Join(v, ",") // API Gateway joins repeated values
			}
			for _, n := range names {
				req.PathParameters[n[1]] = r.PathValue(n[1])
			}

			resp, _ := h.Handle(r.Context(), req)
			for k, v := range resp.Headers {
				w.Header().Set(k, v)
			}
			w.WriteHeader(resp.StatusCode)
			_, _ = io.WriteString(w, resp.Body)
		})
	}
	// Anything else: API Gateway's own answer for a route that does not exist.
	mux.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusNotFound, `{"message":"Not Found"}`)
	})
	return mux
}

func writeJSON(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func envStr(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}
