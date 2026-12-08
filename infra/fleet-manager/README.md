# infra/fleet-manager

The Fleet Manager Lambda (`server/cmd/fleetmanager`, logic in `server/internal/fleet`) and the
EventBridge rule that runs it every minute. The contract is `specs/fleet-manager.yaml`; the
DynamoDB writes are W5, W6 and W7 in `docs/data-storage-spec.md`.

## What one run does

Triggers: the schedule, the Directory (`{"trigger":"directory","reason":"SPARE_USED"|"NO_CAPACITY","pin":...}`,
asynchronous) and manual (`{"trigger":"manual","dryRun":true}`). All run the same reconcile:

1. **Dead servers** (W7): heartbeat older than `heartbeat_dead_sec` (30, same as the Directory's
   `HEARTBEAT_FRESH_SEC`) → `DEAD`, instance terminated **without** decrement (the ASG replaces it),
   its open games `FAILED`.
2. **Stuck instances**: no Servers row `boot_timeout_sec` after launch → terminated without decrement.
3. **Expired games** (W5): `CREATED` after `claim_timeout_sec` → re-read consistently, then
   `EXPIRED` and the slots go back to the server. Games on a missing or `DEAD` server are left to
   step 1.
4. **emptySince** (W6) on empty `ACTIVE` servers.
5. **Scale out**: if empty servers + booting instances < `spare_servers` (K), raise desired capacity,
   up to `max_servers` (or the group max).
6. **Scale in**: if nothing is booting and there are more than K empty servers, drain (W6) and
   terminate **with** decrement at most `scale_in_per_run` servers that have been empty for
   `empty_before_drain_sec`, oldest first, never below the group min.
7. **Cleanup**: `DRAINING` rows whose instance is still running are terminated; `DEAD` and
   `DRAINING` rows whose instance is gone are deleted.

One difference from the spec text, on purpose: "booting" also counts the replacement the ASG will
launch for an instance this run terminated without decrement, and launches the group has not
started yet (desired > instances). Otherwise the run that replaces a dead server would add one
extra spare that a later run removes again.

Each run returns the spec's `RunSummary` (fleet counts, `actions`, `errors`) and logs it as one
JSON line (WARN if any action failed). Outside a dry run the line also carries Embedded Metric
Format fields, so CloudWatch shows metrics under `Quiz/FleetManager` (`ActiveServers`,
`EmptyServers`, `BusyServers`, `PendingInstances`, `DesiredCapacity`, `ScaleOutCount`,
`ScaleInCount`, `DeadServers`, `ExpiredGames`).

## Deploy (Learner Lab)

Apply `infra/dynamodb` and `infra/game-servers` first; this module looks both up by name.

```bash
server/scripts/build_fleetmanager.sh        # writes infra/fleet-manager/build/fleetmanager.zip
cd infra/fleet-manager
terraform init
terraform apply                              # -var enabled=false to keep the schedule off
aws lambda invoke --function-name quiz-fleet-manager \
  --cli-binary-format raw-in-base64-out --payload '{"trigger":"manual","dryRun":true}' out.json && cat out.json
aws logs tail /aws/lambda/quiz-fleet-manager --follow
```

`DRY_RUN` (`-var 'settings={dry_run=true}'`) makes every run log its decisions without writing.
The function uses `LabRole` and reserved concurrency 1; on an account whose concurrency limit is
10, apply with `-var reserved_concurrency=-1` (overlapping runs are still safe).

## Variables

| Name | Default | Notes |
|---|---|---|
| `settings` | spare_servers 1, max_servers 0, heartbeat_dead_sec 30, boot_timeout_sec 600, empty_before_drain_sec 600, claim_timeout_sec 600, scale_in_per_run 1, terminal_ttl_sec 604800, dry_run false | the spec's `configuration`; set only what you change |
| `enabled` | true | the every-minute schedule |
| `asg_name` | `quiz-game-servers` | from `infra/game-servers` |
| `tables` | Servers, Games, ServerIdIndex, StatusCreatedAtIndex | from `infra/dynamodb` |
| `lab_role_arn` | LabRole | |
| `reserved_concurrency` | 1 | -1 for none |

Output `fleet_manager_function_name` is what `infra/directory` passes to the Directory Lambda.

## Tested on Learner Lab (2026-12-06, before the spec alignment)

Version `9ded4e7` (dead after 60 s, no per-run scale-in limit), image `quiz-server:fm1`, t3.small,
ASG min 0, empty grace shortened to 120 s. Directory writes were simulated with the W1
transaction. Times are UTC from the Lambda log.

| Scenario | What happened |
|---|---|
| Scale out from 0 | 19:51:47 desired 0 → 1. Instance launched 12 s later, registered ~80 s after that; runs in between counted it as booting and added nothing |
| Spare used (Directory invoke) | W1 reserved 30,000 slots, then an async `SPARE_USED` invoke: desired 1 → 2 within seconds; no third server while it booted |
| Unclaimed game expires | Game backdated 12 min: next run set it `EXPIRED` (`reservedSlots` 0, `ttl` +7 d); the server's `reserved` went 30,000 → 0 |
| Scale in | Two empty servers: the one empty for 120 s went `DRAINING`, was terminated with decrement (desired 2 → 1; scale-in protection did not block it) and its row deleted |
| Dead server | Stopped the container on a server with a `LOBBY` game: the run after 60 s marked it `DEAD`, the game `FAILED`, terminated it without decrement; the ASG launched a replacement 5 s later; the next run deleted the dead row |

No run reported an error. Reserved concurrency 1 was accepted (the account's limit is 400).

**Re-check after the spec alignment** (`f7a3f7f`, same day, default settings): applied with
`enabled=false` (rule `DISABLED`, async retries 0); a manual `dryRun` invoke returned
`SCALE_OUT desired 0 -> 1` with `dryRun: true` and left desired at 0; a real manual invoke set it
to 1; `enabled=true` turned the rule on. With the container stopped at 20:24:22 on a server with
a `PLAYING` game, the 20:25:40 run logged `MARK_DEAD`, `TERMINATE_DEAD`, `FAIL_GAME 400001`
(pending 1 for the replacement, so desired stayed 1) and the next run `DELETE_ROW`. All nine EMF
metrics appeared in CloudWatch under `Quiz/FleetManager`.
