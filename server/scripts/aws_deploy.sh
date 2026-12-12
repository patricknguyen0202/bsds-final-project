#!/usr/bin/env bash
# Deploy the whole backend to AWS (Learner Lab) with Terraform, in dependency order:
#   1. infra/dynamodb       tables + seed quiz
#   2. ECR image            server/scripts/push_image.sh (skipped with --image)
#   3. infra/game-servers   VPC + Auto Scaling group of game servers
#   4. infra/fleet-manager  autoscaler Lambda (schedule off, dry run, then schedule on)
#   5. infra/directory      Directory Lambda + API Gateway
# Then it waits for a game server to register and checks the Directory.
#
# Usage: server/scripts/aws_deploy.sh [options]
#   -y, --yes          do not ask for confirmation
#   --tag TAG          image tag to build and push (default: git short SHA, plus -dirty)
#   --image URI        use an image already in ECR instead of building one
#   --small            cheap functional run: t3.small, capacity 3000, max_conns 4000
#   --no-wait          do not wait for the first game server to register
#   -h, --help         show this help
#
# Environment: AWS_REGION (default us-east-1), INSTANCE_TYPE, CAPACITY, MAX_CONNS
# (override the game-servers defaults t3.large / 32000 / 33000), FLEET_SETTINGS (Fleet Manager
# settings as a Terraform map, e.g. '{empty_before_drain_sec=120}' for quicker scale-in demos).
#
# Safe to run again: Terraform only changes what differs. Tear down with
# server/scripts/aws_destroy.sh at the end of every Learner Lab session.
set -euo pipefail

scripts="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$scripts/../.." && pwd)"
infra="$root/infra"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export TF_VAR_aws_region="$AWS_REGION"

yes=0 tag="" image="" wait_for_server=1
instance_type="${INSTANCE_TYPE:-}" capacity="${CAPACITY:-}" max_conns="${MAX_CONNS:-}"

usage() { sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; }
say() { printf '\n==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is not installed"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -y | --yes) yes=1 ;;
    --tag) tag="${2:?--tag needs a value}"; shift ;;
    --image) image="${2:?--image needs a value}"; shift ;;
    --small) instance_type="${instance_type:-t3.small}" capacity="${capacity:-3000}" max_conns="${max_conns:-4000}" ;;
    --no-wait) wait_for_server=0 ;;
    -h | --help) usage; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift
done

# ---------- checks ----------
for cmd in terraform aws go zip curl; do need "$cmd"; done
[[ -n "$image" ]] || { need docker; docker info >/dev/null 2>&1 || die "Docker is not running"; }
account="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" ||
  die "no valid AWS credentials. Start the Learner Lab and copy its credentials into ~/.aws/credentials"

if [[ -z "$image" && -z "$tag" ]]; then
  tag="$(git -C "$root" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
  [[ -z "$(git -C "$root" status --porcelain -- server 2>/dev/null)" ]] || tag="$tag-dirty"
fi

cat <<EOF
Deploying the quiz backend
  account        $account
  region         $AWS_REGION
  image          ${image:-build and push quiz-server:$tag}
  instance type  ${instance_type:-t3.large (module default)}
  capacity       ${capacity:-32000 (module default)} slots, max_conns ${max_conns:-33000 (module default)}
  fleet settings ${FLEET_SETTINGS:-module defaults}
EOF
if [[ $yes -eq 0 ]]; then
  read -r -p "Continue? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "Cancelled."; exit 1; }
fi

log="$(mktemp -t aws_deploy.XXXXXX)"
trap 'rm -f "$log"' EXIT

# Run terraform in a module. The output is shown and also kept in $log.
tf() {
  local module="$1"; shift
  terraform -chdir="$infra/$module" "$@" -input=false -no-color 2>&1 | tee "$log"
  return "${PIPESTATUS[0]}"
}
tf_init() { terraform -chdir="$infra/$1" init -input=false -no-color >/dev/null || die "terraform init failed in infra/$1"; }
tf_out() { terraform -chdir="$infra/$1" output -raw "$2"; }

# ---------- 1. DynamoDB ----------
say "1/5 DynamoDB tables (infra/dynamodb)"
tf_init dynamodb
tf dynamodb apply -auto-approve || die "infra/dynamodb apply failed"

# ---------- 2. Game server image ----------
if [[ -z "$image" ]]; then
  say "2/5 Game server image quiz-server:$tag"
  image="$("$scripts/push_image.sh" "$tag" | tee /dev/stderr | sed -n 's/^image = "\(.*\)"$/\1/p')"
  [[ -n "$image" ]] || die "push_image.sh did not print an image URI"
else
  say "2/5 Using existing image $image"
fi

# ---------- 3. Game servers ----------
say "3/5 Game servers (infra/game-servers)"
gs_vars=(-var "image=$image")
[[ -z "$instance_type" ]] || gs_vars+=(-var "instance_type=$instance_type")
[[ -z "$capacity" ]] || gs_vars+=(-var "capacity=$capacity")
[[ -z "$max_conns" ]] || gs_vars+=(-var "max_conns=$max_conns")
tf_init game-servers
tf game-servers apply -auto-approve "${gs_vars[@]}" || die "infra/game-servers apply failed"
asg_name="$(tf_out game-servers asg_name)"

# ---------- 4. Fleet Manager ----------
say "4/5 Fleet Manager (infra/fleet-manager)"
"$scripts/build_fleetmanager.sh"
tf_init fleet-manager
fm_vars=(-var "asg_name=$asg_name")
[[ -z "${FLEET_SETTINGS:-}" ]] || fm_vars+=(-var "settings=$FLEET_SETTINGS")
# First apply with the schedule off, so a dry run can show its decisions before it acts.
if ! tf fleet-manager apply -auto-approve "${fm_vars[@]}" -var enabled=false; then
  if grep -q "UnreservedConcurrentExecution" "$log"; then
    warn "this account cannot reserve Lambda concurrency; retrying with reserved_concurrency=-1"
    fm_vars+=(-var reserved_concurrency=-1)
    tf fleet-manager apply -auto-approve "${fm_vars[@]}" -var enabled=false || die "infra/fleet-manager apply failed"
  else
    die "infra/fleet-manager apply failed"
  fi
fi
fm_name="$(tf_out fleet-manager fleet_manager_function_name)"
echo "Dry run of $fm_name:"
if aws lambda invoke --function-name "$fm_name" --cli-binary-format raw-in-base64-out \
  --payload '{"trigger":"manual","dryRun":true}' "$log" >/dev/null; then
  cat "$log"; echo
else
  warn "the dry-run invoke failed; check aws logs tail /aws/lambda/$fm_name"
fi
tf fleet-manager apply -auto-approve "${fm_vars[@]}" -var enabled=true || die "enabling the Fleet Manager schedule failed"

# ---------- 5. Directory ----------
say "5/5 Directory API (infra/directory)"
"$scripts/build_directory.sh"
tf_init directory
tf directory apply -auto-approve -var "fleet_manager_function_name=$fm_name" || die "infra/directory apply failed"
directory_url="$(tf_out directory directory_url)"

# ---------- checks ----------
say "Checking the deployment"
if curl -fsS "$directory_url/quizzes" >"$log"; then
  echo "GET /quizzes: $(cat "$log")"
else
  warn "GET $directory_url/quizzes failed"
fi

if [[ $wait_for_server -eq 1 ]]; then
  echo "Waiting for a game server to register (usually about 2 minutes, at most 8)..."
  address=""
  for _ in $(seq 1 48); do
    address="$(aws dynamodb scan --table-name Servers --consistent-read \
      --filter-expression '#st = :a' --expression-attribute-names '{"#st":"status"}' \
      --expression-attribute-values '{":a":{"S":"ACTIVE"}}' \
      --query 'Items[0].address.S' --output text 2>/dev/null || true)"
    [[ -n "$address" && "$address" != "None" ]] && break
    address=""
    sleep 10
  done
  if [[ -n "$address" ]]; then
    health_url="http://${address#ws://}/healthz"
    echo "Game server ACTIVE at $address"
    if curl -fsS "$health_url"; then echo; else warn "$health_url did not answer yet"; fi
  else
    warn "no game server registered yet. Check the EC2 console and the instance's logs (docker logs game-server)"
  fi
fi

cat <<EOF

Deployed. To play from this machine:
  export DIRECTORY_URL=$directory_url
  python frontend/src/main.py --player-type host --locality aws
  python frontend/src/main.py --player-type player --locality aws
  python frontend/test/simulate.py --locality aws --players 20

Logs:  aws logs tail /aws/lambda/$fm_name --follow
       aws logs tail /aws/lambda/$(tf_out directory function_name) --follow

Tear everything down at the end of the session:  server/scripts/aws_destroy.sh
EOF
