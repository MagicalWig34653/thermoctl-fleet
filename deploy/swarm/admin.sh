#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -Eeuo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"
# shellcheck source-path=SCRIPTDIR/../.. source=scripts/db-common.sh
source "$swarm_dir/../../scripts/db-common.sh"

load_settings
docker volume inspect "$volume" >/dev/null
mode=${1:-}
if [[ $# -gt 0 ]]; then shift; fi

sqlite_container() { data_run "$image" "$@"; }

maintenance_image() {
  if image=$(service_image 2>/dev/null); then
    docker image inspect "$image" >/dev/null || image=$(resolve_image "$image")
  else
    image=$(resolve_image "$FLEET_IMAGE_REF")
  fi
}

stop_fleet() {
  if ! docker service inspect "$service" >/dev/null 2>&1; then
    [[ -z "$(local_task)" ]] || fail 'Fleet läuft noch. Daten bleiben unverändert.'
    return
  fi
  docker service scale --detach=true "$service=0"
  local active state states
  for (( attempt=0; attempt<45; attempt++ )); do
    states=$(docker service ps --format '{{.CurrentState}}' "$service")
    active=0
    while IFS= read -r state; do
      case "$state" in
        ''|Complete\ *|Shutdown\ *|Failed\ *|Rejected\ *|Remove\ *) ;;
        *) active=1 ;;
      esac
    done <<< "$states"
    if (( active == 0 )) && [[ -z "$(local_task)" ]]; then return 0; fi
    sleep 2
  done
  fail 'Fleet läuft noch. Daten bleiben unverändert.'
}

require_stopped() {
  [[ "$(docker service inspect --format '{{.Spec.Mode.Replicated.Replicas}}' "$service")" == 0 &&
     -z "$(local_task)" ]] || fail 'Vor der Migration Fleet mit admin.sh stop anhalten.'
}

# MariaDB: the backup is mariadb-dump (docs/SWARM.md); here only the schema.
migrate_external() {
  [[ $# == 1 ]] || fail 'Aufruf bei MariaDB: admin.sh migrate IMAGE_REF (vorher mit mariadb-dump sichern, docs/SWARM.md)'
  [[ -n "${DB_HOST:-}" ]] || fail 'Erst update.sh ausführen: es übernimmt das alte URL-Secret.'
  require_stopped
  local pass=${SETUP_DB_PASSWORD:-} new_image
  if [[ -z "$pass" ]]; then
    [[ -t 0 ]] || fail 'Ohne Terminal das Passwort in SETUP_DB_PASSWORD übergeben.'
    IFS= read -r -s -p 'Datenbank-Passwort (verdeckt): ' pass
    echo
  fi
  new_image=$(resolve_image "$1")
  database_run "$new_image" "$pass" upgrade
  echo 'Migration abgeschlossen. Fleet bleibt bis update.sh gestoppt.'
}

case "$mode" in
  exec)
    [[ $# -gt 0 ]] || fail 'Aufruf: admin.sh exec COMMAND [ARGUMENTE]'
    healthy_task || fail 'Ein gesunder Fleet-Task ist erforderlich.'
    tty=()
    if [[ -t 0 && -t 1 ]]; then tty=(-t); fi
    docker exec -i "${tty[@]}" "$(local_task)" /bin/sh /fleet-entrypoint.sh "$@"
    ;;
  stop)
    [[ $# == 0 ]] || fail 'Aufruf: admin.sh stop'
    stop_fleet
    ;;
  backup)
    require_sqlite 'admin.sh backup'
    [[ $# == 1 && ! -e "$1" && ! -L "$1" ]] || fail 'Aufruf: admin.sh backup NEUE_SNAPSHOT_DATEI'
    maintenance_image
    save_snapshot "$1"
    ;;
  restore)
    require_sqlite 'admin.sh restore'
    [[ $# == 2 && "$1" == --replace && -f "$2" && -r "$2" && -s "$2" ]] ||
      fail 'Aufruf: admin.sh restore --replace SNAPSHOT_DATEI'
    maintenance_image
    stop_fleet
    trap 'echo "Restore fehlgeschlagen. Fleet bleibt gestoppt." >&2' ERR
    sqlite_transfer restore < "$2"
    echo 'DB wiederhergestellt. Fleet bleibt gestoppt. Erst Dateien zurückspielen, dann update.sh.'
    ;;
  migrate)
    if external_database; then
      migrate_external "$@"
      exit 0
    fi
    [[ $# == 2 && ! -e "$2" && ! -L "$2" ]] ||
      fail 'Aufruf: admin.sh migrate IMAGE_REF NEUE_SNAPSHOT_DATEI'
    require_stopped
    new_image=$(resolve_image "$1")
    # Snapshot first, with the image that matches the current schema; a
    # failed snapshot (set -e) stops before anything is migrated.
    maintenance_image
    save_snapshot "$2"
    migrate "$new_image"
    echo 'Migration abgeschlossen. Fleet bleibt bis update.sh gestoppt.'
    ;;
  *)
    fail 'Aufruf: admin.sh exec|stop|backup|restore|migrate ...'
    ;;
esac
