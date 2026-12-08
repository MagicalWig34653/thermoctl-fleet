#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"

[[ $# -le 1 ]] || fail 'Aufruf: update.sh [IMAGE_REF]'

# Installations from before keep the whole URL in one Docker secret. Docker
# never hands a secret back, so a short-lived service mounts it and Fleet's own
# image splits it into DB_HOST/PORT/NAME/USER and the password. ./.env changes
# only after the database accepted these values; the old secret stays.
take_over_database_url() {
  local import="${FLEET_STACK}_db-import" task='' attempt parts pass key tmp
  docker secret inspect "$FLEET_DATABASE_SECRET" >/dev/null
  echo "Übernehme das URL-Secret $FLEET_DATABASE_SECRET in DB_HOST, DB_PORT, DB_NAME, DB_USER und ein Passwort-Secret."
  docker service rm "$import" >/dev/null 2>&1 || true
  # shellcheck disable=SC2064 # expand now: import is local
  trap "docker service rm '$import' >/dev/null 2>&1 || true" EXIT
  docker service create --detach --quiet --name "$import" --no-resolve-image --with-registry-auth \
    --constraint "node.id==$FLEET_NODE_ID" --restart-condition none \
    --secret "source=$FLEET_DATABASE_SECRET,target=url" --entrypoint sleep "$FLEET_IMAGE" 600 >/dev/null
  for (( attempt=0; attempt<45; attempt++ )); do
    task=$(docker ps --quiet --filter "label=com.docker.swarm.service.name=$import" --filter status=running)
    [[ -z "$task" ]] || break
    sleep 2
  done
  [[ -n "$task" ]] || fail "Hilfsdienst $import ist nicht gestartet. Nichts geändert."

  parts=$(docker exec "$task" python -c '# url-parts
from pathlib import Path
from sqlalchemy.engine import make_url
url = make_url(Path("/run/secrets/url").read_text().strip())
extra = {k for k, v in url.query.items() if (k, v) != ("charset", "utf8mb4")}
if (url.drivername not in ("mysql+pymysql", "mariadb+pymysql") or extra
        or not (url.host and url.database and url.username and url.password)):
    raise SystemExit("Übernehmbar ist nur mysql+pymysql mit Server, Datenbank, Benutzer, Passwort "
                     "und höchstens charset=utf8mb4 (kein TLS).")
print(url.host, url.port or 3306, url.database, url.username, sep="\n")
') || fail 'Das URL-Secret lässt sich nicht übernehmen. Nichts geändert.'
  { read -r DB_HOST; read -r DB_PORT; read -r DB_NAME; read -r DB_USER; } <<< "$parts"
  # The trailing x keeps $(...) from eating characters of the password.
  pass=$(docker exec "$task" python -c '# url-password
from pathlib import Path
from sqlalchemy.engine import make_url
print(make_url(Path("/run/secrets/url").read_text().strip()).password, end="x")
')
  pass=${pass%x}
  for key in DB_HOST DB_PORT DB_NAME DB_USER; do
    valid_db_value "$key" "${!key}" || fail "$key aus dem URL-Secret ist ungültig: $DB_ERR. Nichts geändert."
  done
  export DB_HOST DB_PORT DB_NAME DB_USER
  database_run "$FLEET_IMAGE" "$pass" check ||
    fail 'Mit den Werten aus dem URL-Secret ist die Datenbank nicht erreichbar. Nichts geändert.'

  export DB_PASSWORD_SECRET; DB_PASSWORD_SECRET=$(free_secret_name db_password)
  printf '%s' "$pass" | docker secret create "$DB_PASSWORD_SECRET" - >/dev/null
  cp -p -- "$env_file" "$env_file.vor-db-umstellung"
  tmp=$(umask 077 && mktemp "$env_file.XXXXXX")
  {
    grep -Ev '^(FLEET_DATABASE_SECRET|DB_HOST|DB_PORT|DB_NAME|DB_USER|DB_PASSWORD_SECRET)=' "$env_file"
    printf '%s=%s\n' DB_HOST "$DB_HOST" DB_PORT "$DB_PORT" DB_NAME "$DB_NAME" DB_USER "$DB_USER" \
      DB_PASSWORD_SECRET "$DB_PASSWORD_SECRET"
  } > "$tmp"
  mv -- "$tmp" "$env_file"
  docker service rm "$import" >/dev/null
  trap - EXIT
  unset FLEET_DATABASE_SECRET
  echo "Übernommen. Vorherige Konfiguration: $env_file.vor-db-umstellung; das alte Secret bleibt erhalten."
}
load_settings
check_override
docker volume inspect "$volume" >/dev/null
docker secret inspect "$FLEET_TOTP_SECRET" "$FLEET_ALERTS_SECRET" >/dev/null
FLEET_IMAGE=$(resolve_image "${1:-$FLEET_IMAGE_REF}")
export FLEET_IMAGE
[[ -z "${FLEET_DATABASE_SECRET:-}" ]] || take_over_database_url
compose_files=("$swarm_dir/stack.yaml")
if external_database; then
  docker secret inspect "$DB_PASSWORD_SECRET" >/dev/null
  compose_files+=("$swarm_dir/stack.mariadb.yaml")
fi
[[ ! -f "$override_file" ]] || compose_files+=("$override_file")

# Before anything changes: what the new image brings compared to the running one (a fresh install has none).
# shellcheck source-path=SCRIPTDIR/../.. source=scripts/changes.sh
source "$project_dir/scripts/changes.sh"
running_image=$(service_image 2>/dev/null || true)
[[ -z "$running_image" ]] || show_whats_new "$FLEET_IMAGE" "$running_image" || true

revision=$(openssl dgst -sha256 "$swarm_dir/entrypoint.sh" | awk '{print substr($NF,1,16)}')
export FLEET_ENTRYPOINT_CONFIG="${FLEET_STACK}_entry_$revision"
if ! docker config inspect "$FLEET_ENTRYPOINT_CONFIG" >/dev/null 2>&1; then
  docker config create "$FLEET_ENTRYPOINT_CONFIG" "$swarm_dir/entrypoint.sh" >/dev/null
fi

# Compare a revision of the whole rollout so a config-only rollback is also
# reported as failure when its image remained the same.
FLEET_ROLLOUT_REV=$(
  { cat "$env_file"; cat "${compose_files[@]}"; printf '\n%s\n%s\n' "$FLEET_IMAGE" "$FLEET_ENTRYPOINT_CONFIG"; } |
    openssl dgst -sha256 | awk '{print $NF}'
)
export FLEET_ROLLOUT_REV
docker stack deploy --detach=true "${compose_files[@]/#/--compose-file=}" \
  --resolve-image never --with-registry-auth "$FLEET_STACK"
for (( attempt=0; attempt<90; attempt++ )); do
  status=$(docker service inspect --format \
    '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{else}}initial{{end}} {{.Spec.TaskTemplate.ContainerSpec.Image}} {{index .Spec.TaskTemplate.ContainerSpec.Labels "org.thermoctl-fleet.rollout"}}' "$service")
  read -r state image deployed_revision <<< "$status"
  case "$state" in
    paused|rollback_paused) fail "$service: $state. Task-Logs prüfen." ;;
    initial|completed|rollback_completed)
      if healthy_task; then
        [[ "$image" == "$FLEET_IMAGE" && "$deployed_revision" == "$FLEET_ROLLOUT_REV" ]] ||
          fail "$service: Rückfall abgeschlossen, gesund mit $image."
        # The spec is new, but the healthy container may still be the old
        # one: success only once the NEW task runs and is healthy.
        if [[ "$(running_revision)" == "$FLEET_ROLLOUT_REV" ]]; then
          echo "$service: gesund mit $image."
          exit 0
        fi
      fi ;;
  esac
  sleep 2
done
fail "$service: kein gesundes Ergebnis innerhalb von 180 Sekunden. Task-Logs prüfen."
