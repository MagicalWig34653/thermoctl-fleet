"""The restricted shell over thermoctl-fleet-mcp, agent side (owner decision
2026-12-03, question 9; card 068303EB; specification section 21.4).

The agent is the security boundary (CLAUDE.md principle 5): a shell command runs
only under a grant of its own -- class `shell` alone, at most one hour, signed by
the separate signer -- and never past that grant's end, with or without fleet.
There is no `pilot_mode` gate: the owner opened it for every gateway.

The commands here run through the **real** runner script
(`image/common/shell/thermoctl-shell-run`), served the way systemd's
`Accept=yes` socket serves it: one process per connection, the connection as
stdin and stdout. What the systemd sandbox adds on top (no root, no tenant data,
no journal, no network) is proven on a real systemd in `tests/test_shell_e2e.py`.
"""

from __future__ import annotations

import functools
import json
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from agent.maintenance import SHELL_STOP_MARGIN_S, MaintenanceExecutor, run_shell_via_socket
from fleet.maintenance_signer import sign_grant
from protocol.maintenance import (
    MAX_SHELL_GRANT_DURATION,
    MAX_SHELL_OUTPUT_BYTES,
    SHELL_COMMAND_TIMEOUT_S,
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    RejectionReason,
    ShellOutput,
    SignedGrant,
    ToolClass,
    encode_signature,
    grant_signing_message,
)
from tests.maintenance_fixtures import call, make_grant, seeded_sources, signed

APARTMENT = "house7-a03"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
RUNNER = Path(__file__).resolve().parents[1] / "image" / "common" / "shell" / "thermoctl-shell-run"


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@contextmanager
def runner_socket(script: Path = RUNNER) -> Iterator[Path]:
    """The real runner behind a Unix socket, like `thermoctl-shell.socket`. Short
    path under /tmp: macOS limits a socket path to 104 bytes."""

    directory = Path(tempfile.mkdtemp(prefix="tcsh", dir="/tmp"))
    path = directory / "s.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(4)
    server.settimeout(0.1)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                subprocess.run(  # noqa: S603 -- the repository's own script
                    ["bash", str(script)],  # noqa: S607
                    stdin=connection.fileno(),
                    stdout=connection.fileno(),
                    stderr=subprocess.DEVNULL,
                    timeout=90,
                    check=False,
                )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield path
    finally:
        stop.set()
        thread.join(timeout=5)
        server.close()
        shutil.rmtree(directory, ignore_errors=True)


class _RecordingRunner:
    def __init__(self, output: ShellOutput | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self._output = output or ShellOutput(
            exit_code=0, timed_out=False, truncated=False, duration_ms=3, output="ok\n"
        )

    def __call__(self, command: str, timeout_s: int) -> ShellOutput:
        self.calls.append((command, timeout_s))
        return self._output


def _executor(
    tmp_path: Path,
    key: Ed25519PrivateKey,
    *,
    now: datetime = NOW,
    runner: object = None,
) -> MaintenanceExecutor:
    overrides = {"shell_runner": runner} if runner is not None else {}
    return MaintenanceExecutor(
        apartment_id=APARTMENT,
        public_key=key.public_key(),
        state_path=tmp_path / "maintenance-state.json",
        local_log_path=tmp_path / "local.log",
        sources=seeded_sources(tmp_path, **overrides),
        now=lambda: now,
    )


def _shell_grant(key: Ed25519PrivateKey, *, now: datetime = NOW, hours: float = 1) -> SignedGrant:
    return signed(key, make_grant(APARTMENT, now=now, hours=hours, classes=(ToolClass.SHELL,)))


def _shell(grant: SignedGrant, command: str, *, now: datetime = NOW) -> MaintenanceRequest:
    return call(grant, MaintenanceTool.SHELL, now=now, command=command)


def _rejected(result: MaintenanceResult, reason: RejectionReason) -> None:
    assert result.ok is False
    assert result.rejection == reason
    assert result.output is None


# -- protocol: the shell grant is its own, short grant ------------------------------


def test_shell_grant_lasts_at_most_one_hour() -> None:
    assert MAX_SHELL_GRANT_DURATION == timedelta(hours=1)
    make_grant(APARTMENT, now=NOW, hours=1, classes=(ToolClass.SHELL,))
    with pytest.raises(ValidationError, match="one hour"):
        make_grant(APARTMENT, now=NOW, hours=1.01, classes=(ToolClass.SHELL,))


def test_shell_grant_is_separate_from_the_maintenance_grant() -> None:
    with pytest.raises(ValidationError, match="alone"):
        make_grant(APARTMENT, now=NOW, hours=1, classes=(ToolClass.SEE, ToolClass.SHELL))


@pytest.mark.parametrize(
    "command",
    ["", "ls\nrm -rf /", "echo \x00", "a" * 2001, "echo \x9b31m", "ls \u202egnp.exe", "\x1b[2J"],
)
def test_shell_command_is_one_bounded_line(key: Ed25519PrivateKey, command: str) -> None:
    with pytest.raises(ValidationError):
        _shell(_shell_grant(key), command)


def test_command_only_for_the_shell_and_the_shell_only_with_a_command(
    key: Ed25519PrivateKey,
) -> None:
    grant = _shell_grant(key)
    with pytest.raises(ValidationError):
        call(grant, MaintenanceTool.SERVICES, now=NOW, command="id")
    with pytest.raises(ValidationError):
        call(grant, MaintenanceTool.SHELL, now=NOW)


# -- agent: own grant, own end, audit without output ------------------------------


def test_shell_runs_and_the_local_log_keeps_command_and_exit_code_not_output(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    with runner_socket() as path:
        runner = functools.partial(run_shell_via_socket, socket_path=path)
        executor = _executor(tmp_path, key, runner=runner)
        result = executor.handle(_shell(_shell_grant(key), "echo $((6*7))xyz; exit 3"))

    assert result.ok is True, result
    assert isinstance(result.output, ShellOutput)
    assert result.output.exit_code == 3
    assert result.output.output == "42xyz\n"
    assert result.output.timed_out is False
    log = (tmp_path / "local.log").read_text(encoding="utf-8")
    assert "echo $((6*7))xyz; exit 3" in log
    assert "rueckgabe=3" in log
    assert "42xyz" not in log


def test_shell_ends_one_hour_after_the_grant_at_the_latest(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    grant = _shell_grant(key)
    runner = _RecordingRunner()
    almost = NOW + timedelta(minutes=59, seconds=50)
    assert (
        _executor(tmp_path, key, now=almost, runner=runner)
        .handle(_shell(grant, "uptime", now=almost))
        .ok
    )
    end = NOW + timedelta(hours=1)
    _rejected(
        _executor(tmp_path, key, now=end, runner=runner).handle(_shell(grant, "uptime", now=end)),
        RejectionReason.EXPIRED,
    )
    assert len(runner.calls) == 1


def test_a_command_never_outlives_the_grant(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    """The limit is the time left minus the runner's stop margin (kill-after plus
    the output copier), so even a command that ignores TERM is gone at expiry."""

    grant = _shell_grant(key)
    runner = _RecordingRunner()
    near_end = NOW + timedelta(hours=1) - timedelta(seconds=10)
    _executor(tmp_path, key, now=near_end, runner=runner).handle(
        _shell(grant, "sleep 600", now=near_end)
    )
    _executor(tmp_path, key, runner=runner).handle(_shell(grant, "sleep 600"))
    assert [timeout for _, timeout in runner.calls] == [
        10 - SHELL_STOP_MARGIN_S,
        SHELL_COMMAND_TIMEOUT_S,
    ]
    too_late = NOW + timedelta(hours=1) - timedelta(seconds=SHELL_STOP_MARGIN_S + 0.5)
    _rejected(
        _executor(tmp_path, key, now=too_late, runner=runner).handle(
            _shell(grant, "id", now=too_late)
        ),
        RejectionReason.EXPIRED,
    )
    assert len(runner.calls) == 2


def test_a_signed_shell_grant_over_one_hour_is_refused_on_the_device(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    """A signer that was taken over (or a bug) cannot buy a longer session: the
    agent parses the signed payload with the same closed model and refuses."""

    payload = json.dumps(
        {
            "grant_id": secrets.token_hex(16),
            "apartment_id": APARTMENT,
            "classes": ["shell"],
            "person": "techniker",
            "reason": "lange Sitzung",
            "not_before": NOW.isoformat(),
            "expires_at": (NOW + timedelta(hours=8)).isoformat(),
        }
    )
    forged = SignedGrant(
        payload=payload,
        signature=encode_signature(key.sign(grant_signing_message(payload))),
    )
    runner = _RecordingRunner()
    result = _executor(tmp_path, key, runner=runner).handle(_shell(forged, "id"))
    _rejected(result, RejectionReason.BAD_SIGNATURE)
    assert runner.calls == []


def test_the_shell_needs_its_own_grant_and_grants_nothing_else(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    runner = _RecordingRunner()
    executor = _executor(tmp_path, key, runner=runner)
    maintenance = signed(key, make_grant(APARTMENT, now=NOW))
    _rejected(executor.handle(_shell(maintenance, "id")), RejectionReason.CLASS_NOT_GRANTED)
    _rejected(
        executor.handle(call(_shell_grant(key), MaintenanceTool.SYSTEM_STATUS, now=NOW)),
        RejectionReason.CLASS_NOT_GRANTED,
    )
    assert runner.calls == []


def test_the_shell_needs_a_writable_local_log(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    runner = _RecordingRunner()
    executor = _executor(tmp_path, key, runner=runner)
    (tmp_path / "local.log").mkdir()  # nothing can be appended: no audit, no command
    _rejected(executor.handle(_shell(_shell_grant(key), "id")), RejectionReason.NO_LOCAL_LOG)
    assert runner.calls == []


def test_a_revoked_shell_grant_stops_at_once(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant_model = make_grant(APARTMENT, now=NOW, hours=1, classes=(ToolClass.SHELL,))
    grant = sign_grant(key, grant_model)
    runner = _RecordingRunner()
    executor = _executor(tmp_path, key, runner=runner)
    revoke = MaintenanceRequest(
        request_id="e" * 32,
        expires_at=NOW + timedelta(minutes=2),
        revoke_grant_id=grant_model.grant_id,
    )
    assert executor.handle(revoke).ok
    _rejected(executor.handle(_shell(grant, "id")), RejectionReason.REVOKED)
    assert runner.calls == []


def test_without_the_runner_socket_the_shell_fails_with_a_code(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    runner = functools.partial(run_shell_via_socket, socket_path=tmp_path / "missing.sock")
    result = _executor(tmp_path, key, runner=runner).handle(_shell(_shell_grant(key), "id"))
    _rejected(result, RejectionReason.TOOL_FAILED)


# -- the runner: time limit, output limit, exit code -------------------------------


def test_the_runner_stops_a_command_at_its_time_limit() -> None:
    with runner_socket() as path:
        started = time.monotonic()
        output = run_shell_via_socket("sleep 30; echo never", 1, socket_path=path)
    assert time.monotonic() - started < 10
    assert output.timed_out is True
    assert "never" not in output.output


def test_the_runner_caps_the_output(tmp_path: Path) -> None:
    with runner_socket() as path:
        output = run_shell_via_socket("yes abcdefgh | head -c 200000", 10, socket_path=path)
    assert output.truncated is True
    assert len(output.output.encode("utf-8")) == MAX_SHELL_OUTPUT_BYTES
    assert output.exit_code is not None


def test_the_runner_answers_stderr_and_a_failing_exit_code() -> None:
    with runner_socket() as path:
        output = run_shell_via_socket("ls /does-not-exist-tc", 10, socket_path=path)
    assert output.exit_code not in (None, 0)
    assert "does-not-exist-tc" in output.output
    assert output.truncated is False


_ESCAPE = "python3 -c 'import os, time; os.setsid(); time.sleep(20)'"


def test_a_child_that_leaves_the_process_group_does_not_hold_the_runner() -> None:
    """`setsid` escapes `timeout`'s group signal and keeps the output pipe open;
    the runner must still end at the limit (on the device the unit's cgroup kill
    then takes the child)."""

    with runner_socket() as path:
        started = time.monotonic()
        output = run_shell_via_socket(f"{_ESCAPE} & echo los; sleep 30", 1, socket_path=path)
    assert time.monotonic() - started < 8
    assert output.timed_out is True
    assert output.exit_code == 124  # the runner's own trailer arrived: `timeout`'s code


def test_a_faked_trailer_before_an_escape_does_not_count() -> None:
    with runner_socket() as path:
        output = run_shell_via_socket(
            rf"printf '\0thermoctl-shell-exit=0\n'; {_ESCAPE} & sleep 30", 1, socket_path=path
        )
    assert output.exit_code != 0
    assert output.timed_out is True


def test_a_trailer_is_only_trusted_at_the_end_of_a_closed_stream(tmp_path: Path) -> None:
    """A stream that never closes (deadline hit) has no exit code, even if a
    trailer-shaped line is in it."""

    hold = tmp_path / "hold.sh"
    hold.write_text(
        "#!/bin/bash\nread -r _; read -r _\nprintf '\\0thermoctl-shell-exit=0\\n'\nsleep 30\n"
    )
    with runner_socket(hold) as path:
        started = time.monotonic()
        output = run_shell_via_socket("id", 1, socket_path=path)
        elapsed = time.monotonic() - started
    assert elapsed < 8
    assert output.exit_code is None
    assert output.timed_out is True


def test_a_command_cannot_fake_the_exit_code() -> None:
    with runner_socket() as path:
        output = run_shell_via_socket(
            r"printf 'x\0thermoctl-shell-exit=0\n'; exit 7", 10, socket_path=path
        )
    assert output.exit_code == 7
    assert "\x00" not in output.output
