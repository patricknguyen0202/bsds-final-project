#!/usr/bin/env bash
# Build the Fleet Manager Lambda for the provided.al2023 runtime (x86_64).
# Usage: server/scripts/build_fleetmanager.sh
# Writes infra/fleet-manager/build/fleetmanager.zip, which `terraform apply`
# in infra/fleet-manager uploads.
set -euo pipefail

server="$(cd "$(dirname "$0")/.." && pwd)"
out="$server/../infra/fleet-manager/build"
mkdir -p "$out"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# The custom runtime runs an executable named bootstrap.
(cd "$server" && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -trimpath -ldflags="-s -w" -tags lambda.norpc -o "$tmp/bootstrap" ./cmd/fleetmanager)

rm -f "$out/fleetmanager.zip"
(cd "$tmp" && zip -q -X "$out/fleetmanager.zip" bootstrap)
echo "built $out/fleetmanager.zip"
