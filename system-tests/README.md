# System tests: stress runs

Stress tests for the quiz game, driven by Locust. Test IDs and targets come from the system testing doc (`BSDS Project - System Testing.docx`). The functional and scenario tests live elsewhere and are owned by other teammates.

How to run the tests (AWS session, deploy, Locust cluster, cleanup) is in the separate run guide, not here.

## What is covered

| ID | What | Run files / tool |
|---|---|---|
| S1 | Calibration: bots one Locust worker can run under 70% CPU; sets the worker count for every later run | `s1-calibration` |
| S2 | One big game: question delivery and spread from 50 to 20,000 (30,000 optional) players | `obg-baseline`, `obg-ladder`, `obg-20k`, `obg-30k` |
| S3 | Joins: the join phase of the 20k games (about 60 s); a matched pair of 20k games joining in about 5 s, client retry rule vs exponential backoff | `obg-20k`, `obg-20k-extras` |
| S4 | Questions at 20k: answer acks, results spread, answered vs acks, missing or duplicate results | `obg-20k` |
| ST3 | Rejoin storm: half of a 20k game drops at once and rejoins; scores must survive | `obg-20k-extras` |
| S6 | Idle baseline cost of the minimum fleet | `tools/record_instance_hours.py --baseline` |
| S8 | Allocation comparison: best fit, worst fit and round robin on t3.small servers | `allocation-best`, `allocation-worst`, `allocation-rr` + `tools/set_placement_strategy.py` |

Also there:

- `smoke` and `smoke-skip`: small runs against the local stack (`server/scripts/local_stack.sh up`) that check the whole path before any AWS run.
- `obg-20k-timer` (S2, S4, recorded only, optional): one 20k game where 15% of the answers are skipped, so questions close on the timer as in a real large room.

The pass/fail result is the three 20k games in `obg-20k`. Every other run is recorded only.

## Layout

```
pyproject.toml        dependencies and ruff settings
config/               aws.yaml (Directory URL, DynamoDB, ASG, pricing), local.yaml (smoke runs)
fixtures/quizzes/     stress-10q.json: 10 questions, 10 s each
testkit/
  settings.py         config/<target>.yaml
  loadgen.py          run files, steps and slots, retry profiles, answer timing, S1 result
  http_client.py      Directory client (lookup with retries), /healthz
  messages.py         client -> server WebSocket messages
  transport/sync.py   SyncGameSocket: one blocking WebSocket (gevent)
  botlog.py           per-worker CSV files
  scoring.py          leaderboard check
  whitebox/dynamo.py  Servers and Games reads, quiz seeding
locust/
  locustfile.py       entry point: --run <name>
  orchestrator.py     master: quiz, games, hosts, /healthz and CPU samples, orchestrator.json
  users.py            PlayerUser (workers): join, answer, rejoin
  events.py           custom Locust events
  runs/               one YAML file per run
  Dockerfile, docker-compose.yml, push_image.sh   the Locust image and cluster
tools/
  report.py                  metrics and pass/fail for one run
  sample_cloudwatch.py       game-server CPU and network, ASG scaling activity
  record_instance_hours.py   S6 baseline and cost per run
  set_placement_strategy.py  S8: the Directory's PLACEMENT_STRATEGY
results/              one folder per run (gitignored)
```

For `aws` runs, `DIRECTORY_URL` (printed at the end of `aws_deploy.sh`) sets the Directory URL in place of the placeholder in `config/aws.yaml`; the `local` target ignores it. Only the master needs it: workers use the URL the master sends with each step.

## Run files

A run file (`locust/runs/<name>.yaml`) is one Locust run: a list of steps played one after another. A step plays one or more games at the same time, each a full game from `POST /games` to the results fetch.

```yaml
name: obg-20k
ids: [S2, S3, S4]
target: aws                 # config/<target>.yaml
capacity: 32000             # every game server's /healthz capacity must equal this
quiz: stress-10q            # fixtures/quizzes/<quiz>.json, seeded once per run
spawn_rate: 500             # users per second while Locust spawns the run's users
answers: {min_response_ms: 300, max_response_ms: 2000}   # optional skip_rate
retry: client               # client | backoff, for lookups and WebSocket upgrades
join_window_s: 60           # each bot starts its join at a random time in [0, window]
results_pause_s: 3          # host waits this long after host_results before `next`
steps:
  - name: 20k-1
    games: [{players: 20000}]
    pass_fail: true         # the report marks the targets PASS or FAIL
```

Per step, optional: `retry`, `join_window_s` and `answers` (replace the run's), `rejoin_storm: {after_question, fraction, wait_s}`, and `create_gap_s` (pause between game creates). A game entry may have `count`: `{players: 35, count: 10}`. S1 also reads `cpu_target_percent` and `cpu_sample_s`; S8 files carry `placement_strategy` (recorded only).

Locust spawns the largest step's player count once and keeps those users for the whole run. In each step, user `i` on worker `w` takes slot `i × workers + w`; slots fill the step's games in order, and users past the step's total sit it out.

Retry profiles: `client` copies the frontend's `BackendRouter` (up to 5 retries, waiting `Retry-After` or 1 s); `backoff` uses exponential backoff with full jitter (base 0.5 s, cap 8 s, `Retry-After` as the minimum, at most 30 s in total). Both retry 429, 5xx and no answer, never other statuses.

## Output and report

Each run writes `results/<run_id>/`:

- `orchestrator.json`: the run file, retry profiles, worker count, and per game the PIN, server, creates and 503s, claim and start times, every question's `host_results`, `final`, the results fetch, `Servers.reserved` after create and after the end, `/healthz` samples, worker CPU samples and, for S1, the calibration result.
- `worker-<n>-joins.csv`, `worker-<n>-questions.csv`, `worker-<n>-rejoins.csv`: one row per bot per game, per question received, and per rejoin. Workers on several load generators write their own files; copy them into one folder before the report.

`python tools/report.py <run_id>` writes `report.json` and prints, per game:

| Metric | Target |
|---|---|
| Question delivery p99 (receive time minus `sentAt`) | < 500 ms |
| Question spread (worst question) | < 1 s |
| Answer ack p99 | < 300 ms |
| Results spread (worst question) | < 1 s |
| Join p95 (bots never throttled) | < 2 s |
| Player-facing failure rate | < 3% |
| Answered vs acks | 0 |
| Missing or duplicate results | 0 |
| Scores changed by a storm rejoin (ST3) | 0 |

It also records 429s, 4008 and 1013 closes, failure causes, rejoin times, `closedBy` counts, skipped answers, servers used and peak connections per server, and for S8 runs a short allocation summary. `tools/sample_cloudwatch.py` adds game-server CPU, network and scale-outs for the run's window; `tools/record_instance_hours.py --start --end` gives its cost.

### Exit code

Locust exits with 0 when the run completed as designed, and with 1 when it did not: the orchestrator stopped the run with an error, the run was cut short (Ctrl+C, `--run-time`), a step or a game recorded an error (no game created or claimed, a step timeout, a game not created after 5 attempts, a failed claim, an error while playing), or bot code raised a Python exception. Bot failures (lookups, joins, acks, rejoins) do not change the exit code; `tools/report.py` judges them against the targets. In Docker, run `docker compose up --exit-code-from master` so compose returns the master's exit code.

## Server settings the runs depend on

- `CAPACITY`: the game server's slot capacity, checked against each run file's `capacity` through `/healthz`. 32000 for the One big game runs; 3000 for S8 (`aws_deploy.sh --small`).
- `MAX_CONNS`: the game server's hard socket limit (default `CAPACITY + 1000`; 4000 with `--small`). Upgrades past it get 503.
- `PLACEMENT_STRATEGY` on the Directory Lambda: `best_fit` (default), `worst_fit` or `round_robin`. Set with `tools/set_placement_strategy.py` right before each S8 run; any `terraform apply` on `infra/directory` resets it to best fit.
