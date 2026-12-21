"""Card FC855CCA: one table per alarm kind (titles and next step) at `AlarmKind`.

Every place that names an alarm reads that table; a kind added to the enum
without a table entry fails here, not silently on a page.
"""

# ruff: noqa: F811 -- pytest fixtures imported from the overview tests

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fleet import alarms
from fleet.alarms import ALARM_TEXTS, AlarmKind, check_absence_alarms
from fleet.storage import Storage
from fleet.ui_apartment import ALARM_KIND_LABELS
from fleet.ui_apartments_list import _STATE_FILTER_LABELS
from fleet.ui_house import STATUS_LABELS, build_house_overview
from fleet.ui_portfolio import build_activity
from tests.test_retired_apartments import RETIRED, _Recorder, _report, _retire
from tests.test_ui_overview import (  # noqa: F401 -- fixtures
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

# The account lock has no apartment: it is never stored as an apartment alarm.
APARTMENT_KINDS = [kind for kind in AlarmKind if kind is not AlarmKind.UI_ACCOUNT_LOCKED]
NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)


def test_every_apartment_alarm_kind_has_a_table_entry() -> None:
    assert set(ALARM_TEXTS) == set(APARTMENT_KINDS)
    for text in ALARM_TEXTS.values():
        assert text.title and text.cleared_title and text.next_step


@pytest.mark.parametrize("kind", APARTMENT_KINDS)
def test_every_kind_is_ended_when_the_apartment_goes_out_of_operation(
    storage: Storage, kind: AlarmKind
) -> None:
    _report(storage, RETIRED, NOW)
    assert storage.raise_alarm(RETIRED, kind.value, "high", NOW) is not None
    _retire(storage, RETIRED)
    notifier = _Recorder()

    check_absence_alarms(storage, NOW + timedelta(minutes=5), [notifier])

    alarm = storage.get_latest_alarm(RETIRED, kind.value)
    assert alarm is not None and alarm.cleared_at is not None
    assert notifier.sent == [(RETIRED, kind.value, "cleared")]


@pytest.mark.parametrize("kind", APARTMENT_KINDS)
def test_every_kind_shows_in_the_activity_feed_raised_and_cleared(
    storage: Storage, kind: AlarmKind
) -> None:
    _report(storage, RETIRED, NOW)
    alarm = storage.raise_alarm(RETIRED, kind.value, "high", NOW - timedelta(hours=1))
    assert alarm is not None
    texts = ALARM_TEXTS[kind]

    raised = build_activity(storage, build_house_overview(storage, NOW), NOW)
    assert [e.title for e in raised if e.tone == "error"] == [texts.title]

    storage.clear_alarm(alarm.id, NOW - timedelta(minutes=5))
    cleared = build_activity(storage, build_house_overview(storage, NOW), NOW)
    assert [e.title for e in cleared] == [texts.cleared_title]


def test_other_places_read_the_table() -> None:
    for kind in APARTMENT_KINDS:
        assert ALARM_KIND_LABELS[kind.value] == ALARM_TEXTS[kind].title
    for status, kind in (
        ("alarm", AlarmKind.NOT_REPORTING),
        ("unreachable", AlarmKind.THERMOCTL_UNREACHABLE),
        ("stalled", AlarmKind.CONTROL_STALLED),
    ):
        assert STATUS_LABELS[status] == ALARM_TEXTS[kind].title
    assert _STATE_FILTER_LABELS == {**STATUS_LABELS, "storage": "Datenträger prüfen"}


def test_no_second_dictionary_of_alarm_names() -> None:
    """The title strings are string constants in `fleet/alarms.py` only."""
    titles = {
        literal
        for texts in ALARM_TEXTS.values()
        for literal in (texts.title, texts.cleared_title)
    }
    fleet_dir = Path(alarms.__file__).parent
    for path in fleet_dir.glob("*.py"):
        if path.name == "alarms.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value in titles
        }
        assert not found, (path.name, found)
