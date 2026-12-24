"""Tests "Eine Wohnung" (P3.2, docs/specification.md section 9's second view).

Runs against a real, migrated SQLite database (`fleet.storage.upgrade`, no
mock -- same pattern as `tests/test_ui_house.py`/`tests/test_alarms.py`).
HTTP-level tests use `TestClient(app, base_url="https://testserver")` and log
in via the real P3.0 flow (`fleet/ui_routes.py::login_submit`), mirroring
`tests/test_ui_house.py::_login` exactly.

Passwords/TOTP secrets/tokens are generated at runtime, never written out as
literals (CLAUDE.md: "no secrets in the repo, not even as a real-looking
example value").
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from fastapi.testclient import TestClient

import fleet.storage as storage_module
from fleet.alarms import ABSENCE_THRESHOLD
from fleet.storage import DesiredStateOutcomeRecord, Storage, create_storage, get_storage, upgrade
from fleet.ui_apartment import (
    DEFAULT_HISTORY_DAYS,
    MAX_HISTORY_DAYS,
    ApartmentDetail,
    TimelineEntry,
    build_apartment_detail,
    build_desired_state_outcome_display,
    clamp_history_days,
)
from fleet.ui_auth import generate_totp_secret, hash_password
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import ensure_admin_role, set_apartment_token, store_encrypted_totp_secret

USERNAME = "landlord"
APARTMENT = "house7-a03"
BASE_TIME = datetime(2026, 9, 22, 12, 0, 0, tzinfo=UTC)
# HTTP-level route tests do not control `now` (the route always uses the
# real `datetime.now(UTC)`, see `fleet/ui_routes.py::apartment_detail`) --
# unlike the `build_apartment_detail` unit tests above, which pass `now`
# explicitly and may safely use the fixed `BASE_TIME`. `RECENT_TIME` is
# computed once, close to the real wall clock at test-collection time, so a
# heartbeat/event stored at this time always falls inside the default
# (3-day) history window regardless of which real day the suite runs on.
RECENT_TIME = datetime.now(UTC) - timedelta(minutes=5)


def _make_heartbeat(
    apartment: str,
    sent_at: datetime,
    *,
    mode: str = "armed",
    reachable: bool = True,
    thermoctl_version: str = "0.9.5",
    agent_version: str = "0.1.0",
    protocol_version: int = PROTOCOL_VERSION,
    open_faults: list[dict[str, str]] | None = None,
    per_device: list[dict[str, object]] | None = None,
) -> Heartbeat:
    return Heartbeat.model_validate(
        {
            "apartment": apartment,
            "sent_at": sent_at.isoformat(),
            "agent": agent_version,
            "protocol_version": protocol_version,
            "thermoctl": {"version": thermoctl_version, "reachable": reachable, "mode": mode},
            "control": {
                "last_decision": sent_at.isoformat(),
                "zones": 6,
                "zones_with_heat_demand": 2,
                "zones_without_reading": 0,
            },
            "devices": {
                "zigbee_bridge": "connected",
                "weakest_battery_percent": 62,
                "worst_signal_quality": 47,
                "silent_devices": 0,
                "per_device": per_device or [],
            },
            "system": {
                "uptime_s": 962114,
                "memory_free_percent": 41,
                "disk_free_percent": 68,
                "clock_drift_s": 0.4,
            },
            "open_faults": open_faults or [],
        }
    )


def _known(detail: ApartmentDetail) -> list[TimelineEntry]:
    """Timeline rows backed by data, without the "Keine Angaben" rows."""

    return [entry for entry in detail.timeline if not entry.is_unknown]


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/apartment-test.db"
    upgrade(url)
    return create_storage(url)


# -- clamp_history_days ---------------------------------------------------------


def test_clamp_history_days_default_for_none() -> None:
    assert clamp_history_days(None) == DEFAULT_HISTORY_DAYS


def test_clamp_history_days_default_for_zero_or_negative() -> None:
    assert clamp_history_days(0) == DEFAULT_HISTORY_DAYS
    assert clamp_history_days(-5) == DEFAULT_HISTORY_DAYS


def test_clamp_history_days_caps_at_maximum() -> None:
    assert clamp_history_days(365) == MAX_HISTORY_DAYS


def test_clamp_history_days_passes_through_an_in_range_value() -> None:
    assert clamp_history_days(7) == 7


def test_clamp_history_days_parses_a_valid_numeric_string() -> None:
    assert clamp_history_days("7") == 7


def test_clamp_history_days_degrades_a_non_numeric_string_to_the_default() -> None:
    assert clamp_history_days("abc") == DEFAULT_HISTORY_DAYS


def test_clamp_history_days_degrades_a_float_string_to_the_default() -> None:
    assert clamp_history_days("3.5") == DEFAULT_HISTORY_DAYS


def test_clamp_history_days_degrades_scientific_notation_to_the_default() -> None:
    assert clamp_history_days("1e400") == DEFAULT_HISTORY_DAYS


def test_clamp_history_days_degrades_an_empty_string_to_the_default() -> None:
    assert clamp_history_days("") == DEFAULT_HISTORY_DAYS


# -- fleet.ui_apartment.build_apartment_detail (unit tests, no HTTP) ----------


def test_unknown_apartment_returns_none(storage: Storage) -> None:
    assert build_apartment_detail(storage, "no-such-apartment", BASE_TIME, None) is None


@pytest.mark.parametrize(
    ("before_midnight", "now"),
    [
        # Winter: 23:50 Berlin time is 22:50 UTC, "now" is 00:20 the next day.
        (datetime(2026, 12, 3, 22, 50, tzinfo=UTC), datetime(2026, 12, 3, 23, 20, tzinfo=UTC)),
        # Summer: the same local times, two hours ahead of UTC.
        (datetime(2026, 7, 1, 21, 50, tzinfo=UTC), datetime(2026, 7, 1, 22, 20, tzinfo=UTC)),
    ],
)
def test_today_in_the_write_history_is_the_day_in_berlin(
    storage: Storage, before_midnight: datetime, now: datetime
) -> None:
    """Acceptance check round 5, B1: shortly after midnight the history
    called yesterday "heute, bisher", because it counted days in UTC while
    "Stand" reads Berlin time."""

    from protocol.heartbeat import StorageMedium, StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    for sent, counter in (
        (before_midnight - timedelta(minutes=10), 1_000_000_000),
        (before_midnight, 1_400_000_000),
        (now - timedelta(minutes=5), 2_000_000_000),
    ):
        report = StorageReport(medium=StorageMedium.SD, written_bytes_since_boot=counter)
        heartbeat = _make_heartbeat(APARTMENT, sent).model_copy(update={"storage": report})
        storage.save_heartbeat(APARTMENT, heartbeat, sent)

    detail = build_apartment_detail(storage, APARTMENT, now, None)

    assert detail is not None
    assert detail.storage_wear is not None
    *_, yesterday, today = detail.storage_wear.history
    assert (today.label, today.text) == ("heute, bisher", "600\u00a0MB")
    weekday = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")[before_midnight.weekday()]
    assert yesterday.label == f"{weekday} {before_midnight:%d.%m.}"
    assert yesterday.text == "400\u00a0MB"


def test_never_reported_apartment_has_no_data_but_is_not_none(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME, None)

    assert detail is not None
    assert detail.never_reported is True
    assert detail.timeline == []
    assert detail.open_faults == []
    assert detail.weakest_battery_percent is None
    assert detail.per_device == []
    assert detail.alarms == []


def test_gap_detection_no_gap_at_exactly_the_absence_threshold(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    first = BASE_TIME
    second = first + ABSENCE_THRESHOLD
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=first), first)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=second), second)

    detail = build_apartment_detail(storage, APARTMENT, second + timedelta(minutes=1), 1)

    assert detail is not None
    assert all(not entry.is_gap for entry in detail.timeline)
    # Both heartbeats belong to the same run (no gap between them) --
    # collapsed into one aggregated row, not two.
    assert len(_known(detail)) == 1
    assert _known(detail)[0].heartbeat_count == 2


def test_gap_detection_gap_just_above_the_absence_threshold(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    first = BASE_TIME
    second = first + ABSENCE_THRESHOLD + timedelta(seconds=1)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=first), first)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=second), second)

    detail = build_apartment_detail(storage, APARTMENT, second + timedelta(minutes=1), 1)

    assert detail is not None
    gaps = [entry for entry in detail.timeline if entry.is_gap]
    assert len(gaps) == 1
    assert gaps[0].duration_text is not None


def test_gap_detection_ignores_data_outside_the_requested_window(storage: Storage) -> None:
    """"Gaps at window edges": a heartbeat sent well before the `days`
    window must not be used to fabricate a gap against the first heartbeat
    that *is* inside the window -- the window boundary is a hard cut, not
    smoothed over using data the caller never asked for. A real gap that is
    entirely inside the window must still be detected."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    now = BASE_TIME
    outside_window = now - timedelta(hours=25)  # excluded once days=1 (24h)
    just_inside = now - timedelta(hours=23)  # included, real 22h gap follows
    well_inside = now - timedelta(hours=1)

    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=outside_window), outside_window
    )
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=just_inside), just_inside)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=well_inside), well_inside)

    detail = build_apartment_detail(storage, APARTMENT, now, 1)

    assert detail is not None
    # Exactly one gap (between just_inside and well_inside) -- not a second,
    # spurious one built from the excluded outside_window heartbeat.
    gaps = [entry for entry in detail.timeline if entry.is_gap]
    assert len(gaps) == 1
    contacts = [entry for entry in _known(detail) if not entry.is_gap]
    assert len(contacts) == 2  # outside_window's heartbeat itself is excluded


def test_a_stale_last_heartbeat_is_not_rendered_as_a_trailing_gap(storage: Storage) -> None:
    """Cross-review round 2 (explicit call-out): the still-open silence after
    the last heartbeat is not a second "Lücke" row -- the open "meldet sich
    nicht" alarm already reports it. It must not count as reachable either
    (card 4A0358DE): the time up to `now` is "Keine Angaben"."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    last_heartbeat = BASE_TIME
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=last_heartbeat), last_heartbeat
    )
    now = last_heartbeat + timedelta(days=2)  # well past ABSENCE_THRESHOLD

    detail = build_apartment_detail(storage, APARTMENT, now, 7)

    assert detail is not None
    assert not any(entry.is_gap for entry in detail.timeline)
    trailing, run, leading = detail.timeline
    assert (trailing.is_unknown, run.is_unknown, leading.is_unknown) == (True, False, True)
    assert (trailing.label, trailing.when_text) == ("Keine Angaben", "seit 2 Tagen")
    assert leading.when_text == "vor 7 Tagen bis vor 2 Tagen"
    assert trailing.width_percent == pytest.approx(100 * 2 / 7, abs=3)
    assert leading.width_percent == pytest.approx(100 * 5 / 7, abs=3)


def test_time_before_the_first_heartbeat_is_not_shown_as_reachable(storage: Storage) -> None:
    """Card 4A0358DE: one report a minute ago must not fill three days green."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME)

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), 3)

    assert detail is not None
    run, leading = detail.timeline
    assert (run.is_unknown, leading.is_unknown, leading.is_gap) == (False, True, False)
    assert leading.when_text == "vor 3 Tagen bis vor 1 Min."
    assert leading.heartbeat_count is None
    assert leading.width_percent > 90


def test_reports_covering_the_whole_window_leave_nothing_unknown(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    now = BASE_TIME + timedelta(days=1)
    sent_at = BASE_TIME
    while sent_at <= now:
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)
        sent_at += ABSENCE_THRESHOLD

    detail = build_apartment_detail(storage, APARTMENT, now, 1)

    assert detail is not None
    (run,) = detail.timeline
    assert run.is_unknown is False
    assert run.width_percent == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("first_ago", "last_ago", "expected"),
    [
        # still reporting: "bis jetzt"
        (timedelta(hours=2), timedelta(minutes=1), "seit 2 Std."),
        # both ends read the same
        (timedelta(seconds=40), timedelta(seconds=10), "vor < 1 Min."),
        (timedelta(days=2, hours=2), timedelta(days=2), "vor 2 Tagen"),
        # over
        (timedelta(days=3), timedelta(hours=2), "vor 3 Tagen bis vor 2 Std."),
    ],
)
def test_reachable_period_reads_like_a_person_says_it(
    storage: Storage, first_ago: timedelta, last_ago: timedelta, expected: str
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    sent_at = BASE_TIME - first_ago
    while sent_at < BASE_TIME - last_ago:
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)
        sent_at += ABSENCE_THRESHOLD
    end = BASE_TIME - last_ago
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=end), end)

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME, 7)

    assert detail is not None
    (run,) = _known(detail)
    assert run.when_text == expected


def test_caught_up_heartbeat_is_marked(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    sent_at = BASE_TIME
    received_at = sent_at + ABSENCE_THRESHOLD + timedelta(minutes=1)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), received_at)

    detail = build_apartment_detail(storage, APARTMENT, received_at + timedelta(minutes=1), 1)

    assert detail is not None
    assert len(_known(detail)) == 1
    assert _known(detail)[0].caught_up_count == 1


def test_a_live_heartbeat_is_not_marked_caught_up(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    sent_at = BASE_TIME
    received_at = sent_at + timedelta(seconds=2)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), received_at)

    detail = build_apartment_detail(storage, APARTMENT, received_at + timedelta(minutes=1), 1)

    assert detail is not None
    assert _known(detail)[0].caught_up_count == 0


def test_a_long_run_of_heartbeats_collapses_into_one_row(storage: Storage) -> None:
    """Cross-review round 1 (main session): a run of many contiguous,
    reachable heartbeats must render as exactly one timeline row, not one
    `<li>` per heartbeat -- otherwise a 14-day window can mean ~10,000 rows."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    count = 25
    for i in range(count):
        sent_at = BASE_TIME + timedelta(minutes=2 * i)  # every 120s, no gaps
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)

    last_sent_at = BASE_TIME + timedelta(minutes=2 * (count - 1))
    detail = build_apartment_detail(storage, APARTMENT, last_sent_at + timedelta(minutes=1), 1)

    assert detail is not None
    (run,) = _known(detail)
    assert run.is_gap is False
    assert run.heartbeat_count == count
    assert run.caught_up_count == 0
    assert run.when_text == "seit 49 Min."


def test_two_runs_separated_by_a_gap_produce_run_gap_run(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    first_run_start = BASE_TIME
    for i in range(3):
        sent_at = first_run_start + timedelta(minutes=2 * i)
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)

    second_run_start = first_run_start + timedelta(hours=1)
    for i in range(4):
        sent_at = second_run_start + timedelta(minutes=2 * i)
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)

    last_sent_at = second_run_start + timedelta(minutes=2 * 3)
    detail = build_apartment_detail(storage, APARTMENT, last_sent_at + timedelta(minutes=1), 1)

    assert detail is not None
    assert len(_known(detail)) == 3
    kinds = [entry.is_gap for entry in _known(detail)]
    assert kinds.count(True) == 1
    assert kinds.count(False) == 2
    runs = [entry for entry in _known(detail) if not entry.is_gap]
    assert {run.heartbeat_count for run in runs} == {3, 4}
    gap = next(entry for entry in detail.timeline if entry.is_gap)
    assert gap.when_text == "vor 57 Min. bis vor 7 Min."
    assert gap.heartbeat_count is None
    assert gap.duration_text is not None


def test_timeline_bar_width_percent_is_proportional_to_elapsed_time_and_sums_to_100(
    storage: Storage,
) -> None:
    """UI-redesign stage 2 polish ("Überblick" tab's compact timeline bar,
    `fleet.ui_apartment._timeline_width_percents`): each entry's
    `width_percent` reflects its own real duration (a long gap reads as a
    much wider segment than a short run), and the whole row sums to 100 --
    not one share per *row* regardless of how long that row actually
    lasted, which would misrepresent a two-week gap as the same width as
    a five-minute one."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    def report(start: datetime, hours: int) -> datetime:
        """Heartbeats every 5 minutes for `hours`, returns the last `sent_at`."""

        for i in range(hours * 12 + 1):
            sent_at = start + timedelta(minutes=5 * i)
            storage.save_heartbeat(
                APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at
            )
        return start + timedelta(hours=hours)

    # A 2-hour run, a 14-hour gap, then a 4-hour run.
    report(BASE_TIME, 2)
    last_sent_at = report(BASE_TIME + timedelta(hours=16), 4)

    detail = build_apartment_detail(storage, APARTMENT, last_sent_at + timedelta(minutes=1), 1)

    assert detail is not None
    assert len(_known(detail)) == 3
    percents = [entry.width_percent for entry in detail.timeline]
    assert sum(percents) == pytest.approx(100.0, abs=0.5)

    gap = next(entry for entry in detail.timeline if entry.is_gap)
    runs = [entry for entry in _known(detail) if not entry.is_gap]
    # The 14-hour gap must be visibly dominant over either 2-/4-hour
    # run, not merely "a bit more" -- otherwise this is just row-counting
    # again with extra steps.
    assert gap.width_percent > max(run.width_percent for run in runs) * 2

    longer_run = next(run for run in runs if run.heartbeat_count == 49)  # spans 4 h
    shorter_run = next(run for run in runs if run.heartbeat_count == 25)  # spans 2 h
    assert longer_run.width_percent > shorter_run.width_percent


def test_timeline_bar_width_percent_never_collapses_a_single_heartbeat_run_to_zero(
    storage: Storage,
) -> None:
    """A run of exactly one heartbeat has a zero-second span (`_close_run`'s
    own "a single point in time, not a zero-length range" case) -- its bar
    segment must still be visible, not divide-by-zero away to nothing."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME)

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), 1)

    assert detail is not None
    (run,) = _known(detail)
    assert run.width_percent > 1
    assert sum(entry.width_percent for entry in detail.timeline) == pytest.approx(100.0)


def test_caught_up_count_is_per_run_not_global(storage: Storage) -> None:
    """Two separate runs, each with a different number of caught-up
    heartbeats -- `caught_up_count` must be scoped to the run it belongs
    to, not a single running total across the whole timeline."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    # First run: two heartbeats, one delivered late (caught up).
    first_run_start = BASE_TIME
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=first_run_start), first_run_start
    )
    second_of_first_run = first_run_start + timedelta(minutes=2)
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(APARTMENT, sent_at=second_of_first_run),
        second_of_first_run + ABSENCE_THRESHOLD + timedelta(minutes=1),  # caught up
    )

    # Second run (after a real gap): three heartbeats, none caught up.
    second_run_start = first_run_start + timedelta(hours=2)
    for i in range(3):
        sent_at = second_run_start + timedelta(minutes=2 * i)
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=sent_at), sent_at)

    last_sent_at = second_run_start + timedelta(minutes=2 * 2)
    detail = build_apartment_detail(storage, APARTMENT, last_sent_at + timedelta(minutes=1), 1)

    assert detail is not None
    runs = sorted(
        (entry for entry in _known(detail) if not entry.is_gap),
        key=lambda entry: entry.heartbeat_count or 0,
    )
    assert len(runs) == 2
    two_heartbeat_run, three_heartbeat_run = runs
    assert two_heartbeat_run.heartbeat_count == 2
    assert two_heartbeat_run.caught_up_count == 1
    assert three_heartbeat_run.heartbeat_count == 3
    assert three_heartbeat_run.caught_up_count == 0


def test_days_parameter_is_used_and_clamped_in_the_detail(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME)

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME, 999)

    assert detail is not None
    assert detail.history_days == MAX_HISTORY_DAYS


def test_open_faults_come_from_the_latest_heartbeat(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=BASE_TIME,
            open_faults=[
                {"kind": "sensor_fault", "since": BASE_TIME.isoformat(), "zone": "bad"},
            ],
        ),
        BASE_TIME,
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=5), None)

    assert detail is not None
    assert len(detail.open_faults) == 1
    assert detail.open_faults[0].kind_label == "Sensorfehler"
    assert detail.open_faults[0].zone == "bad"
    assert "seit" in detail.open_faults[0].since_text
    assert detail.open_faults[0].fault_kind == "sensor_fault"
    assert detail.open_faults[0].since == BASE_TIME
    assert detail.open_faults[0].acknowledged_by is None


def test_an_acknowledged_open_fault_carries_who_when_and_the_note(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=BASE_TIME,
            open_faults=[
                {"kind": "sensor_fault", "since": BASE_TIME.isoformat(), "zone": "bad"},
            ],
        ),
        BASE_TIME,
    )
    ack_time = BASE_TIME + timedelta(minutes=10)
    storage.acknowledge_fault(
        APARTMENT,
        "sensor_fault",
        "bad",
        BASE_TIME,
        acknowledged_by=USERNAME,
        note="Techniker informiert",
        now=ack_time,
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(hours=1), None)

    assert detail is not None
    assert len(detail.open_faults) == 1
    fault = detail.open_faults[0]
    assert fault.acknowledged_by == USERNAME
    assert fault.acknowledged_at == ack_time.replace(tzinfo=None)
    assert fault.acknowledged_note == "Techniker informiert"


def test_an_acknowledgement_for_a_different_since_does_not_apply(storage: Storage) -> None:
    """A fault that cleared and reopened (a new `since`) must not inherit a
    stale acknowledgement of the previous occurrence (section 12: "if the
    same fault recurs, it shows again")."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.acknowledge_fault(
        APARTMENT,
        "sensor_fault",
        "bad",
        BASE_TIME,
        acknowledged_by=USERNAME,
        note=None,
        now=BASE_TIME + timedelta(minutes=10),
    )
    reopened_since = BASE_TIME + timedelta(days=1)
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=reopened_since + timedelta(hours=1),
            open_faults=[
                {"kind": "sensor_fault", "since": reopened_since.isoformat(), "zone": "bad"},
            ],
        ),
        reopened_since + timedelta(hours=1),
    )

    detail = build_apartment_detail(
        storage, APARTMENT, reopened_since + timedelta(hours=2), None
    )

    assert detail is not None
    assert len(detail.open_faults) == 1
    assert detail.open_faults[0].acknowledged_by is None


def test_per_device_values_are_shown_with_no_inventory_label(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=BASE_TIME,
            per_device=[
                {
                    "device_id": "0x00124b0012345678",
                    "battery_percent": 55,
                    "signal_quality": 70,
                }
            ],
        ),
        BASE_TIME,
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), None)

    assert detail is not None
    assert len(detail.per_device) == 1
    assert detail.per_device[0].device_id == "0x00124b0012345678"
    assert detail.per_device[0].label is None
    assert detail.per_device[0].battery_percent == 55
    assert detail.per_device[0].signal_quality == 70


def test_format_zigbee_bridge_translates_the_known_example_value() -> None:
    from fleet.ui_apartment import _format_zigbee_bridge

    assert _format_zigbee_bridge("connected") == "verbunden"


def test_format_zigbee_bridge_marks_an_unrecognized_value_as_technical() -> None:
    """`DeviceState.zigbee_bridge` is "deliberately free text, no enum"
    (protocol/heartbeat.py's own comment) -- any value besides the
    specification's own "connected" example must not be silently printed
    as if it were polished German UI copy."""

    from fleet.ui_apartment import _format_zigbee_bridge

    result = _format_zigbee_bridge("mqtt_timeout")
    assert "mqtt_timeout" in result
    assert result != "mqtt_timeout"


def test_per_device_is_empty_when_the_agent_does_not_send_it(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), None)

    assert detail is not None
    assert detail.per_device == []


def test_battery_signal_version_system_and_control_fields(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(APARTMENT, sent_at=BASE_TIME, agent_version="0.2.1"),
        BASE_TIME,
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), None)

    assert detail is not None
    assert detail.weakest_battery_percent == 62
    assert detail.worst_signal_quality == 47
    assert detail.silent_devices == 0
    # Text-hygiene pass (UI-redesign stage 2 polish): the protocol's own
    # "connected" example value is translated to German for display, not
    # left as an English leftover (fleet.ui_apartment._format_zigbee_bridge).
    assert detail.zigbee_bridge == "verbunden"
    assert detail.agent_version == "0.2.1"
    assert detail.thermoctl_version == "0.9.5"
    assert detail.protocol_version == PROTOCOL_VERSION
    assert detail.outdated is False
    assert detail.memory_free_percent == 41
    assert detail.disk_free_percent == 68
    assert detail.clock_drift_s == 0.4
    assert detail.mode == "Scharf geschaltet (schaltet die Heizung)"
    assert detail.thermoctl_reachable is True
    assert detail.zones == 6
    assert detail.zones_without_reading == 0
    assert detail.zones_with_heat_demand == 2
    assert detail.uptime_text is not None


def test_outdated_protocol_version_is_flagged(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage_module, "PROTOCOL_VERSION", 2)
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME, protocol_version=1), BASE_TIME
    )

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), None)

    assert detail is not None
    assert detail.outdated is True


def test_alarms_open_and_cleared_are_both_shown(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME)
    open_alarm = storage.raise_alarm(
        APARTMENT, "not_reporting", "high", BASE_TIME + timedelta(minutes=6)
    )
    assert open_alarm is not None

    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=10), None)

    assert detail is not None
    assert len(detail.alarms) == 1
    assert detail.alarms[0].kind_label == "Meldet sich nicht"
    assert detail.alarms[0].open is True
    assert detail.alarms[0].cleared_text is None

    storage.clear_alarm(open_alarm.id, BASE_TIME + timedelta(minutes=12))
    detail_after = build_apartment_detail(
        storage, APARTMENT, BASE_TIME + timedelta(minutes=20), None
    )
    assert detail_after is not None
    assert detail_after.alarms[0].open is False
    assert detail_after.alarms[0].cleared_text is not None


# -- Storage read functions (unit-tested directly) -----------------------------


def test_get_heartbeat_history_is_ordered_ascending_and_bounded_by_since(
    storage: Storage,
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    early = BASE_TIME
    late = BASE_TIME + timedelta(hours=1)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=early), early)
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=late), late)

    all_rows = storage.get_heartbeat_history(APARTMENT, since=BASE_TIME - timedelta(days=1))
    assert [row.sent_at for row in all_rows] == [
        early.replace(tzinfo=None),
        late.replace(tzinfo=None),
    ]

    bounded_rows = storage.get_heartbeat_history(APARTMENT, since=BASE_TIME + timedelta(minutes=1))
    assert [row.sent_at for row in bounded_rows] == [late.replace(tzinfo=None)]


def test_get_heartbeat_history_is_scoped_to_the_apartment(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    set_apartment_token(storage, "other", secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=BASE_TIME), BASE_TIME)
    storage.save_heartbeat("other", _make_heartbeat("other", sent_at=BASE_TIME), BASE_TIME)

    rows = storage.get_heartbeat_history(APARTMENT, since=BASE_TIME - timedelta(days=1))

    assert len(rows) == 1


def test_list_events_for_apartment_is_ordered_newest_first_and_bounded_by_since(
    storage: Storage,
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    from protocol import Event

    early = BASE_TIME
    late = BASE_TIME + timedelta(hours=1)
    storage.save_event(
        APARTMENT,
        Event(schluessel="zigbee2mqtt:brücke", schwere="warnung", titel="t", text="x"),
        early,
    )
    storage.save_event(
        APARTMENT,
        Event(schluessel="fenster:kueche", schwere="warnung", titel="t", text="x"),
        late,
    )

    rows = storage.list_events_for_apartment(APARTMENT, since=BASE_TIME - timedelta(days=1))
    assert [row.received_at for row in rows] == [
        late.replace(tzinfo=None),
        early.replace(tzinfo=None),
    ]

    bounded_rows = storage.list_events_for_apartment(
        APARTMENT, since=BASE_TIME + timedelta(minutes=1)
    )
    assert len(bounded_rows) == 1


def test_list_alarms_for_apartment_is_ordered_newest_first_and_scoped(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    set_apartment_token(storage, "other", secrets.token_urlsafe(32))
    older = storage.raise_alarm(APARTMENT, "not_reporting", "high", BASE_TIME)
    assert older is not None
    storage.clear_alarm(older.id, BASE_TIME + timedelta(minutes=5))
    newer = storage.raise_alarm(
        APARTMENT, "not_reporting", "high", BASE_TIME + timedelta(hours=1)
    )
    assert newer is not None
    storage.raise_alarm("other", "not_reporting", "high", BASE_TIME)

    rows = storage.list_alarms_for_apartment(APARTMENT)

    assert [row.id for row in rows] == [newer.id, older.id]


# -- HTTP-level: authentication, sections, gap/caught-up, escaping ------------


@pytest.fixture
def password() -> str:
    return secrets.token_urlsafe(16)


@pytest.fixture
def totp_secret() -> str:
    return generate_totp_secret()


@pytest.fixture
def user_id(storage: Storage, password: str, totp_secret: str) -> int:
    record = storage.create_ui_user(
        username=USERNAME,
        password_hash=hash_password(password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    return record.id


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _extract_hidden_field(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"field {name!r} not found in response body"
    return match.group(1)


def _login(client: TestClient, password: str, totp_secret: str) -> None:
    login_page = client.get("/ui/login")
    pre_csrf = _extract_hidden_field(login_page.text, "pre_csrf")
    now = datetime.now(UTC)
    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "totp_code": pyotp.TOTP(totp_secret).at(now),
            "pre_csrf": pre_csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_unauthenticated_apartment_view_redirects_to_login(client: TestClient) -> None:
    response = client.get(f"/ui/apartments/{APARTMENT}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login"


def test_unknown_apartment_is_404_with_the_same_layout(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login(client, password, totp_secret)
    response = client.get("/ui/apartments/does-not-exist")

    assert response.status_code == 404
    assert "nicht bekannt" in response.text
    assert "Übersicht" in response.text  # base.html's own nav entry


def test_apartment_created_via_inventory_without_a_token_is_200_not_404(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    """Cross-review, 2026-09-26 (P4.1): an apartment created through the
    "Inventar" view's `Storage.create_apartment` (no device confirmed yet,
    hence no token -- P4.1's own "an apartment exists before any device is
    confirmed") genuinely exists and must render normally here, never
    404 -- this is the regression the P4.1 row-existence check in
    `build_apartment_detail` fixed; it used to be
    `get_apartment_token_hash(...) is None` and would have wrongly 404'd this
    exact apartment."""

    property_ = storage.create_property("House 7", "Sample Street 7")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label="3. OG links",
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )
    assert storage.get_apartment_token_hash(APARTMENT) is None  # genuinely token-less

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}")

    assert response.status_code == 200
    assert "Noch keine Daten." in response.text  # never reported, but not unknown
    assert "nicht bekannt" not in response.text  # never the "unknown apartment" message


def test_every_section_renders_from_real_stored_data(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=RECENT_TIME,
            open_faults=[
                {"kind": "window_alarm", "since": RECENT_TIME.isoformat(), "zone": "kueche"}
            ],
        ),
        RECENT_TIME,
    )
    storage.raise_alarm(APARTMENT, "not_reporting", "high", RECENT_TIME + timedelta(minutes=6))

    from protocol import Event

    storage.save_event(
        APARTMENT,
        Event(
            schluessel="fenster:bad",
            schwere="warnung",
            titel="MARKER_TITEL_SHOULD_NOT_APPEAR",
            text="MARKER_TEXT_SHOULD_NOT_APPEAR",
        ),
        RECENT_TIME + timedelta(minutes=1),
    )

    _login(client, password, totp_secret)
    # UI-redesign stage 2: "Eine Wohnung" is now three tabs
    # (`?ansicht=ueberblick`/`wartung`/`technik`) -- every section this
    # test used to find on one page is still there, just split across the
    # tab its own content now belongs to (see fleet/ui_routes.py's
    # `APARTMENT_TABS` and apartment.html's own docstring).
    ueberblick = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick")
    wartung = client.get(f"/ui/apartments/{APARTMENT}?ansicht=wartung")
    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")

    assert ueberblick.status_code == 200
    assert wartung.status_code == 200
    assert technik.status_code == 200
    overview_body = ueberblick.text
    maintenance_body = wartung.text
    technical_body = technik.text

    # heartbeat history
    assert "Erreichbarkeit" in overview_body
    assert "Erreichbar" in overview_body
    # open faults
    assert "Fensteralarm" in overview_body
    assert "kueche" in overview_body
    # past faults (from the events table) -- never titel/text
    assert "Fensteralarm" in overview_body  # derived kind from the "fenster:" prefix
    assert "fenster:bad" not in overview_body  # the event key stays internal
    # The severity is shown as a German label, never the raw protocol tag,
    # and the last heartbeat's age is the "Letzter Kontakt" row.
    assert '<span class="badge gray">Warnung</span>' in overview_body
    assert ">warnung<" not in overview_body
    assert "Letzter Kontakt" in overview_body
    assert "MARKER_TITEL_SHOULD_NOT_APPEAR" not in overview_body
    assert "MARKER_TEXT_SHOULD_NOT_APPEAR" not in overview_body
    # battery/signal
    assert "Schwächste Batterie" in overview_body
    assert "62" in overview_body
    # alarms
    assert "Meldet sich nicht" in overview_body
    # these three tabs never leak the raw event titel/text either
    assert "MARKER_TITEL_SHOULD_NOT_APPEAR" not in maintenance_body
    assert "MARKER_TITEL_SHOULD_NOT_APPEAR" not in technical_body

    # version (Technik tab)
    assert "0.1.0" in technical_body
    assert "0.9.5" in technical_body

    # commands (P5.1b, Wartung tab): one button per CommandType value, no
    # in-page form (buttons are GET links to the confirmation page) except
    # the base layout's own logout form and the fault-acknowledge form
    # (Überblick tab only).
    assert "Sofort melden" in maintenance_body
    assert f"/ui/apartments/{APARTMENT}/commands/report_now/confirm" in maintenance_body
    assert "Keine Befehle für diese Wohnung." in maintenance_body
    assert "<form" not in maintenance_body or "csrf_token" in maintenance_body


def test_events_never_show_titel_or_text_even_with_no_prefix_match(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    """An event whose key matches no known prefix still must not leak
    `titel`/`text` -- "sonstige Meldung" is shown instead of guessing a kind,
    and the two forbidden fields never reach the page regardless."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, APARTMENT, token)

    response = client.post(
        f"/v1/events/{APARTMENT}",
        json={
            "schluessel": "unbekannt:xyz",
            "schwere": "warnung",
            "titel": "GEHEIMER_TITEL",
            "text": "GEHEIMER_TEXT mit Mieternamen",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 204

    _login(client, password, totp_secret)
    apartment_response = client.get(f"/ui/apartments/{APARTMENT}")

    assert apartment_response.status_code == 200
    assert "sonstige Meldung" in apartment_response.text
    assert "unbekannt:xyz" not in apartment_response.text  # the event key stays internal
    assert "GEHEIMER_TITEL" not in apartment_response.text
    assert "GEHEIMER_TEXT" not in apartment_response.text


def test_days_query_parameter_is_capped(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME)

    _login(client, password, totp_secret)

    too_large = client.get(f"/ui/apartments/{APARTMENT}?days=9999")
    assert too_large.status_code == 200
    assert f'class="active" aria-current="true">{MAX_HISTORY_DAYS} Tage</a>' in too_large.text

    default_case = client.get(f"/ui/apartments/{APARTMENT}?days=0")
    assert default_case.status_code == 200
    active_days = f'class="active" aria-current="true">{DEFAULT_HISTORY_DAYS} Tage</a>'
    assert active_days in default_case.text


def test_days_query_parameter_non_numeric_is_not_a_422(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    """Cross-review round 1 (required fix): `days` used to be typed `int`
    at the route, so FastAPI/Pydantic itself rejected a non-numeric value
    with a 422 before `clamp_history_days` ever ran -- contradicting the
    docstring's/STATUS's own "never a 422" claim. `days` is now `str | None`
    at the route; a malformed value degrades to the default (3), same as an
    out-of-range one."""

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}?days=abc")

    assert response.status_code == 200
    assert f'class="active" aria-current="true">{DEFAULT_HISTORY_DAYS} Tage</a>' in response.text


def test_days_query_parameter_a_float_string_is_not_a_422(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}?days=3.5")

    assert response.status_code == 200
    assert f'class="active" aria-current="true">{DEFAULT_HISTORY_DAYS} Tage</a>' in response.text


def test_days_query_parameter_scientific_notation_is_not_a_422(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}?days=1e400")

    assert response.status_code == 200
    assert f'class="active" aria-current="true">{DEFAULT_HISTORY_DAYS} Tage</a>' in response.text


def test_xss_escaping_of_id_zone_mode_and_key(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    dangerous_id = "<script>alert('id')</script>"
    set_apartment_token(storage, dangerous_id, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        dangerous_id,
        _make_heartbeat(
            dangerous_id,
            sent_at=RECENT_TIME,
            mode="<script>alert('mode')</script>",
            open_faults=[
                {
                    "kind": "sensor_fault",
                    "since": RECENT_TIME.isoformat(),
                    "zone": "<script>alert('zone')</script>",
                }
            ],
        ),
        RECENT_TIME,
    )
    token = f"agent_x_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, dangerous_id, token)

    from protocol import Event

    storage.save_event(
        dangerous_id,
        Event(
            schluessel="<script>alert('key')</script>",
            schwere="warnung",
            titel="t",
            text="x",
        ),
        RECENT_TIME + timedelta(minutes=1),
    )

    _login(client, password, totp_secret)
    from urllib.parse import quote

    response = client.get(f"/ui/apartments/{quote(dangerous_id, safe='')}")

    assert response.status_code == 200
    assert "<script>alert" not in response.text
    assert "&lt;script&gt;" in response.text


def test_encoded_id_link_from_the_house_view_resolves_to_this_page(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    dangerous_id = "house/7 a<03>"
    set_apartment_token(storage, dangerous_id, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    house_response = client.get("/ui/")
    assert house_response.status_code == 200

    match = re.search(r'href="(/ui/apartments/[^"]*)"', house_response.text)
    assert match is not None, "no apartment link found on the house view"
    href = match.group(1)
    assert "house%2F7" in href or "%2F" in href  # the "/" is actually encoded

    follow_response = client.get(href)
    assert follow_response.status_code == 200
    assert "nicht bekannt" not in follow_response.text


def test_no_section_6_data_anywhere_on_the_page(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT,
        _make_heartbeat(
            APARTMENT,
            sent_at=RECENT_TIME,
            open_faults=[
                {"kind": "tenant_report", "since": RECENT_TIME.isoformat(), "zone": "wohnzimmer"}
            ],
        ),
        RECENT_TIME,
    )

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}")

    assert response.status_code == 200
    forbidden_markers = ["°C", "Sollwert", "Zeitplan", "Mieter:", "Kontakt:"]
    for marker in forbidden_markers:
        assert marker not in response.text


def test_apartment_view_carries_the_security_headers(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get(f"/ui/apartments/{APARTMENT}")

    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == "default-src 'self'; script-src 'self'"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


def test_no_inline_style_or_script_in_the_apartment_template() -> None:
    """No inline `<style>`/`style=` at all (CSP has no `'unsafe-inline'`).
    `<script>` tags are now permitted here (P5.5b's restore form loads the
    vendored age JS) but only ever as **external, same-origin** references
    -- `src="/ui/static/..."`, never inline JS -- checked directly, not
    only assumed."""

    from pathlib import Path

    path = (
        Path(__file__).resolve().parent.parent / "fleet" / "templates" / "ui" / "apartment.html"
    )
    text = path.read_text(encoding="utf-8")
    assert "<style" not in text
    assert " style=" not in text
    for line in text.splitlines():
        if "<script" in line:
            assert 'src="/ui/static/' in line, line


def test_build_desired_state_outcome_display_service_none_maps_to_none_label() -> None:
    """`fleet/ui_apartment.py`'s own service-label ternary: a reported
    outcome with no `service` (the pre-check rejected before a service was
    ever selected, `agent.loop.ReconcileOutcome.service`'s own default)
    must render with no label at all, not a crash or a placeholder
    string."""

    record = DesiredStateOutcomeRecord(
        id=1,
        apartment_id=APARTMENT,
        revision=1,
        successful=False,
        reason="pilot_mode is not set for this apartment.",
        service=None,
        reported_at=BASE_TIME,
    )

    display = build_desired_state_outcome_display(record)

    assert display.service_label is None


def test_build_desired_state_outcome_display_known_service_maps_to_its_label() -> None:
    record = DesiredStateOutcomeRecord(
        id=1,
        apartment_id=APARTMENT,
        revision=2,
        successful=True,
        reason="swap confirmed healthy.",
        service="zigbee2mqtt",
        reported_at=BASE_TIME,
    )

    display = build_desired_state_outcome_display(record)

    assert display.service_label == "Zigbee2MQTT"


# -- UI-redesign stage 2: apartment tabs ("?ansicht=") -------------------------


def test_default_tab_is_ueberblick(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    _login(client, password, totp_secret)

    response = client.get(f"/ui/apartments/{APARTMENT}")

    assert response.status_code == 200
    assert 'href="?ansicht=ueberblick" class="active" aria-current="page"' in response.text
    assert "history-heading" in response.text
    assert "commands-heading" not in response.text
    assert "version-heading" not in response.text


def test_wartung_tab_shows_commands_and_hides_overview_sections(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    _login(client, password, totp_secret)

    response = client.get(f"/ui/apartments/{APARTMENT}?ansicht=wartung")

    assert response.status_code == 200
    assert 'href="?ansicht=wartung" class="active" aria-current="page"' in response.text
    assert "commands-heading" in response.text
    assert "tenant-change-heading" in response.text
    assert "history-heading" not in response.text
    assert "version-heading" not in response.text


def test_technik_tab_shows_version_and_hides_commands(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    _login(client, password, totp_secret)

    response = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")

    assert response.status_code == 200
    assert 'href="?ansicht=technik" class="active" aria-current="page"' in response.text
    assert "version-heading" in response.text
    assert "desired-state-heading" in response.text
    assert "commands-heading" not in response.text
    assert "history-heading" not in response.text


def test_unknown_ansicht_value_falls_back_to_ueberblick(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    _login(client, password, totp_secret)

    response = client.get(f"/ui/apartments/{APARTMENT}?ansicht=does-not-exist")

    assert response.status_code == 200
    assert 'href="?ansicht=ueberblick" class="active" aria-current="page"' in response.text


def test_tenant_change_is_a_marked_destructive_link_to_its_confirmation_page(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    _login(client, password, totp_secret)

    response = client.get(f"/ui/apartments/{APARTMENT}?ansicht=wartung")

    assert response.status_code == 200
    assert 'id="tenant-change-heading">Wohnung übergeben</h2>' in response.text
    # Destructive styling, and only ever a link to the confirmation page --
    # never a form that would act on one click.
    assert (
        f'<a class="button danger" href="/ui/apartments/{APARTMENT}/tenant-change/confirm">'
        in response.text
    )
    section = response.text[response.text.index('id="tenant-change-heading"') :]
    assert "<form" not in section.split("</section>")[0]


def test_severity_labels_cover_the_known_severities_and_keep_unknown_ones() -> None:
    from fleet.ui_apartment import SEVERITY_LABELS

    assert SEVERITY_LABELS["stoerung"] == "Störung"
    assert SEVERITY_LABELS.get("neu", "neu") == "neu"


def test_single_heartbeat_is_not_pluralised(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME
    )
    _login(client, password, totp_secret)

    body = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text

    assert "1 Statusmeldung<" in body
    assert "1 Statusmeldungen" not in body


# -- fleet path: main/fallback address (card B307C101) -----------------------


def _with_fleet_path(
    active: str, primary: str, fallback: str | None, *, apartment: str = APARTMENT
) -> Heartbeat:
    from protocol.heartbeat import FleetPathReport

    return _make_heartbeat(apartment, BASE_TIME).model_copy(
        update={
            "fleet_path": FleetPathReport.model_validate(
                {"active": active, "primary": primary, "fallback": fallback}
            )
        }
    )


def _detail_for(storage: Storage, heartbeat: Heartbeat | None):  # type: ignore[no-untyped-def]
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    if heartbeat is not None:
        storage.save_heartbeat(APARTMENT, heartbeat, BASE_TIME)
    detail = build_apartment_detail(storage, APARTMENT, BASE_TIME + timedelta(minutes=1), None)
    assert detail is not None
    return detail


def test_an_agent_without_fleet_path_shows_no_connection_path(storage: Storage) -> None:
    detail = _detail_for(storage, _make_heartbeat(APARTMENT, BASE_TIME))
    assert detail.fleet_path is None


@pytest.mark.parametrize(
    ("active", "primary", "fallback", "label", "state_text", "badge"),
    [
        ("primary", "ok", "ok", "Hauptweg", "Ersatzweg bereit", ""),
        ("primary", "ok", "unknown", "Hauptweg", "Ersatzweg ungeprüft", "warn"),
        ("primary", "ok", "failing", "Hauptweg", "Ersatzweg gestört", "warn"),
        ("primary", "ok", None, "Hauptweg", "kein Ersatzweg eingerichtet", "gray"),
        ("fallback", "failing", "ok", "Ersatzweg aktiv", "Hauptweg gestört", "warn"),
        ("fallback", "ok", "ok", "Ersatzweg aktiv", "Hauptweg wieder erreichbar", "warn"),
        ("fallback", "unknown", "ok", "Ersatzweg aktiv", "Hauptweg ungeprüft", "warn"),
    ],
)
def test_connection_path_labels(
    storage: Storage,
    active: str,
    primary: str,
    fallback: str | None,
    label: str,
    state_text: str,
    badge: str,
) -> None:
    detail = _detail_for(storage, _with_fleet_path(active, primary, fallback))
    assert detail.fleet_path is not None
    assert detail.fleet_path.label == label
    assert detail.fleet_path.state_text == state_text
    assert detail.fleet_path.badge == badge


def test_technik_tab_shows_the_active_fallback_path(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    heartbeat = _with_fleet_path("fallback", "failing", "ok")
    storage.save_heartbeat(
        APARTMENT, heartbeat.model_copy(update={"sent_at": RECENT_TIME}), RECENT_TIME
    )
    _login(client, password, totp_secret)

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")
    ueberblick = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick")

    assert technik.status_code == 200
    assert "Verbindungsweg" in technik.text
    assert "Ersatzweg aktiv" in technik.text
    assert "Hauptweg gestört" in technik.text
    assert "Verbindungsweg" not in ueberblick.text


def test_technik_tab_without_a_report_has_no_connection_path_row(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(
        APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME
    )
    _login(client, password, totp_secret)
    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")
    assert technik.status_code == 200
    assert "Verbindungsweg" not in technik.text


def test_the_connection_path_report_survives_the_heartbeat_endpoint(
    storage: Storage,
) -> None:
    """End to end through the real `POST /v1/heartbeat`: the new field is
    accepted, stored as part of the heartbeat JSON and read back."""

    from fleet.app import app

    token = secrets.token_urlsafe(32)
    set_apartment_token(storage, APARTMENT, token)
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        api = TestClient(app, base_url="https://testserver")
        heartbeat = _with_fleet_path("fallback", "failing", "ok")
        response = api.post(
            "/v1/heartbeat",
            content=heartbeat.model_dump_json(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
    finally:
        app.dependency_overrides.pop(get_storage, None)
    assert response.status_code == 204
    latest = storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    assert latest.heartbeat.fleet_path is not None
    assert latest.heartbeat.fleet_path.active.value == "fallback"


# -- Karte F67807D5: Alarm-/Störungslisten mit Hinweis "letzte 50 von N" und Seitenwechsel --


def _seed_alarms(storage: Storage, count: int) -> None:
    """`count` already-cleared alarms, one per minute, plus nothing open
    (`raise_alarm` allows only one *open* alarm per kind)."""

    for index in range(count):
        raised = RECENT_TIME - timedelta(hours=1) + timedelta(minutes=index)
        alarm = storage.raise_alarm(APARTMENT, "not_reporting", "high", raised)
        assert alarm is not None
        storage.clear_alarm(alarm.id, raised + timedelta(seconds=30))


def _seed_events(storage: Storage, count: int) -> None:
    from protocol import Event

    for index in range(count):
        storage.save_event(
            APARTMENT,
            Event(schluessel=f"fenster:{100 + index}", schwere="warnung", titel="t", text="x"),
            RECENT_TIME - timedelta(minutes=index),
        )


def _section(html: str, heading_id: str) -> str:
    start = html.index(f'id="{heading_id}"')
    return html[start : html.index("</section>", start)]


def test_list_alarms_and_events_for_apartment_page_with_limit_offset_and_count(
    storage: Storage,
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    set_apartment_token(storage, "other", secrets.token_urlsafe(32))
    _seed_alarms(storage, 5)
    _seed_events(storage, 5)
    storage.raise_alarm("other", "not_reporting", "high", BASE_TIME)
    since = RECENT_TIME - timedelta(days=1)

    assert storage.count_alarms_for_apartment(APARTMENT) == 5
    assert storage.count_events_for_apartment(APARTMENT, since) == 5
    everything = storage.list_alarms_for_apartment(APARTMENT)
    second_page = storage.list_alarms_for_apartment(APARTMENT, limit=2, offset=2)
    assert [row.id for row in second_page] == [row.id for row in everything][2:4]
    events = storage.list_events_for_apartment(APARTMENT, since)
    event_page = storage.list_events_for_apartment(APARTMENT, since, limit=2, offset=4)
    assert [row.schluessel for row in event_page] == [row.schluessel for row in events][4:]
    # Count is windowed like the list: nothing newer than the newest event.
    assert storage.count_events_for_apartment(APARTMENT, RECENT_TIME + timedelta(hours=1)) == 0


def test_long_alarm_and_fault_lists_show_a_hint_and_page_to_older_entries(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME)
    _seed_alarms(storage, 75)
    _seed_events(storage, 60)
    _login(client, password, totp_secret)

    first = client.get(f"/ui/apartments/{APARTMENT}").text
    alarms = _section(first, "alarms-heading")
    assert "Zeige die letzten 50 von 75" in alarms
    assert alarms.count('class="list-row"') == 50
    assert "Ältere anzeigen" in alarms
    assert "Neuere anzeigen" not in alarms
    faults = first[first.index("Vergangen") : first.index('id="devices-heading"')]
    assert "Zeige die letzten 50 von 60" in faults
    assert "Zone 149 ·" in faults and "Zone 150 ·" not in faults
    assert "Ältere anzeigen" in faults

    # The "Ältere anzeigen" link of the alarm list keeps tab and days, and
    # leaves the fault list on its own (first) page.
    href = re.search(r'href="([^"]*alarme_seite=2[^"]*)"', alarms)
    assert href is not None
    assert "ansicht=ueberblick" in href.group(1) and "days=3" in href.group(1)
    second = client.get(f"/ui/apartments/{APARTMENT}{href.group(1).replace('&amp;', '&')}").text
    alarms2 = _section(second, "alarms-heading")
    assert "Zeige 51–75 von 75" in alarms2
    assert alarms2.count('class="list-row"') == 25
    assert "Neuere anzeigen" in alarms2
    assert "Ältere anzeigen" not in alarms2
    assert "Zeige die letzten 50 von 60" in second  # fault list unchanged

    href_faults = re.search(r'href="([^"]*stoerungen_seite=2[^"]*)"', faults)
    assert href_faults is not None
    third = client.get(
        f"/ui/apartments/{APARTMENT}{href_faults.group(1).replace('&amp;', '&')}"
    ).text
    faults3 = third[third.index("Vergangen") : third.index('id="devices-heading"')]
    assert "Zeige 51–60 von 60" in faults3
    assert "Zone 150 ·" in faults3 and "Zone 149 ·" not in faults3
    assert "Neuere anzeigen" in faults3 and "Ältere anzeigen" not in faults3


def test_short_and_empty_lists_have_no_paging_hint_and_keep_the_empty_state(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME)
    _login(client, password, totp_secret)

    empty = client.get(f"/ui/apartments/{APARTMENT}").text
    assert "Keine Alarme" in empty
    assert "Keine vergangenen Meldungen im gewählten Zeitraum." in empty
    assert "Zeige die letzten" not in empty and "Ältere anzeigen" not in empty

    _seed_alarms(storage, 50)  # exactly one full page: nothing is hidden
    full = client.get(f"/ui/apartments/{APARTMENT}").text
    assert "Zeige die letzten" not in full and "Ältere anzeigen" not in full
    assert _section(full, "alarms-heading").count('class="list-row"') == 50


def test_garbage_page_parameters_degrade_to_the_first_or_last_page(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=RECENT_TIME), RECENT_TIME)
    _seed_alarms(storage, 60)
    _login(client, password, totp_secret)

    newest = "Zeige die letzten 50 von 60"
    for raw, expected in (("abc", newest), ("-3", newest), ("999", "Zeige 51–60 von 60")):
        response = client.get(f"/ui/apartments/{APARTMENT}?alarme_seite={raw}")
        assert response.status_code == 200
        assert expected in response.text


def test_clamp_list_page_degrades_garbage_and_clips_to_the_last_page() -> None:
    from fleet.ui_apartment import clamp_list_page

    assert clamp_list_page(None, 120) == 1
    assert clamp_list_page("abc", 120) == 1
    assert clamp_list_page(0, 120) == 1
    assert clamp_list_page("2", 120) == 2
    assert clamp_list_page(99, 120) == 3  # 120 rows = 3 pages of 50
    assert clamp_list_page(5, 0) == 1


def test_build_list_paging_hint_and_links() -> None:
    from fleet.ui_apartment import build_list_paging

    assert build_list_paging(50, 1).hint is None
    first = build_list_paging(120, 1)
    assert (first.hint, first.older_page, first.newer_page) == (
        "Zeige die letzten 50 von 120",
        2,
        None,
    )
    last = build_list_paging(120, 3)
    assert (last.hint, last.older_page, last.newer_page) == ("Zeige 101–120 von 120", None, 2)


def test_is_apartment_silent_ignores_cleared_and_other_apartments(storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    set_apartment_token(storage, "other", secrets.token_urlsafe(32))
    assert storage.is_apartment_silent(APARTMENT) is False
    storage.raise_alarm("other", "not_reporting", "high", BASE_TIME)
    assert storage.is_apartment_silent(APARTMENT) is False
    alarm = storage.raise_alarm(APARTMENT, "not_reporting", "high", BASE_TIME)
    assert alarm is not None
    assert storage.is_apartment_silent(APARTMENT) is True
    storage.clear_alarm(alarm.id, BASE_TIME + timedelta(minutes=1))
    assert storage.is_apartment_silent(APARTMENT) is False


# -- eMMC wear panel (card 027AE586) -------------------------------------------


@pytest.mark.parametrize(
    ("storage_field", "expected"),
    [
        (
            {"medium": "emmc", "life_time_a": 8, "life_time_b": 2, "pre_eol": 1,
             "written_bytes_since_boot": 5, "fs_errors": 0, "data_free_percent": 63,
             "staging_used_bytes": 0},
            ["Datenträger", "Speichermedium", "Austausch vormerken", "70–80 %", "10–20 %",
             "der höhere Wert zählt", "Reserveblöcke", "80 % verbraucht",
             "noch zu wenig Verlauf", "Geschriebene Daten je Tag",
             "sobald ein ganzer Tag gemeldet ist", "Datenbereich", "63 % frei",
             "Zwischenspeicher", "noch nicht eingespielte Updates", "leer"],
        ),
        (
            {"medium": "sd", "written_bytes_since_boot": 5},
            ["Datenträger", "Kein eingebauter Speicherchip", "SD-Karte", "Schreibvolumen",
             "Datenbereich", "Schreibvolumen und Füllstand"],
        ),
        (
            None,
            [
                "Datenträger",
                "Nicht gemeldet",
                "meldet noch keine Speicherwerte",
                "Programm aktualisieren",
            ],
        ),
    ],
)
def test_technik_tab_shows_the_storage_wear_panel(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
    storage_field: dict[str, object] | None,
    expected: list[str],
) -> None:
    from protocol.heartbeat import StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    report = StorageReport.model_validate(storage_field) if storage_field else None
    # Without a storage report this is an agent from before protocol 14.
    version = PROTOCOL_VERSION if report else 13
    # Not RECENT_TIME: that is fixed at import, and a suite crossing Berlin
    # midnight would turn it into a finished day with a history.
    now = datetime.now(UTC)
    heartbeat = _make_heartbeat(APARTMENT, now, protocol_version=version).model_copy(
        update={"storage": report}
    )
    storage.save_heartbeat(APARTMENT, heartbeat, now)
    _login(client, password, totp_secret)

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")

    assert technik.status_code == 200
    for text in expected:
        assert text in technik.text
    if storage_field is None or storage_field["medium"] != "emmc":
        assert "Reserveblöcke" not in technik.text
    # RAM and disk no longer share the word "Speicher" (acceptance check B1).
    assert "Arbeitsspeicher frei" in technik.text
    assert "Freier Speicher" not in technik.text
    if storage_field is not None:  # B6: the panel says from when its values are
        import re

        assert re.search(r"Stand \d\d\.\d\d\.\d{4}, \d\d:\d\d Uhr", technik.text)
    assert 'style="' not in technik.text  # CSP: no inline styles


@pytest.mark.parametrize(("data_free", "shows_disk_row"), [(58, False), (None, True)])
def test_disk_free_row_only_without_the_data_area(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
    data_free: int | None,
    shows_disk_row: bool,
) -> None:
    """Acceptance check B1: "Plattenplatz frei 68 %" next to "Datenbereich 58 %
    frei" read as a contradiction. Once the agent reports the data area, the
    generic value is left out; an older agent still shows it."""

    from protocol.heartbeat import StorageMedium, StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    report = StorageReport(medium=StorageMedium.EMMC, life_time_a=1, data_free_percent=data_free)
    # Without a storage report this is an agent from before protocol 14.
    version = PROTOCOL_VERSION if report else 13
    heartbeat = _make_heartbeat(APARTMENT, RECENT_TIME, protocol_version=version).model_copy(
        update={"storage": report}
    )
    storage.save_heartbeat(APARTMENT, heartbeat, RECENT_TIME)
    _login(client, password, totp_secret)

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")

    assert ("Plattenplatz frei" in technik.text) is shows_disk_row
    assert "Freier Plattenplatz" not in technik.text


def test_daily_write_values_are_readable_without_hovering(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
) -> None:
    """Acceptance check B5: a tooltip does not exist on a phone, so the daily
    values are a visible list (folded) next to the bars."""

    from protocol.heartbeat import StorageMedium, StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    for days_ago, counter in ((2, 1_000_000_000), (1, 2_500_000_000), (0, 3_000_000_000)):
        report = StorageReport(medium=StorageMedium.SD, written_bytes_since_boot=counter)
        sent = RECENT_TIME - timedelta(days=days_ago)
        heartbeat = _make_heartbeat(APARTMENT, sent).model_copy(update={"storage": report})
        storage.save_heartbeat(APARTMENT, heartbeat, sent)
    _login(client, password, totp_secret)

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik")

    assert "Tageswerte anzeigen" in technik.text
    assert "1,5\u00a0GB</span>" in technik.text
    # Round 3, B3: the folded list must look clickable -- a chevron in the summary.
    summary = technik.text.split('<details class="wear-days">')[1].split("</summary>")[0]
    assert "<svg" in summary
    assert (
        'class="visually-hidden">'
        not in technik.text.split('id="speicher"')[1].split("</section>")[0]
    )


def test_apartments_list_shows_the_storage_light_in_its_own_cell(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
) -> None:
    import re

    from protocol.heartbeat import StorageMedium, StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    report = StorageReport(medium=StorageMedium.EMMC, life_time_a=10, life_time_b=1, pre_eol=1)
    # Without a storage report this is an agent from before protocol 14.
    version = PROTOCOL_VERSION if report else 13
    heartbeat = _make_heartbeat(APARTMENT, RECENT_TIME, protocol_version=version).model_copy(
        update={"storage": report}
    )
    storage.save_heartbeat(APARTMENT, heartbeat, RECENT_TIME)
    _login(client, password, totp_secret)

    page = client.get("/ui/apartments")

    assert page.status_code == 200
    assert '<th scope="col">Datenträger</th>' in page.text
    cell = re.search(r'<td class="storage-cell">(.*?)</td>', page.text, re.S)
    assert cell is not None
    assert "Austausch planen" in cell.group(1)
    assert 'class="badge error"' in cell.group(1)
    # Its own class, not `status-cell`: on a phone both would share one grid
    # area and the storage badge would cover the apartment's status.
    assert page.text.count('class="status-cell"') == 1


def test_panel_marks_the_rows_of_its_findings_and_an_old_state(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
) -> None:
    """Cross review 3.12.: the row badges and the "veraltet" note are
    template paths, so they are checked in the rendered page."""

    import re

    from protocol.heartbeat import StorageMedium, StorageReport

    set_apartment_token(storage, APARTMENT, secrets.token_urlsafe(32))
    report = StorageReport(
        medium=StorageMedium.EMMC, life_time_a=1, data_free_percent=3, fs_errors=2
    )
    # Without a storage report this is an agent from before protocol 14.
    version = PROTOCOL_VERSION if report else 13
    heartbeat = _make_heartbeat(APARTMENT, RECENT_TIME, protocol_version=version).model_copy(
        update={"storage": report}
    )
    storage.save_heartbeat(APARTMENT, heartbeat, RECENT_TIME)
    _login(client, password, totp_secret)

    def panel() -> str:
        page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik").text
        return page.split('id="speicher"')[1].split("</section>")[0]

    fresh = panel()
    data_row = r'Datenbereich<small>.*?</small></span><span><span class="badge error">! 3 % frei'
    assert re.search(data_row, fresh)
    assert re.search(r'Dateisystemfehler</span><span><span class="badge warn">◔ 2 seit', fresh)
    assert "veraltet" not in fresh

    storage.raise_alarm(APARTMENT, "not_reporting", "high", RECENT_TIME)
    old = panel()
    assert '<span class="badge warn">veraltet</span>' in old
    assert "meldet sich nicht mehr" in old
