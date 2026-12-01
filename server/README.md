# Game server (Go)

The data-plane server from the architecture doc: it holds the WebSocket connections for its games,
serves `/healthz`, and registers and heartbeats in DynamoDB. Protocol: `api.yaml` (`x-websocket`).

```
cmd/gameserver/      main: startup, registration, heartbeat loop, graceful shutdown
internal/ws/         connection layer (this PR): /ws, connection health, broadcast
internal/lifecycle/  EC2 metadata, Registry interface (W2/W8), heartbeat loop, /healthz
internal/stub/       throwaway Handler for testing the layer until gameplay exists
```

## Run locally

```bash
cd server
LOCAL=1 go run ./cmd/gameserver        # ws://localhost:8080/ws, http://localhost:8080/healthz
go test -race ./...
```

`LOCAL=1` skips the EC2 metadata service. Other settings: `PORT`, `CAPACITY` (default 32000),
`MAX_CONNS` (default `CAPACITY + 1000`), `VERSION`, `PUBLIC_HOST`.

## Connection layer (`internal/ws`)

Each socket has two goroutines. The **reader** reads frames, applies the checks below and calls the
gameplay `Handler`. The **writer** is the only goroutine that writes data frames: it drains a small
per-socket send queue and sends a ping every 20 s. `Send`, `Broadcast` and `CloseWith` only put
something on that queue, so they never block the caller.

| Rule (api.yaml) | Where |
|---|---|
| First message must be `host_claim`, `join` or `rejoin`, else `INVALID_MESSAGE` + close 1008 | `readLoop` |
| No first message in 10 s: close 4008 (pongs do not count before it) | `readLoop`, pong handler |
| Ping every 20 s; no pong or message for 45 s (two missed pongs) means disconnected; `OnClose` runs, the player can `rejoin` | `writeLoop`, pong handler |
| More than 20 messages/s: one `RATE_LIMITED` error per second, extra messages dropped; 3 seconds in a row: close 4029 | `allow` |
| Plain HTTP to `/ws`: 426. Over `MAX_CONNS`: 503 + `Retry-After`. While shutting down: 503 | `ServeHTTP` |
| SIGTERM: `/healthz` says `draining`, every socket gets close 1001 | `Shutdown`, main |
| Messages queued before `CloseWith` (for example `final`) are sent before the close frame | send queue |

**Broadcast.** `Prepare` encodes a message and builds the WebSocket frame once; `Broadcast` puts that
same frame on every socket's queue. The fan-out loop only queues, so for 30,000 players it costs
microseconds to milliseconds, and the writes happen in parallel on each socket's writer.

**Slow clients.** If a socket's queue (64 frames) is full, the client is not reading. It is dropped
(TCP closed) instead of making the broadcast wait. The player keeps their state and can rejoin. This
is the one behavior not in `api.yaml` yet (`CloseTryAgainLater` = 1013 is used when the close frame
can still be queued).

## Plugging in gameplay and storage

Two lines in `cmd/gameserver/main.go`:

- `handler := stub.New()` → the gameplay Handler. It implements `ws.Handler`:
  `OnMessage(c, env, raw)` for every client message and `OnClose(c)` when a socket goes away.
  Calls for one socket are in order; calls for different sockets run at the same time, so lock per
  game. Use `c.SetSession` / `c.Session` to attach the player or host to the socket,
  `c.Send(v)` for personal messages (`joined`, `results`), `ws.Prepare` + `ws.Broadcast` for
  `question`, and `c.CloseWith(code, reason)` for 1000 / 4001 / 4009. Implementing
  `lifecycle.GameStats` (`ActiveGames`, `Reserved`) feeds heartbeats and `/healthz`.
- `registry := lifecycle.LogRegistry{}` → the DynamoDB registry. It implements
  `lifecycle.Registry`: `Register` is W2, `Heartbeat` is W8 (return `lifecycle.ErrNotRegistered` when
  the `attribute_exists` condition fails; the server then shuts down).

Startup order: read instance ID / public IP / AZ (IMDSv2) → listen (`/healthz` = `starting`) →
`Register` with retry → `/healthz` = `ok` → heartbeat every 10 s.
