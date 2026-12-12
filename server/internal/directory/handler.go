// Package directory is the Directory Lambda: the control plane behind the API
// Gateway HTTP API. specs/directory-api.yaml is the contract, api.yaml defines
// the response bodies, and the one write is W1 in docs/data-storage-spec.md.
//
// Handle routes on the event's routeKey. Every request is validated before any
// AWS call, answered with a JSON body and logged as one JSON line on stdout.
package directory

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"os"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/aws/aws-lambda-go/events"
)

// Route keys (spec x-runtime.apiGateway.routes).
const (
	routeListQuizzes = "GET /quizzes"
	routeGetQuiz     = "GET /quizzes/{quizId}"
	routeCreateGame  = "POST /games"
	routeGetGame     = "GET /games/{pin}"
	routeGetResults  = "GET /games/{pin}/results"
)

// Error codes (api.yaml Error).
const (
	codeValidation  = "VALIDATION_ERROR"
	codeNotFound    = "NOT_FOUND"
	codeNotFinished = "GAME_NOT_FINISHED"
	codeNoCapacity  = "NO_CAPACITY"
	codeInternal    = "INTERNAL"
)

// Server and game status values (data spec: Servers and Games tables).
const (
	statusActive  = "ACTIVE"
	statusCreated = "CREATED"
	statusLobby   = "LOBBY"
	statusPlaying = "PLAYING"
	statusEnded   = "ENDED"
	statusFailed  = "FAILED"
	statusExpired = "EXPIRED"
)

// Config is the Lambda's environment (spec x-runtime.environment).
type Config struct {
	ServersTable, GamesTable, QuizzesTable, ResultsTable string

	FleetManagerFunction string

	HeartbeatFreshSec       int
	ClaimTimeoutSec         int
	MaxPlayersLimit         int
	DefaultMaxPlayers       int
	NoCapacityRetryAfterSec int

	// PlacementStrategy (PLACEMENT_STRATEGY) orders the servers createGame
	// tries: best_fit (the default, and the spec's rule), worst_fit or
	// round_robin. The other two exist for the S8 allocation comparison in
	// system-tests. Empty means best_fit. The round-robin cursor lives in
	// memory, so it holds only while one warm Lambda handles the creates; S8
	// creates games one at a time and records where each game landed.
	PlacementStrategy string
}

// Placement strategies (Config.PlacementStrategy).
const (
	placeBestFit    = "best_fit"
	placeWorstFit   = "worst_fit"
	placeRoundRobin = "round_robin"
)

// ConfigFromEnv reads the environment and applies the spec defaults.
// FLEET_MANAGER_FUNCTION is required.
// An unknown PLACEMENT_STRATEGY is an error.
func ConfigFromEnv() (Config, error) {
	c := Config{
		ServersTable: "Servers", GamesTable: "Games", QuizzesTable: "Quizzes", ResultsTable: "Results",
		FleetManagerFunction: os.Getenv("FLEET_MANAGER_FUNCTION"),
		HeartbeatFreshSec:    30, ClaimTimeoutSec: 600,
		MaxPlayersLimit: 30000, DefaultMaxPlayers: 1000, NoCapacityRetryAfterSec: 60,
	}
	if c.FleetManagerFunction == "" {
		return c, errors.New("FLEET_MANAGER_FUNCTION is required")
	}
	for name, dst := range map[string]*string{
		"SERVERS_TABLE": &c.ServersTable, "GAMES_TABLE": &c.GamesTable,
		"QUIZZES_TABLE": &c.QuizzesTable, "RESULTS_TABLE": &c.ResultsTable,
	} {
		if v := os.Getenv(name); v != "" {
			*dst = v
		}
	}
	for name, dst := range map[string]*int{
		"HEARTBEAT_FRESH_SEC": &c.HeartbeatFreshSec, "CLAIM_TIMEOUT_SEC": &c.ClaimTimeoutSec,
		"MAX_PLAYERS_LIMIT": &c.MaxPlayersLimit, "DEFAULT_MAX_PLAYERS": &c.DefaultMaxPlayers,
		"NO_CAPACITY_RETRY_AFTER_SEC": &c.NoCapacityRetryAfterSec,
	} {
		if v := os.Getenv(name); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil || n < 1 {
				return c, fmt.Errorf("%s=%q: want a positive integer", name, v)
			}
			*dst = n
		}
	}
	c.PlacementStrategy = cmp.Or(os.Getenv("PLACEMENT_STRATEGY"), placeBestFit)
	if !slices.Contains([]string{placeBestFit, placeWorstFit, placeRoundRobin}, c.PlacementStrategy) {
		return c, fmt.Errorf("PLACEMENT_STRATEGY=%q: want best_fit, worst_fit or round_robin", c.PlacementStrategy)
	}
	return c, nil
}

// QuizSummary is a Quizzes item without its questions (api.yaml QuizSummary).
type QuizSummary struct {
	QuizID              string `dynamodbav:"quizId" json:"quizId"`
	Title               string `dynamodbav:"title" json:"title"`
	QuestionCount       int    `dynamodbav:"questionCount" json:"questionCount"`
	DefaultTimeLimitSec *int   `dynamodbav:"defaultTimeLimitSec" json:"defaultTimeLimitSec,omitempty"`
}

// Server is the part of a Servers item that placement needs.
type Server struct {
	ServerID    string `dynamodbav:"serverId"`
	Address     string `dynamodbav:"address"`
	Status      string `dynamodbav:"status"`
	Capacity    int    `dynamodbav:"capacity"`
	Reserved    int    `dynamodbav:"reserved"`
	HeartbeatAt int64  `dynamodbav:"heartbeatAt"` // epoch seconds
}

// Game is a Games item. EndedAt and PlayerCount are set only at the terminal
// transition, so W1 never writes them.
type Game struct {
	Pin           string `dynamodbav:"pin"`
	GameID        string `dynamodbav:"gameId"`
	QuizID        string `dynamodbav:"quizId"`
	ServerID      string `dynamodbav:"serverId"`
	WsURL         string `dynamodbav:"wsUrl"`
	Status        string `dynamodbav:"status"`
	MaxPlayers    int    `dynamodbav:"maxPlayers"`
	ReservedSlots int    `dynamodbav:"reservedSlots"`
	HostTokenHash string `dynamodbav:"hostTokenHash"`
	CreatedAt     int64  `dynamodbav:"createdAt"`         // epoch seconds
	EndedAt       *int64 `dynamodbav:"endedAt,omitempty"` // epoch seconds
	PlayerCount   *int   `dynamodbav:"playerCount,omitempty"`
}

// ResultRow is a Results item as a leaderboard entry (api.yaml LeaderboardEntry).
type ResultRow struct {
	Rank     int    `dynamodbav:"rank" json:"rank"`
	Username string `dynamodbav:"username" json:"username"`
	Score    int    `dynamodbav:"score" json:"score"`
}

// Store is the Directory's DynamoDB access.
type Store interface {
	// ListQuizzes scans one page. startID and the returned ID are the quizId
	// of a LastEvaluatedKey (the table's only key); "" means none.
	ListQuizzes(ctx context.Context, limit int, startID string) ([]QuizSummary, string, error)
	GetQuiz(ctx context.Context, quizID string) (QuizSummary, bool, error)
	QuizExists(ctx context.Context, quizID string) (bool, error)
	// ScanServers reads every Servers row with a strongly consistent read.
	ScanServers(ctx context.Context) ([]Server, error)
	// CreateGame is W1: reserve g.MaxPlayers slots on s and put g, in one
	// transaction. cutoff is the oldest heartbeat still fresh. A cancelled
	// transaction returns ErrServerRejected, ErrPinTaken or ErrTxConflict.
	CreateGame(ctx context.Context, s Server, g Game, cutoff int64) error
	// GetGame reads Games[pin] with a strongly consistent read.
	GetGame(ctx context.Context, pin string) (Game, bool, error)
	// TopResults returns positions 1 to limit of a game, in position order.
	TopResults(ctx context.Context, gameID string, limit int) ([]ResultRow, error)
}

// Errors CreateGame returns for a cancelled W1 transaction.
var (
	ErrServerRejected = errors.New("server condition failed") // full, stale or not ACTIVE
	ErrPinTaken       = errors.New("pin taken")
	ErrTxConflict     = errors.New("transaction conflict")
)

// FleetInvoker invokes the Fleet Manager asynchronously. A nil pin is sent as
// JSON null.
type FleetInvoker interface {
	Notify(ctx context.Context, reason string, pin *string) error
}

// Handler serves the five routes. Now, NewPin and Sleep are fields so tests
// can fix the clock, force PINs and skip the retry delay.
type Handler struct {
	Store  Store
	Fleet  FleetInvoker
	Config Config
	Now    func() time.Time
	NewPin func() string
	Sleep  func(time.Duration)
	Log    io.Writer

	mu         sync.Mutex // guards lastServer; the local runner serves requests concurrently
	lastServer string     // round_robin cursor: the server of the last game created
}

// apiError is the api.yaml Error body.
type apiError struct {
	Code          string `json:"error"`
	Message       string `json:"message"`
	RetryAfterSec int    `json:"retryAfterSec,omitempty"`
}

// logLine is the per-request log record (spec x-runtime.logging). Error holds
// the error code, or the full error text for a 500.
type logLine struct {
	Route     string  `json:"route"`
	Status    int     `json:"status"`
	LatencyMs int64   `json:"latencyMs"`
	Pin       *string `json:"pin"`
	ServerID  *string `json:"serverId"`
	Error     *string `json:"error"`
	Attempts  int     `json:"attempts"`
}

// Handle serves one API Gateway HTTP API request (payload format 2.0). It
// never returns an error, because API Gateway answers a Lambda error with its
// own 500 body instead of the api.yaml Error schema. A panic becomes a 500
// INTERNAL, and every request writes its log line.
func (h *Handler) Handle(ctx context.Context, req events.APIGatewayV2HTTPRequest) (resp events.APIGatewayV2HTTPResponse, _ error) {
	start := time.Now()
	l := logLine{Route: req.RouteKey}
	defer func() {
		if r := recover(); r != nil {
			resp = internalError(&l, fmt.Errorf("panic: %v", r))
		}
		l.Status = resp.StatusCode
		l.LatencyMs = time.Since(start).Milliseconds()
		if err := json.NewEncoder(h.Log).Encode(l); err != nil {
			log.Printf("write log line: %v", err)
		}
	}()

	in, err := parseRequest(req, h.Config)
	if in.pin != "" {
		l.Pin = &in.pin
	}
	if err != nil {
		return fail(&l, http.StatusBadRequest, apiError{Code: codeValidation, Message: err.Error()}), nil
	}
	switch req.RouteKey {
	case routeListQuizzes:
		return h.listQuizzes(ctx, in, &l), nil
	case routeGetQuiz:
		return h.getQuiz(ctx, in, &l), nil
	case routeGetGame, routeGetResults:
		return h.getGame(ctx, req.RouteKey, in, &l), nil
	case routeCreateGame:
		return h.createGame(ctx, in, &l), nil
	default: // API Gateway forwards only the five routes
		return fail(&l, http.StatusNotFound, apiError{Code: codeNotFound, Message: "Route " + req.RouteKey + " not found"}), nil
	}
}

// respond builds a JSON response. Every response has Content-Type
// application/json; headers adds to it.
func respond(status int, body any, headers map[string]string) events.APIGatewayV2HTTPResponse {
	b, err := json.Marshal(body)
	if err != nil {
		panic(err) // the bodies are fixed structs, so this cannot happen
	}
	hdr := map[string]string{"Content-Type": "application/json"}
	maps.Copy(hdr, headers)
	return events.APIGatewayV2HTTPResponse{StatusCode: status, Headers: hdr, Body: string(b)}
}

// fail returns an Error body, with a Retry-After header whenever
// RetryAfterSec is set, and records the code in the log line.
func fail(l *logLine, status int, e apiError) events.APIGatewayV2HTTPResponse {
	l.Error = &e.Code
	var hdr map[string]string
	if e.RetryAfterSec > 0 {
		hdr = map[string]string{"Retry-After": strconv.Itoa(e.RetryAfterSec)}
	}
	return respond(status, e, hdr)
}

// internalError returns a 500 INTERNAL that carries none of err's text and
// logs err in full instead.
func internalError(l *logLine, err error) events.APIGatewayV2HTTPResponse {
	resp := fail(l, http.StatusInternalServerError, apiError{Code: codeInternal, Message: "Internal server error"})
	msg := err.Error()
	l.Error = &msg
	return resp
}
