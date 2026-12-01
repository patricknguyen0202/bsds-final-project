package ws

import (
	"context"
	"encoding/json"
	"net/http"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

// Handler is the gameplay code. The connection layer calls it for every
// client message and once when a connection that sent a valid first message
// goes away.
//
// Calls for one connection come in order from that connection's reader
// goroutine. Calls for different connections run at the same time, so the
// Handler must lock its own game state.
type Handler interface {
	// OnMessage gets every message after the connection layer checked that it
	// is JSON with a `type`, that the rate limit allows it, and (for the first
	// message) that it is host_claim, join or rejoin. raw is the whole message.
	OnMessage(c *Conn, env Envelope, raw []byte)
	// OnClose runs once after the socket is gone (closed by either side, missed
	// pongs, or the server shutting down). Mark the player disconnected here.
	OnClose(c *Conn)
}

// Config holds the connection-layer limits and timings.
type Config struct {
	MaxConns            int           // hard socket limit; more upgrades get 503
	FirstMessageTimeout time.Duration // api.yaml: 10 s, then close 4008
	PingInterval        time.Duration // api.yaml: ping every 20 s
	PongWait            time.Duration // read deadline after a pong; > 2 × PingInterval means "2 missed pongs"
	WriteTimeout        time.Duration // one frame must be written within this
	CloseGrace          time.Duration // wait this long for the client's close frame
	SendQueue           int           // per-connection queued frames before the client counts as too slow
	MaxMessageBytes     int64
	RateLimitPerSec     int // api.yaml: 20
	RateLimitStrikes    int // seconds in a row over the limit before close 4029
	ReadBufferSize      int
	WriteBufferSize     int
}

// DefaultConfig matches api.yaml.
func DefaultConfig() Config {
	return Config{
		MaxConns:            33000,
		FirstMessageTimeout: 10 * time.Second,
		PingInterval:        20 * time.Second,
		PongWait:            45 * time.Second,
		WriteTimeout:        10 * time.Second,
		CloseGrace:          time.Second,
		SendQueue:           64,
		MaxMessageBytes:     4096,
		RateLimitPerSec:     20,
		RateLimitStrikes:    3,
		ReadBufferSize:      1024,
		WriteBufferSize:     1024,
	}
}

// Stats are counters for /healthz, logs and the capacity test.
type Stats struct {
	Connections          int64 `json:"connections"`
	Accepted             int64 `json:"accepted"`
	RejectedFull         int64 `json:"rejectedFull"`
	FirstMessageTimeouts int64 `json:"firstMessageTimeouts"`
	PongTimeouts         int64 `json:"pongTimeouts"`
	SlowConsumerCloses   int64 `json:"slowConsumerCloses"`
	RateLimitCloses      int64 `json:"rateLimitCloses"`
}

type counters struct {
	accepted, rejectedFull, firstMessageTimeouts, pongTimeouts,
	slowConsumerCloses, rateLimitCloses atomic.Int64
}

// Server accepts WebSocket upgrades on /ws and tracks every open Conn.
type Server struct {
	cfg      Config
	handler  Handler
	upgrader websocket.Upgrader

	count    atomic.Int64 // open sockets, including ones still upgrading
	nextID   atomic.Uint64
	draining atomic.Bool
	stats    counters

	mu    sync.Mutex
	conns map[*Conn]struct{}
}

// NewServer returns a Server that passes client messages to h.
func NewServer(cfg Config, h Handler) *Server {
	return &Server{
		cfg:     cfg,
		handler: h,
		conns:   make(map[*Conn]struct{}),
		upgrader: websocket.Upgrader{
			ReadBufferSize:  cfg.ReadBufferSize,
			WriteBufferSize: cfg.WriteBufferSize,
			// Share write buffers between idle connections instead of holding one
			// per socket. Matters at 30,000 mostly idle sockets.
			WriteBufferPool: &sync.Pool{},
			// Clients are CLI programs, not browsers, so there is no Origin to check.
			CheckOrigin: func(*http.Request) bool { return true },
		},
	}
}

// ServeHTTP handles GET /ws.
func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !websocket.IsWebSocketUpgrade(r) {
		writeHTTPError(w, http.StatusUpgradeRequired, httpError{
			Error: "UPGRADE_REQUIRED", Message: "use a WebSocket client to connect to /ws"})
		return
	}
	if s.draining.Load() {
		w.Header().Set("Retry-After", "5")
		writeHTTPError(w, http.StatusServiceUnavailable, httpError{
			Error: "SERVER_UNAVAILABLE", Message: "server is shutting down", RetryAfterSec: 5})
		return
	}
	// Reserve a slot before upgrading so the limit holds under a join storm.
	if s.count.Add(1) > int64(s.cfg.MaxConns) {
		s.count.Add(-1)
		s.stats.rejectedFull.Add(1)
		w.Header().Set("Retry-After", "1")
		writeHTTPError(w, http.StatusServiceUnavailable, httpError{
			Error: "SERVER_UNAVAILABLE", Message: "server is at its connection limit", RetryAfterSec: 1})
		return
	}

	wsConn, err := s.upgrader.Upgrade(w, r, nil) // writes 400 itself on a bad handshake
	if err != nil {
		s.count.Add(-1)
		return
	}
	s.stats.accepted.Add(1)

	c := &Conn{
		ID:         s.nextID.Add(1),
		RemoteAddr: r.RemoteAddr,
		srv:        s,
		ws:         wsConn,
		send:       make(chan outMsg, s.cfg.SendQueue),
		closing:    make(chan struct{}),
		readDone:   make(chan struct{}),
	}
	s.mu.Lock()
	s.conns[c] = struct{}{}
	s.mu.Unlock()

	go c.writeLoop()
	go c.readLoop()
}

func (s *Server) remove(c *Conn) {
	s.mu.Lock()
	delete(s.conns, c)
	s.mu.Unlock()
	s.count.Add(-1)
}

// Connections is the number of open sockets (for heartbeats and /healthz).
func (s *Server) Connections() int { return int(s.count.Load()) }

// Stats returns a copy of the counters.
func (s *Server) Stats() Stats {
	return Stats{
		Connections:          s.count.Load(),
		Accepted:             s.stats.accepted.Load(),
		RejectedFull:         s.stats.rejectedFull.Load(),
		FirstMessageTimeouts: s.stats.firstMessageTimeouts.Load(),
		PongTimeouts:         s.stats.pongTimeouts.Load(),
		SlowConsumerCloses:   s.stats.slowConsumerCloses.Load(),
		RateLimitCloses:      s.stats.rateLimitCloses.Load(),
	}
}

// Shutdown stops new upgrades, closes every socket with 1001 (clients then call
// GET /games/{pin}), and waits until they are gone or ctx ends.
func (s *Server) Shutdown(ctx context.Context) error {
	s.draining.Store(true)
	s.mu.Lock()
	open := make([]*Conn, 0, len(s.conns))
	for c := range s.conns {
		open = append(open, c)
	}
	s.mu.Unlock()
	for _, c := range open {
		c.CloseWith(CloseGoingAway, "server shutting down")
	}

	tick := time.NewTicker(20 * time.Millisecond)
	defer tick.Stop()
	for s.count.Load() > 0 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-tick.C:
		}
	}
	return nil
}

func writeHTTPError(w http.ResponseWriter, status int, body httpError) {
	data, _ := json.Marshal(body)
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.WriteHeader(status)
	_, _ = w.Write(data)
}
