#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only

swarm_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
project_dir=$(cd "$swarm_dir/../.." && pwd)
fail() { echo "$*" >&2; exit 1; }

# Settings live in ./.env in the project folder, the root of the deploy
# checkout (server rulebook ENV-WURZEL, docs/SWARM.md). Until the next
# release an installation that still has the old deploy/swarm/stack.env keeps
# working with a hint; both files at once is ambiguous and stops.
env_file=${FLEET_SWARM_ENV:-"$project_dir/.env"}
old_settings="$swarm_dir/stack.env"
if [[ -z "${FLEET_SWARM_ENV:-}" && -e "$old_settings" ]]; then
  [[ ! -e "$env_file" ]] ||
    fail "Sowohl $env_file als auch $old_settings vorhanden. Gültig ist nur ./.env: die alte deploy/swarm/stack.env abgleichen und entfernen."
  echo "Hinweis: Konfiguration aus $old_settings, bitte nach ./.env umziehen: cd $project_dir && mv deploy/swarm/stack.env .env (docs/SWARM.md)." >&2
  env_file=$old_settings
fi
# Optional, untracked: attaches an existing proxy overlay (override.example.yaml).
override_file=${FLEET_SWARM_OVERRIDE:-"$swarm_dir/override.yaml"}
database_url=sqlite:////data/fleet.sqlite3

valid_name() { [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; }

local_node() {
  local manager node
  read -r manager node <<< "$(docker info --format '{{.Swarm.ControlAvailable}} {{.Swarm.NodeID}}')"
  [[ "$manager" == true && -n "$node" ]] || fail 'Ein lokaler Swarm-Manager ist erforderlich.'
  printf '%s\n' "$node"
}

check_proxy() {
  [[ "$(docker network inspect --format '{{.Driver}} {{.Scope}}' "$1")" == 'overlay swarm' ]] ||
    fail 'Das Proxy-Overlay muss im Swarm bereits vorhanden sein.'
}

# The proxy overlay is optional (docs/SWARM.md, "Proxy-Overlay"). An
# installation that names one needs override.yaml, otherwise the proxy would
# silently lose its route to the Fleet alias after the next update.
check_override() {
  [[ -n "${FLEET_PROXY_NETWORK:-}" ]] || return 0
  [[ -f "$override_file" ]] ||
    fail "FLEET_PROXY_NETWORK ist gesetzt, aber $override_file fehlt. cp $swarm_dir/override.example.yaml $override_file (docs/SWARM.md, Rückweg) oder FLEET_PROXY_NETWORK leeren."
  check_proxy "$FLEET_PROXY_NETWORK"
}

load_settings() {
  [[ -f "$env_file" ]] || fail "Fehlende Konfiguration: $env_file"
  local line key
  while IFS= read -r line || [[ -n "$line" ]]; do
    key=${line%%=*}
    case "$line" in
      ''|'#'*) continue ;;
      *=*) ;;
      *) fail 'Ungültige Zeile in der Swarm-Konfiguration.' ;;
    esac
    case "$key" in
      FLEET_IMAGE_REF|FLEET_STACK|FLEET_NODE_ID|FLEET_PROXY_NETWORK|FLEET_TOTP_SECRET|FLEET_ALERTS_SECRET|PUBLISHED_PORT|\
      FLEET_PUBLIC_URL|FLEET_CERT_FINGERPRINT|FLEET_UI_TRUSTED_PROXIES|\
      FLEET_WEBAUTHN_ORIGIN|FLEET_WEBAUTHN_RP_ID|FLEET_WEBAUTHN_RP_NAME|\
      FLEET_ALERT_SMTP_HOST|FLEET_ALERT_SMTP_PORT|FLEET_ALERT_SMTP_FROM|\
      FLEET_ALERT_SMTP_TO|FLEET_ALERT_SMTP_TLS_MODE|FLEET_DATABASE_SECRET)
        if [[ -n "${line#*=}" ]]; then export "$key=${line#*=}"; else unset "$key"; fi ;;
      *) fail "Unbekannter Konfigurationsschlüssel: $key" ;;
    esac
  done < "$env_file"
  : "${FLEET_IMAGE_REF:?}" "${FLEET_STACK:?}" "${FLEET_NODE_ID:?}"
  : "${FLEET_TOTP_SECRET:?}" "${FLEET_ALERTS_SECRET:?}"
  valid_name "$FLEET_STACK" || fail 'Ungültiger Stack-Name.'
  if [[ -n "${FLEET_PROXY_NETWORK:-}" ]] && ! valid_name "$FLEET_PROXY_NETWORK"; then
    fail 'Ungültiger Netzwerkname in FLEET_PROXY_NETWORK.'
  fi
  if [[ -n "${PUBLISHED_PORT:-}" ]] &&
    ! [[ "$PUBLISHED_PORT" =~ ^[1-9][0-9]{0,4}$ && "$PUBLISHED_PORT" -le 65535 ]]; then
    fail 'PUBLISHED_PORT muss eine Portnummer von 1 bis 65535 sein.'
  fi
  local here
  here=$(local_node)
  [[ "$here" == "$FLEET_NODE_ID" ]] ||
    fail "Dieser Rechner ist der Manager $here, die Daten liegen auf dem Manager $FLEET_NODE_ID. Skript dort ausführen; docker node ls zeigt die Manager."
  service="${FLEET_STACK}_fleet"
  volume="${FLEET_STACK}_data"
}

# Why a first installation of this stack must not go ahead (empty = it may).
stack_problem() {
  if docker service inspect "${1}_fleet" >/dev/null 2>&1; then
    echo 'Der Stack läuft bereits. Die zugehörige ./.env im Projektordner wiederherstellen.'
  elif ! docker secret inspect "${1}_totp_v1" >/dev/null 2>&1 && docker volume inspect "${1}_data" >/dev/null 2>&1; then
    echo "Zum bestehenden Volume fehlt das TOTP-Secret ${1}_totp_v1. Originalschlüssel wiederherstellen."
  fi
}

# Optional external MariaDB (docs/SWARM.md, "Externe MariaDB"): the Docker
# secret named in FLEET_DATABASE_SECRET holds the complete
# FLEET_DATABASE_URL. Without it Fleet uses SQLite in the data volume.
external_database() { [[ -n "${FLEET_DATABASE_SECRET:-}" ]]; }

require_sqlite() {
  external_database || return 0
  fail "$1 gilt nur für SQLite. Bei externer MariaDB mit mariadb-dump sichern und wiederherstellen (docs/SWARM.md)."
}

resolve_image() {
  local requested=$1 repository=ghcr.io/magicalwig34653/thermoctl-fleet output digest
  if [[ "${FLEET_SWARM_LOCAL_IMAGES:-0}" == 1 ]]; then
    docker image inspect "$requested" >/dev/null || return
    printf '%s\n' "$requested"
    return
  fi
  if [[ "$requested" =~ ^(sha-[0-9a-f]{7,40}|[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?)$ ]]; then
    requested="$repository:$requested"
  fi
  if [[ "$requested" == "$repository"@sha256:* && "${requested#*@sha256:}" =~ ^[0-9a-f]{64}$ ]]; then
    docker pull "$requested" >&2 || return
    printf '%s\n' "$requested"
    return
  fi
  [[ "$requested" == "$repository":* && "${requested##*:}" =~ ^(sha-[0-9a-f]{7,40}|[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?)$ ]] ||
    fail 'Vollständige Version, sha-Tag oder SHA256-Digest des Fleet-Images angeben.'
  output=$(docker pull "$requested") || return
  printf '%s\n' "$output" >&2
  digest=$(awk '/^Digest: / { print $2 }' <<< "$output")
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Kein Fleet-Registry-Digest gefunden.'
  printf '%s@%s\n' "$repository" "$digest"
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

# Rollout revision the running container was started with (service label
# org.thermoctl-fleet.rollout, set by stack.yaml). Directly after `stack
# deploy` the old container can still run, healthy, with the previous one.
running_revision() {
  docker inspect --format '{{index .Config.Labels "org.thermoctl-fleet.rollout"}}' "$(local_task)"
}

service_image() {
  docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' "$service"
}

data_run() {
  local image=$1
  shift
  docker run --rm -i --pull never --network none --user 10001:10001 \
    --mount "type=volume,source=$volume,target=/data" -e "FLEET_DATABASE_URL=$database_url" \
    --entrypoint python "$image" "$@"
}

migrate() {
  data_run "$1" -c 'import os; from fleet.storage import upgrade; upgrade(os.environ["FLEET_DATABASE_URL"])' </dev/null
}
