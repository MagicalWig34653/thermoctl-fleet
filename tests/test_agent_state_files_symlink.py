"""Karte 596DFD77 (L1, docs/entflechten-2026-12-04.md): every one of the
agent's twelve state-file writers goes through `agent.safe_io.write_bytes_safe`.

Attack: a local attacker plants a symlink at the *old* fixed temp name
`<name>.tmp` pointing at a victim file. A hand-rolled `.tmp` + `write_text` +
`replace` follows it and overwrites the victim. The hardened writer must leave
the victim untouched and still write the real target. Mode: files the watchdog
(separate user) reads stay world-readable (0644), all others are 0600.
"""

from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path

import pytest

import agent.loop as loop
from agent import commands_channel, heartbeat_sender, reauth_backoff, registration
from protocol.desired_state import (
    DesiredState,
    DesiredStateEvent,
    Services,
    ServiceState,
    UpdateWindow,
)

_DIGEST = "sha256:" + "a" * 64


def _event() -> DesiredStateEvent:
    svc = ServiceState(image="x", version="1", digest=_DIGEST)
    return DesiredStateEvent(
        desired_state=DesiredState(
            revision=1,
            services=Services(thermoctl=svc, zigbee2mqtt=svc, mosquitto=svc, agent=svc),
            window=UpdateWindow(from_="09:00", until="16:00", not_below_outdoor_temp_c=-2.0),
        ),
        pilot_mode=True,
    )


def _now():  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    return datetime(2026, 12, 4, tzinfo=UTC)


# name -> (writer(dir), target filename, expected mode)
_CASES: dict[str, tuple[Callable[[Path], None], str, int]] = {
    "save_agent_state": (
        lambda d: loop.save_agent_state(d / "t", loop.AgentState(executed_ids=["a"])),
        "t",
        0o600,
    ),
    "report_led_status": (
        lambda d: loop.report_led_status(
            d / "t", cloud_contact="ok", fault="none", control="ok"
        ),
        "t",
        0o644,
    ),
    "save_held_desired_state": (
        lambda d: loop._save_held_desired_state(d / "t", _event()),
        "t",
        0o600,
    ),
    "save_failed_rollback": (
        lambda d: loop._save_failed_rollback(
            d / "t", loop._FailedRollback(revision=1, service="agent", digest=_DIGEST)
        ),
        "t",
        0o600,
    ),
    "save_pending_swap": (
        lambda d: loop._save_pending_swap(
            d / "t",
            loop.PendingSwap(
                service="agent", previous_digest=_DIGEST, new_digest=_DIGEST, since=1.0
            ),
        ),
        "t",
        0o600,
    ),
    "report_watchdog_state": (
        lambda d: loop.report_watchdog_state(d / "t", "x"),
        "t",
        0o644,
    ),
    "report_health": (
        lambda d: loop.report_health(d / "t", _DIGEST, "1"),
        "t",
        0o644,
    ),
    "write_last_event_id": (
        lambda d: commands_channel._write_last_event_id(d / "t", "42"),
        "t",
        0o600,
    ),
    "save_outbox": (
        lambda d: commands_channel._save_outbox(d / "t", []),
        "t",
        0o600,
    ),
    "save_heartbeat_buffer": (
        lambda d: heartbeat_sender._save_buffer(d / "t", []),
        "t",
        0o600,
    ),
    "record_backoff": (
        lambda d: reauth_backoff.record_failure(d / "t", _now()),
        "t",
        0o600,
    ),
    "registration_status": (
        lambda d: registration._write_status(d, "assigned"),
        registration._STATUS_FILENAME,
        0o644,
    ),
}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_symlink_on_old_tmp_name_never_overwrites_victim(name: str, tmp_path: Path) -> None:
    writer, filename, expected_mode = _CASES[name]
    victim = tmp_path / "victim"
    victim.write_text("DO NOT TOUCH")
    (tmp_path / f"{filename}.tmp").symlink_to(victim)

    writer(tmp_path)

    assert victim.read_text() == "DO NOT TOUCH"
    target = tmp_path / filename
    assert target.is_file() and not target.is_symlink()
    assert stat.S_IMODE(target.stat().st_mode) == expected_mode


def test_all_twelve_writers_covered() -> None:
    assert len(_CASES) == 12
