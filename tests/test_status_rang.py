"""One source for the status rank: house tile and apartment page deliver the
same status for every combination (finding 3, maintenance report 12.12.)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import product
from types import SimpleNamespace

import pytest

from fleet import ui_house
from fleet.ui_apartment import _detail_status
from fleet.ui_house import STATUS_RANK, status_key

# (open alarm, has heartbeat, reachable, control stalled, faults, outdated)
_COMBINATIONS = [
    (alarm, reported, reachable, stalled, faults, outdated)
    for alarm, reported, reachable, stalled, faults, outdated in product(
        (False, True), (False, True), (False, True), (False, True), (0, 2), (False, True)
    )
    # Without a heartbeat there is no reachability, fault or "outdated", and a
    # control state can only be judged while thermoctl answers.
    if (reported or (reachable and not faults and not outdated))
    and (not stalled or (reported and reachable))
]


def _overview(
    alarm: bool, reported: bool, reachable: bool, stalled: bool, faults: int, outdated: bool
):
    latest = None
    if reported:
        now = datetime.now(UTC)
        age = timedelta(minutes=10 if stalled else 0)
        heartbeat = SimpleNamespace(
            sent_at=now,
            thermoctl=SimpleNamespace(reachable=reachable),
            control=SimpleNamespace(last_decision=now - age) if reachable else None,
            system=SimpleNamespace(uptime_s=None),
            open_faults=[object()] * faults,
        )
        latest = SimpleNamespace(heartbeat=heartbeat, outdated=outdated)
    return SimpleNamespace(
        inactive=None, open_alarm=object() if alarm else None, latest=latest, other_alarms=(),
        tenant_changed_at=None,
    )


@pytest.mark.parametrize(
    ("alarm", "reported", "reachable", "stalled", "faults", "outdated"), _COMBINATIONS
)
def test_tile_and_apartment_page_deliver_the_same_status(
    alarm: bool, reported: bool, reachable: bool, stalled: bool, faults: int, outdated: bool
) -> None:
    overview = _overview(alarm, reported, reachable, stalled, faults, outdated)
    tile_status = ui_house._status(overview, datetime.now(UTC).replace(tzinfo=None))  # type: ignore[arg-type]
    detail_status, _, _ = _detail_status(
        never_reported=not reported,
        has_open_alarm=alarm,
        open_fault_count=faults,
        outdated=outdated,
        thermoctl_unreachable=reported and not reachable,
        stalled=stalled,
    )
    direct = status_key(
        has_open_alarm=alarm,
        never_reported=not reported,
        thermoctl_unreachable=reported and not reachable,
        open_fault_count=faults,
        outdated=outdated,
        stalled=stalled,
    )
    assert tile_status == detail_status == direct


def test_rank_is_the_order_of_the_statuses() -> None:
    assert sorted(STATUS_RANK, key=STATUS_RANK.__getitem__) == [
        "alarm",
        "unreachable",
        "stalled",
        "fault",
        "alarm_open",
        "notice_open",
        "outdated",
        "never_reported",
        "awaiting_report",
        "ok",
        "retired",
        "no_device",
    ]
