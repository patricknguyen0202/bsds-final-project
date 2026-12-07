# infra/directory

The Directory: an API Gateway HTTP API in front of one Lambda (`server/cmd/directory`, logic in
`server/internal/directory`). The contract is `specs/directory-api.yaml`, the response bodies are
in `api.yaml`, and the one write is W1 in `docs/data-storage-spec.md`.

## What it creates

- Lambda `<name>-directory`: `provided.al2023`, x86_64, 256 MB, 10 s timeout, role `LabRole`.
- HTTP API `<name>-directory` with five routes (`GET /quizzes`, `GET /quizzes/{quizId}`,
  `POST /games`, `GET /games/{pin}`, `GET /games/{pin}/results`), all on one `AWS_PROXY`
  integration with payload format 2.0.
- Stage `$default` with auto-deploy and the throttle below, and the permission that lets API
  Gateway invoke the Lambda.

The Lambda reads the four tables and invokes the Fleet Manager asynchronously when it uses the
last empty server (`SPARE_USED`) or finds no capacity (`NO_CAPACITY`).

## Deploy (Learner Lab)

Apply `infra/dynamodb` and `infra/fleet-manager` first: the Lambda uses their tables and function
by name.

```bash
server/scripts/build_directory.sh            # writes infra/directory/build/directory.zip
cd infra/directory
terraform init
terraform apply \
  -var fleet_manager_function_name=$(terraform -chdir=../fleet-manager output -raw fleet_manager_function_name)
curl "$(terraform output -raw directory_url)/quizzes"
aws logs tail /aws/lambda/quiz-directory --follow
```

Without `fleet_manager_function_name` the default `<name>-fleet-manager` gives the same name, as
long as both modules keep `name = "quiz"`. Each request writes one JSON log line with `route`,
`status`, `latencyMs`, `pin`, `serverId`, `error` and `attempts`.

## Throttle

`throttle_rate` and `throttle_burst` (2,000 each) cap the stage, which caps spend during load
tests. A request over the limit gets API Gateway's own `429 {"message":"Too Many Requests"}`,
not the `api.yaml` `Error` body. See `docs/known-issues.md` for the 30,000-player join.

## Variables

| Name | Default | Notes |
|---|---|---|
| `settings` | heartbeat_fresh_sec 30, claim_timeout_sec 600, max_players_limit 30000, default_max_players 1000, no_capacity_retry_after_sec 60 | the spec's `x-runtime.environment`; set only what you change. `heartbeat_fresh_sec` and `claim_timeout_sec` must match the Fleet Manager |
| `fleet_manager_function_name` | `quiz-fleet-manager` | from `infra/fleet-manager` |
| `tables` | Servers, Games, Quizzes, Results | from `infra/dynamodb` output `table_names` |
| `throttle_rate`, `throttle_burst` | 2000, 2000 | stage throttle |
| `lab_role_arn` | LabRole | |

Output `directory_url` is the base URL for clients, without a trailing slash.
