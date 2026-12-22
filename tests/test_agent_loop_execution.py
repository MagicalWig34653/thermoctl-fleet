"""Tests for P5.2 -- command execution in the agent (docs/specification.md
section 7, CLAUDE.md security principle 5: "the agent is the security
boundary, not the cloud").

Unit-level tests for `agent.loop.execute_command`/`_handle_rejected_command`
and the state/log persistence helpers -- the full end-to-end main loop
(`agent.loop.run`, against a real `fleet.app.app` over real TLS) is covered
separately in `tests/test_agent_loop_run.py`.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import agent.loop as loop_module
from agent.commands_channel import RejectedCommand
from agent.loop import (
    HEARTBEAT_INTERVAL_S,
    MAX_EXECUTED_IDS,
    AgentState,
    ExecutionContext,
    _handle_rejected_command,
    _read_watchdog_state,
    execute_command,
    load_agent_state,
    report_led_status,
    run_heartbeat_loop,
    save_agent_state,
)
from protocol.commands import Command, CommandType
from protocol.version import PROTOCOL_VERSION

APARTMENT_NOW = datetime(2026, 9, 27, 12, 0, 0, tzinfo=UTC)


def _command(
    command_type: CommandType,
    *,
    command_id: str = "cmd-1",
    expires_at: datetime | None = None,
    lines: int | None = None,
) -> Command:
    return Command(
        id=command_id,
        command=command_type,
        expires_at=expires_at or APARTMENT_NOW + timedelta(minutes=15),
        lines=lines,
        protocol_version=PROTOCOL_VERSION,
    )


def _ctx(tmp_path: Path, *, now: datetime = APARTMENT_NOW) -> ExecutionContext:
    return ExecutionContext(
        watchdog_state_path=tmp_path / "state.env",
        local_log_path=tmp_path / "agent.log",
        now=lambda: now,
    )


def _write_watchdog_state(path: Path, *, desired: str, proven: str) -> None:
    path.write_text(f"desired={desired}\nproven={proven}\nsince=1000\n", encoding="utf-8")


_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


# --- Handler mapping covers exactly CommandType --------------------------


def test_handler_mapping_covers_exactly_command_type() -> None:
    from agent.loop import _HANDLERS

    assert set(_HANDLERS) == set(CommandType)


# --- Command id charset validation (cross-review finding) -----------------
# `protocol.commands.Command.id` has no charset restriction at the model
# level (`Field(min_length=1)` only) -- a compromised fleet could send an
# id containing a newline, which would silently break
# `save_agent_state`'s newline-joined file format and defeat section 7's
# at-most-once guarantee for exactly that id. Checked in `execute_command`
# before anything is executed or persisted: an invalid id is never
# executed, never added to `state.executed_ids`, and gets no result report
# at all (the id itself cannot be trusted enough to address one to).


@pytest.mark.parametrize(
    ("bad_id", "case_name"),
    [
        ("a\nb", "embedded newline"),
        ("a\rb", "embedded carriage return"),
        ("a\x00b", "embedded NUL"),
        ("a" * 129, "over-long (129 chars)"),
        (" ", "empty after strip (whitespace only)"),
        ("café-42", "unicode letters"),
        ("id with spaces", "embedded space"),
    ],
)
def test_execute_command_rejects_ids_outside_the_charset(
    tmp_path: Path, bad_id: str, case_name: str
) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.AGENT_RESTART, command_id=bad_id)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is None, case_name
    assert outcome.exit_after_report is False, case_name
    # Not spent as a dedup slot either -- an untrustworthy id is not worth
    # remembering.
    assert bad_id not in state.executed_ids, case_name
    assert not tmp_path.joinpath("executed_ids").exists(), case_name


def test_execute_command_accepts_a_real_uuid4_hex_id(tmp_path: Path) -> None:
    """The one shape `fleet.storage.Storage.create_command` actually
    produces (`uuid4().hex`) must still pass -- this check is not a
    functional restriction on any real id."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART, command_id="0123456789abcdef0123456789abcdef")

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is True


def test_execute_command_logs_an_invalid_id_safely(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.AGENT_RESTART, command_id="a\nFAKE forged entry")

    execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    log_contents = ctx.local_log_path.read_text(encoding="utf-8")
    lines = log_contents.splitlines()
    assert len(lines) == 1
    assert "FAKE forged entry" in lines[0]
    assert "\\n" in lines[0]


@pytest.mark.parametrize(
    "bad_id",
    ["a\nb", "a\rb", "a\x00b", "a" * 129, " ", "café-42"],
)
def test_rejected_command_with_invalid_id_is_not_reported(tmp_path: Path, bad_id: str) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    rejected = RejectedCommand(id=bad_id, reason="malformed")

    outcome = _handle_rejected_command(rejected, state, ctx, tmp_path / "executed_ids")

    assert outcome.result is None
    assert bad_id not in state.executed_ids


# --- report_now: sends one heartbeat at once, honest failure otherwise -----


class _Reporter:
    def __init__(self, delivered: bool) -> None:
        self.delivered = delivered
        self.calls = 0

    def report(self) -> bool:
        self.calls += 1
        return self.delivered


@pytest.mark.parametrize(
    ("delivered", "expected_error"),
    [(True, None), (False, "nicht zugestellt"), (None, "nicht eingerichtet")],
)
def test_report_now_result_matches_what_really_happened(
    tmp_path: Path, delivered: bool | None, expected_error: str | None
) -> None:
    state = AgentState()
    reporter = None if delivered is None else _Reporter(delivered)
    ctx = replace(_ctx(tmp_path), heartbeat=reporter)
    command = _command(CommandType.REPORT_NOW)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is (delivered is True)
    if expected_error is None:
        assert outcome.result.error_text is None
    else:
        assert expected_error in (outcome.result.error_text or "")
    assert reporter is None or reporter.calls == 1
    assert command.id in state.executed_ids


def test_heartbeat_loop_sends_at_once_and_survives_a_failure() -> None:
    stop = threading.Event()

    class _Failing:
        calls = 0

        def report(self) -> bool:
            self.calls += 1
            if self.calls == 3:
                stop.set()
            raise OSError("boom")

    reporter = _Failing()
    run_heartbeat_loop(reporter, stop, interval_s=0.001)  # type: ignore[arg-type]

    assert reporter.calls == 3
    assert HEARTBEAT_INTERVAL_S == 120.0


# --- backup_now (P5.5a): genuinely executed, honest failure only when ------
# --- unconfigured -----------------------------------------------------------


def test_backup_now_reports_honest_failure_when_unconfigured(tmp_path: Path) -> None:
    """`ctx.backup_config is None` (the default `_ctx` helper above builds)
    -- `backup_now` refuses cleanly, naming the missing CLI configuration,
    never a `NotImplementedError`/crash and never a fake success (P5.5a
    replaces P5.2's own placeholder failure for this command)."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.BACKUP_NOW)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert "keine Sicherung eingerichtet" in (outcome.result.error_text or "")
    assert outcome.exit_after_report is False
    assert command.id in state.executed_ids


# --- diagnostic_bundle (P5.3b): genuinely executed, honest failure only ----
# --- when unconfigured -------------------------------------------------------


def test_diagnostic_bundle_reports_honest_failure_when_unconfigured(tmp_path: Path) -> None:
    """Same precondition as `backup_now` above -- `ctx.backup_config is
    None` refuses cleanly, naming the missing CLI configuration, never a
    crash and never a fake success. Real end-to-end behaviour (a
    configured `backup_config`, real recipients, real crypto) is covered in
    `tests/test_agent_diagnostic_bundle.py`."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.DIAGNOSTIC_BUNDLE)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert "keine Sicherung eingerichtet" in (outcome.result.error_text or "")
    assert outcome.exit_after_report is False
    assert command.id in state.executed_ids


# --- At-most-once durability (cross-review findings 1/6/7, 2026-10-03) -----
# The id is now recorded *before* the handler runs, not after -- see
# `execute_command`'s own docstring, "At-most-once semantics, chosen
# deliberately". These tests simulate a crash at exactly that boundary:
# the handler never returns at all (a `BaseException`, not merely an
# `Exception` -- `execute_command`'s own broad `except Exception` clause
# must not be what is masking this), and prove two things together: (1)
# the id was durably persisted to `state_path` before the crash (no loss:
# a fresh `load_agent_state` of that same path, simulating the next
# process start, already sees it), and (2) a second `execute_command` call
# for the identical, redelivered command id -- the next thing that would
# happen on reconnect -- does not run the handler again (no double
# execution).


def test_execute_command_persists_the_id_before_the_handler_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that raises `SystemExit` (a `BaseException`, deliberately
    not caught by `execute_command`'s own `except Exception`) simulates the
    agent process dying mid-handler. The id must already be durable on
    disk by the time that happens -- recorded before the handler was ever
    called, not after it would have returned."""

    import agent.loop as loop_module

    def _dies_mid_effect(_command: Command, _ctx: ExecutionContext) -> None:
        raise SystemExit("simulated crash mid-handler")

    monkeypatch.setitem(loop_module._HANDLERS, CommandType.REPORT_NOW, _dies_mid_effect)

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.REPORT_NOW)
    state_path = tmp_path / "executed_ids"

    with pytest.raises(SystemExit):
        execute_command(command, state, ctx, state_path=state_path)

    # Durable, not just in the in-memory `state` object: a fresh load from
    # disk (what the next process start would see) already has it.
    reloaded = load_agent_state(state_path)
    assert command.id in reloaded.executed_ids


def test_execute_command_crash_mid_handler_prevents_a_later_double_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the simulated crash above, a redelivery of the identical
    command id (the SSE bookmark not having advanced past it either, see
    `tests/test_agent_commands_channel.py`) must not run the handler a
    second time -- it is already in `executed_ids`, so the duplicate check
    rejects it before the (still broken, or now fixed) handler is ever
    reached again. This is the "crash after the effect but before the
    report" case resolving to *no retry*, not to *retry* -- the chosen
    at-most-once semantics, not exactly-once."""

    import agent.loop as loop_module

    calls = 0

    def _dies_mid_effect(_command: Command, _ctx: ExecutionContext) -> None:
        nonlocal calls
        calls += 1
        raise SystemExit("simulated crash mid-handler")

    monkeypatch.setitem(loop_module._HANDLERS, CommandType.REPORT_NOW, _dies_mid_effect)

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.REPORT_NOW)
    state_path = tmp_path / "executed_ids"

    with pytest.raises(SystemExit):
        execute_command(command, state, ctx, state_path=state_path)
    assert calls == 1

    # Simulate the next process start: a fresh `AgentState` loaded from the
    # same durable file, as `agent.loop.run` actually does on startup.
    restarted_state = load_agent_state(state_path)
    outcome = execute_command(command, restarted_state, ctx, state_path=state_path)

    assert calls == 1  # handler was not invoked again
    assert outcome.result is None  # nothing (re-)reported for a duplicate


def test_execute_command_normal_completion_still_records_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not just the crash path -- even on ordinary completion, the id is
    already durable on disk *while* the handler is still running (recorded
    before it was called), not only once the handler returns."""

    import agent.loop as loop_module
    from agent.loop import _HandlerResult

    seen_during_handler: list[bool] = []

    def _check_already_recorded(command: Command, _ctx: ExecutionContext) -> _HandlerResult:
        reloaded = load_agent_state(tmp_path / "executed_ids")
        seen_during_handler.append(command.id in reloaded.executed_ids)
        return _HandlerResult(successful=True)

    monkeypatch.setitem(loop_module._HANDLERS, CommandType.REPORT_NOW, _check_already_recorded)

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.REPORT_NOW)

    execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert seen_during_handler == [True]


def test_execute_command_turns_an_unexpected_handler_exception_into_a_failed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-review: a handler raising anything uncaught used to propagate
    straight out of `execute_command`, which would crash `run`'s own main
    loop -- every command after the offending one would then never
    execute either. `execute_command` itself must be the safety net, for
    every handler, not only `backup_now`'s own (separately tested,
    narrower) case."""

    import agent.loop as loop_module

    def _boom(_command: Command, _ctx: ExecutionContext) -> None:
        raise RuntimeError("an unanticipated handler bug")

    monkeypatch.setitem(loop_module._HANDLERS, CommandType.REPORT_NOW, _boom)

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.REPORT_NOW)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    text = outcome.result.error_text or ""
    assert "unerwartet gescheitert. Bitte noch einmal versuchen." in text
    assert "an unanticipated handler bug" not in (outcome.result.error_text or "")
    # The detail stays on the base station.
    assert "an unanticipated handler bug" in (tmp_path / "agent.log").read_text()
    # Still recorded as executed -- a redelivery of the same id must not
    # retry (and potentially crash on) the same broken handler again.
    assert command.id in state.executed_ids


# --- agent_restart: really executed -------------------------------------


def test_agent_restart_succeeds_when_desired_equals_proven(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is True
    assert outcome.result.error_text is None
    assert outcome.exit_after_report is True


def test_agent_restart_refused_while_swap_pending(tmp_path: Path) -> None:
    """`desired != proven` -- a swap is in flight; a self-stop now would be
    indistinguishable from the watchdog's own step-3 swap signal (section
    17)."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_B, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert "Programmwechsel ist noch nicht" in (outcome.result.error_text or "")
    assert outcome.exit_after_report is False


def test_agent_restart_refused_when_watchdog_state_file_absent(tmp_path: Path) -> None:
    """**Fail-closed**: a missing state file cannot be conclusively read
    as "no swap pending" -- `watchdog/state.go`'s own docstring calls an
    empty/missing `proven` "a sign of a faulty delivery, not the normal
    state" (a freshly shipped device always has both fields set at build
    time), so this refuses rather than assuming the best."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert "unbekannt" in (outcome.result.error_text or "")


def test_agent_restart_refused_when_proven_missing(tmp_path: Path) -> None:
    """A state file with only `desired=` (no `proven=` line at all) is
    incomplete -- refused the same way as an absent file, not treated as
    "desired equals nothing, so no mismatch"."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    ctx.watchdog_state_path.write_text(f"desired={_DIGEST_A}\nsince=1000\n", encoding="utf-8")
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False


def test_read_watchdog_state_returns_none_for_a_missing_file(tmp_path: Path) -> None:
    assert _read_watchdog_state(tmp_path / "does-not-exist") is None


# --- agent_restart: P5.4d, the shared agent-wide lock -----------------------


def test_agent_restart_refused_when_the_lock_cannot_be_acquired_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held `ctx.agent_lock` (standing in for an in-flight desired-state
    swap or a concurrent `backup_now`) makes `agent_restart` fail fast and
    clearly -- never block the command thread for however long that other
    operation still has left (up to the 15-minute health deadline)."""

    monkeypatch.setattr(loop_module, "AGENT_RESTART_LOCK_TIMEOUT_S", 0.05)

    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART)

    assert ctx.agent_lock.acquire(blocking=False) is True
    try:
        outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")
    finally:
        ctx.agent_lock.release()

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert "läuft noch" in (outcome.result.error_text or "")
    assert outcome.exit_after_report is False


def test_agent_restart_success_holds_the_lock_for_the_rest_of_the_process(
    tmp_path: Path,
) -> None:
    """P5.4d: the success path deliberately never releases `ctx.agent_lock`
    -- the process is about to exit, and this guarantees nothing else can
    start a container/backup operation in the window before it actually
    does."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is True
    assert outcome.exit_after_report is True
    # A non-blocking probe: the lock is still held.
    assert ctx.agent_lock.acquire(blocking=False) is False


def test_read_watchdog_state_returns_none_when_unreadable(tmp_path: Path) -> None:
    """`path.exists()` is true but reading it raises `OSError` (here: it is
    a directory, not a file) -- fails closed the same way a missing file
    does, not with an uncaught exception."""

    path = tmp_path / "state.env"
    path.mkdir()

    assert _read_watchdog_state(path) is None


def test_read_watchdog_state_tolerates_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "state.env"
    path.write_text(
        f"desired={_DIGEST_A}\nproven={_DIGEST_A}\nsince=1000\n"
        "esim_previous_profile=profile-1\nesim_deadline=123\n",
        encoding="utf-8",
    )
    assert _read_watchdog_state(path) == (_DIGEST_A, _DIGEST_A)


def test_agent_restart_reports_result_before_exit_is_requested(tmp_path: Path) -> None:
    """`execute_command` itself never calls an exit function -- it only
    ever signals `exit_after_report`, so the caller (`agent.loop.run`) can
    guarantee the result was actually reported first."""

    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.exit_after_report is True
    # No process exit happened as a side effect of execute_command itself.


# --- duplicate id: rejected, not executed, not re-reported ----------------


def test_duplicate_id_is_not_executed_and_reports_nothing(tmp_path: Path) -> None:
    state = AgentState(executed_ids=["cmd-1"])
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART, command_id="cmd-1")

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is None
    assert outcome.exit_after_report is False


def test_duplicate_id_persists_across_a_simulated_restart(tmp_path: Path) -> None:
    executed_ids_path = tmp_path / "executed_ids"
    state = AgentState()
    ctx = _ctx(tmp_path)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART, command_id="cmd-restart-1")

    first = execute_command(command, state, ctx, state_path=executed_ids_path)
    assert first.result is not None
    assert first.result.successful is True

    # Simulate a restart: a fresh, empty in-memory AgentState, reloaded from disk.
    reloaded_state = load_agent_state(executed_ids_path)
    assert "cmd-restart-1" in reloaded_state.executed_ids

    second = execute_command(command, reloaded_state, ctx, state_path=executed_ids_path)
    assert second.result is None


# --- 200-id cap: the 201st pushes out the oldest --------------------------


def test_saving_more_than_the_cap_drops_the_oldest(tmp_path: Path) -> None:
    path = tmp_path / "executed_ids"
    state = AgentState(executed_ids=[f"id-{i}" for i in range(MAX_EXECUTED_IDS)])
    save_agent_state(path, state)

    state.executed_ids.append("id-new")
    save_agent_state(path, state)

    reloaded = load_agent_state(path)
    assert len(reloaded.executed_ids) == MAX_EXECUTED_IDS
    assert "id-0" not in reloaded.executed_ids
    assert "id-new" in reloaded.executed_ids


def test_load_agent_state_with_no_file_is_empty(tmp_path: Path) -> None:
    state = load_agent_state(tmp_path / "does-not-exist")
    assert state.executed_ids == []


# --- Hardened reads of the agent's own state files (cross-review finding) -
# `executed_command_ids` fails **closed**: a symlink or FIFO must not be
# silently treated as "no ids yet" (that would quietly erase the very
# at-most-once memory section 7 relies on) -- see `load_agent_state`'s own
# docstring. Mirrors `agent.registration`'s established symlink/FIFO guard
# for the private key and token files, minus that guard's additional
# mode-0600 requirement (`agent.safe_io`'s own module docstring).


def test_load_agent_state_fails_closed_on_a_symlink(tmp_path: Path) -> None:
    from agent.safe_io import UnsafeStateFileError

    target = tmp_path / "elsewhere"
    target.write_text("some-id\n", encoding="utf-8")
    path = tmp_path / "executed_command_ids"
    path.symlink_to(target)

    with pytest.raises(UnsafeStateFileError):
        load_agent_state(path)


def test_load_agent_state_refuses_a_fifo_quickly_not_a_hang(tmp_path: Path) -> None:
    """A hard `signal.alarm` guard, the same tool used to originally
    reproduce this class of hang for `agent.registration`'s own private-key
    file (see `tests/test_agent_registration.py`) -- if this regressed
    back to blocking on a FIFO, this test fails fast with a `TimeoutError`
    instead of hanging the suite."""

    import os
    import signal

    from agent.safe_io import UnsafeStateFileError

    path = tmp_path / "executed_command_ids"
    os.mkfifo(path)

    def _on_alarm(signum: int, frame: object) -> None:
        raise TimeoutError("blocked past the alarm guard -- likely a FIFO hang")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(5)
    try:
        with pytest.raises(UnsafeStateFileError):
            load_agent_state(path)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_run_stops_cleanly_when_executed_ids_file_is_unsafe(tmp_path: Path) -> None:
    """The fail-closed behaviour is not just an internal detail: `run`
    calls `load_agent_state` before anything else, so an unsafe
    `executed_command_ids` file stops the whole loop before a single
    command is ever considered -- proven here at the unit level (the
    exception propagating out of `load_agent_state` itself); the CLI's own
    handling of this (`agent.__main__._run_agent`, a clear exit-1 message)
    is covered in `tests/test_agent_main.py`."""

    from agent.safe_io import UnsafeStateFileError

    path = tmp_path / "executed_command_ids"
    path.symlink_to(tmp_path / "nonexistent-target")

    with pytest.raises((UnsafeStateFileError, OSError)):
        load_agent_state(path)


# --- Local log write degrades safely, does not hang or crash execution ----


def test_append_local_log_degrades_on_a_fifo_quickly_not_a_hang(tmp_path: Path) -> None:
    """Unlike `executed_command_ids` above, the local log fails **safe**,
    not closed (`_append_local_log`'s own docstring): a FIFO at its path
    must not hang, and must not stop `execute_command` from returning a
    real result either."""

    import os
    import signal

    log_path = tmp_path / "agent.log"
    os.mkfifo(log_path)

    def _on_alarm(signum: int, frame: object) -> None:
        raise TimeoutError("blocked past the alarm guard -- likely a FIFO hang")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(5)
    try:
        state = AgentState()
        ctx = ExecutionContext(
            watchdog_state_path=tmp_path / "state.env",
            local_log_path=log_path,
            now=lambda: APARTMENT_NOW,
        )
        _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
        command = _command(CommandType.AGENT_RESTART)

        outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    assert outcome.result is not None
    assert outcome.result.successful is True
    # The FIFO was never actually written to -- `append_bytes_safe` refused
    # it, silently, exactly as documented.
    assert log_path.is_fifo()


# --- expiry: rejected by the agent's own clock -----------------------------


def test_expired_command_is_rejected_not_executed(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path, now=APARTMENT_NOW)
    command = _command(
        CommandType.AGENT_RESTART, expires_at=APARTMENT_NOW - timedelta(seconds=1)
    )

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is False
    assert outcome.result.error_text == loop_module._COMMAND_EXPIRED
    assert outcome.exit_after_report is False
    assert command.id in state.executed_ids


def test_expired_command_is_only_reported_once_on_redelivery(tmp_path: Path) -> None:
    executed_ids_path = tmp_path / "executed_ids"
    state = AgentState()
    ctx = _ctx(tmp_path, now=APARTMENT_NOW)
    command = _command(
        CommandType.AGENT_RESTART, expires_at=APARTMENT_NOW - timedelta(seconds=1)
    )

    first = execute_command(command, state, ctx, state_path=executed_ids_path)
    assert first.result is not None

    second = execute_command(command, state, ctx, state_path=executed_ids_path)
    assert second.result is None


def test_command_exactly_at_expiry_is_not_yet_expired(tmp_path: Path) -> None:
    """`expires_at == now` has not yet passed -- only strictly in the past
    is rejected."""

    state = AgentState()
    ctx = _ctx(tmp_path, now=APARTMENT_NOW)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    command = _command(CommandType.AGENT_RESTART, expires_at=APARTMENT_NOW)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is True


def test_naive_expires_at_is_treated_as_utc(tmp_path: Path) -> None:
    """Clock-skew note (see `_as_aware_utc`'s own docstring): a naive
    `expires_at` -- never produced by the real fleet, but not excluded by
    the model -- is assumed to already be UTC, not silently rejected."""

    state = AgentState()
    ctx = _ctx(tmp_path, now=APARTMENT_NOW)
    _write_watchdog_state(ctx.watchdog_state_path, desired=_DIGEST_A, proven=_DIGEST_A)
    naive_future = (APARTMENT_NOW + timedelta(minutes=5)).replace(tzinfo=None)
    command = _command(CommandType.AGENT_RESTART, expires_at=naive_future)

    outcome = execute_command(command, state, ctx, state_path=tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.successful is True


# --- rejected items from the channel (malformed / unknown / newer version) -


def test_rejected_command_with_no_id_only_logged_locally(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    rejected = RejectedCommand(id=None, reason="malformed command or unknown command type")

    outcome = _handle_rejected_command(rejected, state, ctx, tmp_path / "executed_ids")

    assert outcome.result is None
    log_contents = ctx.local_log_path.read_text(encoding="utf-8")
    assert "no recoverable id" in log_contents


def test_rejected_command_with_id_reports_a_failed_result(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    rejected = RejectedCommand(
        id="cmd-newer-version",
        reason="command protocol_version 99 is newer than this agent understands",
    )

    outcome = _handle_rejected_command(rejected, state, ctx, tmp_path / "executed_ids")

    assert outcome.result is not None
    assert outcome.result.id == "cmd-newer-version"
    assert outcome.result.successful is False
    assert "nicht verstanden" in (outcome.result.error_text or "")
    assert "cmd-newer-version" in state.executed_ids


def test_rejected_command_redelivered_is_not_reported_twice(tmp_path: Path) -> None:
    state = AgentState(executed_ids=["cmd-already-seen"])
    ctx = _ctx(tmp_path)
    rejected = RejectedCommand(id="cmd-already-seen", reason="malformed")

    outcome = _handle_rejected_command(rejected, state, ctx, tmp_path / "executed_ids")

    assert outcome.result is None


# --- local log: bounded, line-based, append-only --------------------------


def test_local_log_contains_every_command_and_rejection(tmp_path: Path) -> None:
    state = AgentState()
    ctx = _ctx(tmp_path)
    executed_ids_path = tmp_path / "executed_ids"

    execute_command(
        _command(CommandType.AGENT_RESTART, command_id="a"),
        state,
        ctx,
        state_path=executed_ids_path,
    )
    execute_command(
        _command(CommandType.REPORT_NOW, command_id="b"),
        state,
        ctx,
        state_path=executed_ids_path,
    )
    execute_command(
        _command(CommandType.AGENT_RESTART, command_id="a"),
        state,
        ctx,
        state_path=executed_ids_path,
    )  # duplicate

    log_contents = ctx.local_log_path.read_text(encoding="utf-8")
    assert "id=a" in log_contents
    assert "id=b" in log_contents
    assert "bereits ausgeführt" in log_contents


def test_local_log_is_bounded_and_rotates(tmp_path: Path) -> None:
    from agent.loop import _append_local_log

    log_path = tmp_path / "agent.log"
    _append_local_log(log_path, "first line, before the cap", max_bytes=50)
    _append_local_log(log_path, "second line, pushes the file past the small cap", max_bytes=50)
    _append_local_log(log_path, "third line, after rotation", max_bytes=50)

    backup_path = log_path.with_suffix(log_path.suffix + ".1")
    assert backup_path.exists()
    assert "third line" in log_path.read_text(encoding="utf-8")


def test_local_log_rotation_degrades_safely_when_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_rotate_local_log_if_needed` fails safe (skips rotation for this
    call, does not raise) if `Path.stat` itself raises `OSError` --
    mirrors `_append_local_log`'s own "the log is advisory, not a security
    control" reasoning. Tested directly against
    `_rotate_local_log_if_needed` (not through `_append_local_log`, which
    itself calls `Path.mkdir`/`Path.exists` -- both internally use `stat`
    too, so patching it globally would break those instead of only the
    rotation check this test means to exercise)."""

    from pathlib import Path as PathType

    from agent.loop import _rotate_local_log_if_needed

    log_path = tmp_path / "agent.log"
    log_path.write_text("existing content\n", encoding="utf-8")

    def _raising_stat(self: PathType, *args: object, **kwargs: object) -> object:
        raise OSError("simulated stat failure")

    with monkeypatch.context() as patch:
        patch.setattr(PathType, "stat", _raising_stat)
        _rotate_local_log_if_needed(log_path, max_bytes=1)

    assert not log_path.with_suffix(log_path.suffix + ".1").exists()


def test_local_log_rotation_degrades_safely_when_replace_fails(tmp_path: Path) -> None:
    """The rotation target (`<log>.1`) already existing as a directory
    makes `Path.replace` raise `OSError` -- also skipped, not raised."""

    from agent.loop import _append_local_log

    log_path = tmp_path / "agent.log"
    log_path.write_text("x" * 100, encoding="utf-8")
    backup_path = log_path.with_suffix(log_path.suffix + ".1")
    backup_path.mkdir()

    _append_local_log(log_path, "a new line", max_bytes=10)

    # Rotation was skipped (the directory is still there, untouched, not
    # replaced by the log file) -- the write itself still happened.
    assert backup_path.is_dir()


def test_local_log_directory_is_created_if_missing(tmp_path: Path) -> None:
    from agent.loop import _append_local_log

    log_path = tmp_path / "nested" / "agent.log"
    _append_local_log(log_path, "hello")
    assert log_path.exists()


def test_local_log_escapes_embedded_newlines_from_untrusted_content(tmp_path: Path) -> None:
    """A `RejectedCommand.reason` can echo back attacker/cloud-controlled
    text (a `pydantic.ValidationError` rendering of the offending payload)
    -- an embedded newline in it must not be able to forge an extra,
    fake-looking log line."""

    from agent.loop import _append_local_log

    log_path = tmp_path / "agent.log"
    hostile = "line one\n2026-01-01T00:00:00 FAKE forged entry"

    _append_local_log(log_path, hostile)

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "\\n" in lines[0]
    assert "FAKE forged entry" in lines[0]


def test_local_log_truncates_one_absurdly_long_message(tmp_path: Path) -> None:
    from agent.loop import _append_local_log

    log_path = tmp_path / "agent.log"
    _append_local_log(log_path, "x" * 10_000, max_bytes=200)

    assert log_path.stat().st_size <= 200


# --- report_led_status: unknown fault/control stay honestly unknown -------


def test_report_led_status_unknown_fault_control_forces_stale_timestamp(
    tmp_path: Path,
) -> None:
    """Section 23, P5.2 addition: writing a fixed `fault="none"`,
    `control="ok"` with no real thermoctl data behind it would be a
    fabricated reading -- `None` instead writes the literal `unknown` and
    forces `timestamp=0` so `cmd/thermoctl-leds`'s own existing staleness
    rule treats the whole file as unknown, not as "no fault"."""

    path = tmp_path / "led-status.env"

    report_led_status(path, cloud_contact="ok", fault=None, control=None)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "timestamp=0"
    assert "cloud_contact=ok" in lines
    assert "fault=unknown" in lines
    assert "control=unknown" in lines


def test_report_led_status_known_fault_control_writes_a_real_timestamp(
    tmp_path: Path,
) -> None:
    path = tmp_path / "led-status.env"

    report_led_status(path, cloud_contact="ok", fault="none", control="ok")

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] != "timestamp=0"
    assert "fault=none" in lines
    assert "control=ok" in lines
