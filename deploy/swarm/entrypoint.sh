#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
set -eu

# External MariaDB: stack.mariadb.yaml sets DB_HOST/PORT/NAME/USER, only the
# password is a secret. URL.create escapes every character of it. The result
# replaces the SQLite default from stack.yaml. DB_PASSWORD_FILE=- reads stdin
# (connection check of setup.sh and update.sh).
if [ -n "${DB_HOST:-}" ]; then
  database_url=$(python -c '
import os, sys
from sqlalchemy.engine import URL
source = os.environ["DB_PASSWORD_FILE"]
entered = (sys.stdin.read() if source == "-" else open(source).read()).rstrip("\r\n")
print(URL.create("mysql+pymysql", username=os.environ["DB_USER"], password=entered,
    host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), database=os.environ["DB_NAME"],
    query={"charset": "utf8mb4"}).render_as_string(hide_password=False))
')
  export "FLEET_DATABASE_URL=$database_url"
  unset database_url
fi
if [ "${1:-}" = db ]; then
  shift
  exec "$@"
fi

key_material=$(cat /run/secrets/fleet_totp_key)
export "FLEET_TOTP_KEY=$key_material"
unset key_material
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    ''|'#'*) ;;
    FLEET_ALERT_SMTP_USER=*|FLEET_ALERT_SMTP_PASSWORD=*|FLEET_ALERT_WEBHOOK_URLS=*)
      export "${line%%=*}=${line#*=}" ;;
    *) echo 'Unbekannter Eintrag im Fleet-Alerts-Secret.' >&2; exit 1 ;;
  esac
done < /run/secrets/fleet_alerts

if [ "${1:-}" = serve ]; then
  # Only start with the expected schema. Image rollback cannot undo a migration.
  python - <<'PY'
import os
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fleet.storage import _alembic_config, create_engine_from_url
from fleet.totp_crypto import load_totp_key

load_totp_key(os.environ["FLEET_TOTP_KEY"])
url = os.environ["FLEET_DATABASE_URL"]
expected = set(ScriptDirectory.from_config(_alembic_config(url)).get_heads())
with create_engine_from_url(url).connect() as connection:
    actual = set(MigrationContext.configure(connection).get_current_heads())
if actual != expected:
    raise SystemExit("Datenbankschema passt nicht zum Fleet-Image. Wartungsmigration erforderlich.")
PY
  # Fleet itself validates proxy peers for session and rate-limit logic.
  set -- uvicorn fleet.app:app --host 0.0.0.0 --port 8000 --no-proxy-headers
fi
exec "$@"
