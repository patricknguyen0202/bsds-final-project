package ws

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// testHandler replies "ok" to every message and remembers connections that
// sent a valid first message, so a test can broadcast to them.
type testHandler struct {
	mu     sync.Mutex
	conns  []*Conn
	closed atomic.Int64
}

func (h *testHandler) OnMessage(c *Conn, env Envelope, _ []byte) {
	if firstMessageTypes[env.Type] && c.Session() == nil {
		c.SetSession(true)
		h.mu.Lock()
		h.conns = append(h.conns, c)
		h.mu.Unlock()
	}
	_ = c.Send(map[string]string{"type": "ok", "reqId": env.ReqID})
}

func (h *testHandler) OnClose(*Conn) { h.closed.Add(1) }

func (h *testHandler) snapshot() []*Conn {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]*Conn(nil), h.conns...)
}

func fastConfig() Config {
	cfg := DefaultConfig()
	cfg.FirstMessageTimeout = 300 * time.Millisecond
	cfg.PingInterval = 100 * time.Millisecond
	cfg.PongWait = 250 * time.Millisecond
	cfg.CloseGrace = 200 * time.Millisecond
	return cfg
}

func start(t *testing.T, cfg Config) (*Server, *testHandler, string) {
	t.Helper()
	h := &testHandler{}
	s := NewServer(cfg, h)
	ts := httptest.NewServer(s)
	t.Cleanup(ts.Close)
	return s, h, "ws" + strings.TrimPrefix(ts.URL, "http")
}

func dial(t *testing.T, url string) *websocket.Conn {
	t.Helper()
	c, _, err := websocket.DefaultDialer.Dial(url, nil)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	t.Cleanup(func() { c.Close() })
	return c
}

func sendJSON(t *testing.T, c *websocket.Conn, v any) {
	t.Helper()
	if err := c.WriteJSON(v); err != nil {
		t.Fatalf("write: %v", err)
	}
}

func readMsg(t *testing.T, c *websocket.Conn) map[string]any {
	t.Helper()
	_ = c.SetReadDeadline(time.Now().Add(2 * time.Second))
	var m map[string]any
	if err := c.ReadJSON(&m); err != nil {
		t.Fatalf("read: %v", err)
	}
	return m
}

// closeCode reads until the connection closes and returns the close code.
func closeCode(t *testing.T, c *websocket.Conn) int {
	t.Helper()
	_ = c.SetReadDeadline(time.Now().Add(3 * time.Second))
	for {
		_, _, err := c.ReadMessage()
		if err == nil {
			continue
		}
		if ce, ok := err.(*websocket.CloseError); ok {
			return ce.Code
		}
		t.Fatalf("expected a close frame, got %v", err)
	}
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestFirstMessageAccepted(t *testing.T) {
	_, _, url := start(t, fastConfig())
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "join", "reqId": "r1"})
	if m := readMsg(t, c); m["type"] != "ok" || m["reqId"] != "r1" {
		t.Fatalf("unexpected reply %v", m)
	}
}

func TestNoFirstMessageCloses4008(t *testing.T) {
	s, _, url := start(t, fastConfig())
	c := dial(t, url)
	if code := closeCode(t, c); code != CloseNoFirstMessage {
		t.Fatalf("close code %d, want %d", code, CloseNoFirstMessage)
	}
	waitFor(t, "socket removed", func() bool { return s.Connections() == 0 })
}

func TestWrongFirstMessageCloses1008(t *testing.T) {
	_, h, url := start(t, fastConfig())
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "answer"})
	if m := readMsg(t, c); m["code"] != "INVALID_MESSAGE" {
		t.Fatalf("expected INVALID_MESSAGE, got %v", m)
	}
	if code := closeCode(t, c); code != ClosePolicyViolation {
		t.Fatalf("close code %d, want %d", code, ClosePolicyViolation)
	}
	if n := len(h.snapshot()); n != 0 {
		t.Fatalf("handler should not see the connection, saw %d", n)
	}
}

func TestBadJSONAfterFirstMessageKeepsSocket(t *testing.T) {
	_, _, url := start(t, fastConfig())
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "join"})
	readMsg(t, c)
	_ = c.WriteMessage(websocket.TextMessage, []byte("not json"))
	if m := readMsg(t, c); m["code"] != "INVALID_MESSAGE" {
		t.Fatalf("expected INVALID_MESSAGE, got %v", m)
	}
	sendJSON(t, c, map[string]string{"type": "answer", "reqId": "r2"})
	if m := readMsg(t, c); m["reqId"] != "r2" {
		t.Fatalf("socket should still work, got %v", m)
	}
}

func TestPlainHTTPGets426(t *testing.T) {
	h := &testHandler{}
	ts := httptest.NewServer(NewServer(DefaultConfig(), h))
	defer ts.Close()
	resp, err := http.Get(ts.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body httpError
	_ = json.NewDecoder(resp.Body).Decode(&body)
	if resp.StatusCode != http.StatusUpgradeRequired || body.Error != "UPGRADE_REQUIRED" {
		t.Fatalf("got %d %+v", resp.StatusCode, body)
	}
}

func TestConnectionLimitGets503(t *testing.T) {
	cfg := fastConfig()
	cfg.MaxConns = 2
	cfg.FirstMessageTimeout = 5 * time.Second
	_, _, url := start(t, cfg)
	dial(t, url)
	dial(t, url)
	_, resp, err := websocket.DefaultDialer.Dial(url, nil)
	if err == nil {
		t.Fatal("third connection should be refused")
	}
	if resp == nil || resp.StatusCode != http.StatusServiceUnavailable || resp.Header.Get("Retry-After") == "" {
		t.Fatalf("expected 503 with Retry-After, got %v", resp)
	}
}

func TestPongKeepsConnectionAlive(t *testing.T) {
	cfg := fastConfig()
	s, _, url := start(t, cfg)
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "join"})
	readMsg(t, c)
	// Keep reading so the client library answers pings, for several PongWaits.
	go func() {
		for {
			if _, _, err := c.ReadMessage(); err != nil {
				return
			}
		}
	}()
	time.Sleep(4 * cfg.PongWait)
	if s.Connections() != 1 || s.Stats().PongTimeouts != 0 {
		t.Fatalf("healthy client was dropped: %+v", s.Stats())
	}
}

func TestMissedPongsDisconnect(t *testing.T) {
	s, h, url := start(t, fastConfig())
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "join"})
	readMsg(t, c)
	// The client stops reading, so it never answers pings.
	waitFor(t, "pong timeout", func() bool { return s.Stats().PongTimeouts == 1 })
	waitFor(t, "OnClose", func() bool { return h.closed.Load() == 1 })
	if s.Connections() != 0 {
		t.Fatalf("socket still counted")
	}
}

func TestRateLimit(t *testing.T) {
	cfg := fastConfig()
	cfg.FirstMessageTimeout = 5 * time.Second
	cfg.PongWait = 5 * time.Second
	s, _, url := start(t, cfg)
	c := dial(t, url)

	// One burst of 30: 20 get "ok", then exactly one RATE_LIMITED.
	for i := 0; i < 30; i++ {
		sendJSON(t, c, map[string]string{"type": "join"})
	}
	ok, limited := 0, 0
	for ok+limited < 21 {
		m := readMsg(t, c)
		switch {
		case m["type"] == "ok":
			ok++
		case m["code"] == "RATE_LIMITED":
			limited++
		}
	}
	if ok != cfg.RateLimitPerSec || limited != 1 {
		t.Fatalf("ok=%d limited=%d", ok, limited)
	}

	// Keep flooding for more seconds: the socket closes with 4029.
	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < 400; i++ {
			if c.WriteJSON(map[string]string{"type": "join"}) != nil {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
	}()
	if code := closeCode(t, c); code != CloseRateLimited {
		t.Fatalf("close code %d, want %d", code, CloseRateLimited)
	}
	<-done
	if s.Stats().RateLimitCloses != 1 {
		t.Fatalf("stats %+v", s.Stats())
	}
}

func TestBroadcastReachesEveryone(t *testing.T) {
	cfg := fastConfig()
	cfg.FirstMessageTimeout = 5 * time.Second
	cfg.PongWait = 5 * time.Second
	_, h, url := start(t, cfg)

	const n = 300
	clients := make([]*websocket.Conn, n)
	for i := range clients {
		clients[i] = dial(t, url)
		sendJSON(t, clients[i], map[string]string{"type": "join"})
		readMsg(t, clients[i])
	}
	waitFor(t, "all attached", func() bool { return len(h.snapshot()) == n })

	pm, err := Prepare(map[string]any{"type": "question", "qIndex": 0})
	if err != nil {
		t.Fatal(err)
	}
	queued, dropped := Broadcast(h.snapshot(), pm)
	if queued != n || dropped != 0 {
		t.Fatalf("queued=%d dropped=%d", queued, dropped)
	}
	for i, c := range clients {
		if m := readMsg(t, c); m["type"] != "question" {
			t.Fatalf("client %d got %v", i, m)
		}
	}
}

func TestSlowClientDoesNotBlockOthers(t *testing.T) {
	cfg := fastConfig()
	cfg.SendQueue = 4
	cfg.FirstMessageTimeout = 5 * time.Second
	cfg.PongWait = 5 * time.Second
	s, h, url := start(t, cfg)

	slow := dial(t, url)
	sendJSON(t, slow, map[string]string{"type": "join"})
	readMsg(t, slow)
	fast := dial(t, url)
	sendJSON(t, fast, map[string]string{"type": "join"})
	readMsg(t, fast)
	waitFor(t, "both attached", func() bool { return len(h.snapshot()) == 2 })

	// The fast client drains in the background; the slow one never reads.
	var got atomic.Int64
	go func() {
		for {
			if _, _, err := fast.ReadMessage(); err != nil {
				return
			}
			got.Add(1)
		}
	}()

	// Large frames so the slow client's TCP buffers fill and its writer blocks.
	// Each round waits until the fast client has read the frame, so the fast
	// client never has more than one queued and cannot be dropped too, however
	// slow the machine (-race) is. The slow client's queue still fills.
	big, _ := Prepare(map[string]string{"type": "question", "pad": strings.Repeat("x", 256<<10)})
	const rounds = 80
	var slowest time.Duration
	for i := 1; i <= rounds; i++ {
		t0 := time.Now()
		Broadcast(h.snapshot(), big)
		slowest = max(slowest, time.Since(t0))
		waitFor(t, fmt.Sprintf("fast client to read frame %d", i), func() bool { return got.Load() >= int64(i) })
	}
	if slowest > 50*time.Millisecond {
		t.Fatalf("a broadcast call blocked for %s", slowest)
	}
	waitFor(t, "slow client dropped", func() bool { return s.Stats().SlowConsumerCloses >= 1 })
	if n := s.Stats().SlowConsumerCloses; n != 1 {
		t.Fatalf("%d slow-consumer closes, want only the slow client", n)
	}
}

func TestCloseWithSendsQueuedMessagesFirst(t *testing.T) {
	_, h, url := start(t, fastConfig())
	c := dial(t, url)
	sendJSON(t, c, map[string]string{"type": "join"})
	readMsg(t, c)
	waitFor(t, "attached", func() bool { return len(h.snapshot()) == 1 })

	conn := h.snapshot()[0]
	_ = conn.Send(map[string]string{"type": "final"})
	conn.CloseWith(CloseNormal, "game over")
	if m := readMsg(t, c); m["type"] != "final" {
		t.Fatalf("expected final before close, got %v", m)
	}
	if code := closeCode(t, c); code != CloseNormal {
		t.Fatalf("close code %d", code)
	}
	if conn.Send(map[string]string{"type": "late"}) != ErrClosed {
		t.Fatal("send after close should fail")
	}
}

func TestShutdownSends1001(t *testing.T) {
	cfg := fastConfig()
	cfg.FirstMessageTimeout = 5 * time.Second
	cfg.PongWait = 5 * time.Second
	s, _, url := start(t, cfg)
	a, b := dial(t, url), dial(t, url)
	sendJSON(t, a, map[string]string{"type": "join"})
	readMsg(t, a)

	codes := make(chan int, 2)
	for _, c := range []*websocket.Conn{a, b} {
		go func(c *websocket.Conn) {
			for {
				if _, _, err := c.ReadMessage(); err != nil {
					if ce, ok := err.(*websocket.CloseError); ok {
						codes <- ce.Code
					} else {
						codes <- -1
					}
					return
				}
			}
		}(c)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := s.Shutdown(ctx); err != nil {
		t.Fatalf("shutdown: %v", err)
	}
	for i := 0; i < 2; i++ {
		if code := <-codes; code != CloseGoingAway {
			t.Fatalf("close code %d, want 1001", code)
		}
	}
	if _, resp, err := websocket.DefaultDialer.Dial(url, nil); err == nil || resp.StatusCode != 503 {
		t.Fatalf("new upgrades should get 503 while draining")
	}
}
