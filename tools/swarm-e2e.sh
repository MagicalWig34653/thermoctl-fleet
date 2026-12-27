#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
mode=${1:-}
# FLEET_E2E_DB=mariadb runs the same path against a real MariaDB container
# that stands in for the external database server.
database=${FLEET_E2E_DB:-sqlite}
[[ "$database" == sqlite || "$database" == mariadb ]] || { echo 'FLEET_E2E_DB: sqlite oder mariadb' >&2; exit 2; }
if [[ "$mode" != smoke && "$mode" != update ]]; then
  echo 'Usage: tools/swarm-e2e.sh smoke BASE_IMAGE | update BASE_IMAGE NEXT_IMAGE BROKEN_IMAGE MIGRATED_IMAGE' >&2
  exit 2
fi
# Check the public entry points before provisioning any test resources.
for file in stack.yaml setup.sh update.sh settings.sh admin.sh healthcheck.sh lock.sh; do
  if [[ ! -f "$root/deploy/swarm/$file" ]]; then
    echo "$mode: deploy/swarm/$file fehlt" >&2
    exit 1
  fi
done
if [[ "$mode" == smoke && $# != 2 ]] || [[ "$mode" == update && $# != 5 ]]; then
  exit 2
fi

work=$(mktemp -d)
export FLEET_SWARM_ENV="$work/.env"
export FLEET_SWARM_OVERRIDE="$work/override.yaml"
export FLEET_SWARM_LOCAL_IMAGES=1
# Swarm watches every rollout for `monitor` (60 s as shipped), and this run has about twenty of them. A copy of the
# operator files watches shorter; the updates that have to fail keep the shipped value.
mkdir "$work/repo"
cp -a "$root/deploy" "$root/scripts" "$root/.env.example" "$work/repo/"
swarm="$work/repo/deploy/swarm"
monitor() { # SECONDS
  sed -i "s/monitor: [0-9]*s/monitor: ${1}s/" "$swarm/stack.yaml"
  grep -q "monitor: ${1}s" "$swarm/stack.yaml"
}
monitor 15
stack="fleet-e2e-$(basename "$work" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
network="${stack}-proxy"
proxy="${stack}-tls"
probe="${stack}-probe"
db_server="${stack}-db"
db_port=${FLEET_E2E_DB_PORT:-33306}
db_host=
port=${FLEET_E2E_PORT:-28000}
cleanup() {
  result=$?
  if (( result != 0 )); then
    docker service ps --no-trunc "${stack}_fleet" >&2 || true
    docker service logs --tail 50 "${stack}_fleet" >&2 || true
  fi
  docker rm -fv "$proxy" "$probe" >/dev/null 2>&1 || true
  docker rm -fv -v "$db_server" >/dev/null 2>&1 || true
  docker stack rm --detach=false "$stack" >/dev/null 2>&1 || true
  docker service rm "${stack}_db-import" >/dev/null 2>&1 || true
  for secret in totp_v1 totp_v2 alerts_v1 alerts_broken database_v1 alerts_v2 db_password db_password_v2 db_password_v3 db_password_v4 \
    db_password_v5 db_password_broken; do
    docker secret rm "${stack}_$secret" >/dev/null 2>&1 || true
  done
  docker volume rm "${stack}_data" >/dev/null 2>&1 || true
  while IFS= read -r config; do
    [[ "$config" == "${stack}_"* ]] && docker config rm "$config" >/dev/null 2>&1 || true
  done < <(docker config ls --format '{{.Name}}')
  docker network rm "$network" >/dev/null 2>&1 || true
  rm -r -- "$work"
}
trap cleanup EXIT

base=$2
# The scripts take tags of the real repository; the local test images get such tags (never pushed).
repo=ghcr.io/magicalwig34653/thermoctl-fleet
docker tag "$base" "$repo:sha-0000001"
if [[ "$mode" == update ]]; then
  docker tag "$3" "$repo:sha-0000002"
  docker tag "$4" "$repo:sha-0000003"
  docker tag "$5" "$repo:sha-0000004"
fi
tag=sha-0000001
set_env() { # KEY VALUE
  sed "s|^$1=.*|$1=$2|" "$FLEET_SWARM_ENV" > "$work/configured"
  cat "$work/configured" > "$FLEET_SWARM_ENV"
}
secret_at() { # target file name -> name of the secret the service uses there
  docker service inspect --format \
    "{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{if eq .File.Name \"$1\"}}{{.SecretName}}{{end}}{{end}}" "${stack}_fleet"
}

# Passwords with characters that must survive the way into the container.
db_password="Pw@:/%#?&+= x$(openssl rand -hex 12)"
db_password_next="Neu!@:/%#$(openssl rand -hex 12)"
db_root_password=$(openssl rand -hex 24)
db_sql() { # statement -> output, as root on the MariaDB container
  printf '%s\n' "$1" | MYSQL_PWD=$db_root_password docker exec -i -e MYSQL_PWD "$db_server" mariadb -uroot -N
}
database_url() { # password -> the URL as installations from before kept it
  printf '%s' "$1" | docker run --rm -i --pull never --network none --entrypoint python "$base" -c \
    'import sys; from urllib.parse import quote; print("mysql+pymysql://fleet:%s@%s:%s/fleet?charset=utf8mb4" % (quote(sys.stdin.read(), safe=""), sys.argv[1], sys.argv[2]), end="")' \
    "$db_host" "$db_port"
}

update() { "$swarm/update.sh" --yes "$@"; }
install() { # DB_PASSWORD
  printf '%s\n' "FLEET_PUBLIC_URL=https://fleet.test" "FLEET_UI_TRUSTED_PROXIES=$subnet" "PUBLISHED_PORT=$port" \
    "DB_HOST=$db_host" "DB_PORT=$db_port" "DB_PASSWORD=$1" "FLEET_ALERT_SMTP_PASSWORD=erste" > "$work/answers"
  "$swarm/setup.sh" --non-interactive --swarm-init --stack "$stack" --tag "$tag" --answers-file "$work/answers"
}
subnet=$(docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' ingress)

# Default like Timetrack/Todolino: no overlay, the port is published through
# the routing mesh and the proxy reaches it on the node. Fleet sees the
# ingress network as the TCP peer.
# Fresh installation with default values: migration job, rollout, health check in one call.
echo '##### Frische Installation mit Standardwerten'
if [[ "$database" == sqlite ]]; then
  install ''
else
  MARIADB_ROOT_PASSWORD=$db_root_password docker run -d --name "$db_server" \
    -p "$db_port:3306" -e MARIADB_ROOT_PASSWORD mariadb:11.4 >/dev/null
  for (( attempt=0; ; attempt++ )); do
    docker exec "$db_server" healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break
    (( attempt < 60 )) || { echo 'MariaDB wurde nicht bereit' >&2; exit 1; }
    sleep 2
  done
  db_host=$(docker info --format '{{.Swarm.NodeAddr}}')
  db_sql "CREATE DATABASE fleet CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin;
    CREATE USER 'fleet'@'%' IDENTIFIED BY '$db_password';
    GRANT ALL PRIVILEGES ON fleet.* TO 'fleet'@'%';"
  if install falsch; then
    echo 'setup.sh nahm ein falsches Datenbank-Passwort an' >&2
    exit 1
  fi
  [[ ! -e "$FLEET_SWARM_ENV" ]]
  if docker secret inspect "${stack}_totp_v1" >/dev/null 2>&1; then
    echo 'setup.sh hat trotz Datenbankfehler etwas angelegt' >&2
    exit 1
  fi
  install "$db_password"
  grep -qx "DB_HOST=$db_host" "$FLEET_SWARM_ENV"
  grep -qx "DB_PASSWORD_SECRET=${stack}_db_password" "$FLEET_SWARM_ENV"
fi
rm -f "$work/answers"
"$swarm/settings.sh" --check
"$swarm/healthcheck.sh"

# Terminate TLS in a separate proxy on the default bridge; it reaches Fleet
# through the published port of this node (its Swarm address).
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
docker create --name "$proxy" --add-host "fleet-node:$(docker info --format '{{.Swarm.NodeAddr}}')" \
  nginx:stable-alpine >/dev/null
for file in nginx.conf tls.crt tls.key; do
  docker cp "$work/$file" "$proxy:/etc/nginx/$file"
done
docker start "$proxy" >/dev/null
proxy_ip=$(docker inspect --format '{{.NetworkSettings.Networks.bridge.IPAddress}}' "$proxy")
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
    role_select = re.search(
        r"""<select\b[^>]*\sid="invite-role"[^>]*>(.*?)</select>""", users.text, re.S,
    )
    assert role_select is not None, "Die Einladung hat keine Rollenauswahl"
    admin_option = re.search(
        r"""<option\b[^>]*\svalue="([0-9]+)"[^>]*>\s*Administrator\s*</option>""", role_select[1],
    )
    assert admin_option is not None, "Die Rollenauswahl enthält keinen Administrator"
    invite = client.post("/ui/users/invite", data={
        "username": "smoke-invite", "role_id": admin_option[1], "csrf_token": csrf,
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
import os
from sqlalchemy import text
from fleet.storage import create_engine_from_url
from fleet.totp_crypto import load_totp_key
assert len(load_totp_key(os.environ["FLEET_TOTP_KEY"])) == 32
with create_engine_from_url(os.environ["FLEET_DATABASE_URL"]).begin() as db:
    db.execute(text("CREATE TABLE swarm_smoke (value VARCHAR(20) NOT NULL)"))
    db.execute(text("INSERT INTO swarm_smoke VALUES (:value)"), {"value": "persists"})
'
verify_row() {
  "$swarm/admin.sh" exec python -c '
import os, sys
from sqlalchemy import text
from fleet.storage import create_engine_from_url
engine = create_engine_from_url(os.environ["FLEET_DATABASE_URL"])
assert engine.url.get_backend_name() == ("sqlite" if sys.argv[1] == "sqlite" else "mysql")
with engine.connect() as db:
    assert [tuple(row) for row in db.execute(text("SELECT value FROM swarm_smoke"))] == [("persists",)]
' "$database"
}

if [[ "$database" == sqlite ]]; then
  "$swarm/admin.sh" backup "$work/before.sqlite3"
  "$swarm/admin.sh" exec python -c '
import sqlite3
with sqlite3.connect("/data/fleet.sqlite3") as db:
    db.execute("DELETE FROM swarm_smoke")
'
  "$swarm/admin.sh" restore --replace "$work/before.sqlite3"
  update --tag "$tag" --force
else
  [[ "$(db_sql 'SELECT value FROM fleet.swarm_smoke')" == persists ]]
  if "$swarm/admin.sh" backup "$work/before.sqlite3"; then
    echo 'admin.sh backup gilt nur für SQLite' >&2
    exit 1
  fi
  # An installation from before: the whole URL in one secret, no DB_* lines.
  # update.sh takes it over by itself.
  echo '##### Upgrade einer alten Installation: URL-Secret übernehmen'
  printf '%s' "$(database_url "$db_password")" | docker secret create "${stack}_database_v1" - >/dev/null
  grep -v '^DB_' "$FLEET_SWARM_ENV" > "$work/configured"
  printf 'FLEET_DATABASE_SECRET=%s\n' "${stack}_database_v1" >> "$work/configured"
  cat "$work/configured" > "$FLEET_SWARM_ENV"
  update --tag "$tag" --force
  for line in "DB_HOST=$db_host" "DB_PORT=$db_port" DB_NAME=fleet DB_USER=fleet \
    "DB_PASSWORD_SECRET=${stack}_db_password_v2"; do
    grep -qx "$line" "$FLEET_SWARM_ENV"
  done
  if grep -q '^FLEET_DATABASE_SECRET=' "$FLEET_SWARM_ENV"; then
    echo 'Das alte URL-Secret steht noch in der Konfiguration' >&2
    exit 1
  fi
  [[ "$(secret_at db_password)" == "${stack}_db_password_v2" ]]
  [[ -z "$(secret_at fleet_database_url)" ]]
  echo '##### settings.sh: Passwort rotieren'
  # A new database password as a new secret, rolled out afterwards.
  db_sql "ALTER USER 'fleet'@'%' IDENTIFIED BY '$db_password_next';"
  printf '%s\n' "$db_password_next" > "$work/password"
  "$swarm/settings.sh" --secret DB_PASSWORD < "$work/password"
  update --tag "$tag" --force
  [[ "$(secret_at db_password)" == "${stack}_db_password_v3" ]]
  echo '##### settings.sh: Datenbankverbindung ändern (anderer Benutzer)'
  db_sql "CREATE USER 'fleet2'@'%' IDENTIFIED BY '$db_password_next'; GRANT ALL ON fleet.* TO 'fleet2'@'%';"
  "$swarm/settings.sh" --set DB_USER=fleet2 --secret DB_PASSWORD < "$work/password"
  rm -f "$work/password"
  update --tag "$tag" --force
  [[ "$("$swarm/admin.sh" exec printenv DB_USER)" == fleet2 ]]
  "$swarm/healthcheck.sh"
fi
verify_row

# Change a setting and roll it out.
echo '##### Einstellung ändern und ausrollen'
"$swarm/settings.sh" --set 'FLEET_WEBAUTHN_RP_NAME=Fleet Smoke'
update --tag "$tag" --force
[[ "$("$swarm/admin.sh" exec printenv FLEET_WEBAUTHN_RP_NAME)" == 'Fleet Smoke' ]]

# A new TOTP key, the guided way. A probe signs in with a code the whole time: no attempt may be rejected, and there
# must be good sign-ins before, while the rows are still under the old key, between re-encrypting and the final
# rollout, and after. (A short "down" during a rollout is one replica with stop-first, as for every update.)
echo '##### TOTP-Schlüssel wechseln, Anmeldung mit Code vorher, währenddessen und danach'
probe_password=$(openssl rand -hex 24)
printf '%s\n' "$probe_password" > "$work/probe.in"
for n in $(seq 1 14); do
  printf '%s\n%s\n' "$probe_password" "$probe_password" |
    "$swarm/admin.sh" exec python -m fleet.admin create-user "probe$n" | awk '/^otpauth:\/\//' >> "$work/probe.in"
done
cat > "$work/probe.py" <<'PY'
import os, re, ssl, time
import httpx
import pyotp

password, *uris = open("/tmp/probe.in").read().split()
tls = ssl.create_default_context(cafile="/tmp/tls.crt")
used: set[tuple[int, int]] = set()
turn = 0
while not os.path.exists("/tmp/stop"):
    step = int(time.time()) // 30
    free = [n for n in range(len(uris)) if (n, step) not in used]
    if free:
        n = free[turn % len(free)]
        turn += 1
        result = "down"
        try:
            with httpx.Client(base_url="https://fleet.test", verify=tls, timeout=10) as client:
                page = client.get("/ui/login")
                if page.status_code == 200:
                    used.add((n, step))
                    answer = client.post("/ui/login", data={
                        "username": f"probe{n + 1}", "password": password,
                        "pre_csrf": re.search(r"""name="pre_csrf" value="([^"]*)["]""", page.text)[1],
                        "totp_code": pyotp.parse_uri(uris[n]).at(step * 30),
                    })
                    result = {303: "ok", 502: "down", 503: "down", 504: "down"}.get(
                        answer.status_code, f"rejected-{answer.status_code}")
        except httpx.TransportError:
            pass
        print(f"{time.time():.3f} {result} probe{n + 1}", flush=True)
    time.sleep(2)
PY
chmod 644 "$work/probe.py" "$work/probe.in" "$work/tls.crt"
docker create --name "$probe" --pull never --add-host "fleet.test:$proxy_ip" --entrypoint python "$base" /tmp/probe.py >/dev/null
for file in probe.py probe.in tls.crt; do docker cp "$work/$file" "$probe:/tmp/$file"; done
docker start "$probe" >/dev/null
# Each time window below is held open until the probe has signed in inside it, so the result does not depend on how fast
# the runner is: the scripts' own docker calls wait right before re-encrypting and right before the final rollout.
wait_for_login() { # [SECONDS] -> a good sign-in later than now plus SECONDS
  local since
  since=$(date +%s)
  for _ in $(seq 120); do
    command docker logs "$probe" 2>/dev/null |
      awk -v after=$(( since + ${1:-2} )) '$2 == "ok" && $1 > after { found = 1 } END { exit !found }' && return 0
    sleep 1
  done
  echo 'Die Probe konnte sich nicht anmelden' >&2
  return 1
}
docker() {
  if [[ "$*" == *rotate-totp-key* ]]; then
    wait_for_login || return 1
    command docker "$@" || return
    : > "$work/rekeyed"
    return 0
  fi
  if [[ "${1:-} ${2:-}" == 'stack deploy' && -e "$work/rekeyed" ]]; then
    wait_for_login || return 1
    rm "$work/rekeyed"
  fi
  command docker "$@"
}
export probe work
export -f docker wait_for_login
wait_for_login
sleep 1
rotation_started=$(date +%s)
"$swarm/settings.sh" --rotate FLEET_TOTP_KEY --yes 2>&1 |
  while IFS= read -r line; do printf '%s %s\n' "$(date +%s)" "$line"; done | tee "$work/rotate.log"
wait_for_login 6
unset -f docker
docker exec "$probe" python -c 'open("/tmp/stop", "w")'
docker wait "$probe" >/dev/null
docker logs "$probe" > "$work/probe.log" 2>&1
cat "$work/probe.log"
# Start times of the tasks of this service, oldest first: the last two are the two rollouts of the change.
started=$(docker ps -a --filter "label=com.docker.swarm.service.name=${stack}_fleet" --format '{{.ID}}' |
  xargs docker inspect --format '{{.State.StartedAt}}' | sort | tail -n 2 | tr '\n' ' ')
rekeyed=$(awk '/Umgeschlüsselt/ { print $1; exit }' "$work/rotate.log")
docker run --rm -i --pull never --network none --entrypoint python "$base" -c '
import sys
from datetime import datetime

both_keys, new_key_only = (datetime.fromisoformat(v).timestamp() for v in sys.argv[3:5])
started, rekeyed = float(sys.argv[1]), float(sys.argv[2])
rows = [line.split() for line in sys.stdin if line.strip()]
assert all(len(r) == 3 and r[1] in ("ok", "down") for r in rows), "abgewiesene Anmeldung oder Fehler der Probe"
ok = [float(r[0]) for r in rows if r[1] == "ok"]
windows = {
    "vor dem Wechsel": [t for t in ok if t < started],
    "beide Schlüssel, Zeilen noch alt": [t for t in ok if both_keys < t < rekeyed],
    "zwischen Umschlüsseln und Rollout": [t for t in ok if rekeyed + 1 < t < new_key_only],
    "nach dem Wechsel": [t for t in ok if t > new_key_only + 5],
}
print({name: len(found) for name, found in windows.items()}, "down:", sum(r[1] == "down" for r in rows))
assert all(windows.values()), "ein Zeitfenster ohne erfolgreiche Anmeldung"
' "$rotation_started" "$rekeyed" $started < "$work/probe.log"

grep -qx "FLEET_TOTP_SECRET=${stack}_totp_v2" "$FLEET_SWARM_ENV"
if grep -q '^FLEET_TOTP_PREVIOUS_SECRET=' "$FLEET_SWARM_ENV"; then
  echo 'Der alte Schlüssel steht nach dem Wechsel noch in der Konfiguration' >&2
  exit 1
fi
[[ "$(secret_at fleet_totp_key)" == "${stack}_totp_v2" ]]
[[ -z "$(secret_at fleet_totp_key_previous)" ]]
if docker secret inspect "${stack}_totp_v1" >/dev/null 2>&1; then
  echo 'Das ersetzte TOTP-Secret blieb liegen' >&2
  exit 1
fi
# The first account signs in with its unchanged authenticator entry, under the new key.
printf '%s\n%s\n' "$smoke_password" "$provisioning_uri" |
  docker run --rm -i --pull never --add-host "fleet.test:$proxy_ip" "$base" python -c '
import re, ssl, sys
import httpx
import pyotp

password, provisioning_uri = sys.stdin.read().splitlines()
with httpx.Client(base_url="https://fleet.test", verify=ssl.create_default_context(cadata=sys.argv[1])) as client:
    page = client.get("/ui/login")
    pre_csrf = re.search(r"""name="pre_csrf" value="([^"]*)["]""", page.text)[1]
    answer = client.post("/ui/login", data={
        "username": "smoke-admin", "password": password, "pre_csrf": pre_csrf,
        "totp_code": pyotp.parse_uri(provisioning_uri).now(),
    })
    assert answer.status_code == 303, answer.status_code
' "$(cat "$work/tls.crt")"
verify_row

# Way back for installations from before the published port: the proxy stays
# on its dedicated overlay through override.yaml (docs/SWARM.md, "Rückweg").
docker network create --driver overlay --attachable "$network" >/dev/null
sed "s|^FLEET_PROXY_NETWORK=.*|FLEET_PROXY_NETWORK=$network|" "$FLEET_SWARM_ENV" > "$work/configured"
cat "$work/configured" > "$FLEET_SWARM_ENV"
if update --tag "$tag" --force; then
  echo 'FLEET_PROXY_NETWORK ohne override.yaml wurde akzeptiert' >&2
  exit 1
fi
cp "$swarm/override.example.yaml" "$FLEET_SWARM_OVERRIDE"
"$swarm/settings.sh" --check
update --tag "$tag" --force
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
  service="${stack}_fleet"
  running() { docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service"; }
  update_state() { docker service inspect --format '{{.UpdateStatus.State}}' "$service"; }
  # update.sh reports the failure as soon as Swarm starts to roll back (like the template); wait for its end.
  rolled_back() {
    local i
    for (( i=0; i<60; i++ )); do
      [[ "$(update_state)" == rollback_completed ]] && "$swarm/healthcheck.sh" && return 0
      sleep 2
    done
    return 1
  }

  echo '##### Update der bestehenden Installation'
  update --tag sha-0000002
  [[ "$(running)" == "$repo:sha-0000002" ]]
  grep -qx 'FLEET_IMAGE_TAG=sha-0000002' "$FLEET_SWARM_ENV"

  monitor 60
  # An image that does not start: Swarm rolls back, the env file keeps the old tag.
  echo '##### Rollback: ein Image, das nicht startet'
  if update --tag sha-0000003; then
    echo 'Ein ungeeignetes Image wurde akzeptiert' >&2
    exit 1
  fi
  rolled_back
  [[ "$(running)" == "$repo:sha-0000002" ]]
  grep -qx 'FLEET_IMAGE_TAG=sha-0000002' "$FLEET_SWARM_ENV"
  verify_row

  # A configuration-only rollback must fail even when the image is unchanged.
  printf 'UNSUPPORTED=fixture\n' | docker secret create "${stack}_alerts_broken" - >/dev/null
  set_env FLEET_ALERTS_SECRET "${stack}_alerts_broken"
  if update --tag sha-0000002 --force; then
    echo 'Ein ungeeignetes Alerts-Secret wurde akzeptiert' >&2
    exit 1
  fi
  rolled_back
  [[ "$(secret_at fleet_alerts)" == "${stack}_alerts_v1" ]]
  set_env FLEET_ALERTS_SECRET "${stack}_alerts_v1"
  verify_row

  if [[ "$database" == mariadb ]]; then
    # A wrong database password stops at the migration job; Fleet stays as it is.
    printf 'falsch' | docker secret create "${stack}_db_password_broken" - >/dev/null
    set_env DB_PASSWORD_SECRET "${stack}_db_password_broken"
    if update --tag sha-0000002 --force; then
      echo 'Ein falsches Datenbank-Passwort wurde akzeptiert' >&2
      exit 1
    fi
    [[ "$(secret_at db_password)" == "${stack}_db_password_v4" ]]
    set_env DB_PASSWORD_SECRET "${stack}_db_password_v4"
    "$swarm/healthcheck.sh"
    verify_row
  fi

  monitor 15
  # Update with a database migration, then back to the previous release (N-1: it runs on the newer database).
  has_table() {
    "$swarm/admin.sh" exec python -c '
import os
from sqlalchemy import inspect
from fleet.storage import create_engine_from_url
print(inspect(create_engine_from_url(os.environ["FLEET_DATABASE_URL"])).has_table("swarm_smoke_migration"))
'
  }
  [[ "$(has_table)" == False ]]
  echo '##### Update mit Migration, danach zurück auf den vorigen Stand'
  update --tag sha-0000004
  [[ "$(running)" == "$repo:sha-0000004" ]]
  [[ "$(has_table)" == True ]]
  if [[ "$database" == sqlite ]]; then
    "$swarm/admin.sh" exec sh -c 'ls /data/fleet.sqlite3.vor-*'
  fi
  verify_row

  # Typed in, not prepared as a file: a new versioned secret, the old one goes after the successful rollout.
  echo '##### settings.sh: Geheimnis neu eingeben, Rotation per versioniertem Namen'
  [[ "$("$swarm/admin.sh" exec cat /run/secrets/fleet_alerts)" == 'FLEET_ALERT_SMTP_PASSWORD=erste' ]]
  printf 'FLEET_ALERT_SMTP_PASSWORD=zweite\n' | "$swarm/settings.sh" --secret FLEET_ALERTS
  grep -qx "FLEET_ALERTS_SECRET=${stack}_alerts_v2" "$FLEET_SWARM_ENV"
  rotated=alerts_v1
  if [[ "$database" == mariadb ]]; then
    printf '%s\n' "$db_password_next" | "$swarm/settings.sh" --secret DB_PASSWORD
    grep -qx "DB_PASSWORD_SECRET=${stack}_db_password_v5" "$FLEET_SWARM_ENV"
    rotated="$rotated db_password_v4"
  fi
  update --tag sha-0000004 --force
  [[ "$(secret_at fleet_alerts)" == "${stack}_alerts_v2" ]]
  [[ "$("$swarm/admin.sh" exec cat /run/secrets/fleet_alerts)" == 'FLEET_ALERT_SMTP_PASSWORD=zweite' ]]
  for old in $rotated; do
    if docker secret inspect "${stack}_$old" >/dev/null 2>&1; then
      echo "Das ersetzte Secret ${stack}_$old blieb liegen" >&2
      exit 1
    fi
  done
  verify_row
  update --tag sha-0000002
  [[ "$(running)" == "$repo:sha-0000002" ]]
  [[ "$(has_table)" == True ]]
  "$swarm/healthcheck.sh"
  verify_row

  # The old calls still work and say what to use instead.
  echo '##### Alte Aufrufe'
  # Collected first: grep -q would close the pipe while update.sh still writes.
  "$swarm/update.sh" "$repo:sha-0000002" > "$work/legacy-update.log" 2>&1
  grep 'Hinweis' "$work/legacy-update.log"
  if [[ "$database" == mariadb ]]; then
    "$swarm/admin.sh" migrate "$repo:sha-0000002"
  else
    "$swarm/admin.sh" migrate "$repo:sha-0000002" "$work/legacy.sqlite3"
    [[ -s "$work/legacy.sqlite3" ]]
  fi
  "$swarm/healthcheck.sh"
  verify_row
fi

echo "$mode ($database) grün"
