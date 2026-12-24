"""Tests for `fleet/ui_format.py` -- the one shared place every absolute
timestamp/date/agent-echoed reason the fleet UI shows a landlord goes
through (text-hygiene pass, UI-redesign stage 2 polish). Pure functions,
no storage/HTTP needed."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

from fleet.storage import aware_utc
from fleet.ui_format import (
    BERLIN,
    duration_text,
    format_activity_time,
    format_local_date,
    format_local_datetime,
    format_stand,
    format_technical_reason,
    format_temperature,
    naive_utc,
    relative_duration,
)

_FLEET = Path(__file__).resolve().parents[1] / "fleet"
# The modules allowed to own a naive-UTC conversion or the Berlin zone
# (docs/entflechten-2026-12-04.md, L2): storage keeps the stored-time
# convention, ui_format the display side. Everything else imports.
_TIME_OWNERS = {"storage.py", "ui_format.py"}
_COPY_PATTERNS = (
    re.compile(r"astimezone\(UTC\)\s*\.replace\(tzinfo=None\)"),
    re.compile(r"ZoneInfo\(\s*[\"']Europe/Berlin[\"']\s*\)"),
    re.compile(r"[\"']< 1 Min\.[\"']"),
)
_AWARE_COPY_PATTERNS = (
    re.compile(r"tzinfo(?:\s+is\s+not\s+None)?\s+else\s+\w+\.replace\(\s*tzinfo=UTC"),
    re.compile(r"tzinfo\s+is\s+None:\s*return\s+\w+\.replace\(\s*tzinfo=UTC"),
    re.compile(r"return\s+value\.replace\(tzinfo=UTC\)"),
)


def test_format_local_datetime_naive_utc_winter() -> None:
    # Winter: Europe/Berlin is UTC+1 (CET), no DST.
    moment = datetime(2026, 1, 4, 18, 46)
    assert format_local_datetime(moment) == "04.01.2026, 19:46 Uhr"


def test_format_local_datetime_naive_utc_summer_dst() -> None:
    # Summer: Europe/Berlin is UTC+2 (CEST) -- DST must be applied, not a
    # fixed one-hour offset.
    moment = datetime(2026, 7, 4, 17, 46)
    assert format_local_datetime(moment) == "04.07.2026, 19:46 Uhr"


def test_format_local_datetime_already_aware_is_trusted() -> None:
    moment = datetime(2026, 1, 4, 18, 46, tzinfo=UTC)
    assert format_local_datetime(moment) == "04.01.2026, 19:46 Uhr"


def test_format_local_datetime_crosses_midnight_into_next_day() -> None:
    # 23:30 UTC in summer is 01:30 the *next* calendar day in Berlin --
    # exercises the date component actually shifting, not only the time.
    moment = datetime(2026, 7, 4, 23, 30)
    assert format_local_datetime(moment) == "05.07.2026, 01:30 Uhr"


def test_format_local_date_has_no_time_component() -> None:
    assert format_local_date(date(2024, 5, 1)) == "01.05.2024"


def test_format_technical_reason_known_literal_is_translated() -> None:
    result = format_technical_reason("agent rejected")

    assert result == "Vom Programm auf der Basisstation abgelehnt."


def test_format_technical_reason_known_apartment_reason_is_translated() -> None:
    assert (
        format_technical_reason("Wohnung 'musterstr1-we3': agent rejected")
        == "Wohnung musterstr1-we3: Vom Programm auf der Basisstation abgelehnt."
    )


def test_format_technical_reason_unknown_apartment_reason_stays_marked() -> None:
    raw = "Wohnung 'musterstr1-we3': unexpected agent error"
    assert format_technical_reason(raw) == f"Meldung im Wortlaut: {raw}"


def test_format_technical_reason_known_success_literal_is_translated() -> None:
    assert (
        format_technical_reason("already at the desired revision.")
        == "Bereits auf der gewünschten Revision."
    )


def test_format_technical_reason_unknown_value_is_marked_technical_not_silently_shown() -> None:
    raw = "service: pulling repo@sha256:deadbeef failed (timeout)"
    result = format_technical_reason(raw)
    # Never silently prints the raw (possibly English) agent text as if it
    # were a polished German sentence -- the raw value must still be
    # present (nothing lost) but explicitly marked as a technical pass-
    # through.
    assert raw in result
    assert "Meldung im Wortlaut" in result
    assert result != raw


def test_format_technical_reason_unknown_value_already_german_still_marked() -> None:
    # Even an already-German raw reason that happens not to be in the
    # fixed translation table is marked, not guessed at -- this function
    # does not attempt to detect language, only known literal matches.
    raw = "Ein unbekannter deutscher Satz."
    assert format_technical_reason(raw) == f"Meldung im Wortlaut: {raw}"


def test_no_fleet_module_keeps_its_own_time_helper_copy() -> None:
    """L2 (B3, B4, B5): naive UTC, the Berlin zone and the duration wording
    live in `fleet.storage`/`fleet.ui_format` only. A new copy elsewhere
    would let the wording or the conversion drift apart again."""

    offenders = [
        f"{path.name}: {pattern.pattern}"
        for path in sorted(_FLEET.glob("*.py"))
        if path.name not in _TIME_OWNERS
        for pattern in _COPY_PATTERNS
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_fleet_has_exactly_one_aware_utc_helper() -> None:
    """Card 22B484A6: "naive means UTC" is spelled out once, as
    `fleet.storage.aware_utc`."""

    hits = [
        path.name
        for path in sorted(_FLEET.rglob("*.py"))
        for pattern in _AWARE_COPY_PATTERNS
        for _ in pattern.finditer(path.read_text(encoding="utf-8"))
    ]
    assert hits == ["storage.py"]


def test_storage_does_not_depend_on_ui_modules() -> None:
    """The direction of L2: `ui_format` imports from `storage`, never the
    other way round (also for the storage helper modules)."""

    ui_import = re.compile(r"^\s*(from|import)\s+fleet\.ui_", re.MULTILINE)
    offenders = [
        path.name
        for path in sorted(_FLEET.glob("storage*.py"))
        if ui_import.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_naive_utc_converts_aware_values_and_keeps_naive_ones() -> None:
    plus_two = timezone(timedelta(hours=2))
    assert naive_utc(datetime(2026, 10, 5, 14, 30, tzinfo=plus_two)) == datetime(
        2026, 10, 5, 12, 30
    )
    naive = datetime(2026, 10, 5, 12, 30)
    assert naive_utc(naive) is naive


def test_berlin_is_the_european_berlin_zone() -> None:
    assert datetime(2026, 1, 5, 12, tzinfo=UTC).astimezone(BERLIN).hour == 13
    assert datetime(2026, 7, 5, 12, tzinfo=UTC).astimezone(BERLIN).hour == 14


def test_duration_text_wording_and_clamp() -> None:
    assert duration_text(-30) == "< 1 Min."
    assert duration_text(59) == "< 1 Min."
    assert duration_text(60) == "1 Min."
    assert duration_text(3599) == "59 Min."
    assert duration_text(3600) == "1 Std."
    assert duration_text(86399) == "23 Std."
    assert duration_text(86400) == "1 Tag"
    assert duration_text(5 * 86400) == "5 Tagen"


def test_relative_duration_mixes_aware_and_naive_and_clamps_backwards_clock() -> None:
    now = datetime(2026, 10, 5, 12, 30, tzinfo=UTC)
    assert relative_duration(now, datetime(2026, 10, 5, 10, 0)) == "2 Std."
    assert relative_duration(datetime(2026, 10, 5, 12, 30), now - timedelta(days=2)) == "2 Tagen"
    assert relative_duration(now, now + timedelta(minutes=5)) == "< 1 Min."


def test_format_activity_time_today_yesterday_and_older_in_berlin_time() -> None:
    now = datetime(2026, 10, 5, 12, 30, tzinfo=UTC)  # 14:30 in Berlin (CEST)
    assert format_activity_time(datetime(2026, 10, 5, 12, 28, tzinfo=UTC), now) == "14:28 Uhr"
    assert (
        format_activity_time(datetime(2026, 10, 4, 12, 28, tzinfo=UTC), now) == "gestern, 14:28 Uhr"
    )
    assert format_activity_time(datetime(2026, 10, 1, 12, 28, tzinfo=UTC), now) == (
        "01.10., 14:28 Uhr"
    )
    # A naive (stored) value is read as UTC, also for `now`.
    assert format_activity_time(datetime(2026, 10, 5, 12, 28), now) == "14:28 Uhr"
    # Naive `now` 22:30 UTC is 00:30 on the 5th in Berlin, 21:00 UTC was yesterday.
    assert format_activity_time(datetime(2026, 10, 4, 21, 0), datetime(2026, 10, 4, 22, 30)) == (
        "gestern, 23:00 Uhr"
    )


def test_format_stand_is_local_time_of_now() -> None:
    assert format_stand(datetime(2026, 10, 5, 12, 32, tzinfo=UTC)) == "heute, 14:32"
    assert format_stand(datetime(2026, 1, 5, 12, 32, tzinfo=UTC)) == "heute, 13:32"
    assert format_stand(datetime(2026, 1, 5, 12, 32)) == "heute, 13:32"


def test_aware_utc_marks_naive_values_and_keeps_aware_ones() -> None:
    plus_two = timezone(timedelta(hours=2))
    aware = datetime(2026, 10, 5, 14, 30, tzinfo=plus_two)
    assert aware_utc(aware) is aware
    assert aware_utc(datetime(2026, 10, 5, 14, 30)) == datetime(2026, 10, 5, 14, 30, tzinfo=UTC)


def test_temperature_has_a_minus_sign_and_a_decimal_comma() -> None:
    assert format_temperature(-40.0) == "−40,0"
    assert format_temperature(5) == "5,0"
