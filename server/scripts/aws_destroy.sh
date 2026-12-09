#!/usr/bin/env bash
# Tear down everything aws_deploy.sh created, in reverse dependency order:
#   1. infra/directory      Directory Lambda + API Gateway
#   2. infra/fleet-manager  autoscaler (removed before its servers, so it cannot launch more)
#   3. infra/game-servers   Auto Scaling group, instances, VPC (scale-in protection removed first)
#   4. infra/dynamodb       tables (skipped with --keep-tables)
#   5. ECR repository       only with --delete-images
# Then it lists any quiz instances still running.
#
# Usage: server/scripts/aws_destroy.sh [options]
#   -y, --yes          do not ask for confirmation
#   --keep-tables      keep the DynamoDB tables (quizzes and results survive)
#   --delete-images    also delete the quiz-server ECR repository and its images
#   -h, --help         show this help
#
# Environment: AWS_REGION (default us-east-1), ECR_REPO (default quiz-server).
#
# Safe to run again: a module with nothing deployed is skipped. It uses the local Terraform
# state in each infra/ module, so run it on the machine that ran aws_deploy.sh.
set -euo pipefail

scripts="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$scripts/../.." && pwd)"
infra="$root/infra"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export TF_VAR_aws_region="$AWS_REGION"
repo="${ECR_REPO:-quiz-server}"

yes=0 keep_tables=0 delete_images=0

usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; }
say() { printf '\n==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is not installed"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -y | --yes) yes=1 ;;
    --keep-tables) keep_tables=1 ;;
    --delete-images) delete_images=1 ;;
    -h | --help) usage; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
  shift
done

for cmd in terraform aws zip; do need "$cmd"; done
account="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" ||
  die "no valid AWS credentials. Start the Learner Lab and copy its credentials into ~/.aws/credentials"

cat <<EOF
Destroying the quiz backend
  account   $account
  region    $AWS_REGION
  tables    $([[ $keep_tables -eq 1 ]] && echo "kept" || echo "DELETED (games, results and the seed quiz)")
  images    $([[ $delete_images -eq 1 ]] && echo "ECR repository $repo DELETED" || echo "kept in ECR ($repo)")
EOF
if [[ $yes -eq 0 ]]; then
  read -r -p "Continue? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "Cancelled."; exit 1; }
fi

failed=()
placeholders=()
cleanup() { [[ ${#placeholders[@]} -eq 0 ]] || rm -f "${placeholders[@]}"; }
trap cleanup EXIT

tf_init() { terraform -chdir="$infra/$1" init -input=false -no-color >/dev/null; }

# True if the module's local state has any resources. Runs init first, so it also works
# in a checkout where `terraform init` was never run.
deployed() {
  tf_init "$1" 2>/dev/null || return 1
  [[ -n "$(terraform -chdir="$infra/$1" state list 2>/dev/null)" ]]
}

# The Lambda modules hash their zip even when destroying. If the zip is gone (a fresh
# checkout), put an empty placeholder there for the destroy and remove it afterwards.
ensure_zip() {
  local zip="$infra/$1/build/$2"
  [[ -f "$zip" ]] && return
  mkdir -p "$(dirname "$zip")"
  (cd "$(dirname "$zip")" && : >bootstrap && zip -q "$2" bootstrap && rm -f bootstrap)
  placeholders+=("$zip")
}

destroy() {
  local module="$1"; shift
  if ! deployed "$module"; then
    echo "infra/$module: nothing deployed, skipping"
    return
  fi
  terraform -chdir="$infra/$module" destroy -auto-approve -input=false -no-color "$@" ||
    failed+=("$module")
}

# ---------- 1. Directory ----------
say "1/5 Directory API (infra/directory)"
ensure_zip directory directory.zip
destroy directory

# ---------- 2. Fleet Manager ----------
say "2/5 Fleet Manager (infra/fleet-manager)"
ensure_zip fleet-manager fleetmanager.zip
destroy fleet-manager
if [[ " ${failed[*]-} " == *" fleet-manager"* ]]; then
  warn "the Fleet Manager may still be running and could launch servers while they are removed"
fi

# ---------- 3. Game servers ----------
say "3/5 Game servers (infra/game-servers)"
if deployed game-servers; then
  asg_name="$(terraform -chdir="$infra/game-servers" output -raw asg_name 2>/dev/null || echo quiz-game-servers)"
  # Every instance has scale-in protection, so Terraform's "drain the group to 0" step would
  # wait forever. Remove the protection first; then the group can empty itself.
  ids="$(aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$asg_name" \
    --query 'AutoScalingGroups[0].Instances[].InstanceId' --output text 2>/dev/null || true)"
  if [[ -n "$ids" && "$ids" != "None" ]]; then
    echo "Removing scale-in protection from: $ids"
    # shellcheck disable=SC2086  # ids is a space-separated list on purpose
    aws autoscaling set-instance-protection --auto-scaling-group-name "$asg_name" \
      --instance-ids $ids --no-protected-from-scale-in ||
      warn "could not remove scale-in protection; destroy may wait on the group"
  fi
fi
# `image` has no default, and destroy does not use its value.
destroy game-servers -var image=unused

# ---------- 4. DynamoDB ----------
say "4/5 DynamoDB tables (infra/dynamodb)"
if [[ $keep_tables -eq 1 ]]; then
  echo "Keeping the tables (--keep-tables)"
else
  destroy dynamodb
fi

# ---------- 5. ECR ----------
say "5/5 ECR repository ($repo)"
if [[ $delete_images -eq 1 ]]; then
  if aws ecr describe-repositories --repository-names "$repo" >/dev/null 2>&1; then
    if aws ecr delete-repository --repository-name "$repo" --force >/dev/null; then
      echo "Deleted $repo"
    else
      failed+=("ecr")
    fi
  else
    echo "No repository $repo, skipping"
  fi
else
  echo "Keeping $repo (use --delete-images to remove it)"
fi

# ---------- leftovers ----------
say "Checking for leftover instances"
# shellcheck disable=SC2016  # the backticks are JMESPath literals, not shell
left="$(aws ec2 describe-instances \
  --filters 'Name=tag:Name,Values=quiz-*' 'Name=instance-state-name,Values=pending,running,stopping,stopped' \
  --query 'Reservations[].Instances[].[InstanceId,State.Name,Tags[?Key==`Name`]|[0].Value]' \
  --output text 2>/dev/null || true)"
if [[ -n "$left" ]]; then
  warn "these quiz instances still exist (they may still be shutting down):"
  echo "$left"
else
  echo "No quiz instances left in $AWS_REGION."
fi

if [[ ${#failed[@]} -gt 0 ]]; then
  die "these steps failed: ${failed[*]}. Fix the error above and run this script again"
fi
echo
echo "Everything is torn down."
