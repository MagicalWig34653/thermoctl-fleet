#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

[[ $# == 1 && ( "$1" == amd64 || "$1" == arm64 ) ]] || {
  echo 'Usage: tools/swarm-check.sh amd64|arm64 (requires a disposable Swarm)' >&2
  exit 2
}
cd "$(dirname "$0")/.."
arch=$1
base="fleet-smoke:$arch-base"
next="fleet-smoke:$arch-next"
broken="fleet-smoke:$arch-broken"
docker build --platform "linux/$arch" -f docker/Dockerfile.fleet -t "$base" .
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$base")" == "linux/$arch" ]]
printf 'FROM %s\nLABEL org.opencontainers.image.title="Fleet update fixture"\n' "$base" |
  docker build --platform "linux/$arch" -t "$next" -
printf 'FROM %s\nUSER root\nRUN rm /usr/local/bin/uvicorn\n' "$next" |
  docker build --platform "linux/$arch" -t "$broken" -
tools/swarm-e2e.sh update "$base" "$next" "$broken"
FLEET_E2E_DB=mariadb tools/swarm-e2e.sh update "$base" "$next" "$broken"
