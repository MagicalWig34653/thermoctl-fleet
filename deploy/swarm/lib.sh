#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Shared helpers for deploy/swarm/*.sh and scripts/swarm-deploy.sh. Source this file, do not execute it.
# Template: Todolino deploy/swarm/lib.sh. The registry helpers, find_newest_sha_tag and running_backend_tag are
# taken over unchanged (names, image and FOLLOW_TAG adapted).
# Deviations, with reason:
#   - FOLLOW_TAG latest: Fleet's CI pushes `latest` and `sha-<commit>`, there is no `edge`.
#   - resolve_image pins the digest (repo:tag@sha256): Fleet deployed digests before, a moved tag must not change
#     what runs.
#   - read_env parses ./.env instead of sourcing it: installations from before hold unquoted values with spaces
#     (FLEET_WEBAUTHN_RP_NAME), which sourcing would execute. ./.env in the project folder is the server rulebook
#     (ENV-WURZEL); deploy/swarm/stack.env from before is still read.
#   - wait_for_rollout also waits for the running container to carry this rollout's revision: with one replica and
#     stop-first the old healthy task must not count as success.
#   - no pinned service / placement: Fleet's data volume ties it to one manager (FLEET_NODE_ID).

swarm_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPT_DIR=${SCRIPT_DIR:-$swarm_dir}
project_dir=$(cd "$swarm_dir/../.." && pwd)
declare -F say >/dev/null || say() { printf '%s\n' "$*"; }
declare -F die >/dev/null || die() { echo "$*" >&2; exit 1; }
fail() { die "$*"; }
# shellcheck source-path=SCRIPTDIR source=secrets.sh
. "$swarm_dir/secrets.sh"

# ---------------------------------------------------------------- missing input
# Every message says what is missing, where, and what to do next. It never prints a value from the file.

# An option given without its value (or with an empty one).
need_value() { # SCRIPT OPTION WHAT VALUE
  [[ -z "${4:-}" ]] || return 0
  printf 'Fehler: Nach %s fehlt %s.\nOrt: Aufruf von %s\nNächster Schritt: den Befehl mit dem Wert hinter %s wiederholen; alle Optionen zeigt %s --help.\n' \
    "$2" "$3" "$1" "$2" "$1" >&2
  exit 64
}

missing_env_file() { # PATH
  die "Die Datei mit der Konfiguration gibt es nicht.
Ort: $1
Nächster Schritt: den Pfad prüfen. Stimmt er: bei einer neuen Installation deploy/swarm/setup.sh ausführen, sonst die Datei aus der Sicherung zurücklegen."
}

# A value the env file (env_file) must have.
require_setting() { # KEY VALUE
  [[ -z "$2" ]] || return 0
  local what next set file=$env_file stack=${FLEET_STACK:-fleet}
  # Absolute and quoted: the named command has to work from any folder.
  [[ $file == /* ]] || file="$PWD/$file"
  set="$(printf '%q --env %q' "$swarm_dir/settings.sh" "$file") --set"
  case "$1" in
    FLEET_STACK)
      what='der Name des Swarm-Stacks'
      next="den Namen mit 'docker stack ls' nachsehen, dann: $set FLEET_STACK=<Name>" ;;
    FLEET_NODE_ID)
      what='die ID des Swarm-Managers, auf dem die Daten liegen'
      next="auf diesem Manager 'docker info --format {{.Swarm.NodeID}}' ausführen und die Zeile FLEET_NODE_ID=<ID> in die Datei schreiben." ;;
    FLEET_TOTP_SECRET)
      what='der Name des Docker-Secrets mit dem Schlüssel für die Anmeldecodes'
      next="den Namen mit 'docker secret ls' nachsehen (meist ${stack}_totp_v1), dann: $set FLEET_TOTP_SECRET=<Name>
Kein neues Secret anlegen: mit einem neuen Schlüssel gilt keine Anmeldung mit Code mehr." ;;
    FLEET_ALERTS_SECRET)
      what='der Name des Docker-Secrets für die Alarm-Zugänge'
      next="den Namen mit 'docker secret ls' nachsehen (meist ${stack}_alerts_v1), dann: $set FLEET_ALERTS_SECRET=<Name>" ;;
    FLEET_PROXY_NETWORK)
      what="der Name des Proxy-Netzes, das $override_file verlangt"
      next="den Namen mit 'docker network ls' nachsehen, dann: $set FLEET_PROXY_NETWORK=<Name>
Läuft der Proxy über den veröffentlichten Port, stattdessen $override_file löschen." ;;
  esac
  die "In der Konfiguration fehlt $1: $what.
Ort: $file
Nächster Schritt: $next
Fehlt mehr als eine Angabe, ergänzt deploy/swarm/setup.sh die Datei in einem Zug."
}

# Optional, untracked: attaches an existing proxy overlay (override.example.yaml).
override_file=${FLEET_SWARM_OVERRIDE:-"$swarm_dir/override.yaml"}
database_url=sqlite:////data/fleet.sqlite3

# Sets env_file: FLEET_SWARM_ENV, else ./.env in the project folder; the old deploy/swarm/stack.env with a hint.
default_env_file() {
  env_file=${FLEET_SWARM_ENV:-"$project_dir/.env"}
  local old_settings="$swarm_dir/stack.env"
  if [[ -z "${FLEET_SWARM_ENV:-}" && -e "$old_settings" ]]; then
    [[ ! -e "$env_file" ]] ||
      die "Sowohl $env_file als auch $old_settings vorhanden. Gültig ist nur ./.env: die alte deploy/swarm/stack.env abgleichen und entfernen."
    echo "Hinweis: Konfiguration aus $old_settings, bitte nach ./.env umziehen: cd $project_dir && mv deploy/swarm/stack.env .env (docs/SWARM.md)." >&2
    env_file=$old_settings
  fi
}

# Value of KEY in env_file (one surrounding pair of quotes removed).
env_value() {
  local value
  value=$(sed -n "s/^$1=//p" "$env_file" | tail -n 1)
  case "$value" in \"*\"|\'*\') value="${value:1:${#value}-2}" ;; esac
  printf '%s' "$value"
}

# Exports every KEY=VALUE of env_file; nothing is executed. Empty values stay unset.
read_env() {
  [[ -f "$env_file" ]] || missing_env_file "$env_file"
  unset DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD_SECRET FLEET_DATABASE_SECRET PUBLISHED_PORT \
    FLEET_PROXY_NETWORK FLEET_IMAGE_TAG FLEET_IMAGE_REF FLEET_TOTP_PREVIOUS_SECRET
  local line key value
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in ''|'#'*) continue ;; esac
    [[ "$line" == *=* ]] || die "Ungültige Zeile in $env_file."
    key=${line%%=*}; value=${line#*=}
    [[ "$key" =~ ^(FLEET_|DB_|PUBLISHED_PORT$|CHECK_NETWORK$)[A-Z0-9_]*$ ]] || continue
    case "$value" in \"*\"|\'*\') value="${value:1:${#value}-2}" ;; esac
    if [[ -n "$value" ]]; then export "$key=$value"; else unset "$key"; fi
  done < "$env_file"
}

# The pin Fleet gives base stations: sha256: and the SHA-256 of the leaf certificate the public address serves now.
# Prints nothing when the address does not answer. Only a proposal: whoever runs setup.sh confirms it.
cert_fingerprint_of() { # https://host[:port]
  local rest host port der hash
  rest=${1#https://}; rest=${rest%%/*}; host=${rest%%:*}; port=443
  [[ "$rest" != *:* ]] || port=${rest##*:}
  der=$(mktemp)
  # shellcheck disable=SC2064
  trap "rm -f -- '$der'" RETURN
  local bounded=()
  ! command -v timeout >/dev/null 2>&1 || bounded=(timeout 10)
  "${bounded[@]+"${bounded[@]}"}" openssl s_client -connect "$host:$port" -servername "$host" </dev/null 2>/dev/null |
    openssl x509 -outform DER > "$der" 2>/dev/null || true
  [[ -s "$der" ]] || return 0
  hash=$(openssl dgst -sha256 -r < "$der" | awk '{ print $1 }')
  [[ ! "$hash" =~ ^[0-9a-f]{64}$ ]] || printf 'sha256:%s' "$hash"
}

valid_name() { [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; }

# 0 = acceptable, otherwise the reason in DB_ERR.
valid_db_value() { # KEY VALUE
  DB_ERR=''
  case "$1" in
    DB_HOST)
      [[ "$2" =~ ^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?$ ]] || DB_ERR='Hostname oder IPv4-Adresse, ohne Port'
      [[ "$2" != localhost && "$2" != 127.* ]] || DB_ERR='localhost ist im Container nicht der Datenbankserver; dessen Adresse angeben' ;;
    DB_PORT) [[ "$2" =~ ^[1-9][0-9]{0,4}$ && "$2" -le 65535 ]] || DB_ERR='Port 1 bis 65535' ;;
    DB_NAME|DB_USER) [[ "$2" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$ ]] || DB_ERR='Name aus Buchstaben, Ziffern, _ . -' ;;
  esac
  [[ -z "$DB_ERR" ]]
}

# External MariaDB: DB_HOST set = MariaDB, empty = SQLite in the data volume. Installations from before keep the
# whole URL in FLEET_DATABASE_SECRET until update.sh takes it over.
external_database() { [[ -n "${DB_HOST:-}${FLEET_DATABASE_SECRET:-}" ]]; }

local_node() {
  local manager node
  read -r manager node <<< "$(docker info --format '{{.Swarm.ControlAvailable}} {{.Swarm.NodeID}}')"
  [[ "$manager" == true && -n "$node" ]] || die 'Ein lokaler Swarm-Manager ist erforderlich.'
  printf '%s\n' "$node"
}

# Everything that can be checked without docker; stops with the reason.
check_values() {
  local key
  for key in FLEET_STACK FLEET_NODE_ID FLEET_TOTP_SECRET FLEET_ALERTS_SECRET; do
    require_setting "$key" "${!key:-}"
  done
  valid_name "$FLEET_STACK" || die 'Ungültiger Stack-Name.'
  if [[ -n "${PUBLISHED_PORT:-}" ]] && ! [[ "$PUBLISHED_PORT" =~ ^[1-9][0-9]{0,4}$ && "$PUBLISHED_PORT" -le 65535 ]]; then
    die 'PUBLISHED_PORT muss eine Portnummer von 1 bis 65535 sein.'
  fi
  if [[ -n "${DB_HOST:-}" ]]; then
    [[ -z "${FLEET_DATABASE_SECRET:-}" ]] ||
      die 'DB_HOST und das alte FLEET_DATABASE_SECRET sind beide gesetzt. update.sh übernimmt das URL-Secret selbst: dafür von Hand eingetragene DB_*-Zeilen entfernen.'
    export DB_PORT=${DB_PORT:-3306} DB_NAME=${DB_NAME:-fleet} DB_USER=${DB_USER:-fleet}
    export DB_PASSWORD_SECRET=${DB_PASSWORD_SECRET:-$(db_secret_default "$FLEET_STACK")}
    for key in DB_HOST DB_PORT DB_NAME DB_USER; do
      valid_db_value "$key" "${!key}" || die "$key ungültig: $DB_ERR"
    done
  fi
}

check_node() {
  local here
  here=$(local_node)
  [[ "$here" == "$FLEET_NODE_ID" ]] ||
    die "Dieser Rechner ist der Manager $here, die Daten liegen auf dem Manager $FLEET_NODE_ID. Skript dort ausführen; docker node ls zeigt die Manager."
}

# The proxy overlay is optional. An installation that names one needs override.yaml, otherwise the proxy would
# silently lose its route after the next update.
check_override() {
  if [[ -z "${FLEET_PROXY_NETWORK:-}" ]]; then
    # An overlay file that names the network cannot work without it.
    # With its own fallback (:-name) it can.
    ! grep -Eqs '^[^#]*\$\{FLEET_PROXY_NETWORK(\}|:?\?)' "$override_file" || require_setting FLEET_PROXY_NETWORK ''
    return 0
  fi
  [[ -f "$override_file" ]] ||
    die "FLEET_PROXY_NETWORK ist gesetzt, aber $override_file fehlt. cp $swarm_dir/override.example.yaml $override_file (docs/SWARM.md, Rückweg) oder FLEET_PROXY_NETWORK leeren."
  [[ "$(docker network inspect --format '{{.Driver}} {{.Scope}}' "$FLEET_PROXY_NETWORK")" == 'overlay swarm' ]] ||
    die 'Das Proxy-Overlay muss im Swarm bereits vorhanden sein.'
}

# Environment of an existing installation, for admin.sh and healthcheck.sh.
load_settings() {
  default_env_file
  read_env
  check_values
  check_node
  service="${FLEET_STACK}_fleet"
  volume="${FLEET_STACK}_data"
}

# ---------------------------------------------------------------- image and registry (template)
# Image repository from stack.yaml (x-image-repository; the image itself is the pinned FLEET_IMAGE).
stack_image_base() {
  sed -n 's/^x-image-repository: *\(ghcr\.io\/[^ ]*\).*/\1/p' "$swarm_dir/stack.yaml"
}

ACCEPT='application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'

registry_token() {
  curl -fsS "https://ghcr.io/token?service=ghcr.io&scope=repository:${REPO}:pull" | sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
}
# Digest of a tag (empty when the tag does not exist).
digest_of() {
  curl -fsSI -H "Authorization: Bearer $TOKEN" -H "Accept: $ACCEPT" "https://ghcr.io/v2/${REPO}/manifests/$1" 2>/dev/null \
    | tr -d '\r' | awk 'tolower($1)=="docker-content-digest:" {print $2}'
}
# Config JSON of the image of a tag (with its labels; for a multi-arch index the first amd64/arm64 image); fails when it cannot be read.
image_config_of() {
  local index manifest config
  index="$(curl -fsS -H "Authorization: Bearer $TOKEN" -H "Accept: $ACCEPT" "https://ghcr.io/v2/${REPO}/manifests/$1")" || return 1
  manifest="$(printf '%s' "$index" | tr -d '\n ' | grep -o '"digest":"sha256:[0-9a-f]*","size":[0-9]*,"platform":{"architecture":"\(amd64\|arm64\)"' | head -1 | grep -o 'sha256:[0-9a-f]*' || true)"
  if [ -n "$manifest" ]; then
    index="$(curl -fsS -H "Authorization: Bearer $TOKEN" -H "Accept: $ACCEPT" "https://ghcr.io/v2/${REPO}/manifests/${manifest}")" || return 1
  fi
  config="$(printf '%s' "$index" | tr -d '\n ' | grep -o '"config":{[^}]*}' | grep -o 'sha256:[0-9a-f]*' | head -1 || true)"
  [ -n "$config" ] || return 1
  curl -fsSL -H "Authorization: Bearer $TOKEN" "https://ghcr.io/v2/${REPO}/blobs/${config}"
}
# Commit in an image config (label org.opencontainers.image.revision); empty when there is none.
revision_in_config() {
  printf '%s' "$1" | grep -o '"org.opencontainers.image.revision":"[0-9a-f]*"' | head -1 | sed 's/.*:"\([0-9a-f]*\)"/\1/' || true
}
# Commit the image of a tag was built from; empty when it cannot be read.
revision_of() {
  local config
  config="$(image_config_of "$1")" || return 1
  revision_in_config "$config"
}

# Sets TAG to the newest sha-<commit> tag (the one whose digest equals FOLLOW_TAG, default latest).
# Needs REPO and curl; prints progress through say.
find_newest_sha_tag() {
  local FOLLOW_TAG="${FOLLOW_TAG:-latest}" candidate
  TAG=""
  say "Registry: ghcr.io, Repository ${REPO}"
  read -r TOKEN <<< "$(registry_token)" || true; [ -n "$TOKEN" ] || die "could not get a registry token (is the package public?)"
  FOLLOW_DIGEST="$(digest_of "$FOLLOW_TAG")"; [ -n "$FOLLOW_DIGEST" ] || die "tag '${FOLLOW_TAG}' not found on ghcr.io"
  say "${FOLLOW_TAG} = ${FOLLOW_DIGEST}"
  REVISION="$(revision_of "$FOLLOW_TAG" || true)"
  if [ -n "$REVISION" ]; then
    candidate="sha-${REVISION:0:7}"
    if [ "$(digest_of "$candidate")" = "$FOLLOW_DIGEST" ]; then TAG="$candidate"; say "${FOLLOW_TAG} wurde aus Commit ${REVISION:0:7} gebaut -> ${candidate} (geprüft)"; fi
  fi
  if [ -z "$TAG" ]; then
    say "Kein geprüftes Tag über das Label gefunden, vergleiche alle sha-Tags (langsam bei vielen Images) ..."
    TAGS="$(curl -fsS -H "Authorization: Bearer $TOKEN" "https://ghcr.io/v2/${REPO}/tags/list?n=1000" | grep -o '"sha-[0-9a-f]*"' | tr -d '"' || true)"
    [ -n "$TAGS" ] || die "no sha- tags found"
    for candidate in $TAGS; do
      if [ "$(digest_of "$candidate")" = "$FOLLOW_DIGEST" ]; then TAG="$candidate"; say "  ${candidate} matches ${FOLLOW_TAG}"; break; fi
    done
  fi
  [ -n "$TAG" ] || die "no sha- tag matches ${FOLLOW_TAG} (${FOLLOW_DIGEST}); pass --tag explicitly"
}

# Prints the reference to deploy for a tag or full reference, pulled and pinned to its digest.
# FLEET_SWARM_LOCAL_IMAGES=1 (smoke tests): the local image as it is, no registry.
resolve_image() {
  local requested=$1 repository output digest
  repository=$(stack_image_base)
  [[ "$requested" == */* || "$requested" == *:* || "$requested" == *@* ]] || requested="$repository:$requested"
  if [[ "${FLEET_SWARM_LOCAL_IMAGES:-0}" == 1 ]]; then
    docker image inspect "$requested" >/dev/null || return
    printf '%s\n' "$requested"
    return
  fi
  [[ "$requested" == "$repository":* || "$requested" == "$repository"@sha256:* ]] ||
    die "Nur Images aus $repository (Tag oder SHA256-Digest)."
  output=$(docker pull "$requested") || return
  printf '%s\n' "$output" >&2
  if [[ "$requested" == *@sha256:* ]]; then printf '%s\n' "$requested"; return; fi
  digest=$(awk '/^Digest: / { print $2 }' <<< "$output")
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die 'Kein Fleet-Registry-Digest gefunden.'
  printf '%s@%s\n' "$requested" "$digest"
}

service_image() {
  docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service"
}

# Tag of the image a service runs now (digest and repository cut off); empty when the service does not exist.
running_backend_tag() {
  local image
  image="$(docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$1" 2>/dev/null)" || return 0
  image="${image%%@*}"
  case "$image" in *:*) printf '%s' "${image##*:}" ;; esac
}

local_task() {
  docker ps --quiet --filter "label=com.docker.swarm.service.name=$service" --filter status=running
}

healthy_task() {
  local task
  task=$(local_task)
  [[ -n "$task" && "$task" != *$'\n'* ]] &&
    [[ "$(docker inspect --format '{{.State.Health.Status}}' "$task" 2>/dev/null)" == healthy ]]
}

# Waits until the rolling update of a service finished and its healthy container carries rollout revision $3;
# dies on rollback or timeout. FLEET_ROLLOUT_REV_FILE is written by scripts/swarm-deploy.sh.
wait_for_rollout() {
  local service="$1" limit="${2:-600}" revision="${3:-}" waited=0 last="" ustate now task seen
  while :; do
    ustate="$(docker service inspect "$service" --format '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}' 2>/dev/null || true)"
    now="update=${ustate:-none}"
    if [ "$now" != "$last" ]; then say "$now"; last="$now"; fi
    case "$ustate" in
      completed|"")
        if healthy_task; then
          task=$(local_task)
          seen=$(docker inspect --format '{{index .Config.Labels "org.thermoctl-fleet.rollout"}}' "$task" 2>/dev/null || true)
          if [ -z "$revision" ] || [ "$seen" = "$revision" ]; then say "Rollout abgeschlossen."; break; fi
        fi ;;
      paused|rollback_started|rollback_completed|rollback_paused)
        docker service inspect "$service" --format '{{.UpdateStatus.Message}}' >&2 || true
        docker service ps "$service" --no-trunc --format '{{.Name}} {{.CurrentState}} {{.Error}}' | head -n 6 >&2 || true
        die "rollout did not succeed (${ustate}); Swarm rolls back automatically" ;;
    esac
    [ "$waited" -lt "$limit" ] || die "rollout did not finish within ${limit}s (see: docker service ps ${service})"
    sleep 3; waited=$((waited + 3))
  done
}

# ---------------------------------------------------------------- database
# Connection check as in the template: throwaway mariadb container, `select 1`, optional CHECK_NETWORK. The
# password goes through the environment of the docker client, never through arguments.
# The client's English notes about its own options say nothing to the reader; real errors pass.
mariadb_noise() { grep -v -e '^WARNING: option --ssl-verify-server-cert' || true; }
database_check() { # PASSWORD
  local net_args=()
  [[ -z "${CHECK_NETWORK:-}" ]] || net_args=(--network "$CHECK_NETWORK")
  MYSQL_PWD="$1" docker run --rm "${net_args[@]+"${net_args[@]}"}" -e MYSQL_PWD mariadb:12.3 \
    mariadb -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" -N -e 'select 1' "$DB_NAME" >/dev/null 2> >(mariadb_noise >&2)
}

# Creates the database and its user as the MariaDB administrator (a throwaway container, the SQL goes in through
# stdin, so no password shows up in a process list). The new password is hex only, so it needs no quoting.
database_provision() { # ADMIN_PASSWORD NEW_PASSWORD
  local net_args=()
  [[ -z "${CHECK_NETWORK:-}" ]] || net_args=(--network "$CHECK_NETWORK")
  # shellcheck disable=SC2016 # the backticks are SQL identifier quotes, nothing to expand
  printf 'CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4;\nCREATE USER IF NOT EXISTS '"'%s'@'%%'"' IDENTIFIED BY '"'%s'"';\nGRANT ALL PRIVILEGES ON `%s`.* TO '"'%s'@'%%'"';\n' \
    "$DB_NAME" "$DB_USER" "$2" "$DB_NAME" "$DB_USER" |
    MYSQL_PWD="$1" docker run --rm -i "${net_args[@]+"${net_args[@]}"}" -e MYSQL_PWD mariadb:12.3 \
      mariadb -h "$DB_HOST" -P "$DB_PORT" -u "${DB_ADMIN_USER}" >/dev/null 2> >(mariadb_noise >&2)
}

# The subnet of Docker's ingress network: from Fleet's side that is where requests over the published port come from.
ingress_subnet() {
  docker network inspect ingress --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | awk 'NF { print $1; exit }'
}

# Default name of the password secret, analog to Todolino's todo_db_password. Another stack name keeps its own, so two
# stacks in one swarm never share a password. A name already in ./.env stays.
db_secret_default() {
  case "$1" in fleet|thermoctl-fleet) echo thermoctl_fleet_db_password ;; *) echo "$1_db_password" ;; esac
}
free_db_secret_name() { # the default name, or the first unused _vN of it
  local base name n
  base=$(db_secret_default "$FLEET_STACK"); name=$base
  for (( n=2; n<100; n++ )); do
    docker secret inspect "$name" >/dev/null 2>&1 || break
    name="${base}_v$n"
  done
  echo "$name"
}
free_secret_name() { # kind -> first unused ${FLEET_STACK}_<kind>_vN
  local n
  for (( n=1; n<1000; n++ )); do
    docker secret inspect "${FLEET_STACK}_$1_v$n" >/dev/null 2>&1 || break
  done
  echo "${FLEET_STACK}_$1_v$n"
}

# Guard for a first setup without an env file: nothing of an existing installation may be overwritten.
stack_problem() {
  if docker service inspect "${1}_fleet" >/dev/null 2>&1; then
    echo 'Der Stack läuft bereits. Die zugehörige ./.env im Projektordner wiederherstellen.'
  elif ! docker secret inspect "${1}_totp_v1" >/dev/null 2>&1 && docker volume inspect "${1}_data" >/dev/null 2>&1; then
    echo "Zum bestehenden Volume fehlt das TOTP-Secret ${1}_totp_v1. Originalschlüssel wiederherstellen."
  fi
}

require_sqlite() {
  external_database || return 0
  die "$1 gilt nur für SQLite. Bei externer MariaDB mit mariadb-dump sichern und wiederherstellen (docs/SWARM.md)."
}

data_run() {
  local image=$1
  shift
  docker run --rm -i --pull never --network none --user 10001:10001 \
    --mount "type=volume,source=$volume,target=/data" -e "FLEET_DATABASE_URL=$database_url" \
    --entrypoint python "$image" "$@"
}

# A changed PUBLISHED_PORT takes this node's firewall rule along (deploy/swarm/firewall.sh). Before the rollout the
# rule closes old and new port, so neither is open in between; only a good rollout drops the old one.
firewall_widen() {
  local firewall="$SCRIPT_DIR/firewall.sh" port="${PUBLISHED_PORT:-28000}" proxy old
  proxy="$("$firewall" proxy)"
  [[ -n "$proxy" ]] || return 0 # no rule on this node: nothing to move
  old="$("$firewall" port)"
  [[ ",$old," != *",$port,"* ]] || return 0
  "$firewall" apply --proxy "$proxy" --port "$old,$port" ||
    die "Die Firewall-Regel ließ sich nicht auf Port $port erweitern; nichts ausgerollt. Als root ausführen: deploy/swarm/firewall.sh apply --proxy $proxy --port $old,$port"
  echo "Auf allen weiteren Swarm-Knoten ebenfalls ausführen: deploy/swarm/firewall.sh apply --proxy <Proxy> --port $port"
}
firewall_narrow() {
  local firewall="$SCRIPT_DIR/firewall.sh" port="${PUBLISHED_PORT:-28000}" proxy
  proxy="$("$firewall" proxy)"
  [[ -n "$proxy" && "$("$firewall" port)" != "$port" ]] || return 0
  "$firewall" apply --proxy "$proxy" --port "$port" ||
    echo "WARNUNG: die Firewall-Regel nennt noch den alten Port. Nachholen: deploy/swarm/firewall.sh apply --proxy $proxy --port $port" >&2
}
