#!/usr/bin/env bash
# Build the Directory Lambda for the provided.al2023 runtime (x86_64).
# Usage: server/scripts/build_directory.sh
# Writes infra/directory/build/directory.zip, which `terraform apply`
# in infra/directory uploads.
set -euo pipefail

server="$(cd "$(dirname "$0")/.." && pwd)"
out="$server/../infra/directory/build"
mkdir -p "$out"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# The custom runtime runs an executable named bootstrap.
(cd "$server" && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -trimpath -ldflags="-s -w" -tags lambda.norpc -o "$tmp/bootstrap" ./cmd/directory)

rm -f "$out/directory.zip"
(cd "$tmp" && zip -q -X "$out/directory.zip" bootstrap)
echo "built $out/directory.zip"
