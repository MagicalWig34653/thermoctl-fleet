"""Swarm operation scripts against a stand-in `docker` (cross review PR #4).

`tools/swarm-e2e.sh` runs the real thing against a disposable Swarm in CI.
These tests run the real `deploy/swarm/update.sh` and `admin.sh` against a
small `docker` stub that models what matters here: after `docker stack
deploy` the service *spec* already names the new image and rollout revision,
while the *running container* is still the old one until Swarm replaces it.
"""

from __future__ import annotations

import os
import pty
import select
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.changes_support import CHANGES_LABEL, REVISION_LABEL, typical_history

ROOT = Path(__file__).resolve().parent.parent
SWARM = ROOT / "deploy" / "swarm"
BASH = shutil.which("bash") or "/bin/bash"
OLD_REVISION = "old-revision"
NEW_IMAGE = "fleet-new:1"
# Everything that breaks a naively built URL or a shell line.
DB_PASSWORD = "p@ss:/%#?!$&+= x;|<>*'\"\\`[]"
URL_PASSWORD = "alt p@ss:/%#$(x)"

# One stub for every `docker` call the scripts make. State lives in $STUB
# (files), behaviour is chosen with environment variables:
#   STUB_NEW_AFTER   number of wait-loop rounds after which the running
#                    container carries the new revision; `never` = it never does
#   STUB_SPEC        `new` (default) or `old`: what the service spec says
#                    (`old` = Swarm rolled the stack back)
#   STUB_LABEL       `missing` = the running container has no rollout label
#   STUB_TASK        `none` = no running container (service scaled to 0)
#   STUB_BACKUP_FAIL `1` = the snapshot run fails
#   STUB_RESTORE_FAIL `1` = the restore run fails
#   STUB_DB_FAIL     `1` = the MariaDB connection/migration run fails
#   STUB_URL_FAIL    `1` = the old database URL cannot be split into DB_* values
DOCKER_STUB = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB/calls.log"
args="$*"
case "$1" in
  info) echo "true NODE1" ;;
  node) echo "manager-1" ;;
  network) echo "overlay swarm" ;;
  config) ;;
  image)
    # `image inspect --format '{{index .Config.Labels "<label>"}}' REF`: the
    # labels of an image come from $STUB/labels/<ref with / : @ as _>.<label>.
    if [[ "$2" == inspect && "$args" == *Config.Labels* ]]; then
      label=${args#*Config.Labels \"}; label=${label%%\"*}
      ref=${*: -1}
      cat "$STUB/labels/${ref//[\/:@]/_}.$label" 2>/dev/null || true
    fi ;;
  volume) [[ "$2" == inspect && "${STUB_NO_VOLUME:-0}" == 1 ]] && exit 1 ;;
  secret)
    # STUB_FRESH_SECRETS=1: secrets of the stack "t" exist only once created.
    case "$2" in
      create)
        [[ "${STUB_SECRET_FAIL:-0}" == 1 ]] && exit 1
        cat > "$STUB/secret_$3" ;;
      inspect)
        [[ "${STUB_FRESH_SECRETS:-0}" == 1 && "$3" == t_* && ! -f "$STUB/secret_$3" ]] && exit 1 ;;
    esac ;;
  stack)
    printf '%s' "${PUBLISHED_PORT-unset}" > "$STUB/published_port"
    printf '%s|%s|%s|%s|%s' "${DB_HOST-}" "${DB_PORT-}" "${DB_NAME-}" "${DB_USER-}" \
      "${DB_PASSWORD_SECRET-}" > "$STUB/db_env"
    printf '%s' "$FLEET_ROLLOUT_REV" > "$STUB/deployed_revision"
    printf '%s' "$FLEET_IMAGE" > "$STUB/deployed_image"
    ;;
  service)
    case "$args" in
      "service inspect "[!-]*) [[ "${STUB_NO_SERVICE:-0}" == 1 ]] && exit 1 ;;
      *UpdateStatus*)
        echo $(( $(cat "$STUB/polls" 2>/dev/null || echo 0) + 1 )) > "$STUB/polls"
        if [[ "${STUB_SPEC:-new}" == old ]]; then
          echo "completed old-image $STUB_OLD_REVISION"
        else
          echo "completed $(cat "$STUB/deployed_image") $(cat "$STUB/deployed_revision")"
        fi ;;
      *Replicated.Replicas*) echo 0 ;;
      *ContainerSpec.Image*) echo "${STUB_LIVE_IMAGE:-old-image}" ;;
    esac ;;
  ps)
    [[ "${STUB_TASK:-}" == none ]] && exit 0
    echo task1 ;;
  inspect)
    case "$args" in
      *Health.Status*) echo healthy ;;
      *'.Config.Labels "org.thermoctl-fleet.rollout"'*)
        polls=$(cat "$STUB/polls")
        if [[ "${STUB_LABEL:-}" == missing ]]; then
          echo ""
        elif [[ "${STUB_SPEC:-new}" == old ]]; then
          echo "$STUB_OLD_REVISION"
        elif [[ "${STUB_NEW_AFTER:-0}" != never ]] && (( polls > STUB_NEW_AFTER )); then
          cat "$STUB/deployed_revision"
        else
          echo "$STUB_OLD_REVISION"
        fi ;;
    esac ;;
  exec)
    case "$args" in
      *url-parts*)
        [[ "${STUB_URL_FAIL:-0}" == 1 ]] && { echo "Adresse mit Zusätzen" >&2; exit 1; }
        printf 'db.test\n3307\nfleetdb\nfleetuser\n' ;;
      *url-password*) printf '%sx' "$STUB_URL_PASSWORD" ;;
    esac ;;
  run)
    last=${*: -1}
    case "$args" in
      *DB_PASSWORD_FILE=-*)
        cat > "$STUB/db_password"
        printf 'RUN db host=%s port=%s name=%s user=%s %s\n' "$DB_HOST" "$DB_PORT" "$DB_NAME" \
          "$DB_USER" "$(grep -o 'database-[a-z]*' <<< "$args" | head -1)" >> "$STUB/calls.log"
        if [[ "${STUB_DB_FAIL:-0}" == 1 ]]; then
          echo "Datenbank nicht nutzbar: (1045)" >&2; exit 1
        fi ;;
      *"fleet.storage import upgrade"*) echo "RUN migrate" >> "$STUB/calls.log" ;;
      *)
        if [[ "$last" == restore ]]; then
          echo "RUN restore" >> "$STUB/calls.log"
          [[ "${STUB_RESTORE_FAIL:-0}" == 1 ]] && { echo "snapshot ungueltig" >&2; exit 1; }
        fi
        if [[ "$last" == backup ]]; then
          echo "RUN backup" >> "$STUB/calls.log"
          [[ "${STUB_BACKUP_FAIL:-0}" == 1 ]] && { echo "snapshot kaputt" >&2; exit 1; }
          echo SNAPSHOT-BYTES
        fi ;;
    esac ;;
  *) echo "unerwarteter docker-Aufruf: $args" >&2; exit 99 ;;
esac
exit 0
"""


@pytest.fixture
def stub(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "stub"
    bin_dir = tmp_path / "bin"
    state.mkdir()
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(DOCKER_STUB)
    docker.chmod(0o755)
    sleep = bin_dir / "sleep"
    sleep.write_text("#!/bin/sh\n")
    sleep.chmod(0o755)
    env_file = tmp_path / "stack.env"
    env_file.write_text(
        "FLEET_IMAGE_REF=fleet-new:1\nFLEET_STACK=t\nFLEET_NODE_ID=NODE1\n"
        "FLEET_TOTP_SECRET=totp\nFLEET_ALERTS_SECRET=alerts\n"
    )
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB": str(state),
        # setup.sh wants a MariaDB unless told otherwise; empty = SQLite.
        "SETUP_DB_HOST": "",
        "STUB_URL_PASSWORD": URL_PASSWORD,
        "STUB_OLD_REVISION": OLD_REVISION,
        "FLEET_SWARM_ENV": str(env_file),
        "FLEET_SWARM_OVERRIDE": str(tmp_path / "override.yaml"),
        "FLEET_SWARM_LOCAL_IMAGES": "1",
    }


def _run(script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(SWARM / script), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB"]) / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


# ---------------------------------------------------------------------------
# update.sh: success only for the NEW task
# ---------------------------------------------------------------------------


def test_update_waits_until_the_new_task_runs(stub: dict[str, str]) -> None:
    # Right after `stack deploy` the spec is already new but the old container
    # is still healthy; that is not a successful update.
    stub["STUB_NEW_AFTER"] = "3"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "gesund mit" in result.stdout
    assert int((Path(stub["STUB"]) / "polls").read_text()) == 4, "old task counted as success"


def test_update_fails_when_only_the_old_task_ever_runs(stub: dict[str, str]) -> None:
    stub["STUB_NEW_AFTER"] = "never"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "kein gesundes Ergebnis" in result.stderr
    assert "gesund mit" not in result.stdout


def test_update_accepts_a_task_that_is_already_the_new_one(stub: dict[str, str]) -> None:
    # Re-running an unchanged update must stay a cheap success.
    stub["STUB_NEW_AFTER"] = "0"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert int((Path(stub["STUB"]) / "polls").read_text()) == 1


def test_update_fails_when_the_running_container_has_no_rollout_label(
    stub: dict[str, str],
) -> None:
    # An old container from before the label existed must never count as the
    # new task (and must not wait forever: the 180 s limit ends it).
    stub["STUB_LABEL"] = "missing"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "kein gesundes Ergebnis" in result.stderr
    assert "gesund mit" not in result.stdout


def test_update_reports_a_completed_rollback_as_failure(stub: dict[str, str]) -> None:
    stub["STUB_SPEC"] = "old"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "Rückfall abgeschlossen" in result.stderr


# ---------------------------------------------------------------------------
# admin.sh migrate: a snapshot first, always
# ---------------------------------------------------------------------------


def test_migrate_saves_a_snapshot_before_it_migrates(stub: dict[str, str], tmp_path: Path) -> None:
    snapshot = tmp_path / "vor-migration.sqlite3"
    stub["STUB_TASK"] = "none"
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE, str(snapshot))
    assert result.returncode == 0, result.stderr
    assert snapshot.read_text().strip() == "SNAPSHOT-BYTES"
    runs = [line for line in _calls(stub) if line.startswith("RUN ")]
    assert runs == ["RUN backup", "RUN migrate"]


def test_migrate_requires_a_snapshot_path(stub: dict[str, str]) -> None:
    stub["STUB_TASK"] = "none"
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE)
    assert result.returncode != 0
    assert "NEUE_SNAPSHOT_DATEI" in result.stderr
    assert not any(line.startswith("RUN ") for line in _calls(stub))


def test_migrate_rejects_extra_arguments(stub: dict[str, str], tmp_path: Path) -> None:
    stub["STUB_TASK"] = "none"
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE, str(tmp_path / "s"), "zuviel")
    assert result.returncode != 0
    assert "NEUE_SNAPSHOT_DATEI" in result.stderr
    assert not any(line.startswith("RUN ") for line in _calls(stub))


def test_migrate_refuses_an_existing_snapshot_file(stub: dict[str, str], tmp_path: Path) -> None:
    snapshot = tmp_path / "alt.sqlite3"
    snapshot.write_text("nicht überschreiben")
    stub["STUB_TASK"] = "none"
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE, str(snapshot))
    assert result.returncode != 0
    assert snapshot.read_text() == "nicht überschreiben"
    assert not any(line.startswith("RUN ") for line in _calls(stub))


def test_migrate_does_not_run_when_the_snapshot_fails(stub: dict[str, str], tmp_path: Path) -> None:
    snapshot = tmp_path / "vor-migration.sqlite3"
    stub["STUB_TASK"] = "none"
    stub["STUB_BACKUP_FAIL"] = "1"
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE, str(snapshot))
    assert result.returncode != 0
    assert not snapshot.exists()
    runs = [line for line in _calls(stub) if line.startswith("RUN ")]
    assert "RUN migrate" not in runs


def test_migrate_still_requires_a_stopped_fleet(stub: dict[str, str], tmp_path: Path) -> None:
    result = _run("admin.sh", stub, "migrate", NEW_IMAGE, str(tmp_path / "s.sqlite3"))
    assert result.returncode != 0
    assert "admin.sh stop" in result.stderr
    assert not any(line.startswith("RUN ") for line in _calls(stub))


# ---------------------------------------------------------------------------
# admin.sh restore: a failure inside sqlite_transfer still reports the ERR trap
# ---------------------------------------------------------------------------


def test_restore_failure_reports_that_fleet_stays_stopped(
    stub: dict[str, str], tmp_path: Path
) -> None:
    snapshot = tmp_path / "snap.sqlite3"
    snapshot.write_text("bytes")
    stub["STUB_TASK"] = "none"
    stub["STUB_RESTORE_FAIL"] = "1"
    result = _run("admin.sh", stub, "restore", "--replace", str(snapshot))
    assert result.returncode != 0
    assert result.stderr.count("Restore fehlgeschlagen. Fleet bleibt gestoppt.") == 1
    assert "DB wiederhergestellt" not in result.stdout


# ---------------------------------------------------------------------------
# External MariaDB: DB_HOST/PORT/NAME/USER in ./.env, only the password as a
# Docker secret, no TLS (card E92F438A). DB_HOST empty = SQLite.
# ---------------------------------------------------------------------------


def _env_text(env: dict[str, str]) -> str:
    return Path(env["FLEET_SWARM_ENV"]).read_text()


def _fresh_install(env: dict[str, str]) -> None:
    Path(env["FLEET_SWARM_ENV"]).unlink()
    env["STUB_NO_SERVICE"] = "1"
    env["STUB_NO_VOLUME"] = "1"
    env["STUB_FRESH_SECRETS"] = "1"


def _entrypoint_url(env: dict[str, str], stdin: str) -> str:
    """Run the real entrypoint.sh in `db` mode and return the URL it builds."""
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        ["/bin/sh", str(SWARM / "entrypoint.sh"), "db", "python", "-c",
         "import os; print(os.environ['FLEET_DATABASE_URL'], end='')"],
        env={
            "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
            "DB_HOST": "db.test",
            "DB_PORT": "3307",
            "DB_NAME": "fleetdb",
            "DB_USER": "fleetuser",
        }
        | env,
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize("source", ["stdin", "secret"])
def test_entrypoint_builds_a_database_url_that_keeps_every_character(
    tmp_path: Path, source: str
) -> None:
    from sqlalchemy.engine import make_url

    if source == "stdin":
        url = _entrypoint_url({"DB_PASSWORD_FILE": "-"}, DB_PASSWORD)
    else:
        secret = tmp_path / "db_password"
        secret.write_text(DB_PASSWORD + "\n")  # an editor's final newline
        url = _entrypoint_url({"DB_PASSWORD_FILE": str(secret)}, "")
    parsed = make_url(url)
    assert parsed.password == DB_PASSWORD
    assert (parsed.drivername, parsed.username, parsed.host, parsed.port, parsed.database) == (
        "mysql+pymysql", "fleetuser", "db.test", 3307, "fleetdb",
    )
    assert dict(parsed.query) == {"charset": "utf8mb4"}  # no TLS parameters


def test_mariadb_overlay_passes_the_fields_and_only_the_password_secret() -> None:
    import yaml

    overlay = yaml.safe_load((SWARM / "stack.mariadb.yaml").read_text())
    environment = overlay["services"]["fleet"]["environment"]
    assert environment == {
        "DB_HOST": "${DB_HOST:?}",
        "DB_PORT": "${DB_PORT:-3306}",
        "DB_NAME": "${DB_NAME:-fleet}",
        "DB_USER": "${DB_USER:-fleet}",
        "DB_PASSWORD_FILE": "/run/secrets/db_password",
    }
    targets = [s["target"] for s in overlay["services"]["fleet"]["secrets"]]
    assert targets == ["fleet_totp_key", "fleet_alerts", "db_password"]
    assert overlay["secrets"] == {
        "database": {"external": True, "name": "${DB_PASSWORD_SECRET}"}
    }
    example = (ROOT / ".env.example").read_text()
    for line in ("DB_HOST=", "DB_PORT=3306", "DB_NAME=fleet", "DB_USER=fleet",
                 "DB_PASSWORD_SECRET="):
        assert f"\n{line}\n" in example
    assert "FLEET_DATABASE_SECRET" not in example


def test_update_with_db_host_adds_the_overlay_and_its_defaults(stub: dict[str, str]) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert any("stack deploy" in c and "stack.mariadb.yaml" in c for c in _calls(stub))
    assert "docker secret inspect t_db_password" in _calls(stub)
    assert (Path(stub["STUB"]) / "db_env").read_text() == "db.test|3306|fleet|fleet|t_db_password"


def test_update_without_db_host_stays_on_sqlite(stub: dict[str, str]) -> None:
    # A DB_HOST left over in the caller's shell must not count.
    result = _run("update.sh", stub | {"DB_HOST": "leftover.test"}, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert not any("stack.mariadb.yaml" in c for c in _calls(stub))


@pytest.mark.parametrize(
    "line",
    ["DB_HOST=localhost", "DB_HOST=127.0.0.1", "DB_HOST=a b", "DB_HOST=u@h", "DB_PORT=0",
     "DB_PORT=70000", "DB_NAME=a;b", "DB_USER=a b"],
)
def test_update_rejects_invalid_database_fields(stub: dict[str, str], line: str) -> None:
    _append_env(stub, "DB_HOST=db.test\n" + line + "\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert line.split("=")[0] in result.stderr
    assert not any("stack deploy" in c for c in _calls(stub))


@pytest.mark.parametrize(
    "args",
    [("backup", "snap.sqlite3"), ("restore", "--replace", "snap.sqlite3")],
)
def test_sqlite_maintenance_refuses_mariadb(stub: dict[str, str], args: tuple[str, ...]) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    result = _run("admin.sh", stub, *args)
    assert result.returncode != 0
    assert "mariadb-dump" in result.stderr
    assert not any(c.startswith("RUN ") for c in _calls(stub))


def test_migrate_on_mariadb_upgrades_the_schema_of_a_stopped_fleet(
    stub: dict[str, str],
) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    stub["STUB_TASK"] = "none"
    result = _run("admin.sh", stub | {"SETUP_DB_PASSWORD": DB_PASSWORD}, "migrate", NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert [c for c in _calls(stub) if c.startswith("RUN ")] == [
        "RUN db host=db.test port=3306 name=fleet user=fleet database-upgrade"
    ]
    assert (Path(stub["STUB"]) / "db_password").read_text() == DB_PASSWORD
    assert not any(DB_PASSWORD in c for c in _calls(stub))


@pytest.mark.parametrize("case", ["running", "no password"])
def test_migrate_on_mariadb_stops_early(stub: dict[str, str], case: str) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    env = dict(stub)
    if case == "no password":
        env["STUB_TASK"] = "none"
    else:
        env["SETUP_DB_PASSWORD"] = DB_PASSWORD
    result = _run("admin.sh", env, "migrate", NEW_IMAGE)
    assert result.returncode != 0
    assert ("admin.sh stop" if case == "running" else "SETUP_DB_PASSWORD") in result.stderr
    assert not any(c.startswith("RUN ") for c in _calls(stub))


def _setup_mariadb(env: dict[str, str], **extra: str) -> subprocess.CompletedProcess[str]:
    _fresh_install(env)
    values = {"SETUP_DB_HOST": "db.test", "SETUP_DB_PASSWORD": DB_PASSWORD} | extra
    return _run("setup.sh", env | values, NEW_IMAGE, "t")


def test_setup_stores_the_fields_and_only_the_password_as_secret(stub: dict[str, str]) -> None:
    result = _setup_mariadb(stub, SETUP_DB_PORT="3307", SETUP_DB_USER="fleet_rw")
    assert result.returncode == 0, result.stderr
    text = _env_text(stub)
    for line in ("DB_HOST=db.test", "DB_PORT=3307", "DB_NAME=fleet", "DB_USER=fleet_rw",
                 "DB_PASSWORD_SECRET=t_db_password_v1"):
        assert f"\n{line}\n" in text
    assert DB_PASSWORD not in text + result.stdout + result.stderr + "".join(_calls(stub))
    assert (Path(stub["STUB"]) / "secret_t_db_password_v1").read_text() == DB_PASSWORD
    # Tables are created through the connection check, not in the SQLite volume.
    assert [c for c in _calls(stub) if c.startswith("RUN ")] == [
        "RUN db host=db.test port=3307 name=fleet user=fleet_rw database-prepare"
    ]


def test_setup_creates_nothing_when_the_database_is_not_usable(stub: dict[str, str]) -> None:
    result = _setup_mariadb(stub, STUB_DB_FAIL="1")
    assert result.returncode != 0
    assert "Datenbank nicht nutzbar" in result.stderr
    assert not Path(stub["FLEET_SWARM_ENV"]).exists()
    assert not any(c.startswith(("docker secret create", "docker volume create"))
                   for c in _calls(stub))


@pytest.mark.parametrize(
    "extra", [{"SETUP_DB_PASSWORD": ""}, {"SETUP_DB_HOST": "localhost"}]
)
def test_setup_rejects_incomplete_database_values(
    stub: dict[str, str], extra: dict[str, str]
) -> None:
    result = _setup_mariadb(stub, **extra)
    assert result.returncode != 0
    assert "SETUP_DB_" in result.stderr or "DB_HOST" in result.stderr
    assert not Path(stub["FLEET_SWARM_ENV"]).exists()


def test_setup_without_a_database_server_needs_an_explicit_choice(
    stub: dict[str, str],
) -> None:
    _fresh_install(stub)
    env = {k: v for k, v in stub.items() if k != "SETUP_DB_HOST"}
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(SWARM / "setup.sh"), NEW_IMAGE, "t"],
        env=env, capture_output=True, text=True, check=False, timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode != 0
    assert "SETUP_DB_HOST fehlt: MariaDB ist der Standard" in result.stderr
    assert not Path(stub["FLEET_SWARM_ENV"]).exists()


def test_setup_with_an_empty_db_host_uses_sqlite(stub: dict[str, str]) -> None:
    _fresh_install(stub)
    result = _run("setup.sh", stub, NEW_IMAGE, "t")
    assert result.returncode == 0, result.stderr
    assert "\nDB_HOST=\n" in _env_text(stub)
    assert not any("db_password" in c for c in _calls(stub))


def test_setup_on_a_terminal_keeps_blanks_around_the_password(stub: dict[str, str]) -> None:
    _fresh_install(stub)
    env = {k: v for k, v in stub.items() if k != "SETUP_DB_HOST"}
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover -- replaced by exec
        os.execve(BASH, [BASH, str(SWARM / "setup.sh"), NEW_IMAGE, "t"], env)  # noqa: S606
    answers = [("MariaDB (Hostname", "db.test"), ("Port [", ""), ("Datenbankname [", ""),
               ("Datenbank-Benutzer [", ""), ("Passwort (verdeckt)", "  pw  ")]
    watcher = select.poll()
    watcher.register(fd, select.POLLIN)
    seen = ""
    while watcher.poll(30_000):
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk.decode(errors="replace")
        if answers and answers[0][0] in seen:
            os.write(fd, (answers.pop(0)[1] + "\n").encode())
            seen = ""
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0, seen
    assert (Path(stub["STUB"]) / "secret_t_db_password_v1").read_text() == "  pw  "


# update.sh takes over an installation that still has the URL secret.

OLD_ENV = "FLEET_DATABASE_SECRET=t_database_v1\n"


def test_update_takes_over_an_installation_with_the_old_url_secret(
    stub: dict[str, str],
) -> None:
    stub["STUB_FRESH_SECRETS"] = "1"
    for name in ("t_database_v1", "t_totp_v1"):
        (Path(stub["STUB"]) / f"secret_{name}").write_text("x")
    _append_env(stub, OLD_ENV)
    before = _env_text(stub)
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    text = _env_text(stub)
    for line in ("DB_HOST=db.test", "DB_PORT=3307", "DB_NAME=fleetdb", "DB_USER=fleetuser",
                 "DB_PASSWORD_SECRET=t_db_password_v1"):
        assert f"\n{line}\n" in text
    assert "FLEET_DATABASE_SECRET" not in text
    assert (Path(stub["STUB"]) / "secret_t_db_password_v1").read_text() == URL_PASSWORD
    backup = Path(stub["FLEET_SWARM_ENV"] + ".vor-db-umstellung")
    assert backup.read_text() == before
    calls = _calls(stub)
    assert any(c.startswith("docker service create") and "source=t_database_v1,target=url" in c
               for c in calls)
    assert any(c.startswith("docker service rm t_db-import") for c in calls)
    assert not any(c.startswith("docker secret rm") for c in calls)  # rollback stays possible
    assert [c for c in calls if c.startswith("RUN ")] == [
        "RUN db host=db.test port=3307 name=fleetdb user=fleetuser database-check"
    ]
    assert any("stack deploy" in c and "stack.mariadb.yaml" in c for c in calls)
    assert URL_PASSWORD not in text + result.stdout + result.stderr + "".join(calls)

    # The second update finds a normal installation.
    (Path(stub["STUB"]) / "calls.log").unlink()
    (Path(stub["STUB"]) / "polls").unlink()
    assert _run("update.sh", stub, NEW_IMAGE).returncode == 0
    assert not any("service create" in c for c in _calls(stub))


@pytest.mark.parametrize("failure", ["STUB_URL_FAIL", "STUB_DB_FAIL", "STUB_SECRET_FAIL"])
def test_failed_takeover_changes_nothing(stub: dict[str, str], failure: str) -> None:
    _append_env(stub, OLD_ENV)
    before = _env_text(stub)
    result = _run("update.sh", stub | {failure: "1"}, NEW_IMAGE)
    assert result.returncode != 0
    assert _env_text(stub) == before
    calls = _calls(stub)
    assert any(c.startswith("docker service rm t_db-import") for c in calls)
    assert not any("stack deploy" in c for c in calls)
    assert not Path(stub["FLEET_SWARM_ENV"] + ".vor-db-umstellung").exists()
    if failure != "STUB_SECRET_FAIL":
        assert not any(c.startswith("docker secret create") for c in calls)


def test_update_rejects_both_ways_at_once(stub: dict[str, str]) -> None:
    _append_env(stub, OLD_ENV + "DB_HOST=db.test\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "FLEET_DATABASE_SECRET" in result.stderr
    assert not any("stack deploy" in c for c in _calls(stub))


# ---------------------------------------------------------------------------
# Published port like Timetrack/Todolino, proxy overlay only via override.yaml
# (card 5F4E8E9A)
# ---------------------------------------------------------------------------


def _append_env(env: dict[str, str], text: str) -> None:
    env_file = Path(env["FLEET_SWARM_ENV"])
    env_file.write_text(env_file.read_text() + text)


def test_stack_publishes_the_port_through_the_routing_mesh() -> None:
    import yaml

    stack = yaml.safe_load((SWARM / "stack.yaml").read_text())
    fleet = stack["services"]["fleet"]
    assert fleet["ports"] == [
        {
            "target": 8000,
            "published": "${PUBLISHED_PORT:-28000}",
            "protocol": "tcp",
            "mode": "ingress",
        }
    ]
    # No mandatory overlay: the proxy network is optional (override.yaml).
    assert "networks" not in fleet
    assert "networks" not in stack
    text = (SWARM / "stack.yaml").read_text()
    assert "FLEET_UI_TRUSTED_PROXIES" in text and "firewall" in text.lower()


def test_override_example_attaches_the_existing_proxy_overlay() -> None:
    import yaml

    override = yaml.safe_load((SWARM / "override.example.yaml").read_text())
    # docker stack deploy refuses files with different versions.
    assert override["version"] == yaml.safe_load((SWARM / "stack.yaml").read_text())["version"]
    assert override["services"]["fleet"]["networks"] == {"proxy": {"aliases": ["${FLEET_STACK}"]}}
    proxy = override["networks"]["proxy"]
    assert proxy["external"] is True
    assert proxy["name"].startswith("${FLEET_PROXY_NETWORK:?")


def _docker_stack_config_available() -> bool:
    docker = shutil.which("docker")
    if docker is None:
        return False
    probe = subprocess.run(  # noqa: S603 -- fixed argument list
        [docker, "stack", "config", "--help"], capture_output=True, check=False
    )
    return probe.returncode == 0


@pytest.mark.skipif(not _docker_stack_config_available(), reason="docker stack config missing")
def test_docker_renders_stack_with_and_without_override() -> None:
    import yaml

    env = {
        **os.environ,
        "FLEET_IMAGE": "fleet:1",
        "FLEET_STACK": "thermoctl-fleet",
        "FLEET_NODE_ID": "n",
        "FLEET_TOTP_SECRET": "t",
        "FLEET_ALERTS_SECRET": "a",
        "FLEET_ENTRYPOINT_CONFIG": "e",
        "FLEET_ROLLOUT_REV": "r",
        "PUBLISHED_PORT": "28111",
    }
    env.pop("FLEET_PROXY_NETWORK", None)

    def render(*files: str, **extra: str) -> subprocess.CompletedProcess[str]:
        args = [f"--compose-file={SWARM / name}" for name in files]
        return subprocess.run(  # noqa: S603 -- fixed argument list
            [shutil.which("docker") or "docker", "stack", "config", *args],
            env={**env, **extra},
            capture_output=True,
            text=True,
            check=False,
        )

    plain = render("stack.yaml")
    assert plain.returncode == 0, plain.stderr
    fleet = yaml.safe_load(plain.stdout)["services"]["fleet"]
    assert fleet["ports"] == [
        {"mode": "ingress", "target": 8000, "published": 28111, "protocol": "tcp"}
    ]
    assert "networks" not in fleet

    merged = render("stack.yaml", "override.example.yaml", FLEET_PROXY_NETWORK="fleet-proxy")
    assert merged.returncode == 0, merged.stderr
    rendered = yaml.safe_load(merged.stdout)
    assert rendered["services"]["fleet"]["networks"] == {"proxy": {"aliases": ["thermoctl-fleet"]}}
    assert rendered["services"]["fleet"]["ports"] == fleet["ports"]
    assert rendered["networks"]["proxy"] == {"name": "fleet-proxy", "external": True}

    missing = render("stack.yaml", "override.example.yaml")
    assert missing.returncode != 0
    assert "FLEET_PROXY_NETWORK" in missing.stderr


def _stack_deploy(env: dict[str, str]) -> str:
    return next(line for line in _calls(env) if line.startswith("docker stack deploy"))


def test_update_without_proxy_network_needs_no_overlay(stub: dict[str, str]) -> None:
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("docker network") for line in _calls(stub))
    assert "override" not in _stack_deploy(stub)
    assert (Path(stub["STUB"]) / "published_port").read_text() == "unset"


def test_update_passes_the_published_port_from_stack_env(stub: dict[str, str]) -> None:
    _append_env(stub, "PUBLISHED_PORT=28123\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    assert (Path(stub["STUB"]) / "published_port").read_text() == "28123"


@pytest.mark.parametrize("port", ["0", "65536", "80a", "-1"])
def test_update_rejects_an_invalid_published_port(stub: dict[str, str], port: str) -> None:
    _append_env(stub, f"PUBLISHED_PORT={port}\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "PUBLISHED_PORT" in result.stderr
    log = Path(stub["STUB"]) / "calls.log"
    assert not log.exists() or "stack deploy" not in log.read_text()


def test_update_with_proxy_network_but_no_override_stops_with_the_way_back(
    stub: dict[str, str],
) -> None:
    # Existing installation (setup with overlay): without override.yaml the
    # proxy would silently lose the route to the fleet alias.
    _append_env(stub, "FLEET_PROXY_NETWORK=proxy\n")
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode != 0
    assert "override.example.yaml" in result.stderr
    assert not any("stack deploy" in line for line in _calls(stub))


def test_update_with_override_checks_the_overlay_and_deploys_it(stub: dict[str, str]) -> None:
    _append_env(stub, "FLEET_PROXY_NETWORK=proxy\n")
    override = Path(stub["FLEET_SWARM_OVERRIDE"])
    override.write_text((SWARM / "override.example.yaml").read_text())
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    calls = _calls(stub)
    assert any(
        line.startswith("docker network inspect") and line.endswith(" proxy") for line in calls
    )
    deploy = _stack_deploy(stub)
    assert deploy.index("stack.yaml") < deploy.index(f"--compose-file={override}")


def test_setup_needs_no_proxy_overlay(stub: dict[str, str]) -> None:
    Path(stub["FLEET_SWARM_ENV"]).unlink()
    stub["STUB_NO_SERVICE"] = "1"
    result = _run("setup.sh", stub, NEW_IMAGE, "t")
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("docker network") for line in _calls(stub))
    settings = Path(stub["FLEET_SWARM_ENV"]).read_text()
    assert "FLEET_PROXY_NETWORK=\n" in settings
    assert "PUBLISHED_PORT=\n" in settings
    assert "FLEET_STACK=t\n" in settings


def test_setup_rejects_the_old_overlay_argument(stub: dict[str, str]) -> None:
    Path(stub["FLEET_SWARM_ENV"]).unlink()
    result = _run("setup.sh", stub, NEW_IMAGE, "t", "proxy")
    assert result.returncode != 0
    assert "override.example.yaml" in result.stderr


def test_settings_check_without_overlay(stub: dict[str, str]) -> None:
    _append_env(stub, "FLEET_PUBLIC_URL=https://fleet.test\nFLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n")
    result = _run("settings.sh", stub, "--check")
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("docker network") for line in _calls(stub))


# ---------------------------------------------------------------------------
# shellcheck finds the sourced files from any directory
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
@pytest.mark.parametrize(
    "script", ["update.sh", "admin.sh", "setup.sh", "settings.sh", "healthcheck.sh"]
)
def test_shellcheck_follows_sourced_files_from_any_directory(script: str, tmp_path: Path) -> None:
    # `source-path` hint: without it shellcheck reports SC1091/SC2154 unless
    # it is started from the repository root.
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [shutil.which("shellcheck") or "shellcheck", "-x", str(SWARM / script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


# ---------------------------------------------------------------------------
# update.sh: "Was ist neu" before anything changes (card 4B3FA1A8)
# ---------------------------------------------------------------------------

FLEET = "ghcr.io/magicalwig34653/thermoctl-fleet"
LIVE_IMAGE = f"{FLEET}@sha256:{'a' * 64}"
UPDATE_IMAGE = f"{FLEET}@sha256:{'b' * 64}"


def _label_file(env: dict[str, str], image: str, label: str) -> Path:
    labels = Path(env["STUB"]) / "labels"
    labels.mkdir(exist_ok=True)
    return labels / f"{image.replace('/', '_').replace(':', '_').replace('@', '_')}.{label}"


def _label(env: dict[str, str], image: str, label: str, value: str) -> None:
    _label_file(env, image, label).write_text(value)


def _whats_new_setup(stub: dict[str, str], tmp_path: Path, *, with_list: bool = True) -> str:
    history, running = typical_history(tmp_path / "history")
    stub["STUB_LIVE_IMAGE"] = LIVE_IMAGE
    stub["STUB_NEW_AFTER"] = "0"
    _label(stub, LIVE_IMAGE, REVISION_LABEL, running)
    _label(stub, UPDATE_IMAGE, REVISION_LABEL, history.head())
    if with_list:
        _label(stub, UPDATE_IMAGE, CHANGES_LABEL, history.label())
    return running


def test_update_shows_what_is_new_since_the_running_revision(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _whats_new_setup(stub, tmp_path)
    result = _run("update.sh", stub, UPDATE_IMAGE)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "Was ist neu" in out
    assert "- Export als CSV im Projektmenü" in out
    assert "- Export merkt sich das letzte Format" in out
    assert "- Fix the date parser for leap years" in out  # card id of the subject removed
    for hidden in ("Running image change", "Ancient change", "Cover the export", "docs: status"):
        assert hidden not in out
    # The list comes before the rollout result.
    assert out.index("Was ist neu") < out.index("gesund mit")


def test_update_goes_on_with_a_hint_when_the_image_has_no_list(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _whats_new_setup(stub, tmp_path, with_list=False)
    result = _run("update.sh", stub, UPDATE_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "keine Änderungsliste im Image" in result.stdout
    assert "gesund mit" in result.stdout


def test_update_without_a_running_revision_shows_the_newest_entries(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _whats_new_setup(stub, tmp_path)
    _label_file(stub, LIVE_IMAGE, REVISION_LABEL).unlink()
    result = _run("update.sh", stub, UPDATE_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "Laufende Revision unbekannt" in result.stdout
    assert "- Export als CSV im Projektmenü" in result.stdout


def test_update_says_so_when_the_running_revision_is_older_than_the_list(
    stub: dict[str, str], tmp_path: Path
) -> None:
    history, _ = typical_history(tmp_path / "history")
    stub["STUB_LIVE_IMAGE"] = LIVE_IMAGE
    stub["STUB_NEW_AFTER"] = "0"
    _label(stub, LIVE_IMAGE, REVISION_LABEL, "c0ffee" * 6)  # not in the list
    _label(stub, UPDATE_IMAGE, REVISION_LABEL, history.head())
    _label(stub, UPDATE_IMAGE, CHANGES_LABEL, history.label("--max", "3"))
    result = _run("update.sh", stub, UPDATE_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "nicht in der Liste" in result.stdout


def test_update_shows_nothing_when_the_image_does_not_change(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _whats_new_setup(stub, tmp_path)
    stub["STUB_LIVE_IMAGE"] = UPDATE_IMAGE
    result = _run("update.sh", stub, UPDATE_IMAGE)
    assert result.returncode == 0, result.stderr
    assert "Was ist neu" not in result.stdout
