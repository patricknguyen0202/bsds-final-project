#!/usr/bin/env bash
# Run the whole backend on this machine, with no AWS account:
#   DynamoDB Local  (Docker)             the four tables and a seeded quiz
#   game server     (cmd/gameserver)     the real gameplay handler, registered in DynamoDB
#   Directory       (cmd/directorylocal) the REST API on http://localhost:$DIRECTORY_PORT
#
# Usage: server/scripts/local_stack.sh [up|down|status|restart]
#   up       start everything (safe to run again; running parts are left alone)
#   up --fresh   also delete and recreate the tables, so old games and results are gone
#   down     stop the game server and the Directory, and DynamoDB Local if this script started it
#   status   show what is running
#
# Settings (environment): DDB_PORT 8000, GAME_PORT 18080, DIRECTORY_PORT 3000,
# QUESTION_SEC 5 (time limit of each quiz question, 5-120), plus anything the game
# server reads (STRICT_TIMING, HOST_TIMEOUT_SEC, ...). Logs and binaries are in
# $TMPDIR/quiz-local-stack.
#
# Then, for example:
#   python frontend/test/simulate.py --locality localhost --base-url http://localhost:3000 --players 8
# The Directory is on 3000, where the system tests expect it, and away from 8080, which
# Jared's fake local_server.py uses.
set -euo pipefail

server="$(cd "$(dirname "$0")/.." && pwd)"
DDB_PORT="${DDB_PORT:-8000}"
GAME_PORT="${GAME_PORT:-18080}"
DIRECTORY_PORT="${DIRECTORY_PORT:-3000}"
QUESTION_SEC="${QUESTION_SEC:-5}"
state="${TMPDIR:-/tmp}/quiz-local-stack"
container="quiz-local-ddb"
tables="Servers Games Quizzes Results"

# Only this script and the programs it starts see these.
export AWS_ENDPOINT_URL="http://localhost:$DDB_PORT"
export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-east-1

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is not installed"; }
port_open() { (echo >"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

ddb_ready() { aws dynamodb list-tables >/dev/null 2>&1; }

wait_for() { # wait_for <what> <command...>
  local what="$1"; shift
  for _ in $(seq 1 60); do
    if "$@" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  die "$what did not become ready (see logs in $state)"
}

start_ddb() {
  if ddb_ready; then
    say "DynamoDB Local already answers on port $DDB_PORT, reusing it"
    return
  fi
  port_open "$DDB_PORT" && die "port $DDB_PORT is in use by something that is not DynamoDB Local"
  docker run -d --rm --name "$container" -p "$DDB_PORT:8000" amazon/dynamodb-local >/dev/null \
    || die "could not start DynamoDB Local (is Docker running, and is the container name $container free?)"
  touch "$state/started-ddb"
  wait_for "DynamoDB Local" ddb_ready
  say "started DynamoDB Local on port $DDB_PORT"
}

create_tables() {
  local existing
  existing=" $(aws dynamodb list-tables --query 'TableNames' --output text | tr '\t' ' ') "
  has() { case "$existing" in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

  has Servers || aws dynamodb create-table --table-name Servers --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=serverId,AttributeType=S \
    --key-schema AttributeName=serverId,KeyType=HASH >/dev/null
  has Quizzes || aws dynamodb create-table --table-name Quizzes --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=quizId,AttributeType=S \
    --key-schema AttributeName=quizId,KeyType=HASH >/dev/null
  has Results || aws dynamodb create-table --table-name Results --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=gameId,AttributeType=S AttributeName=position,AttributeType=N \
    --key-schema AttributeName=gameId,KeyType=HASH AttributeName=position,KeyType=RANGE >/dev/null
  has Games || aws dynamodb create-table --table-name Games --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=pin,AttributeType=S AttributeName=serverId,AttributeType=S \
                            AttributeName=status,AttributeType=S AttributeName=createdAt,AttributeType=N \
    --key-schema AttributeName=pin,KeyType=HASH \
    --global-secondary-indexes \
      'IndexName=ServerIdIndex,KeySchema=[{AttributeName=serverId,KeyType=HASH},{AttributeName=createdAt,KeyType=RANGE}],Projection={ProjectionType=ALL}' \
      'IndexName=StatusCreatedAtIndex,KeySchema=[{AttributeName=status,KeyType=HASH},{AttributeName=createdAt,KeyType=RANGE}],Projection={ProjectionType=ALL}' >/dev/null
}

delete_tables() {
  for t in $tables; do aws dynamodb delete-table --table-name "$t" >/dev/null 2>&1 || true; done
}

# The seed quiz of infra/dynamodb/seed.tf (quizId cs6650-week1), with a time
# limit of QUESTION_SEC seconds per question so local games are quick.
seed_quiz() {
  local t="$QUESTION_SEC"
  q() { # q <text> <correctIndex> <a> <b> <c> <d>
    printf '{"M":{"text":{"S":"%s"},"correctIndex":{"N":"%s"},"timeLimitSec":{"N":"%s"},"options":{"L":[{"S":"%s"},{"S":"%s"},{"S":"%s"},{"S":"%s"}]}}}' \
      "$1" "$2" "$t" "$3" "$4" "$5" "$6"
  }
  local item
  item="{\"quizId\":{\"S\":\"cs6650-week1\"},\"title\":{\"S\":\"Distributed Systems Basics\"},\"questionCount\":{\"N\":\"3\"},\"defaultTimeLimitSec\":{\"N\":\"$t\"},\"createdAt\":{\"N\":\"1764000000\"},\"questions\":{\"L\":[$(
    q "Which property does a quorum read/write overlap guarantee?" 1 Atomicity "Quorum intersection" Durability Isolation
  ),$(
    q "What does the 'P' in CAP stand for?" 2 Persistence Performance "Partition tolerance" Parallelism
  ),$(
    q "Which component spreads incoming requests across servers?" 0 "A load balancer" "A DNS cache" "A message broker" "A garbage collector"
  )]}}"
  aws dynamodb put-item --table-name Quizzes --item "$item" >/dev/null
}

build() {
  (cd "$server" && go build -o "$state/gameserver" ./cmd/gameserver && go build -o "$state/directory" ./cmd/directorylocal)
}

start_game_server() {
  if alive "$state/gameserver.pid"; then say "game server already running (pid $(cat "$state/gameserver.pid"))"; return; fi
  port_open "$GAME_PORT" && die "port $GAME_PORT is in use (set GAME_PORT to another port)"
  LOCAL=1 PORT="$GAME_PORT" nohup "$state/gameserver" >"$state/gameserver.log" 2>&1 &
  echo $! >"$state/gameserver.pid"
  # /healthz says "ok" only after the server registered in DynamoDB.
  wait_for "the game server" curl -sf "http://localhost:$GAME_PORT/healthz"
  say "started the game server on port $GAME_PORT"
}

start_directory() {
  if alive "$state/directory.pid"; then say "Directory already running (pid $(cat "$state/directory.pid"))"; return; fi
  port_open "$DIRECTORY_PORT" && die "port $DIRECTORY_PORT is in use (set DIRECTORY_PORT to another port, or stop what uses it)"
  PORT="$DIRECTORY_PORT" nohup "$state/directory" >"$state/directory.log" 2>&1 &
  echo $! >"$state/directory.pid"
  wait_for "the Directory" curl -sf "http://localhost:$DIRECTORY_PORT/quizzes"
  say "started the Directory on port $DIRECTORY_PORT"
}

up() {
  need docker; need aws; need go; need curl
  mkdir -p "$state"
  local fresh=0
  [ "${1:-}" = "--fresh" ] && fresh=1
  start_ddb
  [ "$fresh" = 1 ] && delete_tables
  create_tables
  seed_quiz
  build
  start_game_server
  start_directory
  say
  say "The local stack is running."
  say "  Directory API   http://localhost:$DIRECTORY_PORT   (quiz: cs6650-week1, $QUESTION_SEC s per question)"
  say "  Game server     ws://localhost:$GAME_PORT/ws   health: http://localhost:$GAME_PORT/healthz"
  say "  DynamoDB Local  $AWS_ENDPOINT_URL"
  say "  Logs            $state/{gameserver,directory}.log"
  say
  say "Play a game:  python frontend/test/simulate.py --locality localhost --base-url http://localhost:$DIRECTORY_PORT --players 8"
  say "To use the AWS CLI on the local tables, run first:"
  say "  export AWS_ENDPOINT_URL=$AWS_ENDPOINT_URL AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-east-1"
  say "and afterwards: unset AWS_ENDPOINT_URL AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_DEFAULT_REGION"
  say "Stop everything with:  server/scripts/local_stack.sh down"
}

stop_pid() { # stop_pid <name>
  if alive "$state/$1.pid"; then
    kill "$(cat "$state/$1.pid")" 2>/dev/null || true
    say "stopped $1"
  fi
  rm -f "$state/$1.pid"
}

down() {
  mkdir -p "$state"
  stop_pid gameserver
  stop_pid directory
  if [ -f "$state/started-ddb" ]; then
    docker stop "$container" >/dev/null 2>&1 && say "stopped DynamoDB Local"
    rm -f "$state/started-ddb"
  elif ddb_ready; then
    say "left DynamoDB Local on port $DDB_PORT running (this script did not start it)"
  fi
}

status() {
  mkdir -p "$state"
  for n in gameserver directory; do
    if alive "$state/$n.pid"; then say "$n: running (pid $(cat "$state/$n.pid"))"; else say "$n: not running"; fi
  done
  if ddb_ready; then say "DynamoDB Local: answering on port $DDB_PORT"; else say "DynamoDB Local: not answering on port $DDB_PORT"; fi
}

case "${1:-up}" in
  up) shift || true; up "${1:-}" ;;
  down) down ;;
  status) status ;;
  restart) down; up ;;
  -h|--help|help) sed -n '2,22p' "$0" ;;
  *) die "unknown command '$1' (use up, down, status or restart)" ;;
esac
