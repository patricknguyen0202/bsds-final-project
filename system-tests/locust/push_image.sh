#!/usr/bin/env bash
# Build the Locust image for linux/amd64 and push it to ECR.
# Usage: system-tests/locust/push_image.sh <tag>        (needs Learner Lab credentials)
# Prints the image URI and the commands to pull it on each load generator, tagged
# as quiz-locust for docker-compose.yml.
set -euo pipefail

tag="${1:?usage: push_image.sh <tag>}"
region="${AWS_REGION:-us-east-1}"
repo="${ECR_REPO:-quiz-locust}"
root="$(cd "$(dirname "$0")/../.." && pwd)"  # repo root: the build context

account="$(aws sts get-caller-identity --query Account --output text)"
registry="${account}.dkr.ecr.${region}.amazonaws.com"
uri="${registry}/${repo}:${tag}"

aws ecr describe-repositories --repository-names "$repo" --region "$region" >/dev/null 2>&1 ||
  aws ecr create-repository --repository-name "$repo" --region "$region" >/dev/null

aws ecr get-login-password --region "$region" | docker login --username AWS --password-stdin "$registry"

docker build --platform linux/amd64 -f "$root/system-tests/locust/Dockerfile" -t "$uri" "$root"
docker push "$uri"

echo
echo "Image: $uri"
echo "On each load generator, before starting Locust:"
echo "  aws ecr get-login-password --region $region | docker login --username AWS --password-stdin $registry"
echo "  docker pull $uri && docker tag $uri quiz-locust"
