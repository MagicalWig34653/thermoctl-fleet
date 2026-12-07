#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only

db_scripts_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

project_dir="$(cd "$db_scripts_dir/.." && pwd)"
compose_dir="$project_dir/deploy/compose"

# Settings live in ./.env in the project folder (server rulebook ENV-WURZEL,
# COMPOSE). Until the next release the old deploy/compose/.env keeps working
# with a hint; both files at once is ambiguous and stops. compose.yaml reads
# the same file through FLEET_ENV_FILE.
# Resolved on first use only: deploy/swarm/admin.sh sources this file for the
# SQLite helpers and never touches Compose. Later calls reuse compose_env, so
# the hint appears once per script run.
compose_env=
resolve_compose_env() {
  [[ -z "$compose_env" ]] || return 0
  local env_file="$project_dir/.env" old_settings="$compose_dir/.env"
  if [[ -e "$old_settings" ]]; then
    if [[ -e "$env_file" ]]; then
      echo "Both $env_file and $old_settings exist. Only ./.env counts: reconcile and remove the old deploy/compose/.env." >&2
      return 1
    fi
    echo "Hinweis: settings read from $old_settings, bitte nach ./.env umziehen: cd $project_dir && mv deploy/compose/.env .env (docs/BETRIEB.md)." >&2
    env_file=$old_settings
  fi
  compose_env=$env_file
}

compose() {
  resolve_compose_env || return 1
  FLEET_ENV_FILE=$compose_env docker compose --env-file "$compose_env" -f "$compose_dir/compose.yaml" "$@"
}

prepare_volume() {
  # The image runs as UID 10001. A new named volume is initially owned by root.
  compose run --rm -T --no-deps --pull never --user 0:0 fleet sh -ec \
    'chown 10001 /data && chmod 0700 /data'
}

sqlite_container() {
  compose run --rm -T --no-deps --pull never fleet python "$@"
}

sqlite_transfer() {
  local program
  program=$(cat <<'PY'
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

prefix = "sqlite:///"
url = os.environ["FLEET_DATABASE_URL"]
path = Path(url.removeprefix(prefix))
if not url.startswith(prefix) or not path.is_absolute() or "?" in url or "#" in url:
    sys.exit("Backup and restore require an absolute SQLite file URL.")

os.umask(0o077)
with tempfile.TemporaryDirectory() as work:
    snapshot = Path(work) / "snapshot.sqlite3"
    if sys.argv[1] == "backup":
        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(snapshot)) as target,
        ):
            source.backup(target)
        with snapshot.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
    else:
        with snapshot.open("wb") as stream:
            shutil.copyfileobj(sys.stdin.buffer, stream)
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as source:
            if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                sys.exit("SQLite snapshot failed integrity_check.")
            has_table = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
            ).fetchone()
            if not has_table or not source.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone():
                sys.exit("SQLite snapshot has no Fleet migration revision.")
            with closing(sqlite3.connect(path)) as target:
                source.backup(target)
PY
  )
  sqlite_container -c "$program" "$1"
}

save_snapshot() (
  set -e
  umask 077
  local snapshot=$1 temp
  temp=$(mktemp -- "$(dirname -- "$snapshot")/.fleet-backup.XXXXXX")
  trap 'rm -f -- "$temp"' EXIT
  sqlite_transfer backup </dev/null > "$temp"
  ln -- "$temp" "$snapshot"
  printf 'Fleet database snapshot saved to %s\n' "$snapshot"
)
