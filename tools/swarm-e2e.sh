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
export FLEET_SWARM_OVERRIDE="$work/override.yaml"
export FLEET_SWARM_LOCAL_IMAGES=1
swarm="$root/deploy/swarm"
stack="fleet-e2e-$(basename "$work" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
network="${stack}-proxy"
proxy="${stack}-tls"
port=${FLEET_E2E_PORT:-28000}
cleanup() {
  result=$?
  if (( result != 0 )); then
    docker service ps --no-trunc "${stack}_fleet" >&2 || true
    docker service logs --tail 50 "${stack}_fleet" >&2 || true
  fi
  docker rm -f "$proxy" >/dev/null 2>&1 || true
  docker stack rm --detach=false "$stack" >/dev/null 2>&1 || true
  docker secret rm "${stack}_totp_v1" "${stack}_alerts_v1" "${stack}_alerts_broken" >/dev/null 2>&1 || true
  docker volume rm "${stack}_data" >/dev/null 2>&1 || true
  while IFS= read -r config; do
    [[ "$config" == "${stack}_entry_"* ]] && docker config rm "$config" >/dev/null 2>&1 || true
  done < <(docker config ls --format '{{.Name}}')
  docker network rm "$network" >/dev/null 2>&1 || true
  rm -r -- "$work"
}
trap cleanup EXIT

base=$2
# Default like Timetrack/Todolino: no overlay, the port is published through
# the routing mesh and the proxy reaches it on the node. Fleet sees the
# ingress network as the TCP peer.
"$swarm/setup.sh" "$base" "$stack"
subnet=$(docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' ingress)
sed -e 's|^FLEET_PUBLIC_URL=.*|FLEET_PUBLIC_URL=https://fleet.test|' \
  -e "s|^FLEET_UI_TRUSTED_PROXIES=.*|FLEET_UI_TRUSTED_PROXIES=$subnet|" \
  -e "s|^PUBLISHED_PORT=.*|PUBLISHED_PORT=$port|" \
  "$FLEET_SWARM_ENV" > "$work/configured"
cat "$work/configured" > "$FLEET_SWARM_ENV"
"$swarm/settings.sh" --check
"$swarm/update.sh"
"$swarm/healthcheck.sh"

# Terminate TLS in a separate proxy on the default bridge; it reaches Fleet
# through the published port of this node (host gateway).
openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj '/CN=fleet.test' \
  -addext 'subjectAltName=DNS:fleet.test' -keyout "$work/tls.key" -out "$work/tls.crt" 2>/dev/null
cat > "$work/nginx.conf" <<CONF
events {}
http {
  server {
    listen 443 ssl;
    server_name fleet.test;
    ssl_certificate /etc/nginx/tls.crt;
    ssl_certificate_key /etc/nginx/tls.key;
    location / {
      proxy_pass http://fleet-node:$port;
      proxy_http_version 1.1;
      proxy_buffering off;
      proxy_set_header Host \$host;
      proxy_set_header X-Forwarded-Proto https;
      proxy_set_header X-Forwarded-For \$remote_addr;
    }
  }
}
CONF
docker create --name "$proxy" --add-host fleet-node:host-gateway nginx:stable-alpine >/dev/null
for file in nginx.conf tls.crt tls.key; do
  docker cp "$work/$file" "$proxy:/etc/nginx/$file"
done
docker start "$proxy" >/dev/null
proxy_ip=$(docker inspect --format '{{.NetworkSettings.IPAddress}}' "$proxy")
smoke_password=$(openssl rand -hex 24)
provisioning_uri=$(
  printf '%s\n%s\n' "$smoke_password" "$smoke_password" |
  "$swarm/admin.sh" exec python -m fleet.admin create-user smoke-admin |
  awk '/^otpauth:\/\//'
)
printf '%s\n%s\n' "$smoke_password" "$provisioning_uri" |
  docker run --rm -i --pull never --add-host "fleet.test:$proxy_ip" "$base" python -c '
import re, ssl, sys, time
import httpx
import pyotp

password, provisioning_uri = sys.stdin.read().splitlines()
tls = ssl.create_default_context(cadata=sys.argv[1])
with httpx.Client(base_url="https://fleet.test", verify=tls) as client:
    for attempt in range(10):
        try:
            assert client.get("/healthz").json() == {"status": "ok"}
            break
        except httpx.TransportError:
            if attempt == 9:
                raise
            time.sleep(1)
    login = client.get("/ui/login")
    assert login.status_code == 200
    pre_csrf = re.search(r"""name="pre_csrf" value="([^"]*)["]""", login.text)[1]
    result = client.post("/ui/login", data={
        "username": "smoke-admin", "password": password, "pre_csrf": pre_csrf,
        "totp_code": pyotp.parse_uri(provisioning_uri).now(),
    })
    assert result.status_code == 303
    users = client.get("/ui/users")
    assert users.status_code == 200
    csrf = re.search(r"""name="csrf_token" value="([^"]*)["]""", users.text)[1]
    role_id = re.search(r"""id="invite-role" name="role_id"><option value="([0-9]+)["]""", users.text)[1]
    invite = client.post("/ui/users/invite", data={
        "username": "smoke-invite", "role_id": role_id, "csrf_token": csrf,
    })
    assert invite.status_code == 200
    assert """value="https://fleet.test/ui/invite/""" in invite.text
' "$(cat "$work/tls.crt")"

ports=$(docker service inspect --format \
  '{{range .Endpoint.Spec.Ports}}{{.TargetPort}}/{{.PublishedPort}}/{{.PublishMode}} {{end}}' "${stack}_fleet")
[[ "$ports" == "8000/$port/ingress " ]] || { echo "Veröffentlichter Port falsch: $ports" >&2; exit 1; }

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

# Way back for installations from before the published port: the proxy stays
# on its dedicated overlay through override.yaml (docs/SWARM.md, "Rückweg").
docker network create --driver overlay --attachable "$network" >/dev/null
sed "s|^FLEET_PROXY_NETWORK=.*|FLEET_PROXY_NETWORK=$network|" "$FLEET_SWARM_ENV" > "$work/configured"
cat "$work/configured" > "$FLEET_SWARM_ENV"
if "$swarm/update.sh"; then
  echo 'FLEET_PROXY_NETWORK ohne override.yaml wurde akzeptiert' >&2
  exit 1
fi
cp "$swarm/override.example.yaml" "$FLEET_SWARM_OVERRIDE"
"$swarm/settings.sh" --check
"$swarm/update.sh"
docker run --rm --pull never --network "$network" "$base" python -c '
import sys, time, urllib.request
for attempt in range(10):
    try:
        with urllib.request.urlopen(f"http://{sys.argv[1]}:8000/healthz", timeout=3) as response:
            assert response.read() == b"{\"status\":\"ok\"}"
        break
    except OSError:
        if attempt == 9:
            raise
        time.sleep(1)
' "$stack"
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

  # A configuration-only rollback must fail even when the image is unchanged.
  printf 'UNSUPPORTED=fixture\n' | docker secret create "${stack}_alerts_broken" - >/dev/null
  sed "s/^FLEET_ALERTS_SECRET=.*/FLEET_ALERTS_SECRET=${stack}_alerts_broken/" \
    "$FLEET_SWARM_ENV" > "$work/configured"
  cat "$work/configured" > "$FLEET_SWARM_ENV"
  if "$swarm/update.sh" "$next"; then
    echo 'Ein ungeeignetes Alerts-Secret wurde akzeptiert' >&2
    exit 1
  fi
  [[ "$(docker service inspect --format '{{.UpdateStatus.State}}' "$service")" == rollback_completed ]]
  alerts_secret=$(docker service inspect --format \
    '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{if eq .File.Name "fleet_alerts"}}{{.SecretName}}{{end}}{{end}}' "$service")
  [[ "$alerts_secret" == "${stack}_alerts_v1" ]]
  "$swarm/healthcheck.sh"
  verify_row
fi

echo "$mode grün"
