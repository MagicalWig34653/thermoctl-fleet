"""Swarm operation scripts against a stand-in `docker` (cross review PR #4).

`tools/swarm-e2e.sh` runs the real thing against a disposable Swarm in CI.
These tests run the real `deploy/swarm/update.sh` and `admin.sh` against a
small `docker` stub that models what matters here: after `docker stack
deploy` the service *spec* already names the new image and rollout revision,
while the *running container* is still the old one until Swarm replaces it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SWARM = ROOT / "deploy" / "swarm"
BASH = shutil.which("bash") or "/bin/bash"
OLD_REVISION = "old-revision"
NEW_IMAGE = "fleet-new:1"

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
DOCKER_STUB = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB/calls.log"
args="$*"
case "$1" in
  info) echo "true NODE1" ;;
  network) echo "overlay swarm" ;;
  volume|secret|config|image) ;;
  stack)
    printf '%s' "$FLEET_ROLLOUT_REV" > "$STUB/deployed_revision"
    printf '%s' "$FLEET_IMAGE" > "$STUB/deployed_image"
    ;;
  service)
    case "$args" in
      *UpdateStatus*)
        echo $(( $(cat "$STUB/polls" 2>/dev/null || echo 0) + 1 )) > "$STUB/polls"
        if [[ "${STUB_SPEC:-new}" == old ]]; then
          echo "completed old-image $STUB_OLD_REVISION"
        else
          echo "completed $(cat "$STUB/deployed_image") $(cat "$STUB/deployed_revision")"
        fi ;;
      *Replicated.Replicas*) echo 0 ;;
      *ContainerSpec.Image*) echo old-image ;;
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
  run)
    last=${*: -1}
    case "$args" in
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
        "FLEET_PROXY_NETWORK=proxy\nFLEET_TOTP_SECRET=totp\nFLEET_ALERTS_SECRET=alerts\n"
    )
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB": str(state),
        "STUB_OLD_REVISION": OLD_REVISION,
        "FLEET_SWARM_ENV": str(env_file),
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
    )


def _calls(env: dict[str, str]) -> list[str]:
    return (Path(env["STUB"]) / "calls.log").read_text().splitlines()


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
# optional external MariaDB (FLEET_DATABASE_SECRET)
# ---------------------------------------------------------------------------


def _with_database_secret(env: dict[str, str]) -> dict[str, str]:
    env_file = Path(env["FLEET_SWARM_ENV"])
    env_file.write_text(env_file.read_text() + "FLEET_DATABASE_SECRET=t_database_v1\n")
    return env


def _stack_deploy(env: dict[str, str]) -> str:
    return next(line for line in _calls(env) if line.startswith("docker stack deploy"))


def test_update_without_database_secret_deploys_only_the_sqlite_stack(
    stub: dict[str, str],
) -> None:
    stub["STUB_NEW_AFTER"] = "0"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    deploy = _stack_deploy(stub)
    assert f"--compose-file={SWARM / 'stack.yaml'}" in deploy
    assert "stack.mariadb.yaml" not in deploy
    assert not any("t_database_v1" in line for line in _calls(stub))


def test_update_with_database_secret_checks_it_and_adds_the_mariadb_overlay(
    stub: dict[str, str],
) -> None:
    _with_database_secret(stub)
    stub["STUB_NEW_AFTER"] = "0"
    result = _run("update.sh", stub, NEW_IMAGE)
    assert result.returncode == 0, result.stderr
    calls = _calls(stub)
    assert "docker secret inspect t_database_v1" in calls
    deploy = _stack_deploy(stub)
    assert f"--compose-file={SWARM / 'stack.yaml'}" in deploy
    assert f"--compose-file={SWARM / 'stack.mariadb.yaml'}" in deploy


@pytest.mark.parametrize(
    ("mode", "args"),
    [("backup", ["new.sqlite3"]), ("restore", ["--replace", "x"]), ("migrate", [NEW_IMAGE, "s"])],
)
def test_sqlite_maintenance_refuses_an_external_database(
    stub: dict[str, str], tmp_path: Path, mode: str, args: list[str]
) -> None:
    _with_database_secret(stub)
    result = _run("admin.sh", stub, mode, *[str(tmp_path / a) if "." in a else a for a in args])
    assert result.returncode != 0
    assert "gilt nur für SQLite" in result.stderr
    assert not any(line.startswith("RUN ") for line in _calls(stub))


def test_mariadb_overlay_mounts_the_url_secret_the_entrypoint_reads() -> None:
    import yaml

    overlay = yaml.safe_load((SWARM / "stack.mariadb.yaml").read_text())
    base = yaml.safe_load((SWARM / "stack.yaml").read_text())
    targets = {entry["target"] for entry in overlay["services"]["fleet"]["secrets"]}
    base_targets = {entry["target"] for entry in base["services"]["fleet"]["secrets"]}
    assert targets == base_targets | {"fleet_database_url"}
    assert overlay["secrets"]["database"] == {"external": True, "name": "${FLEET_DATABASE_SECRET}"}
    assert "/run/secrets/fleet_database_url" in (SWARM / "entrypoint.sh").read_text()
    assert "FLEET_DATABASE_SECRET=" in (SWARM / "stack.env.example").read_text()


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
