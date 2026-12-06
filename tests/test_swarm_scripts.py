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

from tests.changes_support import CHANGES_LABEL, REVISION_LABEL, typical_history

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
    assert "FLEET_DATABASE_SECRET=" in (ROOT / ".env.example").read_text()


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
