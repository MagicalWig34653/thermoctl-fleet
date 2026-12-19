"""Eine Quelle fuer den Statusrang: Haus-Kachel und Wohnungsseite liefern fuer
jede Kombination denselben Status (Befund 3, Pflege-Bericht 12.12.)."""

from __future__ import annotations

from itertools import product
from types import SimpleNamespace

import pytest

from fleet import ui_house
from fleet.ui_apartment import _detail_status
from fleet.ui_house import STATUS_RANK, status_key

# (offener Alarm, hat Herzschlag, erreichbar, Stoerungen, veraltet)
_COMBINATIONS = [
    (alarm, reported, reachable, faults, outdated)
    for alarm, reported, reachable, faults, outdated in product(
        (False, True), (False, True), (False, True), (0, 2), (False, True)
    )
    # Ohne Herzschlag gibt es weder Erreichbarkeit noch Stoerungen noch "veraltet".
    if reported or (reachable and not faults and not outdated)
]


def _overview(alarm: bool, reported: bool, reachable: bool, faults: int, outdated: bool):
    latest = None
    if reported:
        heartbeat = SimpleNamespace(
            thermoctl=SimpleNamespace(reachable=reachable),
            open_faults=[object()] * faults,
        )
        latest = SimpleNamespace(heartbeat=heartbeat, outdated=outdated)
    return SimpleNamespace(
        inactive=None, open_alarm=object() if alarm else None, latest=latest
    )


@pytest.mark.parametrize(("alarm", "reported", "reachable", "faults", "outdated"), _COMBINATIONS)
def test_kachel_und_wohnungsseite_liefern_denselben_status(
    alarm: bool, reported: bool, reachable: bool, faults: int, outdated: bool
) -> None:
    overview = _overview(alarm, reported, reachable, faults, outdated)
    tile_status = ui_house._status(overview)  # type: ignore[arg-type]
    detail_status, _, _ = _detail_status(
        never_reported=not reported,
        has_open_alarm=alarm,
        open_fault_count=faults,
        outdated=outdated,
        thermoctl_unreachable=reported and not reachable,
    )
    direct = status_key(
        has_open_alarm=alarm,
        never_reported=not reported,
        thermoctl_unreachable=reported and not reachable,
        open_fault_count=faults,
        outdated=outdated,
    )
    assert tile_status == detail_status == direct


def test_rang_ist_die_reihenfolge_der_status() -> None:
    assert sorted(STATUS_RANK, key=STATUS_RANK.__getitem__) == [
        "alarm",
        "unreachable",
        "fault",
        "outdated",
        "never_reported",
        "ok",
        "retired",
        "no_device",
    ]
