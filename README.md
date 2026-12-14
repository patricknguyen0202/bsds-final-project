# bsds-final-project

Kahoot has been the industry leading live, online quiz platform but even kahoot has its own limitation for a single live game at 5,000 players for education settings. 
Settings like a livestreams event or conferences want 10,000 to 20,000 people in one game with every question must reach everyone at once and the fastest answers win
This increase in room size will allow the software to be used at a larger settings and even able to reach live-streaming platforms like twitch or being used at a convention by companies to increase engagement with the customer.

# Front end application

To run the game, go into the frontend folder and run the following commands to start a game (assuming the backend is running)

For a host:
```bash
python main.py --locality aws --no-debug --player-type host --base-url <AWS URL, remove arg if localhost>
```

For a player:
```bash
python main.py --locality aws --no-debug --player-type player --base-url <AWS URL, remove arg if localhost>
```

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

## Gameplay and storage

`cmd/gameserver/main.go` builds the backend in `newBackend`:

- **On DynamoDB** (the default, and with `LOCAL=1` plus `AWS_ENDPOINT_URL`): the gameplay handler in
  `internal/game` and the DynamoDB registry in `internal/store`.
- **Purely local** (`LOCAL=1`, no `AWS_ENDPOINT_URL`): the throwaway `internal/stub` handler and a
  logging registry, so the connection layer can be run without any database.

`internal/game` implements `ws.Handler` and `lifecycle.GameStats`. The rules and every message are in
`specs/gameplay-websocket.yaml`; the DynamoDB writes are in `docs/data-storage-spec.md`.

Implemented: `host_claim` (W3, and the host reconnecting), `join`, `rejoin` with `snapshot`, `start`
(W4), questions, `answer` with its checks, closing a question (timer, everyone answered, or a player
leaving), scoring and ranks, `next`, `end`, `final`, the end write (W5), the lobby updates, the
host-timeout (`HOST_TIMEOUT`) and lobby-idle (`LOBBY_TIMEOUT`) timers.

Close codes: 1011 when `host_claim` cannot read the game or the quiz; 1013 comes from the
connection layer when a client cannot keep up.

Not done: a load test with many players, and anything on AWS beyond registration (see
`specs/gameplay-websocket.yaml`, `x-acceptance-tests`).

Gameplay never waits on DynamoDB, except the first `host_claim`. W4 and W5 run in goroutines; W5
retries with backoff and removes the game from memory when it finishes.

Extra settings (defaults in `internal/game/config.go`): `QUIZZES_TABLE`, `RESULTS_TABLE`,
`STRICT_TIMING` (`false` lets bots send any `responseMs`), `ANSWER_GRACE_MS`, `RESPONSE_SLACK_MS`,
`LOBBY_TICK_MS`, `PROGRESS_INTERVAL_MS`, `RESULTS_TOP_N`, `TERMINAL_TTL_SEC`, `HOST_TIMEOUT_SEC`
(default 600), `LOBBY_IDLE_TIMEOUT_SEC` (default 1800).

## Local stack (one command)

`scripts/local_stack.sh` starts DynamoDB Local (Docker), creates the four tables, seeds the quiz
`cs6650-week1`, then starts the game server and the Directory runner, and waits until each answers:

```bash
server/scripts/local_stack.sh up            # add --fresh to wipe the tables first
python frontend/test/simulate.py --locality localhost --base-url http://localhost:3000 --players 8
server/scripts/local_stack.sh down          # also: status, restart
```

Needs Docker, the AWS CLI, Go and curl. Ports: `DDB_PORT` 8000, `GAME_PORT` 18080, `DIRECTORY_PORT` 3000
(where the system tests expect it; Jared's fake `local_server.py` uses 8080, so they do not clash), and `QUESTION_SEC`
(default 5) sets the time limit of each question. It refuses to start if a port is taken by something
else. Logs are in `$TMPDIR/quiz-local-stack`. The AWS settings it exports are only seen by the
programs it starts, never by your shell.

### Check that it works

```bash
server/scripts/local_stack.sh status       # gameserver and directory: running; DynamoDB Local: answering
curl -s localhost:18080/healthz            # "status":"ok" (the server registered itself in DynamoDB)
curl -s localhost:3000/quizzes             # the quiz cs6650-week1, 3 questions
curl -s -X POST localhost:3000/games -d '{"quizId":"cs6650-week1","maxPlayers":50}'   # 201, a 6-digit pin
python frontend/test/simulate.py --locality localhost --base-url http://localhost:3000 --players 8 --quiet   # Host and 8 bots: COMPLETED
```

After the game, `GET /games/<pin>/results?limit=3` returns the leaderboard, and in DynamoDB the game
is `ENDED` with `reservedSlots` 0 (point the AWS CLI at the emulator first, as the script prints).
If a port is taken, `up` says which and stops; set `DDB_PORT`, `GAME_PORT` or `DIRECTORY_PORT`.
When `up` cannot reach a service, read the logs it prints.

## Local Directory

`cmd/directorylocal` runs the Directory (the same handler as the Lambda in `cmd/directory`) as a
plain HTTP server, so the frontend and the system tests work on a laptop with DynamoDB Local:

```bash
export AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local
PORT=3000 go run ./cmd/directorylocal      # http://localhost:3000, the URL in system-tests/config/local.yaml
```

The Fleet Manager call is only logged, there is no stage throttle, and a request that matches none
of the five routes gets API Gateway's `404 {"message":"Not Found"}`. A full local stack is: DynamoDB
Local with the four tables and a seeded quiz, a game server (`LOCAL=1 PORT=18080 go run
./cmd/gameserver`, which registers itself), then the Directory runner. Jared's `simulate.py
--locality localhost` uses `http://localhost:8080` unless you pass `--base-url`, so give it the runner's URL.

## Tests

```bash
go test -race ./...    # gameplay tests use a fake store; DynamoDB tests are skipped
```

The `internal/store` tests need DynamoDB Local and are skipped without it:

```bash
docker run -d --rm --name ddb-local -p 8000:8000 amazon/dynamodb-local
AWS_ENDPOINT_URL=http://localhost:8000 AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local \
  go test -race ./internal/store
docker stop ddb-local
```
