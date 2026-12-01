#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
mode=${1:-}
if [[ "$mode" != smoke && "$mode" != update ]]; then
  echo 'Usage: tools/swarm-e2e.sh smoke BASE_IMAGE | update BASE_IMAGE NEXT_IMAGE BROKEN_IMAGE' >&2
  exit 2
fi
# Check the public entry points before provisioning any test resources.
for file in stack.yaml setup.sh update.sh admin.sh healthcheck.sh; do
  if [[ ! -f "$root/deploy/swarm/$file" ]]; then
    echo "$mode: deploy/swarm/$file fehlt" >&2
    exit 1
  fi
done
if [[ "$mode" == smoke && $# != 2 ]] || [[ "$mode" == update && $# != 4 ]]; then
  exit 2
fi

work=$(mktemp -d)
export FLEET_SWARM_ENV="$work/stack.env"
export FLEET_SWARM_LOCAL_IMAGES=1
swarm="$root/deploy/swarm"
stack="fleet-e2e-$(basename "$work" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
network="${stack}-proxy"
cleanup() {
  result=$?
  if (( result != 0 )); then
    docker service ps --no-trunc "${stack}_fleet" >&2 || true
    docker service logs --tail 50 "${stack}_fleet" >&2 || true
  fi
  docker stack rm --detach=false "$stack" >/dev/null 2>&1 || true
  docker secret rm "${stack}_totp_v1" "${stack}_alerts_v1" >/dev/null 2>&1 || true
  docker volume rm "${stack}_data" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
  rm -r -- "$work"
}
trap cleanup EXIT

base=$2
docker network create --driver overlay --attachable "$network" >/dev/null
"$swarm/setup.sh" "$base" "$stack" "$network"
"$swarm/update.sh"
"$swarm/healthcheck.sh"
docker run --rm --pull never --network "$network" "$base" python -c '
import sys, urllib.request
for path in ("/healthz", "/ui/login"):
    with urllib.request.urlopen(f"http://{sys.argv[1]}:8000{path}", timeout=5) as response:
        assert response.status == 200
' "$stack"
[[ "$(docker service inspect --format '{{json .Endpoint.Spec.Ports}}' "${stack}_fleet")" == null ]]

# A real command inside the running task checks volume access and the key
# loaded from the Swarm secret without displaying any secret contents.
"$swarm/admin.sh" exec python -c '
import os, sqlite3
from fleet.totp_crypto import load_totp_key
assert len(load_totp_key(os.environ["FLEET_TOTP_KEY"])) == 32
with sqlite3.connect("/data/fleet.sqlite3") as db:
    db.execute("CREATE TABLE swarm_smoke (value TEXT NOT NULL)")
    db.execute("INSERT INTO swarm_smoke VALUES (?)", ("persists",))
'
"$swarm/admin.sh" backup "$work/before.sqlite3"
"$swarm/admin.sh" exec python -c '
import sqlite3
with sqlite3.connect("/data/fleet.sqlite3") as db:
    db.execute("DELETE FROM swarm_smoke")
'
"$swarm/admin.sh" restore --replace "$work/before.sqlite3"
"$swarm/update.sh"

verify_row() {
  "$swarm/admin.sh" exec python -c '
import sqlite3
with sqlite3.connect("/data/fleet.sqlite3") as db:
    assert db.execute("SELECT value FROM swarm_smoke").fetchall() == [("persists",)]
'
}
verify_row

if [[ "$mode" == update ]]; then
  next=$3
  broken=$4
  "$swarm/update.sh" "$next"
  if "$swarm/update.sh" "$broken"; then
    echo 'Ein ungeeignetes Image wurde akzeptiert' >&2
    exit 1
  fi
  service="${stack}_fleet"
  [[ "$(docker service inspect --format '{{.UpdateStatus.State}}' "$service")" == rollback_completed ]]
  [[ "$(docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service")" == "$next" ]]
  "$swarm/healthcheck.sh"
  verify_row
fi

echo "$mode grün"
