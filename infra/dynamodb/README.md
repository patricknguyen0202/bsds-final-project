# infra/dynamodb

Terraform for the four DynamoDB tables in `docs/data-storage-spec.md` and the seed quiz. The game
servers, the Directory Lambda and the Fleet Manager read the table names from this module's outputs.

| Table | Key | Indexes | TTL |
|---|---|---|---|
| `Servers` | `serverId` | none | none |
| `Games` | `pin` | `ServerIdIndex` (serverId, createdAt), `StatusCreatedAtIndex` (status, createdAt), both project all attributes | `ttl` |
| `Quizzes` | `quizId` | none | none |
| `Results` | `gameId` + `position` | none | `ttl` |

All tables are on-demand. Only key and index attributes are declared; everything else
(`reserved`, `heartbeatAt`, ...) is described in the spec.

The seed is one item in `Quizzes`: `cs6650-week1`, three questions, 20 seconds each
(`seed.tf`). Set `seed_quiz = false` to skip it.

## Deploy (Learner Lab)

```bash
cd infra/dynamodb
terraform init
terraform apply
terraform output table_names
terraform destroy   # if you wish to destroy the tables
```

State is local, like `infra/game-servers`. Tables are deleted with `destroy`, so seed data and
game history do not survive a Learner Lab session. That is intended; `apply` reseeds the quiz.

## Table names for the game server

The names are fixed (`Servers`, `Games`, `Quizzes`, `Results`), so nothing needs to be passed
between modules. `infra/game-servers` takes extra container environment variables in `server_env`,
for example `SERVERS_TABLE = "Servers"` and `GAMES_TABLE = "Games"` (see its
`terraform.tfvars.example`). `terraform output table_names` prints all four.

## Validate locally (DynamoDB Local)

Terraform cannot apply to DynamoDB Local: the AWS provider's wait step after `CreateTable` never
finishes there. So the local
check creates the same tables with the AWS CLI. It validates the table design, not the Terraform
files; those are checked by `terraform validate` and by a real `apply`.

```bash
terraform init && terraform fmt -check && terraform validate

docker run -d --rm --name ddb-local -p 8000:8000 amazon/dynamodb-local
export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL=http://localhost:8000

aws dynamodb create-table --table-name Servers --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=serverId,AttributeType=S \
  --key-schema AttributeName=serverId,KeyType=HASH

aws dynamodb create-table --table-name Quizzes --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=quizId,AttributeType=S \
  --key-schema AttributeName=quizId,KeyType=HASH

aws dynamodb create-table --table-name Results --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=gameId,AttributeType=S AttributeName=position,AttributeType=N \
  --key-schema AttributeName=gameId,KeyType=HASH AttributeName=position,KeyType=RANGE

aws dynamodb create-table --table-name Games --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=pin,AttributeType=S AttributeName=serverId,AttributeType=S \
                          AttributeName=status,AttributeType=S AttributeName=createdAt,AttributeType=N \
  --key-schema AttributeName=pin,KeyType=HASH \
  --global-secondary-indexes \
    'IndexName=ServerIdIndex,KeySchema=[{AttributeName=serverId,KeyType=HASH},{AttributeName=createdAt,KeyType=RANGE}],Projection={ProjectionType=ALL}' \
    'IndexName=StatusCreatedAtIndex,KeySchema=[{AttributeName=status,KeyType=HASH},{AttributeName=createdAt,KeyType=RANGE}],Projection={ProjectionType=ALL}'
```

Seed the quiz with the same item Terraform would send, then read it back (expect 3 questions):

```bash
echo 'jsonencode({quizId={S=local.seed_quiz_id}, title={S="Distributed Systems Basics"}, questionCount={N=tostring(length(local.seed_questions))}, defaultTimeLimitSec={N=tostring(local.seed_quiz_time_limit)}, questions={L=local.seed_questions_attr}, createdAt={N="1764000000"}})' \
  | terraform console | python3 -c "import sys,json; print(json.loads(sys.stdin.read().strip()))" > /tmp/quiz.json
aws dynamodb put-item --table-name Quizzes --item file:///tmp/quiz.json
aws dynamodb get-item --table-name Quizzes --key '{"quizId":{"S":"cs6650-week1"}}'
```

Check the behavior the spec relies on:

```bash
# PIN uniqueness: the first put succeeds, the second fails with ConditionalCheckFailedException
aws dynamodb put-item --table-name Games --condition-expression 'attribute_not_exists(pin)' \
  --item '{"pin":{"S":"111111"},"serverId":{"S":"s1"},"status":{"S":"CREATED"},"createdAt":{"N":"1"}}'
aws dynamodb put-item --table-name Games --condition-expression 'attribute_not_exists(pin)' \
  --item '{"pin":{"S":"111111"}}'

# Both indexes should return Count 1
aws dynamodb query --table-name Games --index-name StatusCreatedAtIndex \
  --key-condition-expression '#s = :c AND createdAt <= :t' --expression-attribute-names '{"#s":"status"}' \
  --expression-attribute-values '{":c":{"S":"CREATED"},":t":{"N":"100"}}' --query Count
aws dynamodb query --table-name Games --index-name ServerIdIndex \
  --key-condition-expression 'serverId = :s' --expression-attribute-values '{":s":{"S":"s1"}}' --query Count

docker stop ddb-local
unset AWS_ENDPOINT_URL AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_DEFAULT_REGION
```

Table names are case-sensitive. The `unset` line matters: leftover fake credentials or a leftover
endpoint would make later AWS commands (and `terraform apply`) hit the emulator or fail. TTL is not covered here; check it on AWS with
`aws dynamodb describe-time-to-live --table-name Games`.
