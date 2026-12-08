package game

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/ws"
)

const (
	testPin   = "482193"
	testToken = "host-token-1"
	serverID  = "srv-1"
)

// ------------------------------------------------------------------ fake store

type fakeStore struct {
	mu       sync.Mutex
	row      GameRow
	quiz     Quiz
	claimErr error
	getErr   error         // returned by GetGame
	quizErr  error         // returned by GetQuiz
	gate     chan struct{} // when set, Finish waits for it, so the game stays in memory

	claims    int
	startMax  int
	startN    int
	starts    int
	finishes  []FinishInput
	finishedC chan struct{}
}

func newFakeStore(questions ...Question) *fakeStore {
	return &fakeStore{
		row: GameRow{Pin: testPin, GameID: "g-1", QuizID: "quiz-1", ServerID: serverID,
			Status: StatusCreated, HostTokenHash: hashToken(testToken), MaxPlayers: 1000, ReservedSlots: 1000},
		quiz:      Quiz{ID: "quiz-1", Title: "Test quiz", Questions: questions},
		finishedC: make(chan struct{}, 4),
	}
}

func (s *fakeStore) GetGame(_ context.Context, pin string) (GameRow, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.getErr != nil {
		return GameRow{}, s.getErr
	}
	if pin != s.row.Pin {
		return GameRow{}, ErrNotFound
	}
	return s.row, nil
}

func (s *fakeStore) GetQuiz(context.Context, string) (Quiz, error) { return s.quiz, s.quizErr }

func (s *fakeStore) Claim(context.Context, string, string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.claims++
	return s.claimErr
}

func (s *fakeStore) Start(_ context.Context, _, _ string, max, n int) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.starts++
	s.startMax, s.startN = max, n
	return nil
}

func (s *fakeStore) Finish(_ context.Context, in FinishInput) error {
	if s.gate != nil {
		<-s.gate
	}
	s.mu.Lock()
	s.finishes = append(s.finishes, in)
	s.mu.Unlock()
	s.finishedC <- struct{}{}
	return nil
}

// counts returns the number of W3 and W4 calls and the W4 arguments, safely.
func (s *fakeStore) counts() (claims, starts, startMax, startN int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.claims, s.starts, s.startMax, s.startN
}

func (s *fakeStore) waitFinish(t *testing.T) FinishInput {
	t.Helper()
	select {
	case <-s.finishedC:
	case <-time.After(3 * time.Second):
		t.Fatal("Finish (W5) was not called")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.finishes[len(s.finishes)-1]
}

// ---------------------------------------------------------------- test harness

func testConfig() Config {
	cfg := DefaultConfig()
	cfg.StrictTiming = false
	cfg.AnswerGrace = 50 * time.Millisecond
	cfg.LobbyTick = time.Hour // no lobby messages unless a test wants them
	cfg.ProgressInterval = 0
	cfg.FinishBackoffs = nil
	return cfg
}

func startServer(t *testing.T, cfg Config, store *fakeStore) (*Handler, string) {
	t.Helper()
	h := NewHandler(cfg, store, serverID)
	ts := httptest.NewServer(ws.NewServer(ws.DefaultConfig(), h))
	t.Cleanup(ts.Close)
	return h, "ws" + strings.TrimPrefix(ts.URL, "http")
}

type client struct {
	t *testing.T
	c *websocket.Conn
}

func dial(t *testing.T, url string) *client {
	t.Helper()
	c, _, err := websocket.DefaultDialer.Dial(url, nil)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	t.Cleanup(func() { _ = c.Close() })
	return &client{t: t, c: c}
}

func (c *client) send(v any) {
	c.t.Helper()
	if err := c.c.WriteJSON(v); err != nil {
		c.t.Fatalf("send: %v", err)
	}
}

// read returns the next message, skipping lobby and progress updates.
func (c *client) read() map[string]any {
	c.t.Helper()
	for {
		_ = c.c.SetReadDeadline(time.Now().Add(3 * time.Second))
		_, data, err := c.c.ReadMessage()
		if err != nil {
			c.t.Fatalf("read: %v", err)
		}
		var m map[string]any
		if err := json.Unmarshal(data, &m); err != nil {
			c.t.Fatalf("bad json %q: %v", data, err)
		}
		if m["type"] == "lobby" || m["type"] == "progress" {
			continue
		}
		return m
	}
}

func (c *client) expect(typ string) map[string]any {
	c.t.Helper()
	m := c.read()
	if m["type"] != typ {
		c.t.Fatalf("got %v, want type %s", m, typ)
	}
	return m
}

func (c *client) expectError(code string) map[string]any {
	c.t.Helper()
	m := c.expect("error")
	if m["code"] != code {
		c.t.Fatalf("error code = %v, want %s (%v)", m["code"], code, m)
	}
	return m
}

// expectClose reads until the socket closes and checks the close code.
func (c *client) expectClose(code int) {
	c.t.Helper()
	for {
		_ = c.c.SetReadDeadline(time.Now().Add(3 * time.Second))
		_, _, err := c.c.ReadMessage()
		if err == nil {
			continue
		}
		ce, ok := err.(*websocket.CloseError)
		if !ok || ce.Code != code {
			c.t.Fatalf("closed with %v, want code %d", err, code)
		}
		return
	}
}

func (c *client) claim() map[string]any {
	c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
	return c.expect("claimed")
}

func (c *client) join(username string) map[string]any {
	c.send(map[string]any{"type": "join", "pin": testPin, "username": username})
	return c.expect("joined")
}

func (c *client) answer(q, choice, responseMs int) {
	c.send(map[string]any{"type": "answer", "qIndex": q, "choice": choice, "responseMs": responseMs})
}

func twoQuestions() []Question {
	return []Question{
		{Text: "Q0", Options: []string{"a", "b", "c", "d"}, CorrectIndex: 1, TimeLimitMs: 2000},
		{Text: "Q1", Options: []string{"a", "b", "c", "d"}, CorrectIndex: 2, TimeLimitMs: 300},
	}
}

func intOf(m map[string]any, key string) int { return int(m[key].(float64)) }

// ------------------------------------------------------------------- the tests

func TestFullGame(t *testing.T) {
	store := newFakeStore(twoQuestions()...)
	h, url := startServer(t, testConfig(), store)

	host := dial(t, url)
	claimed := host.claim()
	if claimed["quizTitle"] != "Test quiz" || claimed["phase"] != "LOBBY" || claimed["qIndex"] != nil || intOf(claimed, "questionCount") != 2 {
		t.Fatalf("claimed = %v", claimed)
	}
	if claims, _, _, _ := store.counts(); claims != 1 {
		t.Fatalf("W3 ran %d times, want 1", claims)
	}

	alice, bob, carol := dial(t, url), dial(t, url), dial(t, url)
	alice.join("alice")
	bob.join("Bob")
	carol.join("carol")
	if got := h.Reserved(); got != 1000 {
		t.Errorf("Reserved before start = %d, want 1000", got)
	}

	host.send(map[string]any{"type": "start"})
	for _, p := range []*client{alice, bob, carol} {
		q := p.expect("question")
		if intOf(q, "qIndex") != 0 || intOf(q, "timeLimitMs") != 2000 || intOf(q, "questionCount") != 2 {
			t.Fatalf("question = %v", q)
		}
	}
	hq := host.expect("host_question")
	if hq["text"] != "Q0" || len(hq["options"].([]any)) != 4 {
		t.Fatalf("host_question = %v", hq)
	}
	if got := h.Reserved(); got != 3 {
		t.Errorf("Reserved after start = %d, want 3", got)
	}

	// Q0: alice right and fast, bob right and slower, carol wrong. Everyone
	// answered, so the question closes at once (ALL_ANSWERED).
	alice.answer(0, 1, 100)
	alice.expect("answer_ack")
	bob.answer(0, 1, 1000)
	bob.expect("answer_ack")
	carol.answer(0, 3, 200)
	carol.expect("answer_ack")

	wantPoints := map[*client]int{alice: 975, bob: 750, carol: 0}
	for p, pts := range wantPoints {
		r := p.expect("results")
		if intOf(r, "points") != pts || intOf(r, "score") != pts {
			t.Errorf("results = %v, want %d points", r, pts)
		}
	}
	hr := host.expect("host_results")
	if hr["closedBy"] != "ALL_ANSWERED" || intOf(hr, "answered") != 3 || hr["isLastQuestion"] != false {
		t.Fatalf("host_results = %v", hr)
	}
	if d := hr["distribution"].([]any); intOf(map[string]any{"v": d[1]}, "v") != 2 || intOf(map[string]any{"v": d[3]}, "v") != 1 {
		t.Errorf("distribution = %v", d)
	}

	// Q1: only bob answers (right, instantly); the timer closes the question.
	host.send(map[string]any{"type": "next"})
	for _, p := range []*client{alice, bob, carol} {
		p.expect("question")
	}
	host.expect("host_question")
	bob.answer(1, 2, 0)
	bob.expect("answer_ack")

	r := bob.expect("results")
	if intOf(r, "points") != 1000 || intOf(r, "score") != 1750 || intOf(r, "rank") != 1 {
		t.Errorf("bob q1 results = %v", r)
	}
	r = alice.expect("results")
	if r["yourChoice"] != nil || r["correct"] != false || intOf(r, "points") != 0 || intOf(r, "rank") != 2 {
		t.Errorf("alice q1 results = %v (she did not answer)", r)
	}
	carol.expect("results")
	hr = host.expect("host_results")
	if hr["closedBy"] != "TIMER" || hr["isLastQuestion"] != true {
		t.Fatalf("host_results = %v", hr)
	}

	// After the last question, next finishes the game.
	host.send(map[string]any{"type": "next"})
	hf := host.expect("final")
	if hf["reason"] != "COMPLETED" || intOf(hf, "playerCount") != 3 || hf["yourRank"] != nil {
		t.Fatalf("host final = %v", hf)
	}
	host.expectClose(1000)
	for p, rank := range map[*client]int{bob: 1, alice: 2, carol: 3} {
		f := p.expect("final")
		if intOf(f, "yourRank") != rank {
			t.Errorf("final = %v, want yourRank %d", f, rank)
		}
		p.expectClose(1000)
	}

	// W4 shrank 1000 reserved slots to the 3 players; W5 released those 3.
	if _, starts, startMax, startN := store.counts(); starts != 1 || startMax != 1000 || startN != 3 {
		t.Errorf("W4 = %d calls, max %d, n %d", starts, startMax, startN)
	}
	in := store.waitFinish(t)
	if in.Terminal != StatusEnded || strings.Join(in.From, ",") != "LOBBY,PLAYING" || in.Held != 3 || in.PlayerCount != 3 {
		t.Errorf("W5 input = %+v", in)
	}
	want := []ResultRow{{1, 1, "Bob", 1750}, {2, 2, "alice", 975}, {3, 3, "carol", 0}}
	if len(in.Results) != 3 || in.Results[0] != want[0] || in.Results[1] != want[1] || in.Results[2] != want[2] {
		t.Errorf("results rows = %+v, want %+v", in.Results, want)
	}
	waitFor(t, func() bool { return h.lookup(testPin) == nil }, "game removed after W5")
	if h.ActiveGames() != 0 || h.Reserved() != 0 {
		t.Errorf("ActiveGames %d, Reserved %d, want 0, 0", h.ActiveGames(), h.Reserved())
	}
}

func waitFor(t *testing.T, cond func() bool, what string) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for: %s", what)
}

func TestClaimRefusals(t *testing.T) {
	t.Run("unknown pin", func(t *testing.T) {
		_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": "111111", "hostToken": testToken})
		c.expectError("GAME_NOT_FOUND")
		c.expectClose(4004)
	})
	t.Run("another server", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		store.row.ServerID = "someone-else"
		_, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
		c.expectError("WRONG_SERVER")
		c.expectClose(4004)
	})
	t.Run("wrong token", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		_, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": "nope"})
		c.expectError("INVALID_TOKEN")
		c.expectClose(4001)
		if claims, _, _, _ := store.counts(); claims != 0 {
			t.Error("W3 ran for a wrong token")
		}
	})
	t.Run("already ended", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		store.row.Status = StatusEnded
		_, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
		c.expectError("GAME_FINISHED")
		c.expectClose(1000)
	})
	t.Run("expired by the fleet manager during the claim", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		store.claimErr = ErrConditionFailed
		h, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
		c.expectError("GAME_FINISHED")
		c.expectClose(1000)
		if h.lookup(testPin) != nil {
			t.Error("the game stayed in memory after W3 failed")
		}
	})
}

func TestJoinRefusals(t *testing.T) {
	store := newFakeStore(twoQuestions()...)
	store.row.MaxPlayers = 2
	_, url := startServer(t, testConfig(), store)

	// Before the host claims, the game is not in memory.
	early := dial(t, url)
	early.send(map[string]any{"type": "join", "pin": testPin, "username": "early"})
	early.expectError("GAME_NOT_FOUND")
	early.expectClose(4004)

	host := dial(t, url)
	host.claim()

	bad := dial(t, url)
	bad.send(map[string]any{"type": "join", "pin": testPin, "username": "no/slash"})
	bad.expectError("INVALID_USERNAME")
	bad.expectClose(1000)

	dial(t, url).join("Sam")
	dup := dial(t, url)
	dup.send(map[string]any{"type": "join", "pin": testPin, "username": "sAM"})
	dup.expectError("USERNAME_TAKEN") // case-insensitive
	dup.expectClose(1000)

	dial(t, url).join("second")
	full := dial(t, url)
	full.send(map[string]any{"type": "join", "pin": testPin, "username": "third"})
	full.expectError("GAME_FULL")
	full.expectClose(1000)

	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	late := dial(t, url)
	late.send(map[string]any{"type": "join", "pin": testPin, "username": "late"})
	late.expectError("JOINING_CLOSED")
	late.expectClose(1000)
}

func TestStartAndHostCommands(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()

	host.send(map[string]any{"type": "start"})
	host.expectError("WRONG_PHASE") // no players yet
	host.send(map[string]any{"type": "next"})
	host.expectError("WRONG_PHASE") // no question has closed

	player := dial(t, url)
	player.join("pat")
	player.send(map[string]any{"type": "start"})
	player.expectError("NOT_HOST")
	player.send(map[string]any{"type": "end"})
	player.expectError("NOT_HOST")
}

func TestAnswerChecks(t *testing.T) {
	cfg := testConfig()
	cfg.StrictTiming = true
	store := newFakeStore(twoQuestions()...)
	_, url := startServer(t, cfg, store)

	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")

	p.answer(0, 1, 100)
	p.expectError("WRONG_PHASE") // the lobby has no open question

	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	p.expect("question")

	host.answer(0, 1, 100)
	host.expectError("NOT_PLAYER")

	for _, choice := range []any{4, -1, true, "2", nil, 1.5} {
		p.send(map[string]any{"type": "answer", "qIndex": 0, "choice": choice, "responseMs": 100})
		p.expectError("INVALID_CHOICE")
	}
	p.answer(1, 1, 100)
	p.expectError("WRONG_QUESTION")
	p.answer(0, 1, -5)
	p.expectError("INVALID_RESPONSE_TIME")
	p.send(map[string]any{"type": "answer", "qIndex": 0, "choice": 1, "responseMs": "fast"})
	p.expectError("INVALID_RESPONSE_TIME")
	p.answer(0, 1, 30000) // far longer than the question has been open
	p.expectError("INVALID_RESPONSE_TIME")

	// Rejected answers did not use up the player's answer.
	p.answer(0, 1, 10)
	p.expect("answer_ack")
	p.expect("results") // the only player answered, so the question closes
	p.answer(0, 1, 10)
	p.expectError("WRONG_PHASE")
}

func TestAlreadyAnswered(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	a, b := dial(t, url), dial(t, url)
	a.join("a")
	b.join("b")
	host.send(map[string]any{"type": "start"})
	a.expect("question")

	a.answer(0, 1, 10)
	a.expect("answer_ack")
	a.answer(0, 2, 20)
	a.expectError("ALREADY_ANSWERED")
}

func TestPlayerDisconnectClosesQuestionEarly(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	a, b := dial(t, url), dial(t, url)
	a.join("a")
	b.join("b")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	a.expect("question")

	a.answer(0, 1, 10)
	a.expect("answer_ack")
	_ = b.c.Close() // the only player who has not answered leaves

	r := a.expect("results")
	if intOf(r, "points") == 0 {
		t.Errorf("results = %v", r)
	}
	if hr := host.expect("host_results"); hr["closedBy"] != "ALL_ANSWERED" {
		t.Fatalf("host_results = %v", hr)
	}
}

func TestHostEndsFromLobby(t *testing.T) {
	store := newFakeStore(twoQuestions()...)
	h, url := startServer(t, testConfig(), store)
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")

	host.send(map[string]any{"type": "end"})
	if f := host.expect("final"); f["reason"] != "HOST_ENDED" {
		t.Fatalf("final = %v", f)
	}
	host.expectClose(1000)
	p.expect("final")
	p.expectClose(1000)

	// The reservation was never shrunk (no W4), so W5 releases all of it.
	in := store.waitFinish(t)
	if _, starts, _, _ := store.counts(); in.Terminal != StatusEnded || in.Held != 1000 || starts != 0 {
		t.Errorf("W5 input = %+v, W4 calls = %d", in, starts)
	}
	waitFor(t, func() bool { return h.lookup(testPin) == nil }, "game removed")
}

func TestHostReconnectDuringQuestion(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")

	again := dial(t, url)
	claimed := again.claim()
	if claimed["phase"] != "QUESTION" || intOf(claimed, "qIndex") != 0 {
		t.Fatalf("claimed = %v", claimed)
	}
	again.expect("host_question")
	host.expectClose(4009) // the older host socket is superseded
}

func TestLobbyMessages(t *testing.T) {
	cfg := testConfig()
	cfg.LobbyTick = 20 * time.Millisecond
	_, url := startServer(t, cfg, newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	dial(t, url).join("pat")

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		_ = host.c.SetReadDeadline(time.Now().Add(time.Second))
		_, data, err := host.c.ReadMessage()
		if err != nil {
			t.Fatal(err)
		}
		var m map[string]any
		_ = json.Unmarshal(data, &m)
		if m["type"] == "lobby" && intOf(m, "playerCount") == 1 && intOf(m, "connectedCount") == 1 {
			return
		}
	}
	t.Fatal("no lobby message with the player count")
}

// -------------------------------------------------------------- pure functions

func TestPoints(t *testing.T) {
	for _, tc := range []struct{ responseMs, limitMs, want int }{
		{0, 20000, 1000},
		{20000, 20000, 500},
		{10000, 20000, 750},
		{100, 2000, 975},
		{0, 0, 0},
		{99999, 20000, 0}, // clamped
	} {
		if got := points(tc.responseMs, tc.limitMs); got != tc.want {
			t.Errorf("points(%d, %d) = %d, want %d", tc.responseMs, tc.limitMs, got, tc.want)
		}
	}
}

func TestRankPlayersSharesRanksOnTies(t *testing.T) {
	mk := func(name string, score int) *Player {
		return &Player{username: name, lower: strings.ToLower(name), score: score}
	}
	players := []*Player{mk("dave", 100), mk("Bob", 300), mk("alice", 200), mk("carol", 200)}
	rankPlayers(players)

	var order []string
	var ranks []int
	for _, p := range players {
		order = append(order, p.username)
		ranks = append(ranks, p.rank)
	}
	if strings.Join(order, ",") != "Bob,alice,carol,dave" {
		t.Errorf("order = %v", order)
	}
	if got := ranks; got[0] != 1 || got[1] != 2 || got[2] != 2 || got[3] != 4 {
		t.Errorf("ranks = %v, want [1 2 2 4]", got)
	}
}

// ------------------------------------------------------------ rejoin, snapshot

// dropped closes a client's socket and waits until the server noticed.
func dropped(t *testing.T, h *Handler, c *client, wantConnected int) {
	t.Helper()
	_ = c.c.Close()
	waitFor(t, func() bool {
		g := h.lookup(testPin)
		g.mu.Lock()
		defer g.mu.Unlock()
		return g.connected == wantConnected
	}, "the disconnect to be noticed")
}

func (c *client) rejoin(token string) map[string]any {
	c.send(map[string]any{"type": "rejoin", "pin": testPin, "token": token})
	return c.expect("snapshot")
}

func TestRejoinDuringQuestion(t *testing.T) {
	h, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	a, b := dial(t, url), dial(t, url)
	tokenA := a.join("alice")["token"].(string)
	b.join("bob")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	a.expect("question")
	b.expect("question")

	a.answer(0, 1, 10)
	a.expect("answer_ack")
	dropped(t, h, a, 1) // the question stays open: bob has not answered

	again := dial(t, url)
	snap := again.rejoin(tokenA)
	if snap["phase"] != "QUESTION" || intOf(snap, "qIndex") != 0 || snap["username"] != "alice" ||
		snap["answeredCurrent"] != true || intOf(snap, "score") != 0 || snap["rank"] != nil || intOf(snap, "questionCount") != 2 {
		t.Fatalf("snapshot = %v", snap)
	}
	if left := intOf(snap, "timeLeftMs"); left <= 0 || left > 2000 {
		t.Errorf("timeLeftMs = %d, want between 1 and 2000", left)
	}
	again.answer(0, 2, 20)
	again.expectError("ALREADY_ANSWERED") // the answer survived the reconnect

	// The rejoined player counts as connected again, so the question closes
	// once bob answers.
	b.answer(0, 1, 30)
	b.expect("answer_ack")
	if r := again.expect("results"); intOf(r, "points") == 0 {
		t.Errorf("results = %v", r)
	}
}

func TestRejoinInLobbyAndResults(t *testing.T) {
	h, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	a := dial(t, url)
	token := a.join("alice")["token"].(string)

	dropped(t, h, a, 0)
	snap := dial(t, url).rejoin(token)
	if snap["phase"] != "LOBBY" || snap["qIndex"] != nil || snap["timeLeftMs"] != nil || snap["rank"] != nil || snap["answeredCurrent"] != false {
		t.Fatalf("lobby snapshot = %v", snap)
	}

	// Play question 0, then drop and rejoin while the results are showing.
	a2 := dial(t, url)
	a2.rejoin(token)
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	a2.expect("question")
	a2.answer(0, 1, 100)
	a2.expect("answer_ack")
	a2.expect("results")
	dropped(t, h, a2, 0)

	snap = dial(t, url).rejoin(token)
	if snap["phase"] != "RESULTS" || intOf(snap, "qIndex") != 0 || snap["timeLeftMs"] != nil ||
		intOf(snap, "score") != 975 || intOf(snap, "rank") != 1 {
		t.Fatalf("results snapshot = %v", snap)
	}
}

func TestRejoinSupersedesTheOldSocket(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	old := dial(t, url)
	token := old.join("alice")["token"].(string)

	dial(t, url).rejoin(token)
	old.expectClose(4009)
}

func TestRejoinRefusals(t *testing.T) {
	store := newFakeStore(twoQuestions()...)
	store.gate = make(chan struct{}) // keeps a finished game in memory
	t.Cleanup(func() { close(store.gate) })
	_, url := startServer(t, testConfig(), store)

	unknown := dial(t, url)
	unknown.send(map[string]any{"type": "rejoin", "pin": "111111", "token": "x"})
	unknown.expectError("GAME_NOT_FOUND")
	unknown.expectClose(4004)

	host := dial(t, url)
	host.claim()
	token := dial(t, url).join("alice")["token"].(string)

	bad := dial(t, url)
	bad.send(map[string]any{"type": "rejoin", "pin": testPin, "token": "not-a-token"})
	bad.expectError("INVALID_TOKEN")
	bad.expectClose(4001)

	host.send(map[string]any{"type": "end"})
	host.expect("final")
	late := dial(t, url)
	late.send(map[string]any{"type": "rejoin", "pin": testPin, "token": token})
	late.expectError("GAME_FINISHED")
	late.expectClose(1000)
}

// ------------------------------------------------------------------- timers

func TestHostTimeoutEndsTheGame(t *testing.T) {
	cfg := testConfig()
	cfg.HostTimeout = 150 * time.Millisecond
	store := newFakeStore(twoQuestions()...)
	_, url := startServer(t, cfg, store)
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")

	_ = host.c.Close()
	if f := p.expect("final"); f["reason"] != "HOST_TIMEOUT" {
		t.Fatalf("final = %v", f)
	}
	p.expectClose(1000)
	if in := store.waitFinish(t); in.Terminal != StatusEnded || in.Held != 1000 {
		t.Errorf("W5 input = %+v", in)
	}
}

func TestHostReconnectCancelsTheTimeout(t *testing.T) {
	cfg := testConfig()
	cfg.HostTimeout = 250 * time.Millisecond
	h, url := startServer(t, cfg, newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	_ = host.c.Close()
	time.Sleep(50 * time.Millisecond)
	dial(t, url).claim() // back before the timeout

	time.Sleep(500 * time.Millisecond) // well past the old deadline
	if h.ActiveGames() != 1 {
		t.Fatalf("ActiveGames = %d, want 1: the game must survive a host who came back", h.ActiveGames())
	}
}

func TestLobbyIdleTimeoutExpiresTheGame(t *testing.T) {
	cfg := testConfig()
	cfg.LobbyIdle = 150 * time.Millisecond
	store := newFakeStore(twoQuestions()...)
	_, url := startServer(t, cfg, store)
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")

	if f := host.expect("final"); f["reason"] != "LOBBY_TIMEOUT" {
		t.Fatalf("final = %v", f)
	}
	host.expectClose(1000)
	p.expect("final")
	p.expectClose(1000)

	in := store.waitFinish(t)
	if in.Terminal != StatusExpired || strings.Join(in.From, ",") != "LOBBY" || in.Held != 1000 || len(in.Results) != 0 {
		t.Errorf("W5 input = %+v, want EXPIRED from LOBBY with no results", in)
	}
}

func TestStartingStopsTheLobbyIdleTimer(t *testing.T) {
	cfg := testConfig()
	cfg.LobbyIdle = 150 * time.Millisecond
	h, url := startServer(t, cfg, newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	dial(t, url).join("pat")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")

	time.Sleep(400 * time.Millisecond)
	if h.ActiveGames() != 1 {
		t.Fatal("the lobby idle timer ended a game that had already started")
	}
}

// ----------------------------------------------------- remaining refusal cases

func TestClaimStoreFailureClosesWith1011(t *testing.T) {
	t.Run("game read fails", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		store.getErr = context.DeadlineExceeded
		_, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
		c.expectError("INTERNAL")
		c.expectClose(1011)
	})
	t.Run("quiz missing", func(t *testing.T) {
		store := newFakeStore(twoQuestions()...)
		store.quizErr = ErrNotFound
		h, url := startServer(t, testConfig(), store)
		c := dial(t, url)
		c.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
		c.expectError("INTERNAL")
		c.expectClose(1011)
		if h.lookup(testPin) != nil {
			t.Error("a game without a quiz stayed in memory")
		}
	})
}

func TestReclaimRefusals(t *testing.T) {
	store := newFakeStore(twoQuestions()...)
	store.gate = make(chan struct{})
	t.Cleanup(func() { close(store.gate) })
	_, url := startServer(t, testConfig(), store)
	host := dial(t, url)
	host.claim()

	wrong := dial(t, url)
	wrong.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": "nope"})
	wrong.expectError("INVALID_TOKEN")
	wrong.expectClose(4001)

	host.send(map[string]any{"type": "end"})
	host.expect("final")
	late := dial(t, url)
	late.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
	late.expectError("GAME_FINISHED")
	late.expectClose(1000)
}

func TestClaimMessageValidation(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	for name, msg := range map[string]map[string]any{
		"claim, bad pin":      {"type": "host_claim", "pin": "12ab", "hostToken": testToken},
		"claim, no token":     {"type": "host_claim", "pin": testPin},
		"join, bad pin":       {"type": "join", "pin": "x", "username": "a"},
		"rejoin, no token":    {"type": "rejoin", "pin": testPin},
		"answer as first msg": {"type": "answer", "qIndex": 0, "choice": 1, "responseMs": 1},
		"start as first msg":  {"type": "start"},
	} {
		c := dial(t, url)
		c.send(msg)
		c.expectError("INVALID_MESSAGE")
		c.expectClose(1008)
		_ = name
	}
}

func TestFirstMessageTypesAreRejectedLater(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")

	p.send(map[string]any{"type": "join", "pin": testPin, "username": "again"})
	p.expectError("INVALID_MESSAGE")
	p.send(map[string]any{"type": "host_claim", "pin": testPin, "hostToken": testToken})
	p.expectError("INVALID_MESSAGE")
	p.send(map[string]any{"type": "dance"})
	p.expectError("INVALID_MESSAGE")
	host.send(map[string]any{"type": "answer", "qIndex": 0, "choice": 1, "responseMs": 1})
	host.expectError("NOT_PLAYER")
}

func TestAnswerAfterTheDeadline(t *testing.T) {
	h, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	p.expect("question")

	// Pretend the question opened long ago, before its timer closes it.
	g := h.lookup(testPin)
	g.mu.Lock()
	g.qStartedAt = time.Now().Add(-time.Minute)
	g.mu.Unlock()

	p.answer(0, 1, 10)
	p.expectError("DEADLINE_PASSED")
}

// expectSilence fails if the client receives anything but lobby or progress
// updates within d.
func (c *client) expectSilence(d time.Duration) {
	c.t.Helper()
	deadline := time.Now().Add(d)
	for {
		_ = c.c.SetReadDeadline(deadline)
		_, data, err := c.c.ReadMessage()
		if err != nil {
			return // the read timed out: nothing arrived
		}
		var m map[string]any
		_ = json.Unmarshal(data, &m)
		if m["type"] != "lobby" && m["type"] != "progress" {
			c.t.Fatalf("unexpected message: %v", m)
		}
	}
}

// The timer and the early finish can both try to close a question. It must
// close once, and each player must get exactly one `results`.
func TestQuestionClosesOnlyOnce(t *testing.T) {
	store := newFakeStore(Question{Text: "Q0", Options: []string{"a", "b", "c", "d"}, CorrectIndex: 1, TimeLimitMs: 150},
		Question{Text: "Q1", Options: []string{"a", "b", "c", "d"}, CorrectIndex: 1, TimeLimitMs: 150})
	h, url := startServer(t, testConfig(), store)
	host := dial(t, url)
	host.claim()
	a, b := dial(t, url), dial(t, url)
	a.join("a")
	b.join("b")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	a.expect("question")
	b.expect("question")

	a.answer(0, 1, 10)
	b.answer(0, 1, 10)
	a.expect("answer_ack")
	b.expect("answer_ack")
	a.expect("results")
	b.expect("results")
	if hr := host.expect("host_results"); hr["closedBy"] != "ALL_ANSWERED" {
		t.Fatalf("host_results = %v", hr)
	}

	// Force a second close for the same question, as a late timer would, and
	// let the real timer's deadline pass as well.
	g := h.lookup(testPin)
	g.mu.Lock()
	h.closeQuestion(g, 0, "TIMER")
	g.mu.Unlock()
	time.Sleep(300 * time.Millisecond)

	for name, c := range map[string]*client{"a": a, "b": b, "host": host} {
		c.t.Run(name, func(t *testing.T) { c.expectSilence(150 * time.Millisecond) })
	}
}

// A host who reconnects while the results are showing gets the stored
// host_results again.
func TestHostReconnectDuringResults(t *testing.T) {
	_, url := startServer(t, testConfig(), newFakeStore(twoQuestions()...))
	host := dial(t, url)
	host.claim()
	p := dial(t, url)
	p.join("pat")
	host.send(map[string]any{"type": "start"})
	host.expect("host_question")
	p.expect("question")
	p.answer(0, 1, 100)
	p.expect("answer_ack")
	p.expect("results")
	first := host.expect("host_results")

	again := dial(t, url)
	claimed := again.claim()
	if claimed["phase"] != "RESULTS" || intOf(claimed, "qIndex") != 0 {
		t.Fatalf("claimed = %v", claimed)
	}
	replay := again.expect("host_results")
	if intOf(replay, "answered") != intOf(first, "answered") || replay["closedBy"] != first["closedBy"] ||
		intOf(replay, "qIndex") != 0 || replay["isLastQuestion"] != false {
		t.Errorf("replayed host_results = %v, want the one sent at the close: %v", replay, first)
	}
	host.expectClose(4009)
}
