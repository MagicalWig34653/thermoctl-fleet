"""First boot of a prepared base station (card E66885D2): containers are
preloaded, the device registers itself, the code leaves the boot partition.

The scripts run for real; only `docker` is a stub that records its calls.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON = REPO_ROOT / "image" / "common"
PRELOAD = COMMON / "thermoctl" / "thermoctl-preload.sh"
REGISTER = COMMON / "thermoctl" / "thermoctl-register.py"
BASH = shutil.which("bash") or "/bin/bash"
CODE = "one-time-code-abcdefghijklmnopqrstuvwxyz012"


def _stub_docker(tmp_path: Path, body: str = "") -> tuple[dict[str, str], Path]:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    (stubs / "docker").write_text(f'#!/bin/sh\necho "$@" >>"{log}"\n{body}\nexit 0\n')
    (stubs / "docker").chmod(0o755)
    return {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}, log


def _preload(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [BASH, str(PRELOAD)],
        env={**env, "THERMOCTL_IMAGE_DIR": str(tmp_path / "images")},
        capture_output=True,
        text=True,
        check=False,
    )


def test_preload_loads_tags_and_removes_both_archives(tmp_path: Path) -> None:
    images = tmp_path / "images"
    images.mkdir()
    (images / "thermoctl-agent.tar").write_bytes(b"a")
    (images / "thermoctl.tar").write_bytes(b"t")
    env, log = _stub_docker(tmp_path)

    assert _preload(tmp_path, env).returncode == 0

    calls = log.read_text().splitlines()
    for name in ("thermoctl-agent", "thermoctl"):
        assert f"load -i {images / name}.tar" in calls
        assert f"tag ghcr.io/magicalwig34653/{name}:preload {name}:current" in calls
    assert list(images.iterdir()) == []


def test_preload_keeps_the_archive_when_loading_fails(tmp_path: Path) -> None:
    images = tmp_path / "images"
    images.mkdir()
    (images / "thermoctl-agent.tar").write_bytes(b"a")
    env, _log = _stub_docker(tmp_path, 'case "$1" in load) exit 1;; esac')

    assert _preload(tmp_path, env).returncode != 0
    assert (images / "thermoctl-agent.tar").exists()


def test_preload_without_archives_does_nothing(tmp_path: Path) -> None:
    env, log = _stub_docker(tmp_path)
    assert _preload(tmp_path, env).returncode == 0
    assert not log.exists()


def _register(
    tmp_path: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [shutil.which("python3") or "python3", str(REGISTER)],
        env={
            **env,
            "THERMOCTL_REGISTRATION_FILE": str(tmp_path / "agent-registration.json"),
            "THERMOCTL_DATA_DIR": str(tmp_path / "data"),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def _registration_file(tmp_path: Path, code: str = CODE) -> Path:
    path = tmp_path / "agent-registration.json"
    path.write_text(
        json.dumps(
            {
                "fleet_address": "https://fleet.example",
                "registration_code": code,
            }
        )
    )
    return path


# `docker compose run ... register` stores the token, like the real agent.
def _successful_register(tmp_path: Path) -> str:
    data = tmp_path / "data"
    return f'case "$*" in *register*) mkdir -p "{data}"; echo t >"{data}/agent_token";; esac'


def test_register_runs_the_agent_and_erases_the_code(tmp_path: Path) -> None:
    path = _registration_file(tmp_path)
    env, log = _stub_docker(tmp_path, _successful_register(tmp_path))

    result = _register(tmp_path, env)

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "python -m agent register" in calls
    assert "up -d --pull never agent" in calls
    assert CODE not in path.read_text()
    assert json.loads(path.read_text())["fleet_address"] == "https://fleet.example"
    assert CODE not in result.stdout + result.stderr + calls


def test_register_failure_keeps_the_code_and_exits_non_zero_for_a_retry(tmp_path: Path) -> None:
    path = _registration_file(tmp_path)
    env, log = _stub_docker(tmp_path, 'case "$*" in *register*) exit 1;; esac')

    result = _register(tmp_path, env)

    assert result.returncode != 0
    assert CODE in path.read_text()
    assert "up -d" not in log.read_text()
    assert CODE not in result.stdout + result.stderr


@pytest.mark.parametrize("code", ["", "used"])
def test_register_does_nothing_on_an_unprepared_card(tmp_path: Path, code: str) -> None:
    _registration_file(tmp_path, code)
    env, log = _stub_docker(tmp_path)

    assert _register(tmp_path, env).returncode == 0
    assert not log.exists()


def test_an_empty_token_after_a_power_cut_registers_again(tmp_path: Path) -> None:
    path = _registration_file(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "agent_token").write_text("")
    env, log = _stub_docker(tmp_path, 'case "$*" in *register*) exit 1;; esac')

    assert _register(tmp_path, env).returncode != 0
    assert "python -m agent register" in log.read_text()
    assert CODE in path.read_text()


def test_the_agent_starts_even_if_the_code_cannot_be_erased(tmp_path: Path) -> None:
    """The boot partition can turn read-only after an error."""
    path = _registration_file(tmp_path)
    path.chmod(0o400)
    env, log = _stub_docker(tmp_path, _successful_register(tmp_path))

    result = _register(tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert "up -d --pull never agent" in log.read_text()
    assert "could not be erased" in result.stderr
    assert CODE not in result.stdout + result.stderr


def test_registered_device_only_erases_a_leftover_code(tmp_path: Path) -> None:
    path = _registration_file(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "agent_token").write_text("t")
    env, log = _stub_docker(tmp_path)

    assert _register(tmp_path, env).returncode == 0
    assert CODE not in path.read_text()
    assert "register" not in log.read_text()


def test_register_without_a_boot_file_does_nothing(tmp_path: Path) -> None:
    env, log = _stub_docker(tmp_path)
    assert _register(tmp_path, env).returncode == 0
    assert not log.exists()


def test_register_unit_retries_without_limit_and_does_not_block_the_boot() -> None:
    unit = (COMMON / "thermoctl" / "thermoctl-register.service").read_text()
    for line in (
        # Waits for the landlord's confirmation for as long as it takes:
        # `exec`, not `oneshot`, so multi-user.target is reached meanwhile.
        "Type=exec",
        "Restart=on-failure",
        "StartLimitIntervalSec=0",
        "After=docker.service thermoctl-preload.service network-online.target",
        "Wants=network-online.target thermoctl-preload.service",
        "ExecStart=/usr/local/bin/thermoctl-register",
    ):
        assert line in unit.splitlines(), line
