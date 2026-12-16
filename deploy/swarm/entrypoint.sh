#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Not part of Todolino's template (its app reads DB_* and *_FILE secrets itself): Fleet only knows
# FLEET_DATABASE_URL, and its image stays unchanged by the deployment.
set -eu

# External MariaDB: stack.yaml sets DB_HOST/PORT/NAME/USER, only the
# password is a secret. URL.create escapes every character of it. The result
# replaces the SQLite default from stack.yaml.
if [ -n "${DB_HOST:-}" ]; then
  database_url=$(python -c '
import os, sys
from sqlalchemy.engine import URL
source = os.environ["DB_PASSWORD_FILE"]
entered = open(source).read().rstrip("\r\n")
print(URL.create("mysql+pymysql", username=os.environ["DB_USER"], password=entered,
    host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), database=os.environ["DB_NAME"],
    query={"charset": "utf8mb4"}).render_as_string(hide_password=False))
')
  export "FLEET_DATABASE_URL=$database_url"
  unset database_url
fi
# Services deployed before DB_HOST existed mount the whole URL. scripts/swarm-deploy.sh gives such a running
# service this entrypoint before it migrates, and Swarm may roll back to exactly that.
url_file=${FLEET_DATABASE_URL_FILE:-/run/secrets/fleet_database_url}
if [ -z "${DB_HOST:-}" ] && [ -f "$url_file" ]; then
  database_url=$(cat "$url_file")
  export "FLEET_DATABASE_URL=$database_url"
  unset database_url
fi
if [ "${1:-}" = db ]; then
  shift
  exec "$@"
fi

# One-shot job of the stack (scripts/swarm-deploy.sh), like Todolino's `migrate --yes`. A database that is newer
# than this image is the way back: migrations only add (N-1), so the old image runs on it and nothing is migrated.
# SQLite gets a snapshot next to the database before its schema changes.
if [ "${1:-}" = migrate ]; then
  exec python - <<'PY'
import os
import sqlite3
from datetime import datetime, timezone

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

from fleet.storage import _alembic_config, create_engine_from_url, upgrade

url = os.environ["FLEET_DATABASE_URL"]
script = ScriptDirectory.from_config(_alembic_config(url))
with create_engine_from_url(url).connect() as connection:
    actual = set(MigrationContext.configure(connection).get_current_heads())
if actual - {revision.revision for revision in script.walk_revisions()}:
    print("Datenbank ist neuer als dieses Image (Rückweg): keine Migration.")
elif actual == set(script.get_heads()):
    print("Datenbankschema ist aktuell.")
else:
    parsed = make_url(url)
    if actual and parsed.drivername.startswith("sqlite"):
        # With the time: a second attempt after a half-done migration must not overwrite the clean copy.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        snapshot = f"{parsed.database}.vor-{'-'.join(sorted(script.get_heads()))}-{stamp}"
        source, target = sqlite3.connect(parsed.database), sqlite3.connect(snapshot)
        with target:
            source.backup(target)
        source.close()
        target.close()
        print(f"Sicherung vor der Migration: {snapshot}")
    upgrade(url)
    print("Migration abgeschlossen.")
PY
fi

key_material=$(cat /run/secrets/fleet_totp_key)
export "FLEET_TOTP_KEY=$key_material"
unset key_material
# Only mounted while the TOTP key is being changed (settings.sh --rotate): the old one, Fleet only reads with it.
if [ -f /run/secrets/fleet_totp_key_previous ]; then
  key_material=$(cat /run/secrets/fleet_totp_key_previous)
  export "FLEET_TOTP_KEY_PREVIOUS=$key_material"
  unset key_material
fi
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    ''|'#'*) ;;
    FLEET_ALERT_SMTP_USER=*|FLEET_ALERT_SMTP_PASSWORD=*|FLEET_ALERT_WEBHOOK_URLS=*)
      export "${line%%=*}=${line#*=}" ;;
    *) echo 'Unbekannter Eintrag im Fleet-Alerts-Secret.' >&2; exit 1 ;;
  esac
done < /run/secrets/fleet_alerts

if [ "${1:-}" = serve ]; then
  # Only start when the schema is not behind the image (a newer schema is the way back, see above).
  python - <<'PY'
import os
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fleet.storage import _alembic_config, create_engine_from_url
from fleet.totp_crypto import load_totp_key

load_totp_key(os.environ["FLEET_TOTP_KEY"])
url = os.environ["FLEET_DATABASE_URL"]
script = ScriptDirectory.from_config(_alembic_config(url))
with create_engine_from_url(url).connect() as connection:
    actual = set(MigrationContext.configure(connection).get_current_heads())
ahead = actual - {revision.revision for revision in script.walk_revisions()}
if not ahead and actual != set(script.get_heads()):
    raise SystemExit("Datenbankschema ist älter als das Fleet-Image: update.sh ausführen (migriert).")
PY
  # Fleet itself validates proxy peers for session and rate-limit logic.
  set -- uvicorn fleet.app:app --host 0.0.0.0 --port 8000 --no-proxy-headers
fi
exec "$@"
