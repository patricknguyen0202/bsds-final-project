# System test suite

End-to-end tests against a real backend: the Directory API over HTTP and the game server over
WebSocket, the same way the clients use them. Every run saves its measurements and draws charts
for the presentation.

| ID | Feature | File |
|---|---|---|
| F2-B | Create game | `test_directory.py` |
| F3 | Lookup | `test_directory.py` |
| F4 | Host claim and lobby | `test_gameplay.py` |
| F5 | Join | `test_gameplay.py` |
| F6-B | Start | `test_gameplay.py` |
| F7 | Answer | `test_gameplay.py` |
| F8 | Question close and scoring | `test_gameplay.py` |
| F9 | Next and final | `test_game_flow.py` |
| F10-B | Persistence | `test_game_flow.py` |
| F11 | Rejoin | `test_gameplay.py` |
| F12 | Host end | `test_gameplay.py` |
| F13-B | Health endpoint | `test_health.py` |
| F15 | Client interop | `test_interop.py` |
| EH1 | Join errors | `test_errors.py` |
| EH2 | Answer errors (needs `STRICT_TIMING` on, the default) | `test_errors.py` |
| S9 | Simple scaling test (AWS only) | `test_scaling.py` |

Without `--stack` these tests are skipped, so a plain `pytest` still runs only the unit tests.

## Setup

```bash
python3 -m venv frontend/.venv
frontend/.venv/bin/pip install -r frontend/requirements.txt
```

Run every command below from `frontend/`.

## 1. Local stack

```bash
../server/scripts/local_stack.sh up --fresh        # DynamoDB Local + game server + Directory
.venv/bin/python -m pytest test/system --stack localhost
```

The whole run takes about a minute. Questions last 5 seconds locally (`QUESTION_SEC`), so F8's
timer-closed question is quick.

## 2. AWS

```bash
../server/scripts/aws_deploy.sh                    # or pass --base-url / set DIRECTORY_URL
.venv/bin/python -m pytest test/system --stack aws
```

The Directory URL comes from `--base-url`, `DIRECTORY_URL` or the `infra/directory` Terraform
output, in that order. On AWS, F13-B reads the expected capacity from the `Servers` table (it
needs boto3 and the lab credentials), or pass `--expected-capacity`. The seeded quiz has
20-second questions, so F8 takes about 30 seconds.

## 3. S9 scaling scenarios (AWS)

Scaling follows **reserved slots**, not connected players: a game reserves `maxPlayers` slots
when it is created. So these scenarios scale the fleet with only a few real bots per game.

| Scenario | What it does | Shows |
|---|---|---|
| `gradual` | 9 games of capacity/4 slots, one every 15 s | best-fit packing (4 games per server) and step-by-step scale-out while the spare keeps hosts from waiting |
| `burst` | 3 games of a full server (at most 30,000) at once | worst-case host delay: two hosts get `503 NO_CAPACITY` until new servers boot |
| `max` | 2 games of 30,000 slots, the first with `--scale-max-bots` real players | scaling at the maximum game size (needs servers with capacity ≥ 30,000) |

After the games are placed, each scenario holds the fleet for `--scale-hold-sec` (default 60).
Then every game plays one question and the host ends it, and the scenario waits until the fleet
scales back to where it started. Each host's delay is measured from `POST /games` (including
503 retries) to an accepted `host_claim`. The scenario fails if any host waits longer than
`--max-host-delay-sec` (default 420).

Small, cheap servers scale sooner, so run `gradual` and `burst` on a `--small` deploy
(capacity 3,000). Run `max` on a default deploy (t3.large, 32,000). Shorten the 10-minute
"empty before drain" wait so scale-in shows up within the demo:

```bash
FLEET_SETTINGS='{empty_before_drain_sec=120}' ../server/scripts/aws_deploy.sh --small -y
.venv/bin/python -m pytest test/system --stack aws --run-scaling -k S9 --scaling-scenarios gradual,burst

../server/scripts/aws_destroy.sh -y --keep-tables
FLEET_SETTINGS='{empty_before_drain_sec=120}' ../server/scripts/aws_deploy.sh -y
.venv/bin/python -m pytest test/system --stack aws --run-scaling -k S9 --scaling-scenarios max
```

Budget about 15-20 minutes per scenario with the 120 s setting (scale-out, hold, then scale-in
one server per minute). With the default 600 s it is closer to 25 minutes each.

The `max` scenario reserves full 30,000-slot games but connects only `--scale-max-bots` (default
300) real players from this machine. Holding 30,000 real WebSockets needs the load generator
instances (`loadgen_count` in `infra/game-servers`) and a load tool. The `/conntest` tool that
`loadgen.tf` mentions is not in the repository.

## Results

Each run writes `test/results/<timestamp>-<stack>/`:

| File | Contents |
|---|---|
| `run.json` | stack, Directory URL, git commit, start and end time |
| `measurements.jsonl` | every measurement (latencies, timelines, comparisons) as one JSON line each |
| `outcomes.json` | pass / fail / skip and duration of every test |
| `scaling/<scenario>.json` | S9: each host's timings, a 5-second fleet timeline (Auto Scaling group + `Servers` table), CloudWatch series (`Quiz/FleetManager`, `AWS/AutoScaling`, EC2 CPU) and the group's scaling activities |
| `charts/*.png` | one or more charts per test |
| `report.md` | table of every test with its pass condition, result, key numbers and chart links |

The report is drawn at the end of every run. To redraw it from saved data:

```bash
.venv/bin/python test/system/report.py test/results/<run>
```

Useful options: `--no-report`, `--results-dir DIR`, `--quiz ID`, `-k F8` (one test),
`--scale-players-per-game N`, `--host-retry-sec N`.
