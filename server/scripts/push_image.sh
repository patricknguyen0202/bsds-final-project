#!/usr/bin/env bash
# Build the game server image for linux/amd64 and push it to ECR.
# Usage: server/scripts/push_image.sh <tag>        (needs Learner Lab credentials)
# Prints the image URI to use as `image` in infra/game-servers/terraform.tfvars.
set -euo pipefail

tag="${1:?usage: push_image.sh <tag>}"
region="${AWS_REGION:-us-east-1}"
repo="${ECR_REPO:-quiz-server}"

account="$(aws sts get-caller-identity --query Account --output text)"
registry="${account}.dkr.ecr.${region}.amazonaws.com"
uri="${registry}/${repo}:${tag}"

aws ecr describe-repositories --repository-names "$repo" --region "$region" >/dev/null 2>&1 ||
  aws ecr create-repository --repository-name "$repo" --region "$region" >/dev/null

aws ecr get-login-password --region "$region" | docker login --username AWS --password-stdin "$registry"

docker build --platform linux/amd64 -t "$uri" "$(dirname "$0")/.."
docker push "$uri"

echo
echo "image = \"$uri\""
