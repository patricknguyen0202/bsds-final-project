# infra/fleet-manager

The Fleet Manager Lambda (`server/cmd/fleetmanager`, logic in `server/internal/fleet`) and the
EventBridge rule that runs it every minute. The Directory Lambda also invokes it asynchronously
with `{"trigger": "directory", "reason": "SPARE_USED" | "NO_CAPACITY", "pin": "..."}`; every
invocation does the same full pass.

## What one run does

1. **Expire unclaimed games** (W5): `CREATED` games older than `claim_timeout` become `EXPIRED`
   and their slots go back to the server.
2. **Dead servers** (W7): a server whose heartbeat is older than `dead` becomes `DEAD`, its open
   games `FAILED`, and its instance is terminated **without** decrementing desired capacity, so the
   ASG launches a replacement.
3. **Empty servers** (W6): `emptySince` is stamped on `ACTIVE` servers with `reserved = 0`.
4. **Scale out**: if spare servers (`ACTIVE`, heartbeat within `fresh`, `reserved = 0`) plus
   servers still booting are fewer than `spare_servers`, raise desired capacity (up to the ASG max).
5. **Scale in**: if there are more spares than `spare_servers` and nothing is booting, the ones
   empty for longer than `empty_grace` go `DRAINING`, are terminated **with** decrement, and their
   rows are deleted. Never below the ASG min.

Also: an instance that has not registered within `boot_grace` (bad image, crashed on start) is
replaced, and `DEAD` / `DRAINING` rows whose instance is gone are deleted.

All DynamoDB writes are the conditional writes in `docs/data-storage-spec.md`, so a run can race
the Directory or a game server safely. Each run logs one JSON line with a report (what it saw and
did) to CloudWatch Logs.

## Tested on Learner Lab (2026-12-06)

All three modules deployed (image `quiz-server:fm1` from main, t3.small, ASG min 0, `empty_grace`
shortened to 120 s). Directory writes were simulated with the W1 transaction from the spec. Times
are UTC from the Lambda's JSON log.

| Scenario | What happened |
|---|---|
| Scale out from 0 | 19:51:47 desired 0 → 1. Instance launched 12 s later and registered ~80 s after that; runs in between counted it as booting and added nothing |
| Spare used (Directory invoke) | W1 reserved 30,000 slots, then an async invoke with `SPARE_USED`: desired 1 → 2 within seconds; no third server while it booted |
| Unclaimed game expires | Game backdated 12 min: next run set it `EXPIRED` (`reservedSlots` 0, `ttl` +7 d) and the server's `reserved` went 30,000 → 0 |
| Scale in | Two empty servers: the one empty for 120 s went `DRAINING`, was terminated with decrement (desired 2 → 1, scale-in protection did not block it) and its row deleted |
| Dead server | Stopped the container on a server with a `LOBBY` game: next run after 60 s marked it `DEAD`, the game `FAILED`, terminated it without decrement; the ASG launched a replacement 5 s later; the next run deleted the dead row |

No run reported an error. The `reserved_concurrency = 1` default was accepted (the account's
concurrency quota is 400).

## Deploy (Learner Lab)

Apply `infra/dynamodb` and `infra/game-servers` first; this module looks both up by name.

```bash
server/scripts/build_fleetmanager.sh        # writes infra/fleet-manager/build/fleetmanager.zip
cd infra/fleet-manager
terraform init
terraform apply
aws logs tail /aws/lambda/quiz-fleet-manager --follow
```

Run it once by hand: `aws lambda invoke --function-name quiz-fleet-manager out.json && cat out.json`.

The function uses `LabRole`. It runs with reserved concurrency 1 so two runs never overlap; if the
account's concurrency quota rejects that, apply with `-var reserved_concurrency=-1` (overlapping
runs are still safe, at worst one extra spare for a minute).

## Variables

| Name | Default | Notes |
|---|---|---|
| `spare_servers` | 1 | K |
| `thresholds_sec` | fresh 30, dead 60, claim_timeout 600, empty_grace 600, boot_grace 600 | seconds |
| `asg_name` | `quiz-game-servers` | from `infra/game-servers` |
| `servers_table` / `games_table` | `Servers` / `Games` | from `infra/dynamodb` |
| `schedule` | `rate(1 minute)` | |
| `reserved_concurrency` | 1 | -1 for no limit |
