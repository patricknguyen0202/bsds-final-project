# System tests

System tests for the quiz game: black-box over HTTP, WebSocket and `/healthz`, and white-box against DynamoDB and AWS. Test IDs and pass conditions come from the system testing doc (`BSDS Project - System Testing.docx`: 42 test IDs in 16 grouped runs).

How to run the tests (local stack, AWS sessions, Locust cluster) is in the separate run guide, not here.

## What is covered

Tests are grouped by how much of the backend they need:

| Needs | IDs |
|---|---|
| A running game server (Hao's stub is enough) | T3 (socket part), F13-B (capacity and connections), S1, S6 |
| The game server writing its own `Servers` row | F13-W |
| The gameplay handler and the Directory API | F2-B, F3, F4, F5, F6-B, F7, F8, F9, F10-B, F11, F12, F15, EH1, EH2, EH4a, EH6, FL5, N1, T2, T3 (host view) |

Not written yet: Slots, server crash and restart, edge cases, the large stress runs and the allocation comparison. They need multi-server placement, the Fleet Manager or placement strategies that do not exist yet.

Every test carries a `test_id(...)` marker with the testing-doc IDs it covers. Tests that need more than a running game server carry `needs_gameplay`, `needs_directory` or `needs_servers_row`. A test whose target is not reachable is skipped with the reason, so the suite stays green while parts of the backend are missing. The failure tests F1, F3 and F5 of the doc are named `FL1`, `FL3` and `FL5` here, because the functional tests already use those numbers.

## Layout

```
pyproject.toml        dependencies, pytest markers, ruff
config/               local.yaml, aws.yaml (picked by --target), expectations.yaml
fixtures/quizzes/     quizzes the tests seed into the Quizzes table
testkit/              shared code: settings, contract, scoring oracle, clients, bots
tests/                connection/, functional/, scenario/, e2e/
locust/               stress runs: locustfile, orchestrator (master), PlayerUser (workers),
                      runs/*.yaml (S1 calibration), Dockerfile, docker-compose.yml
tools/                record_instance_hours.py (S6 baseline and every stress run)
results/              output, one folder per run (gitignored)
```

`api.yaml` is read at runtime from the repo root (`../api.yaml`) and never copied here, so the tests always follow the current contract.

## Configuration

- `--target=local|aws` picks `config/<target>.yaml`. Values marked `TODO(team)` are placeholders until the matching code lands.
- `--run-slow` runs tests marked `slow` (contract-default timeouts of 10–30 min); they are skipped otherwise.
- `config/expectations.yaml` holds the expected values for open contract questions (anti-cheat, late answers). A team decision changes one value there, not the tests. Its header lists the assumptions the tests make and the open contract issues.
- Each test run writes `results/<run_id>/pytest-summary.json`, mapping every test to its testing-doc IDs and outcome.

## Settings the tests expect

The tests only read these values; the team decides whether the server supports them.

**Exist now** (server `main.go` and Terraform):

| Env var | Default | Test value | Tests |
|---|---|---|---|
| `CAPACITY` | 32000 | 3000 / 10000 / low | S5, S7, ST1 (not written yet) |
| `MAX_CONNS` | `CAPACITY + 1000` | above 41000 | ST1 (not written yet) |
| `PORT`, `LOCAL`, `PUBLIC_HOST` | 8080, unset, unset | local port from config | All local tests |

On AWS, `CAPACITY` and `MAX_CONNS` come from the Terraform variables `capacity` and `max_conns`. They change the launch template, so they reach only new instances.

**Still to request:**

| Proposed env var | Default (contract) | Test value | Tests |
|---|---|---|---|
| `SERVER_ID` (game server, local only) | `local-<hostname>` | `local-a`, `local-b` | Slots on local (not written yet) |
| `ANSWER_GRACE_MS` | 1000 | 1000 | T2, N1 |
| `MIN_RESPONSE_MS`, `ANTI_CHEAT` (on/off) | undefined | 100, on | EH6 |
| `PLACEMENT_STRATEGY` (Directory) | `best_fit` | all three | S8 (not written yet) |

Also requested from Hao: the server's `Stats()` counters (`slowConsumerCloses`, `pongTimeouts`, `rateLimitCloses`, `rejectedFull`, `firstMessageTimeouts`) in `/healthz`, so stress runs can tell server-side drops from client-side ones.
