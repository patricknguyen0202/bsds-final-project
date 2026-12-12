package directory

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-lambda-go/events"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// These tests cover the createGame paths that DynamoDB Local cannot produce
// on demand. They need no AWS.

// fakeFleet records Notify calls. It is safe for concurrent use.
type fakeFleet struct {
	mu    sync.Mutex
	calls []fleetCall
	err   error
}

type fleetCall struct {
	reason string
	pin    *string
}

func (f *fakeFleet) Notify(_ context.Context, reason string, pin *string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, fleetCall{reason, pin})
	return f.err
}

// errStorePanic makes fakeStore.CreateGame panic.
var errStorePanic = errors.New("panic")

// fakeStore scripts CreateGame: each call returns the next error in results,
// and nil once they run out. The methods createGame does not use are the nil
// embedded Store and panic.
type fakeStore struct {
	Store
	servers []Server
	results []error
	scans   int
	writes  []Game
}

func (s *fakeStore) QuizExists(context.Context, string) (bool, error) { return true, nil }

func (s *fakeStore) ScanServers(context.Context) ([]Server, error) {
	s.scans++
	return s.servers, nil
}

func (s *fakeStore) CreateGame(_ context.Context, _ Server, g Game, _ int64) error {
	s.writes = append(s.writes, g)
	if len(s.results) == 0 {
		return nil
	}
	err := s.results[0]
	s.results = s.results[1:]
	if err == errStorePanic {
		panic("secret panic text")
	}
	return err
}

// fake is a Handler on a fakeStore with two fresh servers that are not empty:
// a with 50 free slots and b with 500. PINs count up from 100001.
type fake struct {
	h      *Handler
	store  *fakeStore
	fleet  *fakeFleet
	sleeps []time.Duration
	log    bytes.Buffer
}

func newFake(t *testing.T, results ...error) *fake {
	f := &fake{fleet: &fakeFleet{}, store: &fakeStore{results: results, servers: []Server{
		{ServerID: "a", Address: "ws://10.0.0.1:8080", Status: statusActive, Capacity: 100, Reserved: 50, HeartbeatAt: fixedNow.Unix()},
		{ServerID: "b", Address: "ws://10.0.0.2:8080", Status: statusActive, Capacity: 1000, Reserved: 500, HeartbeatAt: fixedNow.Unix()},
	}}}
	pin := 100000
	f.h = &Handler{
		Store:  f.store,
		Fleet:  f.fleet,
		Config: testConfig(t),
		Now:    func() time.Time { return fixedNow },
		NewPin: func() string { pin++; return strconv.Itoa(pin) },
		Sleep:  func(d time.Duration) { f.sleeps = append(f.sleeps, d) },
		Log:    &f.log,
	}
	return f
}

// post creates a game for 10 players and decodes the body into out.
func (f *fake) post(t *testing.T, out any) events.APIGatewayV2HTTPResponse {
	t.Helper()
	resp, err := f.h.Handle(context.Background(), event(routeCreateGame, nil, nil, `{"quizId":"q1","maxPlayers":10}`))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(resp.Body), out); err != nil {
		t.Fatalf("body %q: %v", resp.Body, err)
	}
	return resp
}

func TestConflictsMoveToNextServer(t *testing.T) {
	f := newFake(t, ErrTxConflict, ErrTxConflict, ErrTxConflict, ErrTxConflict)
	var got struct{ Pin, WsURL string }
	resp := f.post(t, &got)
	w := f.store.writes
	if resp.StatusCode != 201 || len(w) != 5 || w[4].ServerID != "b" || got.WsURL != "ws://10.0.0.2:8080/ws" || got.Pin != w[4].Pin {
		t.Fatalf("got %d %+v after writes %+v, want 201 on b after 4 writes on a", resp.StatusCode, got, w)
	}
	for _, g := range w[:4] {
		if g.ServerID != "a" || g.Pin != w[0].Pin {
			t.Errorf("conflict retry wrote %s on %s, want %s on a", g.Pin, g.ServerID, w[0].Pin)
		}
	}
	if len(f.sleeps) != 3 {
		t.Errorf("slept %v, want 3 waits", f.sleeps)
	}
	for _, d := range f.sleeps {
		if d < 25*time.Millisecond || d > 100*time.Millisecond {
			t.Errorf("slept %v, want 25-100 ms", d)
		}
	}
}

func TestPinCollisionsGiveInternal(t *testing.T) {
	f := newFake(t, ErrPinTaken, ErrPinTaken, ErrPinTaken, ErrPinTaken, ErrPinTaken)
	var e apiError
	resp := f.post(t, &e)
	if resp.StatusCode != 500 || e.Code != codeInternal || len(f.store.writes) != 5 {
		t.Fatalf("got %d %+v after %d writes, want 500 INTERNAL after 5", resp.StatusCode, e, len(f.store.writes))
	}
	seen := map[string]bool{}
	for _, g := range f.store.writes {
		if g.ServerID != "a" || seen[g.Pin] {
			t.Errorf("write %s on %s: want a new PIN on a each time", g.Pin, g.ServerID)
		}
		seen[g.Pin] = true
	}
}

func TestRejectedEverywhereGivesNoCapacity(t *testing.T) {
	f := newFake(t, ErrServerRejected, ErrServerRejected, ErrServerRejected, ErrServerRejected)
	var e apiError
	resp := f.post(t, &e)
	if resp.StatusCode != 503 || e.Code != codeNoCapacity || resp.Headers["Retry-After"] != "60" || e.RetryAfterSec != 60 {
		t.Errorf("got %d %v %+v, want 503 NO_CAPACITY with Retry-After 60", resp.StatusCode, resp.Headers, e)
	}
	if f.store.scans != 2 || len(f.store.writes) != 4 {
		t.Errorf("%d scans and %d writes, want 2 and 4", f.store.scans, len(f.store.writes))
	}
	if len(f.fleet.calls) != 1 || f.fleet.calls[0] != (fleetCall{"NO_CAPACITY", nil}) {
		t.Errorf("fleet calls %+v, want one NO_CAPACITY with no pin", f.fleet.calls)
	}
}

func TestCancellationError(t *testing.T) {
	canceled := func(codes ...string) *types.TransactionCanceledException {
		e := &types.TransactionCanceledException{}
		for _, c := range codes {
			e.CancellationReasons = append(e.CancellationReasons, types.CancellationReason{Code: aws.String(c)})
		}
		return e
	}
	for _, c := range []struct {
		codes []string
		want  error
	}{
		{[]string{"None", "TransactionConflict"}, ErrTxConflict},
		{[]string{"TransactionConflict", "ConditionalCheckFailed"}, ErrTxConflict},
		{[]string{"ConditionalCheckFailed", "None"}, ErrServerRejected},
		{[]string{"None", "ConditionalCheckFailed"}, ErrPinTaken},
		{[]string{"ConditionalCheckFailed", "ConditionalCheckFailed"}, ErrServerRejected},
	} {
		if got := cancellationError(canceled(c.codes...)); got != c.want {
			t.Errorf("%v: got %v, want %v", c.codes, got, c.want)
		}
	}
	var tce *types.TransactionCanceledException
	if got := cancellationError(canceled("ThrottlingError", "None")); !errors.As(got, &tce) {
		t.Errorf("other reason: got %v, want the wrapped exception", got)
	}
}

func TestFleetErrorKeepsResponse(t *testing.T) {
	t.Run("spare used", func(t *testing.T) {
		f := newFake(t)
		f.fleet.err = errors.New("invoke failed")
		f.store.servers = []Server{{ServerID: "e", Address: "ws://10.0.0.3:8080", Status: statusActive, Capacity: 1000, HeartbeatAt: fixedNow.Unix()}}
		var got struct{ Pin string }
		resp := f.post(t, &got)
		if resp.StatusCode != 201 || len(f.fleet.calls) != 1 || f.fleet.calls[0].reason != "SPARE_USED" || *f.fleet.calls[0].pin != got.Pin {
			t.Errorf("got %d, fleet calls %+v, want 201 after one SPARE_USED for %s", resp.StatusCode, f.fleet.calls, got.Pin)
		}
	})
	t.Run("no capacity", func(t *testing.T) {
		f := newFake(t)
		f.fleet.err = errors.New("invoke failed")
		f.store.servers = nil
		var e apiError
		resp := f.post(t, &e)
		if resp.StatusCode != 503 || resp.Headers["Retry-After"] != "60" || len(f.fleet.calls) != 1 {
			t.Errorf("got %d %v, fleet calls %+v, want 503 with Retry-After after one notify", resp.StatusCode, resp.Headers, f.fleet.calls)
		}
	})
}

func TestStoreFailureGivesInternal(t *testing.T) {
	for name, result := range map[string]error{"error": errors.New("secret aws text"), "panic": errStorePanic} {
		t.Run(name, func(t *testing.T) {
			f := newFake(t, result)
			var e apiError
			resp := f.post(t, &e)
			if resp.StatusCode != 500 || e != (apiError{Code: codeInternal, Message: "Internal server error"}) || strings.Contains(resp.Body, "secret") {
				t.Errorf("got %d %s, want 500 INTERNAL without the error text", resp.StatusCode, resp.Body)
			}
			lines := strings.Split(strings.TrimSpace(f.log.String()), "\n")
			var line map[string]any
			if len(lines) != 1 || json.Unmarshal([]byte(lines[0]), &line) != nil {
				t.Fatalf("log %q, want one JSON line", f.log.String())
			}
			for _, k := range []string{"route", "status", "latencyMs", "pin", "serverId", "error", "attempts"} {
				if _, ok := line[k]; !ok {
					t.Errorf("log line %v has no %s", line, k)
				}
			}
			if line["status"] != 500.0 || !strings.Contains(line["error"].(string), "secret") {
				t.Errorf("log line %v, want status 500 and the full error", line)
			}
		})
	}
}

func TestBase64Body(t *testing.T) {
	f := newFake(t)
	req := event(routeCreateGame, nil, nil, base64.StdEncoding.EncodeToString([]byte(`{"quizId":"q1","maxPlayers":10}`)))
	req.IsBase64Encoded = true
	resp, err := f.h.Handle(context.Background(), req)
	if err != nil || resp.StatusCode != 201 {
		t.Errorf("got %d %s %v, want 201", resp.StatusCode, resp.Body, err)
	}
}

func TestPlacementStrategies(t *testing.T) {
	for _, tc := range []struct {
		strategy string
		want     []string // server of each create, in order
	}{
		{"", []string{"a"}}, // empty means best_fit
		{placeBestFit, []string{"a", "a"}},
		{placeWorstFit, []string{"b", "b"}},
		{placeRoundRobin, []string{"a", "b", "a"}},
	} {
		t.Run(tc.strategy, func(t *testing.T) {
			f := newFake(t)
			f.h.Config.PlacementStrategy = tc.strategy
			for i, want := range tc.want {
				var got struct{ WsURL string }
				if resp := f.post(t, &got); resp.StatusCode != 201 {
					t.Fatalf("create %d: got %d, want 201", i+1, resp.StatusCode)
				}
				if w := f.store.writes[len(f.store.writes)-1]; w.ServerID != want {
					t.Errorf("create %d on %s, want %s", i+1, w.ServerID, want)
				}
			}
		})
	}
}

func TestUnknownPlacementStrategy(t *testing.T) {
	t.Setenv("FLEET_MANAGER_FUNCTION", "quiz-fleet-manager")
	t.Setenv("PLACEMENT_STRATEGY", "random")
	if _, err := ConfigFromEnv(); err == nil || !strings.Contains(err.Error(), "random") {
		t.Fatalf("got %v, want an error naming the unknown strategy", err)
	}
}
