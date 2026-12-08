// Command gameserver is the data-plane game server: WebSocket on :8080/ws,
// health on :8080/healthz, registration and heartbeats in DynamoDB.
//
// Environment:
//
//	PORT          listen port (default 8080)
//	CAPACITY      player slots advertised in the Servers row (default 32000)
//	MAX_CONNS     hard socket limit, upgrades beyond it get 503 (default CAPACITY + 1000)
//	VERSION       Docker image tag reported in /healthz (default dev)
//	LOCAL=1       skip EC2 metadata; use serverId local-<hostname> and ws://localhost:PORT
//	PUBLIC_HOST   override the host in the advertised address
//	SERVERS_TABLE, GAMES_TABLE, QUIZZES_TABLE, RESULTS_TABLE   DynamoDB table names
//	              (default Servers, Games, Quizzes, Results)
//	AWS_ENDPOINT_URL   DynamoDB Local, e.g. http://localhost:8000
//	STRICT_TIMING, ANSWER_GRACE_MS, RESPONSE_SLACK_MS, LOBBY_TICK_MS,
//	PROGRESS_INTERVAL_MS, RESULTS_TOP_N, TERMINAL_TTL_SEC   gameplay settings (internal/game/config.go)
//
// With LOCAL=1 and no AWS_ENDPOINT_URL there is no DynamoDB: registration and
// heartbeats are only logged, and the stub handler answers connection tests.
package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/patricknguyen0202/bsds-final-project/server/internal/game"
	"github.com/patricknguyen0202/bsds-final-project/server/internal/lifecycle"
	"github.com/patricknguyen0202/bsds-final-project/server/internal/store"
	"github.com/patricknguyen0202/bsds-final-project/server/internal/stub"
	"github.com/patricknguyen0202/bsds-final-project/server/internal/ws"
)

func main() {
	port := envInt("PORT", 8080)
	capacity := envInt("CAPACITY", 32000)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	info := lifecycle.ServerInfo{Capacity: capacity, Version: envStr("VERSION", "dev")}
	host := os.Getenv("PUBLIC_HOST")
	if os.Getenv("LOCAL") == "1" {
		name, _ := os.Hostname()
		info.ServerID, info.AZ = "local-"+name, "local"
		if host == "" {
			host = "localhost"
		}
	} else {
		in, err := lifecycle.FetchInstance(ctx)
		if err != nil {
			log.Fatalf("read EC2 metadata (set LOCAL=1 to run outside EC2): %v", err)
		}
		info.ServerID, info.AZ = in.ID, in.AZ
		if host == "" {
			host = in.PublicIP
		}
	}
	info.Address = "ws://" + host + ":" + strconv.Itoa(port)

	handler, registry, err := newBackend(ctx, info.ServerID)
	if err != nil {
		log.Fatalf("backend: %v", err)
	}

	cfg := ws.DefaultConfig()
	cfg.MaxConns = envInt("MAX_CONNS", capacity+1000)
	wsServer := ws.NewServer(cfg, handler)
	health := lifecycle.NewHealth(info, wsServer.Connections, handler)

	mux := http.NewServeMux()
	mux.Handle("/ws", wsServer)
	mux.Handle("/healthz", health)
	httpServer := &http.Server{
		Addr:              ":" + strconv.Itoa(port),
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		if err := httpServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Fatalf("listen: %v", err)
		}
	}()
	log.Printf("game server %s listening on :%d, advertising %s, capacity %d, max sockets %d",
		info.ServerID, port, info.Address, capacity, cfg.MaxConns)

	if err := lifecycle.RegisterWithRetry(ctx, registry, info); err != nil {
		log.Printf("never registered: %v", err)
	} else {
		health.SetStatus(lifecycle.StatusOK)
		log.Printf("registered as ACTIVE")
	}

	beatCtx, stopBeats := context.WithCancel(ctx)
	beatErr := make(chan error, 1)
	go func() {
		beatErr <- lifecycle.RunHeartbeat(beatCtx, registry, info.ServerID, 10*time.Second,
			wsServer.Connections, handler)
	}()

	select {
	case <-ctx.Done():
		log.Printf("signal received, shutting down")
	case err := <-beatErr:
		log.Printf("heartbeat stopped (%v), shutting down", err)
	}
	stopBeats()

	// Graceful shutdown: /healthz says draining, new upgrades get 503, every
	// socket gets close code 1001 so clients look the game up again.
	health.SetStatus(lifecycle.StatusDraining)
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := wsServer.Shutdown(shutdownCtx); err != nil {
		log.Printf("sockets still open after timeout: %d", wsServer.Connections())
	}
	_ = httpServer.Shutdown(shutdownCtx)
	log.Printf("stopped")
}

// gameplay is what the connection layer and /healthz need from the game code.
type gameplay interface {
	ws.Handler
	lifecycle.GameStats
}

// newBackend returns the gameplay handler and the registry (W2/W8), both on
// DynamoDB. For a purely local run (LOCAL=1, no AWS_ENDPOINT_URL) there is no
// DynamoDB, so it returns the stub handler and a logging registry.
func newBackend(ctx context.Context, serverID string) (gameplay, lifecycle.Registry, error) {
	if os.Getenv("LOCAL") == "1" && os.Getenv("AWS_ENDPOINT_URL") == "" {
		return stub.New(), lifecycle.LogRegistry{Quiet: true}, nil
	}
	tables := store.TablesFromEnv()
	registry, err := store.NewRegistry(ctx, tables)
	if err != nil {
		return nil, nil, err
	}
	games, err := store.NewGames(ctx, tables)
	if err != nil {
		return nil, nil, err
	}
	return game.NewHandler(game.ConfigFromEnv(), games, serverID), registry, nil
}

func envStr(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}

func envInt(name string, def int) int {
	v := os.Getenv(name)
	if v == "" {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		log.Fatalf("%s must be an integer, got %q", name, v)
	}
	return n
}
