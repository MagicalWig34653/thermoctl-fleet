#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

[[ $# == 1 && ( "$1" == amd64 || "$1" == arm64 ) ]] || {
  echo 'Usage: tools/swarm-check.sh amd64|arm64 (requires a disposable Swarm)' >&2
  exit 2
}
cd "$(dirname "$0")/.."
arch=$1
base="fleet-smoke:$arch-base"
next="fleet-smoke:$arch-next"
broken="fleet-smoke:$arch-broken"
docker build --platform "linux/$arch" -f docker/Dockerfile.fleet -t "$base" .
[[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$base")" == "linux/$arch" ]]
printf 'FROM %s\nLABEL org.opencontainers.image.title="Fleet update fixture"\n' "$base" |
  docker build --platform "linux/$arch" -t "$next" -
printf 'FROM %s\nUSER root\nRUN rm /usr/local/bin/uvicorn\n' "$next" |
  docker build --platform "linux/$arch" -t "$broken" -
# The next release with one more (additive) migration, for update and way back.
migrated="fleet-smoke:$arch-migrated"
printf 'FROM %s\nUSER root\nRUN python /dev/stdin <<"PY"\n%s\nPY\nUSER fleet\n' "$next" 'from alembic.script import ScriptDirectory
from pathlib import Path
from fleet.storage import _alembic_config
script = ScriptDirectory.from_config(_alembic_config("sqlite://"))
Path(script.versions, "ffff_swarm_smoke.py").write_text(f"""import time

import sqlalchemy as sa
from alembic import op

revision = "ffffsmoke0001"
down_revision = "{script.get_current_head()}"
branch_labels = depends_on = None


def upgrade():
    # Longer than the image healthcheck tolerates (about 70 s): the migration job must survive it.
    time.sleep(100)
    op.create_table("swarm_smoke_migration", sa.Column("id", sa.Integer, primary_key=True))


def downgrade():
    op.drop_table("swarm_smoke_migration")
""")' | docker build --platform "linux/$arch" -t "$migrated" -
# SQLite and MariaDB at the same time: both mostly wait for Swarm, and each run has its own stack and port.
update_path() { # DATABASE PORT, every line of the output names the database
  FLEET_E2E_DB=$1 FLEET_E2E_PORT=$2 tools/swarm-e2e.sh update "$base" "$next" "$broken" "$migrated" 2>&1 |
    sed -u "s/^/[$1] /"
}
update_path sqlite 28000 &
sqlite=$!
update_path mariadb 28001 &
mariadb=$!
failed=0
wait "$sqlite" || failed=1
wait "$mariadb" || failed=1
exit "$failed"
