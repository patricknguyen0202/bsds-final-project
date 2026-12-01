package lifecycle

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"sync/atomic"
	"time"
)

// GameStats is implemented by the gameplay Handler so heartbeats and /healthz
// can report games and reserved slots. Optional: zero is reported without it.
type GameStats interface {
	ActiveGames() int
	Reserved() int
}

// Status values for /healthz (components/schemas/Health).
const (
	StatusStarting = "starting"
	StatusOK       = "ok"
	StatusDraining = "draining"
)

// Health serves GET /healthz.
type Health struct {
	info        ServerInfo
	started     time.Time
	status      atomic.Value // string
	connections func() int
	games       GameStats
}

// NewHealth starts in "starting"; call SetStatus(StatusOK) once registered.
func NewHealth(info ServerInfo, connections func() int, games GameStats) *Health {
	h := &Health{info: info, started: time.Now(), connections: connections, games: games}
	h.status.Store(StatusStarting)
	return h
}

func (h *Health) SetStatus(s string) { h.status.Store(s) }
func (h *Health) Status() string     { return h.status.Load().(string) }

func (h *Health) ServeHTTP(w http.ResponseWriter, _ *http.Request) {
	status := h.Status()
	body := map[string]any{
		"status":      status,
		"serverId":    h.info.ServerID,
		"version":     h.info.Version,
		"capacity":    h.info.Capacity,
		"reserved":    0,
		"connections": h.connections(),
		"activeGames": 0,
		"uptimeSec":   int(time.Since(h.started).Seconds()),
	}
	if h.games != nil {
		body["reserved"] = h.games.Reserved()
		body["activeGames"] = h.games.ActiveGames()
	}
	code := http.StatusOK
	if status != StatusOK {
		code = http.StatusServiceUnavailable // api.yaml: 503 while starting or draining
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body)
}

// RegisterWithRetry calls Register until it succeeds or ctx ends. DynamoDB can
// fail for a moment right after boot, so this backs off from 1 s to 10 s.
func RegisterWithRetry(ctx context.Context, reg Registry, info ServerInfo) error {
	wait := time.Second
	for {
		err := reg.Register(ctx, info)
		if err == nil {
			return nil
		}
		log.Printf("register failed, retrying in %s: %v", wait, err)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
		wait = min(wait*2, 10*time.Second)
	}
}

// RunHeartbeat calls Heartbeat every interval until ctx ends. A failed beat is
// logged and the next one tries again; the Fleet Manager only acts after 30 s
// without one. It returns ErrNotRegistered if the server row was removed, so
// the caller can shut down.
func RunHeartbeat(ctx context.Context, reg Registry, serverID string, every time.Duration,
	connections func() int, games GameStats) error {
	tick := time.NewTicker(every)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-tick.C:
		}
		gameCount := 0
		if games != nil {
			gameCount = games.ActiveGames()
		}
		beatCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
		err := reg.Heartbeat(beatCtx, serverID, connections(), gameCount)
		cancel()
		if errors.Is(err, ErrNotRegistered) {
			return err
		}
		if err != nil {
			log.Printf("heartbeat failed: %v", err)
		}
	}
}
