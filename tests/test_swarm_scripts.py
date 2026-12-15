"""Swarm operation scripts against a stand-in `docker`.

The scripts follow Todolino's deploy template (`deploy/swarm/*`,
`scripts/swarm-deploy.sh`). `tools/swarm-e2e.sh` runs the real thing against a
disposable Swarm in CI; these tests run the real scripts against a small
`docker` stub: same options as the template, migration before the rollout,
takeover of installations from before, and the old commands with a hint.
"""

from __future__ import annotations

import os
import pty
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from fleet import server_settings
from tests.changes_support import CHANGES_LABEL, REVISION_LABEL, typical_history

ROOT = Path(__file__).resolve().parent.parent
SWARM = ROOT / "deploy" / "swarm"
BASH = shutil.which("bash") or "/bin/bash"
REPO = "ghcr.io/magicalwig34653/thermoctl-fleet"
DB_PASSWORD = "p@ss:/%#?!$&+= x;|<>*'\"\\`[]"
URL_PASSWORD = "alt p@ss:/%#$(x)"

# One stub for every `docker` call. State lives in $STUB (files):
#   STUB_NO_SERVICE=1   the stack has never been deployed
#   STUB_MIGRATE=state  state of the migration task (default complete)
#   STUB_ROLLOUT=state  UpdateStatus of the fleet service (default completed)
#   STUB_NEW_AFTER=n    the new container shows up after n polls (`never`)
#   STUB_DB_FAIL=1      the mariadb `select 1` fails
#   STUB_URL_FAIL=1     the old database URL cannot be split
#   STUB_FRESH=1        secrets exist only once the scripts created them
DOCKER_STUB = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB/calls.log"
args="$*"
case "$1" in
  info)
    case "$args" in
      *LocalNodeState*) echo active ;;
      *ControlAvailable*NodeID*) echo "true NODE1" ;;
      *ControlAvailable*) echo true ;;
      *NodeID*) echo NODE1 ;;
    esac ;;
  node) echo manager-1 ;;
  network)
    if [[ "$2" == inspect && "$args" == *ingress* ]]; then
      echo "${STUB_INGRESS-10.0.7.0/24}"
    else echo "overlay swarm"; fi ;;
  pull) echo "Digest: sha256:$(printf '%064d' 1)" ;;
  volume) [[ "$2" == inspect && "${STUB_FRESH:-0}" == 1 && ! -f "$STUB/volume" ]] && exit 1
          [[ "$2" == create ]] && : > "$STUB/volume" ;;
  image)
    if [[ "$args" == *Config.Labels* ]]; then
      label=${args#*Config.Labels \"}; label=${label%%\"*}
      ref=${*: -1}
      cat "$STUB/labels/${ref//[\/:@]/_}.$label" 2>/dev/null || true
    fi ;;
  secret)
    case "$2" in
      create) cat > "$STUB/secret_$3" ;;
      inspect)
        shift 2
        for name in "$@"; do
          [[ "${STUB_FRESH:-0}" == 1 && ! -f "$STUB/secret_$name" ]] && exit 1
        done ;;
    esac ;;
  config)
    case "$2" in
      create)
        if [[ "${STUB_RACE:-0}" == 1 && "$args" == *lock.token=* ]]; then
          sed 's/_TAG=sha-.*/_TAG=sha-9999999/' "$FLEET_SWARM_ENV" > "$STUB/raced"
          cat "$STUB/raced" > "$FLEET_SWARM_ENV"
        fi
        name=${*: -2:1}
        [[ -f "$STUB/config_$name" ]] && { echo "already exists" >&2; exit 1; }
        token=${args#*lock.token=}; echo "${token%% *}" > "$STUB/config_$name" ;;
      inspect)
        name=${*: -1}
        [[ -f "$STUB/config_$name" ]] || exit 1
        [[ "$args" == *--format* ]] &&
          echo "$name|1000|update.sh|elsewhere|root|1|t|$(cat "$STUB/config_$name")" ;;
      rm) rm -f "$STUB/config_$3" ;;
    esac ;;
  stack)
    file=''
    for a in "$@"; do case "$a" in --compose-file=*) a=${a#*=};; esac
      [[ -f "$a" && "$a" == *.y*ml ]] && { file=$a; break; }; done
    kind=full
    grep -q '^  fleet:' "$file" || kind=migrate
    cp "$file" "$STUB/stack_$kind.yaml"
    : > "$STUB/files_$kind"
    for a in "$@"; do
      [[ "$a" != --compose-file=* ]] || cat "${a#*=}" >> "$STUB/files_$kind"
    done
    line="STACK $kind image=${FLEET_IMAGE-} replicas=${FLEET_REPLICAS-}"
    line+=" db=${DB_HOST-}|${DB_PORT-}|${DB_NAME-}|${DB_USER-}"
    echo "$line secret=${DB_PASSWORD_SECRET-} port=${PUBLISHED_PORT-}" >> "$STUB/calls.log"
    if [[ $kind == full ]]; then
      printf '%s' "$FLEET_ROLLOUT_REV" > "$STUB/deployed_revision"
      printf '%s' "$FLEET_IMAGE" > "$STUB/deployed_image"
    fi ;;
  service)
    case "$2" in
      inspect)
        [[ "${STUB_NO_SERVICE:-0}" == 1 && ! -f "$STUB/deployed_image" ]] && exit 1
        case "$args" in
          *ContainerSpec.Configs*) echo "${STUB_ENTRY_CONFIG-}" ;;
          *UpdateStatus.Message*) echo "task failed" ;;
          *UpdateStatus*)
            echo $(( $(cat "$STUB/polls" 2>/dev/null || echo 0) + 1 )) > "$STUB/polls"
            echo "${STUB_ROLLOUT-completed}" ;;
          *Replicated.Replicas*) cat "$STUB/replicas" 2>/dev/null || echo 1 ;;
          *ContainerSpec.Image*)
            cat "$STUB/deployed_image" 2>/dev/null || echo "${STUB_LIVE_IMAGE-}" ;;
        esac ;;
      ps)
        if [[ "$args" == *_migrate* ]]; then
          [[ -f "$STUB/migrate_ran" ]] && echo mtask
        elif [[ "$args" == *CurrentState* ]]; then echo "Shutdown 1 second ago"
        else echo task1; fi ;;
      update) [[ "$args" != *_migrate ]] || : > "$STUB/migrate_ran" ;;
      scale) [[ "$args" == *_fleet=0* ]] && echo 0 > "$STUB/replicas" ;;
      ls) echo "t_fleet 1/1" ;;
      logs) echo "migration log" ;;
      create|rm) ;;
    esac ;;
  ps) [[ "${STUB_TASK:-}" == none ]] || echo task1 ;;
  inspect)
    case "$args" in
      *Status.State*) echo "${STUB_MIGRATE:-complete}" ;;
      *Health.Status*) echo healthy ;;
      *org.thermoctl-fleet.rollout*)
        polls=$(cat "$STUB/polls" 2>/dev/null || echo 0)
        if [[ "${STUB_NEW_AFTER:-0}" != never ]] && (( polls > ${STUB_NEW_AFTER:-0} )); then
          cat "$STUB/deployed_revision"
        else echo old; fi ;;
    esac ;;
  exec)
    case "$args" in
      *url-parts*)
        [[ "${STUB_URL_FAIL:-0}" == 1 ]] && { echo "Adresse mit Zusätzen" >&2; exit 1; }
        printf 'db.test\n3307\nfleetdb\nfleetuser\n' ;;
      *count-users*) echo "${STUB_USERS:-0}" ;;
      *create-user*) echo "${args#*create-user }" > "$STUB/created_user" ;;
      *url-password*)
        [[ "${STUB_URL_PASSWORD_FAIL:-0}" == 1 ]] && exit 1
        printf '%sx' "$STUB_URL_PASSWORD" ;;
    esac ;;
  run)
    case "$args" in
      *"run --rm -i "*"mariadb:12.3"*)
        cat > "$STUB/provision_sql"; printf '%s' "${MYSQL_PWD-}" > "$STUB/admin_password"
        [[ "${STUB_PROVISION_FAIL:-0}" == 1 ]] && exit 1 ;;
      *"select 1"*)
        printf '%s' "${MYSQL_PWD-}" > "$STUB/db_password"
        [[ "${STUB_DB_FAIL:-0}" == 1 ]] && exit 1 ;;
      *" backup") echo SNAPSHOT-BYTES ;;
    esac ;;
  *) echo "unerwarteter docker-Aufruf: $args" >&2; exit 99 ;;
esac
exit 0
"""

# ghcr.io as lib.sh asks it: token, digest of a tag, image config with label.
CURL_STUB = r"""#!/usr/bin/env bash
echo "curl $*" >> "$STUB/calls.log"
case "$*" in
  *token?service*) echo '{"token":"t"}' ;;
  *-fsSI*) printf 'docker-content-digest: sha256:aaa\r\n' ;;
  */manifests/*) echo '{"config":{"digest":"sha256:cccc"}}' ;;
  */blobs/*) echo '{"config":{"Labels":{"org.opencontainers.image.revision":"abcdef0123456"}}}' ;;
  *http_code*healthz*fleet.example.org*|*http_code*fleet.example.org*healthz*)
    rule="$FLEET_FIREWALL_SBIN/thermoctl-fleet-firewall"
    if [[ "${STUB_PUBLIC_ANSWERS_ONCE:-0}" == 1 ]]; then
      [[ ! -f "$STUB/public_asked" ]] || { printf 000; exit 0; }
      touch "$STUB/public_asked"; printf 200
      exit 0
    fi
    if [[ -n "${STUB_PUBLIC_DIES_WITH_PROXY:-}" ]] &&
        grep -qx "# proxy=$STUB_PUBLIC_DIES_WITH_PROXY" "$rule" 2>/dev/null; then
      printf 000
    elif [[ "${STUB_PUBLIC_DIES_WITH_RULE:-0}" == 1 &&
          -f "$FLEET_FIREWALL_SBIN/thermoctl-fleet-firewall" ]]; then
      printf 000
    else printf 200; fi ;;
  *http_code*healthz*) printf 200 ;;
  *healthz*) echo '{"status":"ok"}' ;;
esac
"""

# iptables/ip6tables: the rules are kept in a file (one "-A <chain> ..." line each), the drop
# counter in another one. Like the real tool it refuses an address that is none (`1.2.3.400`).
IPTABLES_STUB = r"""#!/usr/bin/env bash
name=${0##*/}
echo "$name $*" >> "$STUB/calls.log"
jumps="$STUB/jumps_$name"; touch "$jumps"
[[ "$1" == -w ]] && shift
case "$1" in
  -S) grep "^-A $2 " "$jumps" || true ;;
  -nL) [[ "${2:-}" == DOCKER-USER && "${STUB_NO_DOCKER_USER:-0}" == 1 ]] && exit 1; exit 0 ;;
  -N) ! grep -q "^-A $2 " "$jumps" ;;
  -F) grep -v "^-A $2 " "$jumps" > "$jumps.n" || true; cp "$jumps.n" "$jumps" ;;
  -E) sed -e "s/^-A $2 /-A $3 /" -e "s/-j $2\$/-j $3/" "$jumps" > "$jumps.n"
      cp "$jumps.n" "$jumps" ;;
  -A) [[ "$*" != *.400* ]] || { echo "host/network '1.2.3.400' not found" >&2; exit 2; }
      echo "$*" >> "$jumps" ;;
  -I) shift; [[ "${STUB_INPUT_INSERT_FAILS:-0}" != 1 || "$1" != INPUT ]] || exit 4
      echo "-A $*" >> "$jumps" ;;
  -D) shift; grep -vxF -- "-A $*" "$jumps" > "$jumps.n" || true; cp "$jumps.n" "$jumps" ;;
  -nvxL)
    count=$(cat "$STUB/dropped" 2>/dev/null || echo 0)
    if [[ "${STUB_DROPPED_GROWS:-0}" == 1 ]]; then echo $((count + 1)) > "$STUB/dropped"; fi
    printf '      pkts      bytes target\n         %s        0 DROP\n' "$count" ;;
esac
"""

OLD_ENV = (
    "FLEET_IMAGE_REF=sha-1111111\nFLEET_STACK=t\nFLEET_NODE_ID=NODE1\n"
    "FLEET_TOTP_SECRET=totp\nFLEET_ALERTS_SECRET=alerts\n"
    "FLEET_PUBLIC_URL=https://fleet.example.org\nFLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n"
    "FLEET_WEBAUTHN_RP_NAME=thermoctl fleet\n"
)
NEW_ENV = OLD_ENV.replace("FLEET_IMAGE_REF=", "FLEET_IMAGE_TAG=")


@pytest.fixture
def stub(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "stub"
    bin_dir = tmp_path / "bin"
    state.mkdir()
    bin_dir.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("curl", CURL_STUB), ("sleep", "#!/bin/sh\n"),
                       ("iptables", IPTABLES_STUB), ("ip6tables", IPTABLES_STUB),
                       ("systemctl", '#!/bin/sh\necho "systemctl $*" >> "$STUB/calls.log"\n')):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    env_file = tmp_path / "settings.env"
    env_file.write_text(NEW_ENV)
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB": str(state),
        "FLEET_FIREWALL_SBIN": str(tmp_path / "sbin"),
        "FLEET_FIREWALL_UNITS": str(tmp_path / "units"),
        "FLEET_FIREWALL_SYSTEMD": str(tmp_path),
        "FLEET_FIREWALL_AS_ROOT": "1",
        "STUB_URL_PASSWORD": URL_PASSWORD,
        "FLEET_SWARM_ENV": str(env_file),
        "FLEET_SWARM_OVERRIDE": str(tmp_path / "override.yaml"),
    }


def _run(
    script: str, env: dict[str, str], *args: str, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    path = ROOT / script if "/" in script else SWARM / script
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(path), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        input=stdin,
    )


def _ok(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout + result.stderr


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB"]) / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _index(env: dict[str, str], start: str) -> int:
    return next(i for i, line in enumerate(_calls(env)) if line.startswith(start))


def _env_text(env: dict[str, str]) -> str:
    return Path(env["FLEET_SWARM_ENV"]).read_text()


def _set_env(env: dict[str, str], text: str) -> None:
    Path(env["FLEET_SWARM_ENV"]).write_text(text)


def _append_env(env: dict[str, str], text: str) -> None:
    _set_env(env, _env_text(env) + text)


# --- update.sh: the template's options ---------------------------------------


def test_update_help_lists_the_options_of_the_template(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "--help"))
    for option in ("--env-file", "--tag", "--stack", "--dry-run", "--force", "--yes"):
        assert option in out


def test_update_rejects_an_unknown_option(stub: dict[str, str]) -> None:
    assert _run("update.sh", stub, "--nope").returncode == 64


def test_update_dry_run_changes_nothing_and_calls_no_docker(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--dry-run"))
    assert "Dry run" in out
    assert _env_text(stub) == NEW_ENV
    assert not [c for c in _calls(stub) if c.startswith("docker")]


def test_update_migrates_before_it_rolls_out(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    migrate_spec = _index(stub, "STACK migrate")
    migration = _index(stub, "docker service update")
    rollout = _index(stub, "STACK full")
    assert migrate_spec < migration < rollout
    new = f"{REPO}:sha-2222222@sha256:"
    assert new in _calls(stub)[migration] and "t_migrate" in _calls(stub)[migration]
    assert new in _calls(stub)[rollout]
    assert "FLEET_IMAGE_TAG=sha-2222222" in _env_text(stub)
    assert "gesund mit" in out
    # Like the template, the run ends with the table of the running tasks.
    assert _index(stub, "docker service ps t_fleet --filter desired-state=running") > rollout
    # The lock is gone again.
    assert not (Path(stub["STUB"]) / "config_t_deployment-lock").exists()


def test_update_finds_the_newest_sha_tag_on_the_registry(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "--yes"))
    assert "latest wurde aus Commit abcdef0 gebaut -> sha-abcdef0" in out
    assert "FLEET_IMAGE_TAG=sha-abcdef0" in _env_text(stub)


def test_update_does_nothing_on_the_current_tag_unless_forced(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "--tag", "sha-1111111", "--yes"))
    assert "Nothing to do" in out and "--force" in out
    assert not [c for c in _calls(stub) if c.startswith("STACK")]
    _ok(_run("update.sh", stub, "--tag", "sha-1111111", "--yes", "--force"))
    assert _index(stub, "docker service update") < _index(stub, "STACK full")


def test_update_without_confirmation_aborts(stub: dict[str, str]) -> None:
    result = _run("update.sh", stub, "--tag", "sha-2222222", stdin="n\n")
    assert result.returncode != 0
    assert "Database backed up?" in result.stdout
    assert _env_text(stub) == NEW_ENV


def test_failed_migration_restores_the_env_file_and_rolls_nothing_out(
    stub: dict[str, str],
) -> None:
    stub["STUB_MIGRATE"] = "failed"
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "Migration failed" in result.stderr
    assert not [c for c in _calls(stub) if c.startswith("STACK full")]
    assert _env_text(stub) == NEW_ENV


def test_update_stops_while_another_deploy_holds_the_lock(stub: dict[str, str]) -> None:
    (Path(stub["STUB"]) / "config_t_deployment-lock").write_text("other\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "Deploy-Sperre t_deployment-lock besteht bereits" in result.stdout
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


@pytest.mark.parametrize("state", ["rollback_completed", "paused"])
def test_update_reports_a_rollback_as_failure(stub: dict[str, str], state: str) -> None:
    stub["STUB_ROLLOUT"] = state
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "rollout did not succeed" in result.stderr


def test_update_waits_until_the_new_task_runs(stub: dict[str, str]) -> None:
    stub["STUB_NEW_AFTER"] = "3"
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    assert int((Path(stub["STUB"]) / "polls").read_text()) > 3


def test_update_shows_what_is_new_since_the_running_revision(
    stub: dict[str, str], tmp_path: Path
) -> None:
    history, running = typical_history(tmp_path / "history")
    labels = Path(stub["STUB"]) / "labels"
    labels.mkdir()
    new = f"{REPO}:sha-2222222@sha256:{1:064d}"
    stub["STUB_LIVE_IMAGE"] = "running-image"
    safe = new.replace("/", "_").replace(":", "_").replace("@", "_")
    (labels / f"{safe}.{CHANGES_LABEL}").write_text(
        history.label()
    )
    (labels / f"running-image.{REVISION_LABEL}").write_text(running)
    out = _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    assert "Was ist neu" in out
    assert out.index("Was ist neu") < out.index("Bestätigung übersprungen")


# --- takeover of installations from before ------------------------------------


def test_update_takes_over_an_installation_from_before(stub: dict[str, str]) -> None:
    _set_env(stub, OLD_ENV)
    stub["STUB_LIVE_IMAGE"] = f"{REPO}@sha256:{9:064d}"
    out = _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    text = _env_text(stub)
    assert "FLEET_IMAGE_TAG=sha-2222222" in text
    assert "\nFLEET_IMAGE_REF=" not in "\n" + text
    # Everything else stays, including the unquoted value with a space.
    assert "FLEET_WEBAUTHN_RP_NAME=thermoctl fleet\n" in text
    assert Path(stub["FLEET_SWARM_ENV"] + ".bak").read_text() == OLD_ENV
    assert "FLEET_IMAGE_REF" in out
    # SQLite installation: no database secret in the deployed stack.
    stack = (Path(stub["STUB"]) / "stack_full.yaml").read_text()
    assert "db_password" not in stack


@pytest.mark.parametrize("ref", [f"{REPO}@sha256:{7:064d}", "fleet-local:next"])
def test_old_call_with_an_image_reference_still_works(stub: dict[str, str], ref: str) -> None:
    stub["FLEET_SWARM_LOCAL_IMAGES"] = "1"
    out = _ok(_run("update.sh", stub, ref))
    assert "Hinweis" in out and "--tag" in out
    assert f"image={ref} " in _calls(stub)[_index(stub, "STACK full")]


def test_old_call_with_a_version_tag_becomes_the_tag(stub: dict[str, str]) -> None:
    out = _ok(_run("update.sh", stub, "sha-2222222"))
    assert "Hinweis" in out
    assert "FLEET_IMAGE_TAG=sha-2222222" in _env_text(stub)


URL_ENV = NEW_ENV + "FLEET_DATABASE_SECRET=t_database_v1\n"


def test_update_takes_over_the_old_url_secret(stub: dict[str, str]) -> None:
    _set_env(stub, URL_ENV)
    stub["STUB_FRESH"] = "1"
    for name in ("t_database_v1", "totp", "alerts"):
        (Path(stub["STUB"]) / f"secret_{name}").write_text("x")
    (Path(stub["STUB"]) / "volume").write_text("")
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    text = _env_text(stub)
    for line in ("DB_HOST=db.test", "DB_PORT=3307", "DB_NAME=fleetdb", "DB_USER=fleetuser",
                 "DB_PASSWORD_SECRET=t_db_password"):
        assert line in text
    assert "FLEET_DATABASE_SECRET" not in text
    assert (Path(stub["STUB"]) / "secret_t_db_password").read_text() == URL_PASSWORD
    assert Path(stub["FLEET_SWARM_ENV"] + ".vor-db-umstellung").read_text() == URL_ENV
    stack = (Path(stub["STUB"]) / "stack_full.yaml").read_text()
    assert "db_password" in stack


@pytest.mark.parametrize("failure", ["STUB_URL_FAIL", "STUB_DB_FAIL"])
def test_failed_url_takeover_changes_nothing(stub: dict[str, str], failure: str) -> None:
    _set_env(stub, URL_ENV)
    stub[failure] = "1"
    assert _run("update.sh", stub, "--tag", "sha-2222222", "--yes").returncode != 0
    assert _env_text(stub) == URL_ENV
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


def test_update_rejects_both_database_ways_at_once(stub: dict[str, str]) -> None:
    _set_env(stub, URL_ENV + "DB_HOST=db.test\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "FLEET_DATABASE_SECRET" in result.stderr


@pytest.mark.parametrize("line", ["DB_HOST=db:3306", "DB_HOST=127.0.0.1", "DB_PORT=0"])
def test_update_rejects_invalid_database_fields(stub: dict[str, str], line: str) -> None:
    _append_env(stub, "DB_HOST=db.test\n" + line + "\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert line.split("=")[0] in result.stderr
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


def test_update_with_db_host_passes_defaults_and_keeps_the_secret(stub: dict[str, str]) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    line = _calls(stub)[_index(stub, "STACK full")]
    assert "db=db.test|3306|fleet|fleet secret=t_db_password" in line


@pytest.mark.parametrize("port", ["0", "65536", "abc"])
def test_update_rejects_an_invalid_published_port(stub: dict[str, str], port: str) -> None:
    _append_env(stub, f"PUBLISHED_PORT={port}\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "PUBLISHED_PORT" in result.stderr


def test_update_with_proxy_network_but_no_override_stops(stub: dict[str, str]) -> None:
    _append_env(stub, "FLEET_PROXY_NETWORK=fleet-proxy\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "override.example.yaml" in result.stderr
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


def test_update_with_override_deploys_it(stub: dict[str, str]) -> None:
    _append_env(stub, "FLEET_PROXY_NETWORK=fleet-proxy\n")
    shutil.copy(SWARM / "override.example.yaml", stub["FLEET_SWARM_OVERRIDE"])
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    deploys = [c for c in _calls(stub) if c.startswith("docker stack deploy")]
    assert stub["FLEET_SWARM_OVERRIDE"] in deploys[-1]


# --- setup.sh -----------------------------------------------------------------

ANSWERS = (
    "FLEET_PUBLIC_URL=https://fleet.example.org\nFLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n"
    "DB_HOST=db.test\nCHECK_NETWORK=dbnet\n"
)


def _setup(stub: dict[str, str], tmp_path: Path, answers: str, *args: str,
           ) -> tuple[subprocess.CompletedProcess[str], Path]:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    answers_file = tmp_path / "answers"
    answers_file.write_text(answers)
    target = tmp_path / "new.env"
    result = _run(
        "setup.sh", stub, "--non-interactive", "--env-file", str(target),
        "--answers-file", str(answers_file), "--stack", "t", "--tag", "sha-2222222", *args,
    )
    return result, target


def test_setup_help_lists_the_options_of_the_template(stub: dict[str, str]) -> None:
    out = _ok(_run("setup.sh", stub, "--help"))
    for option in ("--env-file", "--answers-file", "--non-interactive", "--reconfigure", "--stack",
                   "--tag", "--swarm-init", "--skip-checks", "--no-deploy", "--dry-run", "--yes"):
        assert option in out


def test_setup_checks_the_database_creates_secrets_and_deploys(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n")
    _ok(result)
    check = _calls(stub)[_index(stub, "docker run --rm --network dbnet")]
    assert "mariadb:12.3" in check and "select 1" in check and DB_PASSWORD not in check
    text = target.read_text()
    for line in ("FLEET_STACK=t", "FLEET_IMAGE_TAG=sha-2222222", "DB_HOST=db.test",
                 "DB_PASSWORD_SECRET=t_db_password", "PUBLISHED_PORT=28000", "FLEET_NODE_ID=NODE1",
                 "FLEET_TOTP_SECRET=t_totp_v1", "FLEET_ALERTS_SECRET=t_alerts_v1"):
        assert line in text
    assert DB_PASSWORD not in text
    assert (target.stat().st_mode & 0o777) == 0o600
    assert (Path(stub["STUB"]) / "secret_t_db_password").read_text() == DB_PASSWORD
    assert (Path(stub["STUB"]) / "secret_t_totp_v1").read_text()
    assert _index(stub, "docker service update") < _index(stub, "STACK full")
    # What setup just wrote has to pass the check (empty values mean "default").
    assert "0 Fehler" in _ok(_run("settings.sh", stub, "--env", str(target), "--check"))


def test_setup_takes_the_name_of_the_password_secret_from_the_answers_without_asking(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    answers = tmp_path / "answers"
    answers.write_text(ANSWERS + "PUBLISHED_PORT=28000\nDB_PORT=3306\nDB_NAME=fleet\n"
                       f"DB_USER=fleet\nDB_PASSWORD={DB_PASSWORD}\nDB_PASSWORD_SECRET=my_db_secret\n")
    target = tmp_path / "new.env"
    # Prompts need a terminal; port, database, user and secret name are no questions any more.
    master, slave = pty.openpty()
    try:
        os.write(master, b"\n\n")  # stack name, mail server
        result = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(SWARM / "setup.sh"), "--env-file", str(target),
             "--answers-file", str(answers), "--stack", "t", "--tag", "sha-2222222",
             "--no-deploy", "--yes"],
            env=stub, stdin=slave, capture_output=True, text=True, check=False, timeout=45,
        )
    finally:
        os.close(master)
        os.close(slave)
    _ok(result)
    assert "DB_PASSWORD_SECRET=my_db_secret" in target.read_text()
    assert (Path(stub["STUB"]) / "secret_my_db_secret").read_text() == DB_PASSWORD


def test_setup_creates_nothing_when_the_database_is_not_usable(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_DB_FAIL"] = "1"
    result, target = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n")
    assert result.returncode != 0
    assert not target.exists()
    assert not list(Path(stub["STUB"]).glob("secret_*"))


def test_setup_with_an_empty_db_host_uses_sqlite(stub: dict[str, str], tmp_path: Path) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS.replace("DB_HOST=db.test", "DB_HOST="),
                            "--no-deploy")
    _ok(result)
    assert "\nDB_HOST=\n" in target.read_text()
    assert not (Path(stub["STUB"]) / "secret_t_db_password").exists()


def test_setup_dry_run_calls_no_docker(stub: dict[str, str], tmp_path: Path) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS, "--dry-run")
    assert "Trockenlauf" in _ok(result)
    assert not target.exists()
    assert not [c for c in _calls(stub) if c.startswith("docker")]


def test_old_setup_call_still_works_with_a_hint(stub: dict[str, str], tmp_path: Path) -> None:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub["SETUP_DB_HOST"] = ""
    stub["FLEET_SWARM_ENV"] = str(tmp_path / "new.env")
    out = _ok(_run("setup.sh", stub, "sha-2222222", "t"))
    assert "Hinweis" in out and "--non-interactive" in out
    text = (tmp_path / "new.env").read_text()
    assert "FLEET_IMAGE_TAG=sha-2222222" in text and "FLEET_STACK=t" in text
    # As before: nothing is rolled out.
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


# --- settings.sh: the template's options ---------------------------------------


def test_settings_set_get_unset_with_backup(stub: dict[str, str]) -> None:
    _ok(_run("settings.sh", stub, "--set", "PUBLISHED_PORT=28111"))
    assert "PUBLISHED_PORT=28111" in _env_text(stub)
    assert _ok(_run("settings.sh", stub, "--get", "PUBLISHED_PORT")).strip() == "28111"
    backups = list(Path(stub["FLEET_SWARM_ENV"]).parent.glob("settings.env.bak.*"))
    assert backups
    _ok(_run("settings.sh", stub, "--unset", "PUBLISHED_PORT"))
    assert "#PUBLISHED_PORT=28111" in _env_text(stub)
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


def test_settings_rejects_bad_values_and_secrets(stub: dict[str, str]) -> None:
    for pair in ("PUBLISHED_PORT=0", "DB_PASSWORD=x", "FLEET_NODE_ID=other"):
        assert _run("settings.sh", stub, "--set", pair).returncode != 0
    assert _env_text(stub) == NEW_ENV


def test_settings_list_info_and_check(stub: dict[str, str]) -> None:
    listing = _ok(_run("settings.sh", stub, "--list"))
    assert "PUBLISHED_PORT" in listing and "28000" in listing
    assert "Firewall" in _ok(_run("settings.sh", stub, "--info", "PUBLISHED_PORT"))
    assert "0 Fehler" in _ok(_run("settings.sh", stub, "--check"))
    _set_env(stub, NEW_ENV.replace("https://fleet.example.org", ""))
    # setup.sh allows "later" for both: a hint, never a block (settings could not apply anything).
    _set_env(stub, NEW_ENV.replace("https://fleet.example.org", "").replace("10.0.0.0/24", ""))
    out = _ok(_run("settings.sh", stub, "--check"))
    assert "0 Fehler" in out and "FLEET_PUBLIC_URL" in out and "FLEET_UI_TRUSTED_PROXIES" in out
    _set_env(stub, NEW_ENV.replace("https://fleet.example.org", "http://fleet.example.org"))
    result = _run("settings.sh", stub, "--check")
    assert result.returncode == 1 and "FLEET_PUBLIC_URL" in result.stdout


def test_settings_secret_file_creates_the_secret_without_showing_it(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_FRESH"] = "1"
    source = tmp_path / "pw"
    source.write_text(DB_PASSWORD + "\n")
    _append_env(stub, "DB_HOST=db.test\n")
    out = _ok(_run("settings.sh", stub, "--set", "DB_PASSWORD_SECRET=t_db_password_v2",
                   "--secret-file", f"DB_PASSWORD={source}"))
    assert (Path(stub["STUB"]) / "secret_t_db_password_v2").read_text() == DB_PASSWORD
    assert DB_PASSWORD not in out and DB_PASSWORD not in _env_text(stub)
    alerts = tmp_path / "alerts"
    alerts.write_text("FLEET_ALERT_SMTP_PASSWORD=geheim\n")
    _ok(_run("settings.sh", stub, "--set", "FLEET_ALERTS_SECRET=t_alerts_v2",
             "--secret-file", f"FLEET_ALERTS={alerts}"))
    assert "geheim" in (Path(stub["STUB"]) / "secret_t_alerts_v2").read_text()
    alerts.write_text("ANDERES=1\n")
    assert _run("settings.sh", stub, "--set", "FLEET_ALERTS_SECRET=t_alerts_v3",
                "--secret-file", f"FLEET_ALERTS={alerts}").returncode != 0


# --- the other old commands ----------------------------------------------------


def test_old_healthcheck_on_the_host_still_answers(stub: dict[str, str]) -> None:
    stub["STUB_LIVE_IMAGE"] = "img"
    out = _ok(_run("healthcheck.sh", stub))
    assert "t_fleet: gesund mit img." in out and "Hinweis" in out


def test_old_admin_migrate_hands_over_to_update(stub: dict[str, str], tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshot.sqlite3"
    (Path(stub["STUB"]) / "replicas").write_text("0")
    stub["STUB_TASK"] = "none"
    stub["FLEET_SWARM_LOCAL_IMAGES"] = "1"
    stub["STUB_LIVE_IMAGE"] = "fleet:old"
    result = _run("admin.sh", stub, "migrate", "sha-2222222", str(snapshot))
    assert "Hinweis" in result.stderr and "update.sh" in result.stderr
    assert snapshot.read_text() == "SNAPSHOT-BYTES\n"
    assert _index(stub, "docker run") < _index(stub, "docker service update")


def test_sqlite_maintenance_refuses_mariadb(stub: dict[str, str]) -> None:
    _append_env(stub, "DB_HOST=db.test\n")
    result = _run("admin.sh", stub, "backup", "x")
    assert result.returncode != 0 and "mariadb-dump" in result.stderr


# --- stack and entrypoint ------------------------------------------------------


def _stack() -> dict:
    import yaml

    return yaml.safe_load((SWARM / "stack.yaml").read_text())


def test_stack_has_the_database_in_the_base_file_and_a_migrate_job() -> None:
    stack = _stack()
    migrate, fleet = stack["services"]["migrate"], stack["services"]["fleet"]
    assert migrate["command"] == ["migrate"]
    assert migrate["deploy"]["replicas"] == 0
    assert migrate["deploy"]["restart_policy"] == {"condition": "none"}
    for service in (migrate, fleet):
        env = service["environment"]
        assert env["DB_HOST"] == "${DB_HOST:-}"
        assert env["DB_PASSWORD_FILE"] == "/run/secrets/db_password"
    name = stack["secrets"]["db_password"]["name"]
    assert name == "${DB_PASSWORD_SECRET:-thermoctl_fleet_db_password}"
    assert not (SWARM / "stack.mariadb.yaml").exists()


def test_every_secret_of_the_stack_is_named_after_what_it_holds() -> None:
    """SECRET-ART: the keys under `secrets:` say password/key, not what the value is used for."""
    stack = _stack()
    assert sorted(stack["secrets"]) == ["alerts_key", "db_password", "totp"]
    sources = {s["source"] for s in stack["services"]["fleet"]["secrets"]}
    assert sources == set(stack["secrets"])


def test_the_documented_server_rulebook_deviations_still_hold() -> None:
    """The `Abweichung ...` lines in stack.yaml rest on these facts; change one, change both."""
    text = (SWARM / "stack.yaml").read_text()
    fleet = _stack()["services"]["fleet"]["deploy"]
    assert fleet["replicas"] == "${FLEET_REPLICAS:-1}"
    assert fleet["placement"]["constraints"] == ["node.id == ${FLEET_NODE_ID}"]
    assert fleet["update_config"]["order"] == "stop-first"
    rules = ("VORLAGE-STACK[order: start-first]", "STATELESS", "VORLAGE-SECRET[bootstrap_token]")
    for rule in rules:
        assert f"Abweichung {rule}:" in text
    assert "Abweichung VORLAGE-DATEI[deploy/swarm/placement.sh]:" in text
    assert not (SWARM / "bootstrap_token").exists()


def test_stack_publishes_the_port_through_the_routing_mesh() -> None:
    stack = _stack()
    fleet = stack["services"]["fleet"]
    assert fleet["ports"] == [
        {"target": 8000, "published": "${PUBLISHED_PORT:-28000}", "protocol": "tcp",
         "mode": "ingress"}
    ]
    assert fleet["deploy"]["replicas"] == "${FLEET_REPLICAS:-1}"
    assert fleet["deploy"]["update_config"]["order"] == "stop-first"
    text = (SWARM / "stack.yaml").read_text()
    assert "FLEET_UI_TRUSTED_PROXIES" in text and "firewall" in text.lower()


def test_override_example_attaches_the_existing_proxy_overlay() -> None:
    import yaml

    override = yaml.safe_load((SWARM / "override.example.yaml").read_text())
    assert override["version"] == _stack()["version"]
    assert override["services"]["fleet"]["networks"] == {"proxy": {"aliases": ["${FLEET_STACK}"]}}


def _entrypoint(env: dict[str, str], command: list[str], tmp_path: Path,
                ) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "bin-python"
    fake.mkdir(exist_ok=True)
    link = fake / "python"
    if not link.exists():
        # A symlink would lose the virtualenv; a wrapper keeps it.
        link.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        link.chmod(0o755)
    full = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT), **env}
    return subprocess.run(  # noqa: S603 -- fixed argument list
        ["/bin/sh", str(SWARM / "entrypoint.sh"), *command],
        env=full, capture_output=True, text=True, check=False, timeout=60, cwd=ROOT,
    )


def test_entrypoint_migrates_and_accepts_a_database_ahead_of_the_image(tmp_path: Path) -> None:
    database = tmp_path / "fleet.sqlite3"
    env = {"FLEET_DATABASE_URL": f"sqlite:///{database}", "DB_HOST": ""}
    first = _entrypoint(env, ["migrate"], tmp_path)
    assert first.returncode == 0, first.stderr
    with sqlite3.connect(database) as connection:
        head = connection.execute("select version_num from alembic_version").fetchone()[0]
        # Behind: one revision back is migrated again, with a snapshot first.
        connection.execute("update alembic_version set version_num = ?", ("from-a-newer-image",))
    ahead = _entrypoint(env, ["migrate"], tmp_path)
    assert ahead.returncode == 0, ahead.stderr
    assert "neuer als dieses Image" in ahead.stdout
    with sqlite3.connect(database) as connection:
        assert connection.execute("select version_num from alembic_version").fetchone()[0] != head


@pytest.mark.sqlite_only("snapshot of the SQLite file, written by a separate process")
def test_entrypoint_keeps_a_sqlite_snapshot_before_it_migrates(tmp_path: Path) -> None:
    from alembic import command

    from fleet.storage import _alembic_config

    database = tmp_path / "fleet.sqlite3"
    url = f"sqlite:///{database}"
    command.upgrade(_alembic_config(url), "head-1")
    result = _entrypoint({"FLEET_DATABASE_URL": url, "DB_HOST": ""}, ["migrate"], tmp_path)
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.glob("fleet.sqlite3.vor-*"))


def test_entrypoint_builds_a_database_url_that_keeps_every_character(tmp_path: Path) -> None:
    from sqlalchemy.engine import make_url

    secret = tmp_path / "db_password"
    secret.write_text(DB_PASSWORD + "\n")
    result = _entrypoint(
        {"DB_HOST": "db.test", "DB_PORT": "3306", "DB_NAME": "fleet", "DB_USER": "fleet",
         "DB_PASSWORD_FILE": str(secret)},
        ["db", "sh", "-c", 'printf %s "$FLEET_DATABASE_URL"'], tmp_path,
    )
    assert result.returncode == 0, result.stderr
    url = make_url(result.stdout)
    assert url.password == DB_PASSWORD and url.host == "db.test"


# --- linting --------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck missing")
@pytest.mark.parametrize(
    "script",
    ["deploy/swarm/update.sh", "deploy/swarm/setup.sh", "deploy/swarm/settings.sh",
     "deploy/swarm/admin.sh", "deploy/swarm/healthcheck.sh", "deploy/swarm/lib.sh",
     "deploy/swarm/lock.sh", "scripts/swarm-deploy.sh"],
)
def test_shellcheck_follows_sourced_files_from_any_directory(script: str, tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [shutil.which("shellcheck") or "shellcheck", "-x", str(ROOT / script)],
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stdout


def test_settings_menu_entries_are_unique_and_secrets_opens_its_group(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # A whiptail double: records every call, picks "Secrets" in the main menu, then cancels.
    log = tmp_path / "whiptail.log"
    double = tmp_path / "ui" / "whiptail"
    double.parent.mkdir()
    double.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\037" "$@" >> "$WT_LOG"; printf "\\036" >> "$WT_LOG"\n'
        '[ -e "$WT_LOG.picked" ] && exit 1\n: > "$WT_LOG.picked"; printf Secrets >&2\n'
    )
    double.chmod(0o755)
    stub["PATH"] = f"{double.parent}:{stub['PATH']}"
    stub["WT_LOG"] = str(log)
    stub["TERM"] = "xterm"
    master, slave = pty.openpty()
    try:
        subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(SWARM / "settings.sh")],
            env=stub, stdin=slave, stdout=slave, stderr=subprocess.PIPE, check=False, timeout=45,
        )
    finally:
        os.close(master)
        os.close(slave)
    calls = [c.split("\x1f") for c in log.read_text().split("\x1e") if "--menu" in c]
    main = calls[0]
    # After --menu: text, height, width, list height, then tag/label pairs.
    items = main[main.index("--menu") + 5 : -1]
    tags = items[::2]
    assert "Secrets" in tags and len(tags) == len(set(tags)), tags
    assert "FLEET_TOTP_SECRET" in calls[1]


# --- Findings of the cross review ---------------------------------------------

OVERRIDE = """services:
  fleet:
    networks:
      proxy:
        aliases: ["t"]
  migrate:
    networks:
      proxy:
networks:
  proxy:
    external: true
    name: "proxy"
"""


def test_the_migration_job_gets_the_override_but_not_its_fleet_part(stub: dict[str, str]) -> None:
    Path(stub["FLEET_SWARM_OVERRIDE"]).write_text(OVERRIDE)
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    migrate = (Path(stub["STUB"]) / "files_migrate").read_text()
    assert 'name: "proxy"' in migrate and "aliases" not in migrate and "\n  fleet:" not in migrate
    assert "aliases" in (Path(stub["STUB"]) / "files_full").read_text()


def test_the_running_version_gets_the_new_entrypoint_before_the_migration(
    stub: dict[str, str],
) -> None:
    # Its old entrypoint refuses a newer database, so Swarm's rollback would not start.
    stub["STUB_ENTRY_CONFIG"] = "t_entry_old"
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    switch = _index(stub, "docker service update --config-rm t_entry_old")
    assert "target=/fleet-entrypoint.sh" in _calls(stub)[switch]
    migration = next(i for i, c in enumerate(_calls(stub))
                     if c.startswith("docker service update") and c.endswith("t_migrate"))
    assert switch < migration


def test_nothing_is_migrated_when_the_running_version_does_not_take_the_new_entrypoint(
    stub: dict[str, str],
) -> None:
    stub["STUB_ENTRY_CONFIG"] = "t_entry_old"
    stub["STUB_ROLLOUT"] = "rollback_completed"
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "nichts migriert" in result.stderr
    assert not [c for c in _calls(stub) if c.endswith("t_migrate")]
    assert _env_text(stub) == NEW_ENV


def test_entrypoint_still_reads_the_url_secret_of_older_stacks(tmp_path: Path) -> None:
    secret = tmp_path / "url"
    secret.write_text("sqlite:////from/secret.sqlite3")
    result = _entrypoint(
        {"FLEET_DATABASE_URL_FILE": str(secret), "DB_HOST": ""},
        ["db", "printenv", "FLEET_DATABASE_URL"], tmp_path,
    )
    assert result.stdout.strip() == "sqlite:////from/secret.sqlite3", result.stderr


@pytest.mark.sqlite_only("snapshot of the SQLite file, written by a separate process")
def test_a_second_attempt_keeps_the_first_sqlite_snapshot(tmp_path: Path) -> None:
    from alembic import command

    from fleet.storage import _alembic_config

    database = tmp_path / "fleet.sqlite3"
    url = f"sqlite:///{database}"
    command.upgrade(_alembic_config(url), "head-1")
    before = database.read_bytes()
    env = {"FLEET_DATABASE_URL": url, "DB_HOST": ""}
    assert _entrypoint(env, ["migrate"], tmp_path).returncode == 0
    database.write_bytes(before)
    assert _entrypoint(env, ["migrate"], tmp_path).returncode == 0
    assert len(list(tmp_path.glob("fleet.sqlite3.vor-*"))) == 2


def test_update_stops_when_the_env_file_changed_while_it_asked(stub: dict[str, str]) -> None:
    stub["STUB_RACE"] = "1"
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "Env-Datei wurde geändert" in result.stderr
    assert "FLEET_IMAGE_TAG=sha-9999999" in _env_text(stub)


def test_the_url_helper_service_is_removed_when_reading_fails(stub: dict[str, str]) -> None:
    _set_env(stub, URL_ENV)
    stub["STUB_URL_PASSWORD_FAIL"] = "1"
    assert _run("update.sh", stub, "--tag", "sha-2222222", "--yes").returncode != 0
    created = _index(stub, "docker service create")
    assert "docker service rm t_db-import" in _calls(stub)[created:]
    assert _env_text(stub) == URL_ENV


def test_a_digest_reference_is_remembered_in_the_env_file(stub: dict[str, str]) -> None:
    ref = f"{REPO}@sha256:{'0' * 63}2"
    _ok(_run("update.sh", stub, ref))
    text = _env_text(stub)
    assert f"FLEET_IMAGE_REF={ref}" in text and "FLEET_IMAGE_TAG" not in text


def test_apply_in_settings_keeps_an_image_named_by_reference(
    stub: dict[str, str], tmp_path: Path
) -> None:
    ref = f"{REPO}@sha256:{'0' * 63}2"
    env = NEW_ENV.replace("FLEET_IMAGE_TAG=sha-1111111", f"FLEET_IMAGE_REF={ref}")
    _set_env(stub, env + "FLEET_PUBLIC_URL=https://f.example.org\n"
             "FLEET_UI_TRUSTED_PROXIES=10.0.0.1\n")
    swarm = tmp_path / "copy" / "deploy" / "swarm"
    shutil.copytree(SWARM, swarm)
    shutil.copy(ROOT / ".env.example", tmp_path / "copy")
    (swarm / "update.sh").write_text('#!/usr/bin/env bash\necho "$*" > "$STUB/update_args"\n')
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "whiptail").write_text(
        '#!/usr/bin/env bash\ncase "$*" in *--yesno*) exit 0 ;; *--menu*) ;; *) exit 0 ;; esac\n'
        'n=$(cat "$STUB/menus" 2>/dev/null || echo 0); echo $((n+1)) > "$STUB/menus"\n'
        'case $n in 0) printf Anwenden >&2 ;; 1) printf A >&2 ;; *) exit 1 ;; esac\n'
    )
    (ui / "whiptail").chmod(0o755)
    stub["PATH"] = f"{ui}:{stub['PATH']}"
    stub["TERM"] = "xterm"
    master, slave = pty.openpty()
    try:
        os.write(master, b"\n")  # "Enter zum Zurueckkehren"
        subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(swarm / "settings.sh")],
            env=stub, stdin=slave, stdout=slave, stderr=subprocess.PIPE, check=False, timeout=45,
        )
    finally:
        os.close(master)
        os.close(slave)
    args = (Path(stub["STUB"]) / "update_args").read_text().split()
    assert ref in args and "--tag" not in args and "--force" in args


def test_the_hint_of_the_old_setup_call_names_a_command_that_works(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub["SETUP_DB_HOST"] = ""
    stub["FLEET_SWARM_ENV"] = str(tmp_path / "new.env")
    ref = f"{REPO}@sha256:{'0' * 63}2"
    out = _ok(_run("setup.sh", stub, ref, "t"))
    assert f"update.sh --env-file {tmp_path / 'new.env'} '{ref}'" in out
    assert f"--tag {REPO}" not in out


# --- Database URL (Lino 8.12.) --------------------------------------------------


def test_setup_without_a_database_answer_does_not_fall_back_to_sqlite(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS.replace("DB_HOST=db.test\n", ""))
    assert result.returncode != 0
    assert "MariaDB ist der Standard" in result.stdout + result.stderr
    assert not target.exists()


@pytest.mark.parametrize(
    ("stack", "secret"),
    [("fleet", "thermoctl_fleet_db_password"), ("t", "t_db_password")],
)
def test_the_password_secret_has_the_product_name_for_the_default_stack(
    stub: dict[str, str], tmp_path: Path, stack: str, secret: str
) -> None:
    result, target = _setup(
        stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n", "--no-deploy", "--stack", stack
    )
    _ok(result)
    assert f"DB_PASSWORD_SECRET={secret}\n" in target.read_text()


def test_update_takes_the_url_secret_over_even_on_the_current_tag(stub: dict[str, str]) -> None:
    _set_env(stub, URL_ENV)
    stub["STUB_LIVE_IMAGE"] = f"{REPO}:sha-1111111"
    stub["STUB_FRESH"] = "1"
    for name in ("t_database_v1", "totp", "alerts"):
        (Path(stub["STUB"]) / f"secret_{name}").write_text("x")
    (Path(stub["STUB"]) / "volume").write_text("")
    _ok(_run("update.sh", stub, "--tag", "sha-1111111", "--yes"))
    assert "FLEET_DATABASE_SECRET" not in _env_text(stub)
    stack = (Path(stub["STUB"]) / "stack_full.yaml").read_text()
    assert "fleet_database_url" not in stack and "target: db_password" in stack


def test_a_deploy_never_starts_a_url_installation_on_sqlite(stub: dict[str, str]) -> None:
    _set_env(stub, URL_ENV)
    result = _run("scripts/swarm-deploy.sh", stub)
    assert result.returncode != 0
    assert "update.sh" in result.stderr
    assert not [c for c in _calls(stub) if c.startswith("STACK")]


# --- No promises the web UI cannot keep (card AEB5B1E5) ------------------------

PROMISE_FILES = ["deploy/swarm/settings.sh", "deploy/swarm/setup.sh",
                 "deploy/swarm/update.sh", "docs/SWARM.md"]


@pytest.mark.parametrize("path", PROMISE_FILES)
def test_no_file_says_a_setting_can_be_changed_in_the_web_ui(path: str) -> None:
    text = (ROOT / path).read_text()
    assert not re.findall(r"^.*(?:\bPWA\b|\blive[:/ ]+(?:auch|Neustart)).*$", text, re.MULTILINE)


def test_settings_says_where_a_value_is_changed_and_when_it_applies(
    stub: dict[str, str],
) -> None:
    listing = _ok(_run("settings.sh", stub, "--list"))
    info = _ok(_run("settings.sh", stub, "--info", "FLEET_PUBLIC_URL"))
    assert "PWA" not in listing + info
    assert "Weboberfläche" in info and "nach dem nächsten Rollout" in info


def _table_keys() -> list[tuple[str, str, bool]]:
    """(key, type, is secret) for every setting --info can show."""

    rows = [
        line.split("\t")
        for line in (SWARM / "config-extra.tsv").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    return [(row[0], row[2], row[9] == "1") for row in rows]


@pytest.mark.parametrize(("key", "kind", "secret"), _table_keys())
def test_info_says_for_every_setting_where_it_really_lives(
    stub: dict[str, str], key: str, kind: str, secret: bool
) -> None:
    info = _ok(_run("settings.sh", stub, "--info", key))
    if secret:
        # Never "in the env file" right under "never in the file" (M1).
        assert "nur in der Env-Datei" not in info
        assert "steht im Docker-Secret" in info
        holder = {"DB_PASSWORD": "DB_PASSWORD_SECRET", "FLEET_TOTP_KEY": "FLEET_TOTP_SECRET"}
        assert holder.get(key, "FLEET_ALERTS_SECRET") in info
        # The script cannot know the value, so it must not call it empty.
        assert "Aktuell:" not in info and "Default:" not in info
        # The TOTP key must not be presented as something to swap.
        assert ("keine Anmeldung mit Code" in info) == (key == "FLEET_TOTP_KEY")
        assert ("nach dem nächsten Rollout" in info) == (key != "FLEET_TOTP_KEY")
    elif kind == "readonly":
        assert "nur in der Env-Datei" in info and "nur an" in info
        assert "Rollout" not in info.split("Wirkung:")[1]
    elif key not in server_settings.FIELDS:
        assert "nur in der Env-Datei" in info and "nach dem nächsten Rollout" in info
    else:
        assert "nur in der Env-Datei" not in info and "nach dem nächsten Rollout" in info
    # server_settings is the one catalogue of what the web UI knows; the menu must agree.
    field = server_settings.FIELDS.get(key)
    assert ("Weboberfläche" in info) == (field is not None)
    if field is None:
        return
    assert "hat Vorrang" in info
    if field.kind == "derived":
        assert "aus der öffentlichen Adresse" in info and "änderbar" not in info
    else:
        assert "änderbar" in info and "sperrt das Feld" in info


def test_the_notes_in_the_menu_say_what_the_web_ui_can_change(
    stub: dict[str, str], tmp_path: Path
) -> None:
    log = tmp_path / "whiptail.log"
    double = tmp_path / "ui" / "whiptail"
    double.parent.mkdir()
    # First menu: open "Hinweise"; everything afterwards is confirmed or left.
    double.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\037" "$@" >> "$WT_LOG"; printf "\\036" >> "$WT_LOG"\n'
        '[[ " $* " == *" --menu "* ]] || exit 0\n'
        '[ -e "$WT_LOG.picked" ] && exit 1\n: > "$WT_LOG.picked"; printf Hinweise >&2\n'
    )
    double.chmod(0o755)
    stub.update(PATH=f"{double.parent}:{stub['PATH']}", WT_LOG=str(log), TERM="xterm")
    master, slave = pty.openpty()
    try:
        subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(SWARM / "settings.sh")],
            env=stub, stdin=slave, stdout=slave, stderr=subprocess.PIPE, check=False, timeout=45,
        )
    finally:
        os.close(master)
        os.close(slave)
    shown = log.read_text()
    assert "Wirkung der Einstellungen" in shown
    assert "PWA" not in shown and "live" not in shown
    assert "nicht in der Weboberfläche" not in shown
    assert "Einstellungen" in shown and "Weboberfläche" in shown and "Vorrang" in shown
    # The script says "Sie" elsewhere; no switching to "du".
    assert not re.search(r"\b([Dd]u|[Dd]ein\w*)\b", shown)


# --- A missing value is explained in German (card AEB5B1E5) --------------------


def test_no_file_in_deploy_swarm_leaves_the_message_to_the_shell() -> None:
    found = [
        f"{path.name}: {line.strip()}"
        for path in sorted(SWARM.iterdir()) if path.is_file()
        for line in path.read_text().splitlines()
        if re.search(r"\$\{[A-Za-z0-9_]+:?\?", line)
    ]
    assert not found, found


def _explains(out: str, what: str, where: str) -> None:
    assert what in out, out
    assert f"Ort: {where}" in out, out
    assert "Nächster Schritt:" in out, out
    assert "parameter null or not set" not in out, out


@pytest.mark.parametrize(("script", "args"), [
    ("update.sh", ["--tag", "sha-2222222", "--yes"]),
    ("healthcheck.sh", []),
    ("scripts/swarm-deploy.sh", []),
])
@pytest.mark.parametrize(
    "key", ["FLEET_STACK", "FLEET_NODE_ID", "FLEET_TOTP_SECRET", "FLEET_ALERTS_SECRET"]
)
def test_a_missing_setting_names_it_the_file_and_the_next_step(
    stub: dict[str, str], script: str, args: list[str], key: str
) -> None:
    _set_env(stub, "".join(
        line for line in NEW_ENV.splitlines(keepends=True) if not line.startswith(f"{key}=")
    ))
    before = _env_text(stub)
    result = _run(script, stub, *args)
    assert result.returncode != 0
    _explains(result.stdout + result.stderr, key, stub["FLEET_SWARM_ENV"])
    assert _env_text(stub) == before
    assert not any(c.startswith(("docker stack", "docker secret create")) for c in _calls(stub))


@pytest.mark.parametrize(
    ("key", "value"), [("FLEET_STACK", "t"), ("FLEET_TOTP_SECRET", "totp"),
                       ("FLEET_ALERTS_SECRET", "alerts")]
)
def test_the_named_next_step_repairs_the_file(
    stub: dict[str, str], tmp_path: Path, key: str, value: str
) -> None:
    # A folder with a blank, the file given relative: the command must still work from anywhere.
    folder = tmp_path / "My Fleet"
    folder.mkdir()
    (folder / "prod.env").write_text(NEW_ENV.replace(f"{key}={value}\n", ""))
    stub["FLEET_SWARM_ENV"] = "prod.env"
    out = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(SWARM / "update.sh"), "--tag", "sha-2222222", "--yes"],
        env=stub, cwd=folder, capture_output=True, text=True, check=False, timeout=120,
    )
    command = re.search(r"dann: (.*)<Name>$", out.stderr, re.MULTILINE)
    assert command, out.stderr
    _ok(subprocess.run(  # noqa: S603 -- the command the message names
        shlex.split(command[1] + value), env=stub, cwd="/",
        capture_output=True, text=True, check=False, timeout=120,
    ))
    stub["FLEET_SWARM_ENV"] = str(folder / "prod.env")
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))


@pytest.mark.parametrize("script", ["update.sh", "healthcheck.sh"])
def test_a_missing_env_file_is_explained(stub: dict[str, str], script: str) -> None:
    Path(stub["FLEET_SWARM_ENV"]).unlink()
    result = _run(script, stub)
    assert result.returncode != 0
    _explains(result.stderr, "Konfiguration", stub["FLEET_SWARM_ENV"])
    assert "Die Datei mit der Konfiguration gibt es nicht." in result.stderr
    # A typo in --env-file must not send people to setup.sh first.
    assert "den Pfad prüfen" in result.stderr and "setup.sh" in result.stderr


@pytest.mark.parametrize(("script", "option"), [
    *(("setup.sh", o) for o in ("--env-file", "--answers-file", "--stack", "--tag")),
    *(("update.sh", o) for o in ("--env-file", "--tag", "--stack")),
    *(("settings.sh", o) for o in
      ("--env", "--get", "--set", "--unset", "--info", "--secret-file")),
])
def test_an_option_without_its_value_is_explained(
    stub: dict[str, str], script: str, option: str
) -> None:
    result = _run(script, stub, option)
    assert result.returncode == 64, result.stdout + result.stderr
    _explains(result.stderr, option, f"Aufruf von {script}")
    assert f"{script} --help" in result.stderr


@pytest.mark.parametrize("name", ["${FLEET_PROXY_NETWORK}", "${FLEET_PROXY_NETWORK:?set it}"])
@pytest.mark.parametrize("script", ["update.sh", "scripts/swarm-deploy.sh"])
def test_an_overlay_without_its_network_name_is_explained(
    stub: dict[str, str], script: str, name: str
) -> None:
    # Today's example, and a copy made from the example before.
    example = (SWARM / "override.example.yaml").read_text()
    Path(stub["FLEET_SWARM_OVERRIDE"]).write_text(
        example.replace('name: "${FLEET_PROXY_NETWORK}"', f'name: "{name}"')
    )
    args = ["--tag", "sha-2222222", "--yes"] if script == "update.sh" else []
    result = _run(script, stub, *args)
    assert result.returncode != 0
    _explains(result.stdout + result.stderr, "FLEET_PROXY_NETWORK", stub["FLEET_SWARM_ENV"])
    assert not any(c.startswith("docker stack") for c in _calls(stub))


def test_an_overlay_with_its_own_fallback_network_still_deploys(stub: dict[str, str]) -> None:
    Path(stub["FLEET_SWARM_OVERRIDE"]).write_text(
        OVERRIDE.replace('name: "proxy"', 'name: "${FLEET_PROXY_NETWORK:-fleet-proxy}"')
    )
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))


def test_no_message_shows_a_value_from_the_file(stub: dict[str, str]) -> None:
    marker = "sehr-geheim-4711"
    _set_env(stub, NEW_ENV.replace("FLEET_TOTP_SECRET=totp\n", "")
             + f"FLEET_TOTP_KEY={marker}\nDB_PASSWORD={marker}\n")
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert marker not in result.stdout + result.stderr


# --- A half-finished env file is named in German and repaired by setup.sh (card F7C96276) ---

_REQUIRED = ("FLEET_STACK", "FLEET_IMAGE_TAG", "FLEET_NODE_ID", "FLEET_TOTP_SECRET",
             "FLEET_ALERTS_SECRET")
_HALF_ENV = (
    "FLEET_PUBLIC_URL=https://fleet.example.org\nFLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n"
    "DB_HOST=db.test\nDB_PORT=3306\nDB_NAME=fleet\nDB_USER=fleet\n"
)


def _setup_on(stub: dict[str, str], tmp_path: Path, env_text: str, *args: str,
              answers: str = "CHECK_NETWORK=dbnet\n") -> tuple[
                  subprocess.CompletedProcess[str], Path]:
    """setup.sh --non-interactive on an env file that already exists."""
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    target = tmp_path / "half.env"
    target.write_text(env_text)
    answers_file = tmp_path / "answers"
    answers_file.write_text(answers + f"DB_PASSWORD={DB_PASSWORD}\n")
    result = _run("setup.sh", stub, "--non-interactive", "--env-file", str(target),
                  "--answers-file", str(answers_file), "--tag", "sha-2222222", *args)
    return result, target


def test_setup_names_what_a_half_finished_env_file_lacks_and_repairs_it(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup_on(stub, tmp_path, _HALF_ENV)
    out = _ok(result)
    assert "Die Konfiguration ist unvollständig" in out
    assert f"Ort: {target}" in out
    for key in ("FLEET_STACK", "FLEET_NODE_ID", "FLEET_TOTP_SECRET", "FLEET_ALERTS_SECRET"):
        assert key in out
    text = target.read_text()
    for line in ("FLEET_STACK=fleet", "FLEET_NODE_ID=NODE1", "FLEET_TOTP_SECRET=fleet_totp_v1",
                 "FLEET_ALERTS_SECRET=fleet_alerts_v1", "FLEET_IMAGE_TAG=sha-2222222",
                 "FLEET_PUBLIC_URL=https://fleet.example.org"):
        assert line in text
    assert "0 Fehler" in _ok(_run("settings.sh", stub, "--env", str(target), "--check"))
    assert (Path(stub["STUB"]) / "secret_fleet_totp_v1").exists()


def test_setup_treats_the_placeholders_of_the_template_as_missing(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # What a hand copy of .env.example leaves behind.
    copied = _HALF_ENV + "".join(
        f"{key}=<{key.removeprefix('FLEET_')}>\n" for key in _REQUIRED
    )
    result, target = _setup_on(stub, tmp_path, copied)
    out = _ok(result)
    assert "Die Konfiguration ist unvollständig" in out
    assert "=<" not in target.read_text()
    assert "FLEET_STACK=fleet" in target.read_text()
    assert "0 Fehler" in _ok(_run("settings.sh", stub, "--env", str(target), "--check"))


def test_setup_does_not_guess_sqlite_when_the_env_file_never_named_a_database(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup_on(stub, tmp_path, "FLEET_STACK=t\n", "--no-deploy")
    assert result.returncode != 0
    out = result.stdout + result.stderr
    assert "DB_HOST" in out and "Die Konfiguration ist unvollständig" in out
    assert "Nächster Schritt" in out
    assert not list(Path(stub["STUB"]).glob("secret_*"))
    assert target.read_text() == "FLEET_STACK=t\n"


def test_setup_stays_quiet_about_a_complete_env_file(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup_on(stub, tmp_path, NEW_ENV + "DB_HOST=\n", "--no-deploy")
    assert "unvollständig" not in _ok(result)


def test_update_points_at_setup_for_a_missing_setting(stub: dict[str, str]) -> None:
    _set_env(stub, NEW_ENV.replace("FLEET_STACK=t\n", ""))
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "setup.sh" in result.stderr


# --- setup.sh asks for the alarm mail and derives the passkey address (card F7C96276, M5/S8) ---

_MAIL = (
    "FLEET_ALERT_SMTP_HOST=smtp.example.org\nFLEET_ALERT_SMTP_FROM=fleet@example.org\n"
    "FLEET_ALERT_SMTP_TO=lino@example.org,vaty@example.org\n"
)


def test_setup_takes_the_alarm_mail_settings_and_names_what_is_left(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n" + _MAIL, "--no-deploy")
    out = _ok(result)
    text = target.read_text()
    for line in ("FLEET_ALERT_SMTP_HOST=smtp.example.org", "FLEET_ALERT_SMTP_PORT=587",
                 "FLEET_ALERT_SMTP_FROM=fleet@example.org",
                 "FLEET_ALERT_SMTP_TO=lino@example.org,vaty@example.org",
                 "FLEET_ALERT_SMTP_TLS_MODE=starttls"):
        assert line in text
    assert "Alarme gehen per Mail an lino@example.org,vaty@example.org" in out
    assert "0 Fehler" in _ok(_run("settings.sh", stub, "--env", str(target), "--check"))


def test_setup_warns_that_alarms_go_nowhere_without_a_channel(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n", "--no-deploy")
    out = _ok(result)
    assert "Alarme gehen noch nirgends hin" in out
    assert "settings.sh" in out


@pytest.mark.parametrize(("line", "reason"), [
    ("FLEET_ALERT_SMTP_FROM=kein-mail", "Absender"),
    ("FLEET_ALERT_SMTP_TO=a@b.de,kaputt", "Empfänger"),
    ("FLEET_ALERT_SMTP_TLS_MODE=ssl", "starttls"),
])
def test_setup_rejects_a_broken_alarm_mail_answer(
    stub: dict[str, str], tmp_path: Path, line: str, reason: str
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n" + _MAIL + line + "\n",
                            "--no-deploy")
    assert result.returncode != 0
    assert reason in result.stdout + result.stderr
    assert not target.exists()


def test_setup_derives_the_passkey_address_from_the_public_address(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n", "--no-deploy")
    _ok(result)
    text = target.read_text()
    assert "FLEET_WEBAUTHN_ORIGIN=https://fleet.example.org\n" in text
    assert "FLEET_WEBAUTHN_RP_ID=fleet.example.org\n" in text
    assert "FLEET_WEBAUTHN_RP_NAME=Fleet\n" in text


def test_setup_keeps_a_passkey_address_that_was_set_by_hand(
    stub: dict[str, str], tmp_path: Path
) -> None:
    answers = ANSWERS + "DB_PASSWORD=x\nFLEET_WEBAUTHN_RP_ID=example.org\n"
    result, target = _setup(stub, tmp_path, answers, "--no-deploy")
    _ok(result)
    assert "FLEET_WEBAUTHN_RP_ID=example.org\n" in target.read_text()


def test_setup_leaves_the_passkey_address_empty_without_a_public_address(
    stub: dict[str, str], tmp_path: Path
) -> None:
    no_url = ANSWERS.replace("FLEET_PUBLIC_URL=https://fleet.example.org\n", "")
    answers = no_url + "DB_PASSWORD=x\n"
    result, target = _setup(stub, tmp_path, answers, "--no-deploy")
    _ok(result)
    assert "FLEET_WEBAUTHN_ORIGIN=\n" in target.read_text()


# --- setup.sh creates the first account (card F7C96276, M6) ----------------------


def _setup_with_terminal(
    stub: dict[str, str], tmp_path: Path, answers: str, typed: bytes
) -> subprocess.CompletedProcess[str]:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    answers_file = tmp_path / "answers"
    answers_file.write_text(
        ANSWERS + "PUBLISHED_PORT=28000\nDB_PORT=3306\nDB_NAME=fleet\nDB_USER=fleet\n"
        + f"DB_PASSWORD={DB_PASSWORD}\n" + answers
    )
    master, slave = pty.openpty()
    try:
        os.write(master, typed)
        return subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(SWARM / "setup.sh"), "--env-file", str(tmp_path / "new.env"),
             "--answers-file", str(answers_file), "--stack", "t", "--tag", "sha-2222222", "--yes"],
            env=stub, stdin=slave, capture_output=True, text=True, check=False, timeout=60,
        )
    finally:
        os.close(master)
        os.close(slave)


def test_setup_creates_the_first_account_when_there_is_none(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # Typed: stack, mail server (empty), proxy address (empty), user name.
    out = _ok(_setup_with_terminal(stub, tmp_path, "", b"\n\n\nlino\n"))
    assert (Path(stub["STUB"]) / "created_user").read_text().strip() == "lino"
    assert "Es gibt noch kein Konto" in out


def test_setup_leaves_the_first_account_for_later_on_an_empty_answer(
    stub: dict[str, str], tmp_path: Path
) -> None:
    out = _ok(_setup_with_terminal(stub, tmp_path, "", b"\n\n\n\n"))
    assert not (Path(stub["STUB"]) / "created_user").exists()
    assert "admin.sh exec python -m fleet.admin create-user" in out


def test_setup_does_not_ask_again_when_an_account_exists(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_USERS"] = "2"
    out = _ok(_setup_with_terminal(stub, tmp_path, "", b"\n\n\n"))
    assert not (Path(stub["STUB"]) / "created_user").exists()
    assert "Es gibt schon 2 Konten" in out


def test_setup_without_a_terminal_names_the_command_for_the_first_account(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n")
    out = _ok(result)
    assert not (Path(stub["STUB"]) / "created_user").exists()
    assert "admin.sh exec python -m fleet.admin create-user" in out


def test_setup_names_the_backup_for_mariadb(stub: dict[str, str], tmp_path: Path) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n")
    out = _ok(result)
    assert "mariadb-dump --single-transaction" in out
    assert "fleet_totp_key" in out and "fleet_alerts" in out
    assert "admin.sh backup" not in out


def test_setup_names_the_backup_for_sqlite(stub: dict[str, str], tmp_path: Path) -> None:
    answers = ANSWERS.replace("DB_HOST=db.test\n", "DB_HOST=-\n")
    out = _ok(_setup(stub, tmp_path, answers)[0])
    assert "admin.sh backup" in out
    assert "mariadb-dump" not in out


# --- setup.sh reads the certificate pin from the public address (card F7C96276) ----------

_REAL_OPENSSL = shutil.which("openssl") or "/usr/bin/openssl"


@pytest.fixture
def served_certificate(stub: dict[str, str], tmp_path: Path) -> str:
    """`openssl s_client` answers with a throw-away certificate; everything
    else is the real openssl. Returns the pin that certificate has."""
    cert, key = tmp_path / "served.crt", tmp_path / "served.key"
    subprocess.run(  # noqa: S603 -- fixed argument list
        [_REAL_OPENSSL, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
         "-subj", "/CN=fleet.example.org", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    der = subprocess.run(  # noqa: S603 -- fixed argument list
        [_REAL_OPENSSL, "x509", "-in", str(cert), "-outform", "DER"],
        check=True, capture_output=True,
    ).stdout
    import hashlib

    stand_in = Path(stub["PATH"].split(":")[0]) / "openssl"
    stand_in.write_text(
        f'#!/usr/bin/env bash\n[[ "$1" == s_client ]] && {{ cat {cert}; exit 0; }}\n'
        f'exec {_REAL_OPENSSL} "$@"\n'
    )
    stand_in.chmod(0o755)
    return f"sha256:{hashlib.sha256(der).hexdigest()}"


def test_setup_offers_the_pin_of_the_served_certificate(
    stub: dict[str, str], tmp_path: Path, served_certificate: str
) -> None:
    out = _ok(_setup_with_terminal(stub, tmp_path, "", b"\n\n\n\n\n"))
    assert served_certificate in out
    assert f"FLEET_CERT_FINGERPRINT={served_certificate}" in (tmp_path / "new.env").read_text()


def test_setup_without_a_terminal_never_pins_a_certificate_by_itself(
    stub: dict[str, str], tmp_path: Path, served_certificate: str
) -> None:
    result, target = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n", "--no-deploy")
    out = _ok(result)
    assert "FLEET_CERT_FINGERPRINT=\n" in target.read_text()
    assert served_certificate not in target.read_text()
    assert "Fingerabdruck" in out and "settings.sh" in out


def test_setup_takes_a_pin_from_the_answers(stub: dict[str, str], tmp_path: Path) -> None:
    pin = "sha256:" + "ab" * 32
    answers = ANSWERS + f"DB_PASSWORD=x\nFLEET_CERT_FINGERPRINT={pin}\n"
    result, target = _setup(stub, tmp_path, answers, "--no-deploy")
    _ok(result)
    assert f"FLEET_CERT_FINGERPRINT={pin}\n" in target.read_text()


def test_setup_rejects_a_pin_in_the_wrong_format(stub: dict[str, str], tmp_path: Path) -> None:
    answers = ANSWERS + "DB_PASSWORD=x\nFLEET_CERT_FINGERPRINT=AB:CD\n"
    result, target = _setup(stub, tmp_path, answers, "--no-deploy")
    assert result.returncode != 0
    assert "Fingerabdruck" in result.stdout + result.stderr
    assert not target.exists()


# --- setup.sh does by itself what used to be handwork (card F7C96276, acceptance f-a8295936) ---


def test_setup_takes_the_proxy_address_from_the_ingress_network(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_INGRESS"] = "10.0.9.0/24"
    answers = ANSWERS.replace("FLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n", "")
    result, target = _setup(stub, tmp_path, answers + f"DB_PASSWORD={DB_PASSWORD}\n")
    out = _ok(result)
    assert "FLEET_UI_TRUSTED_PROXIES=10.0.9.0/24" in target.read_text()
    assert "10.0.9.0/24" in out and "ingress" in out


def test_setup_keeps_a_proxy_address_that_was_given(stub: dict[str, str], tmp_path: Path) -> None:
    stub["STUB_INGRESS"] = "10.0.9.0/24"
    result, target = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n")
    _ok(result)
    assert "FLEET_UI_TRUSTED_PROXIES=10.0.0.0/24" in target.read_text()


def test_setup_creates_the_database_and_its_user_with_admin_access(
    stub: dict[str, str], tmp_path: Path
) -> None:
    admin = "DB_ADMIN_USER=root\nDB_ADMIN_PASSWORD=admin-pw\n"
    result, target = _setup(stub, tmp_path, ANSWERS + admin)
    out = _ok(result)
    state = Path(stub["STUB"])
    sql = (state / "provision_sql").read_text()
    password = (state / "secret_t_db_password").read_text()
    assert re.fullmatch(r"[0-9a-f]{48}", password)
    assert "CREATE DATABASE IF NOT EXISTS `fleet`" in sql
    assert "CREATE USER IF NOT EXISTS 'fleet'@'%'" in sql and password in sql
    assert "GRANT ALL PRIVILEGES ON `fleet`.* TO 'fleet'@'%'" in sql
    assert (state / "admin_password").read_text() == "admin-pw"
    # The admin password and the new one stay out of the file, the log and the output.
    for text in (target.read_text(), "\n".join(_calls(stub)), out):
        assert "admin-pw" not in text and password not in text
    assert _index(stub, "docker run --rm -i") < _index(stub, "docker run --rm --network dbnet")


def test_setup_creates_no_database_without_admin_access(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n")
    _ok(result)
    assert not (Path(stub["STUB"]) / "provision_sql").exists()


def test_setup_stops_when_the_database_cannot_be_created(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_PROVISION_FAIL"] = "1"
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_ADMIN_USER=root\nDB_ADMIN_PASSWORD=admin-pw\n")
    assert result.returncode != 0
    assert "Datenbank oder Benutzer konnten nicht angelegt werden" in result.stdout + result.stderr
    assert not (Path(stub["STUB"]) / "secret_t_db_password").exists()


def test_setup_ends_with_a_checklist_of_what_is_still_open(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n")
    out = _ok(result)
    tail = out[out.index("Was jetzt noch fehlt"):]
    assert "[x] Fleet läuft" in tail
    assert "[x] Über https://fleet.example.org erreichbar" in tail
    assert "[ ] Port 28000" in tail and "firewall.sh apply" in tail  # no proxy address was given
    assert "[ ] Alarm-Mail" in tail
    assert "docs/PROXY.md" in out and "docs/EINRICHTUNG.md" in tail


def test_the_checklist_says_when_the_public_address_does_not_answer(
    stub: dict[str, str], tmp_path: Path
) -> None:
    (Path(stub["STUB"]) / "x").write_text("")
    curl = Path(stub["PATH"].split(":")[0]) / "curl"
    curl.write_text("#!/usr/bin/env bash\n[[ \"$*\" == *fleet.example.org* ]] && exit 7\n"
                    + curl.read_text().split("\n", 1)[1])
    result, _ = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n", "--skip-checks")
    out = _ok(result)
    assert "[ ] Über https://fleet.example.org erreichbar" in out
    assert "docs/PROXY.md" in out


def test_setup_with_sqlite_prints_no_empty_steps(stub: dict[str, str], tmp_path: Path) -> None:
    result, _ = _setup(stub, tmp_path, "DB_HOST=\nFLEET_PUBLIC_URL=\n")
    out = _ok(result)
    assert "Verbindungsprüfung" not in out and "nichts zu prüfen" not in out
    assert "Schritt 5: Secrets" not in out


def test_the_deploy_scripts_speak_german(stub: dict[str, str], tmp_path: Path) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD={DB_PASSWORD}\n")
    out = _ok(result)
    for english in ("Rollout completed", "Migration complete", "Password:", "Add this account"):
        assert english not in out


@pytest.mark.parametrize(
    ("doc", "needles"),
    [
        ("docs/PROXY.md", ["Zoraxy", "/v1/commands", "Pufferung", "X-Forwarded-For", "Timeout",
                           "nginx", "Caddy"]),
        ("docs/EINRICHTUNG.md", ["setup.sh", "Zoraxy", "Basisstation", "Bestätigungscode", "Alarm",
                                 "Sicherung", "thermoctl-token", "fallback-fleet-address"]),
    ],
)
def test_the_german_guides_cover_what_the_card_asks_for(doc: str, needles: list[str]) -> None:
    text = (ROOT / doc).read_text()
    for needle in needles:
        assert needle in text, (doc, needle)


def test_swarm_md_no_longer_sends_the_reader_to_create_user_by_hand_as_a_step() -> None:
    text = (ROOT / "docs/SWARM.md").read_text()
    assert "legt den ersten Zugang an" in text


def test_a_hand_copied_template_is_asked_again_instead_of_taken_as_the_answers(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # .env.example copied to .env: empty values are no decisions, so the questions come
    # (found on a real swarm: the file silently chose SQLite and no address, no alarm mail).
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    target = tmp_path / "copy.env"
    shutil.copy(ROOT / ".env.example", target)
    no_tls = Path(stub["PATH"].split(":")[0]) / "openssl"  # the address answers nothing here
    no_tls.write_text(
        f'#!/usr/bin/env bash\n[[ "$1" == s_client ]] && exit 1\nexec {_REAL_OPENSSL} "$@"\n'
    )
    no_tls.chmod(0o755)
    answers = tmp_path / "answers"
    answers.write_text(f"CHECK_NETWORK=dbnet\nDB_PASSWORD={DB_PASSWORD}\n")
    # stack, address, mail, db host, then the four database fields
    typed = b"\nhttps://fleet.example.org\n\ndb.test\n\n\n\n\n\n"
    master, slave = pty.openpty()
    try:
        os.write(master, typed)
        try:
            result = subprocess.run(  # noqa: S603 -- fixed argument list
                [BASH, str(SWARM / "setup.sh"), "--env-file", str(target),
                 "--answers-file", str(answers), "--tag", "sha-2222222", "--yes"],
                env=stub, stdin=slave, capture_output=True, text=True, check=False, timeout=20,
            )
        except subprocess.TimeoutExpired as hung:
            seen = (hung.stdout or b"").decode() + (hung.stderr or b"").decode()
            pytest.fail("waits for an answer: " + seen)
    finally:
        os.close(master)
        os.close(slave)
    out = _ok(result)
    assert "Mailserver für Alarm-Mails" in out and "MariaDB-Server" in out
    text = target.read_text()
    assert "FLEET_PUBLIC_URL=https://fleet.example.org" in text
    assert "DB_HOST=db.test" in text


def test_setup_names_every_value_a_half_finished_env_file_no_longer_has(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # Core values present: a deleted database line and an emptied address still have to be named.
    result, _ = _setup_on(stub, tmp_path, NEW_ENV.replace(
        "FLEET_PUBLIC_URL=https://fleet.example.org\n", "FLEET_PUBLIC_URL=\n"), "--no-deploy")
    out = result.stdout + result.stderr
    assert "Die Konfiguration ist unvollständig" in out
    assert "DB_HOST (Datenbank)" in out
    assert "FLEET_PUBLIC_URL (öffentliche Adresse)" in out


# --- a changed PUBLISHED_PORT takes the firewall rule along (card 1F47DB01) ----


def _rules(env: dict[str, str], tool: str = "iptables") -> list[str]:
    return (Path(env["STUB"]) / f"jumps_{tool}").read_text().splitlines()


def _closed_ports(env: dict[str, str]) -> set[str]:
    """Published ports whose traffic is sent into the chain, which ends in DROP."""
    rules = _rules(env)
    assert "-A FLEET-FIREWALL -j DROP" in rules
    return {line.split("--ctorigdstport ")[1].split()[0] for line in rules
            if line.startswith("-A DOCKER-USER ") and line.endswith("-j FLEET-FIREWALL")}


def _rule_then_new_port(env: dict[str, str]) -> None:
    _ok(_run("firewall.sh", env, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    _ok(_run("settings.sh", env, "--set", "PUBLISHED_PORT=29000"))
    (Path(env["STUB"]) / "calls.log").write_text("")


def test_a_new_port_is_closed_before_the_rollout_and_the_old_one_dropped_after_it(
    stub: dict[str, str],
) -> None:
    _rule_then_new_port(stub)
    out = _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    assert _closed_ports(stub) == {"29000"}
    calls = _calls(stub)
    closed = next(i for i, c in enumerate(calls) if "--ctorigdstport 29000" in c)
    assert closed < _index(stub, "docker stack deploy")
    assert _run("firewall.sh", stub, "proxy").stdout.strip() == "10.1.2.3"
    assert "weiteren Swarm-Knoten" in out  # their rules cannot be changed from here


def test_a_failed_rollout_leaves_old_and_new_port_closed(stub: dict[str, str]) -> None:
    _rule_then_new_port(stub)
    stub["STUB_ROLLOUT"] = "rollback_completed"
    assert _run("update.sh", stub, "--tag", "sha-2222222", "--yes").returncode != 0
    assert _closed_ports(stub) == {"28000", "29000"}


def test_without_the_rule_for_the_new_port_nothing_is_rolled_out(stub: dict[str, str]) -> None:
    _rule_then_new_port(stub)
    stub["STUB_NO_DOCKER_USER"] = "1"
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0 and "nichts ausgerollt" in result.stderr
    assert not [c for c in _calls(stub) if c.startswith("docker stack deploy")]
    assert _closed_ports(stub) == {"28000"}


def test_an_update_without_a_rule_on_this_node_sets_none(stub: dict[str, str]) -> None:
    _ok(_run("settings.sh", stub, "--set", "PUBLISHED_PORT=29000"))
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    assert not [c for c in _calls(stub) if c.startswith("iptables")]
