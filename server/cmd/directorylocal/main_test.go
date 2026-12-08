package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/directory"
)

// fakeStore is just enough of directory.Store for these tests.
type fakeStore struct {
	mu          sync.Mutex
	quizzes     []directory.QuizSummary
	servers     []directory.Server
	games       map[string]directory.Game
	listedLimit int
	created     []directory.Game
}

func (s *fakeStore) ListQuizzes(_ context.Context, limit int, _ string) ([]directory.QuizSummary, string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.listedLimit = limit
	return s.quizzes, "", nil
}

func (s *fakeStore) GetQuiz(_ context.Context, id string) (directory.QuizSummary, bool, error) {
	for _, q := range s.quizzes {
		if q.QuizID == id {
			return q, true, nil
		}
	}
	return directory.QuizSummary{}, false, nil
}

func (s *fakeStore) QuizExists(_ context.Context, id string) (bool, error) {
	_, ok, err := s.GetQuiz(context.Background(), id)
	return ok, err
}

func (s *fakeStore) ScanServers(context.Context) ([]directory.Server, error) { return s.servers, nil }

func (s *fakeStore) CreateGame(_ context.Context, _ directory.Server, g directory.Game, _ int64) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.created = append(s.created, g)
	s.games[g.Pin] = g
	return nil
}

func (s *fakeStore) GetGame(_ context.Context, pin string) (directory.Game, bool, error) {
	g, ok := s.games[pin]
	return g, ok, nil
}

func (s *fakeStore) TopResults(context.Context, string, int) ([]directory.ResultRow, error) {
	return nil, nil
}

type fleetCalls struct {
	mu      sync.Mutex
	reasons []string
}

func (f *fleetCalls) Notify(_ context.Context, reason string, _ *string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.reasons = append(f.reasons, reason)
	return nil
}

func newTestServer(t *testing.T, store *fakeStore, fleet *fleetCalls) *httptest.Server {
	t.Helper()
	h := &directory.Handler{
		Store: store, Fleet: fleet,
		Config: directory.Config{
			HeartbeatFreshSec: 30, ClaimTimeoutSec: 600, MaxPlayersLimit: 30000,
			DefaultMaxPlayers: 1000, NoCapacityRetryAfterSec: 60,
		},
		Now:    func() time.Time { return time.Unix(1_800_000_000, 0) },
		NewPin: func() string { return "482193" },
		Sleep:  func(time.Duration) {},
		Log:    io.Discard,
	}
	ts := httptest.NewServer(newServer(h))
	t.Cleanup(ts.Close)
	return ts
}

func newStore() *fakeStore {
	limit := 20
	return &fakeStore{
		quizzes: []directory.QuizSummary{{QuizID: "cs6650-week1", Title: "Basics", QuestionCount: 3, DefaultTimeLimitSec: &limit}},
		games:   map[string]directory.Game{},
	}
}

func do(t *testing.T, method, url, body string) (*http.Response, map[string]any) {
	t.Helper()
	req, err := http.NewRequest(method, url, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = resp.Body.Close() })
	raw, _ := io.ReadAll(resp.Body)
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatalf("%s %s: body is not JSON: %q", method, url, raw)
	}
	return resp, m
}

func TestListQuizzesPassesTheQuery(t *testing.T) {
	store := newStore()
	ts := newTestServer(t, store, &fleetCalls{})
	resp, body := do(t, "GET", ts.URL+"/quizzes?limit=7", "")
	if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "application/json" {
		t.Fatalf("status %d, content type %q", resp.StatusCode, resp.Header.Get("Content-Type"))
	}
	if store.listedLimit != 7 {
		t.Errorf("limit reaching the store = %d, want 7", store.listedLimit)
	}
	if q := body["quizzes"].([]any); len(q) != 1 || q[0].(map[string]any)["quizId"] != "cs6650-week1" {
		t.Errorf("body = %v", body)
	}
}

func TestPathParametersReachTheHandler(t *testing.T) {
	ts := newTestServer(t, newStore(), &fleetCalls{})
	resp, body := do(t, "GET", ts.URL+"/quizzes/cs6650-week1", "")
	if resp.StatusCode != 200 || body["title"] != "Basics" {
		t.Errorf("known quiz: %d %v", resp.StatusCode, body)
	}
	resp, body = do(t, "GET", ts.URL+"/quizzes/missing", "")
	if resp.StatusCode != 404 || body["error"] != "NOT_FOUND" {
		t.Errorf("unknown quiz: %d %v", resp.StatusCode, body)
	}
	resp, body = do(t, "GET", ts.URL+"/games/12ab", "")
	if resp.StatusCode != 400 || body["error"] != "VALIDATION_ERROR" {
		t.Errorf("bad pin: %d %v", resp.StatusCode, body)
	}
}

func TestCreateGamePlacesAndLooksUp(t *testing.T) {
	store := newStore()
	store.servers = []directory.Server{{ServerID: "srv-1", Address: "ws://10.0.0.5:8080", Status: "ACTIVE",
		Capacity: 32000, Reserved: 0, HeartbeatAt: 1_800_000_000}}
	fleet := &fleetCalls{}
	ts := newTestServer(t, store, fleet)

	resp, body := do(t, "POST", ts.URL+"/games", `{"quizId":"cs6650-week1","maxPlayers":50}`)
	if resp.StatusCode != 201 || body["pin"] != "482193" || body["wsUrl"] != "ws://10.0.0.5:8080/ws" ||
		body["status"] != "CREATED" || body["hostToken"] == "" {
		t.Fatalf("create: %d %v", resp.StatusCode, body)
	}
	if resp.Header.Get("Location") != "/games/482193" {
		t.Errorf("Location = %q", resp.Header.Get("Location"))
	}
	if len(store.created) != 1 || store.created[0].MaxPlayers != 50 {
		t.Errorf("stored games = %+v", store.created)
	}
	if len(fleet.reasons) != 1 || fleet.reasons[0] != "SPARE_USED" {
		t.Errorf("fleet manager calls = %v, want one SPARE_USED (the only server was empty)", fleet.reasons)
	}

	// The game is in the store as CREATED, so a player lookup finds it.
	g := store.games["482193"]
	g.Status = "LOBBY"
	store.games["482193"] = g
	resp, body = do(t, "GET", ts.URL+"/games/482193", "")
	if resp.StatusCode != 200 || body["status"] != "LOBBY" || body["joinable"] != true {
		t.Errorf("lookup: %d %v", resp.StatusCode, body)
	}
}

func TestCreateGameValidationAndNoCapacity(t *testing.T) {
	fleet := &fleetCalls{}
	ts := newTestServer(t, newStore(), fleet)

	resp, body := do(t, "POST", ts.URL+"/games", `not json`)
	if resp.StatusCode != 400 || body["error"] != "VALIDATION_ERROR" {
		t.Errorf("bad body: %d %v", resp.StatusCode, body)
	}
	resp, body = do(t, "POST", ts.URL+"/games", `{"quizId":"nope"}`)
	if resp.StatusCode != 404 {
		t.Errorf("unknown quiz: %d %v", resp.StatusCode, body)
	}
	resp, body = do(t, "POST", ts.URL+"/games", `{"quizId":"cs6650-week1"}`)
	if resp.StatusCode != 503 || body["error"] != "NO_CAPACITY" || resp.Header.Get("Retry-After") != "60" {
		t.Errorf("no servers: %d %v, Retry-After %q", resp.StatusCode, body, resp.Header.Get("Retry-After"))
	}
	if len(fleet.reasons) != 1 || fleet.reasons[0] != "NO_CAPACITY" {
		t.Errorf("fleet manager calls = %v, want one NO_CAPACITY", fleet.reasons)
	}
}

func TestUnknownRoutesGetApiGatewaysNotFound(t *testing.T) {
	ts := newTestServer(t, newStore(), &fleetCalls{})
	for _, tc := range []struct{ method, path string }{
		{"GET", "/nope"}, {"POST", "/quizzes"}, {"DELETE", "/games/482193"}, {"GET", "/games/482193/extra"},
	} {
		resp, body := do(t, tc.method, ts.URL+tc.path, "")
		if resp.StatusCode != 404 || body["message"] != "Not Found" {
			t.Errorf("%s %s: %d %v, want 404 {message: Not Found}", tc.method, tc.path, resp.StatusCode, body)
		}
	}
}
