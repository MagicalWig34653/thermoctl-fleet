"""Fleet derivations for the eMMC wear telemetry (card 027AE586): traffic
light, daily write delta and the projection to level 80 %. Pure functions,
written before the implementation."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from fleet.storage import wear_day
from fleet.storage_wear import (
    DATA_FREE_RED_BELOW,
    DATA_FREE_YELLOW_BELOW,
    MIN_PROJECTION_DAYS,
    STAGING_PLANNED_BYTES,
    STAGING_WARN_ABOVE_BYTES,
    StorageIssue,
    WearDay,
    WearLight,
    average_daily_written,
    project_level_80,
    storage_findings,
    wear_light,
    written_delta,
)
from protocol.heartbeat import StorageMedium, StorageReport

START = date(2026, 1, 1)


def _emmc(a: int | None = 1, b: int | None = 1, pre_eol: int | None = 1) -> StorageReport:
    return StorageReport(medium=StorageMedium.EMMC, life_time_a=a, life_time_b=b, pre_eol=pre_eol)


# -- traffic light ---------------------------------------------------------------


def test_no_report_from_an_older_agent() -> None:
    assert wear_light(None) is WearLight.NO_REPORT


@pytest.mark.parametrize("medium", [StorageMedium.SD, StorageMedium.OTHER])
def test_non_emmc_storage_has_no_light(medium: StorageMedium) -> None:
    assert wear_light(StorageReport(medium=medium)) is WearLight.NOT_EMMC


def test_emmc_that_reports_no_values() -> None:
    assert wear_light(_emmc(None, None, None)) is WearLight.NO_VALUES


@pytest.mark.parametrize(
    ("a", "b", "pre_eol", "light"),
    [
        (1, 1, 1, WearLight.GREEN),
        (7, 7, 1, WearLight.GREEN),  # 60-70 % used: still green
        (8, 1, 1, WearLight.YELLOW),  # level 70 % reached (type A)
        (1, 8, None, WearLight.YELLOW),  # type B alone
        (1, 1, 2, WearLight.YELLOW),  # PRE_EOL warning
        (10, 1, 1, WearLight.RED),  # level 90 %
        (1, 11, 1, WearLight.RED),  # exceeded
        (1, 1, 3, WearLight.RED),  # PRE_EOL urgent
        (None, 9, None, WearLight.YELLOW),  # partial values still count
        (None, None, 1, WearLight.GREEN),  # only PRE_EOL, normal
    ],
)
def test_light_from_levels_and_pre_eol(
    a: int | None, b: int | None, pre_eol: int | None, light: WearLight
) -> None:
    assert wear_light(_emmc(a, b, pre_eol)) is light


# -- daily write delta -------------------------------------------------------------


@pytest.mark.parametrize(
    ("previous", "current", "delta"),
    [
        (None, 500, 0),  # first value after a gap in knowledge: only a baseline
        (100, None, 0),  # counter not readable
        (None, None, 0),
        (100, 350, 250),
        (100, 100, 0),
        (5_000, 40, 40),  # reboot: the counter restarted at 0
    ],
)
def test_written_delta(previous: int | None, current: int | None, delta: int) -> None:
    assert written_delta(previous, current) == delta


# -- projection --------------------------------------------------------------------


def _days(levels: list[tuple[int, int | None, int | None]]) -> list[WearDay]:
    """(day offset, life_time_a, life_time_b)."""

    return [
        WearDay(day=START + timedelta(days=offset), life_time_a=a, life_time_b=b, written_bytes=0)
        for offset, a, b in levels
    ]


def test_no_levels_no_projection() -> None:
    assert project_level_80([]) is None
    assert project_level_80(_days([(0, None, None), (30, None, None)])) is None


def test_too_short_history_is_marked_insufficient() -> None:
    projection = project_level_80(_days([(0, 1, 1), (MIN_PROJECTION_DAYS - 1, 1, 1)]))
    assert projection is not None
    assert projection.insufficient
    assert projection.earliest is None


def test_flat_level_gives_only_an_earliest_bound() -> None:
    # Level 1 (under 10 % used) for 100 days: at most 10 % per 100 days, so
    # the remaining 70 % (from under 10 % to 80 %) take at least 700 days.
    projection = project_level_80(_days([(0, 1, 1), (100, 1, 1)]))
    assert projection is not None
    assert not projection.insufficient
    assert not projection.reached
    assert projection.earliest == START + timedelta(days=100 + 700)
    assert projection.latest is None


def test_two_steps_give_an_earliest_and_a_latest_bound() -> None:
    # Level 2 on day 0 (10-20 %), level 4 on day 200 (30-40 %). Rate between
    # (30-20)/200 and (40-10)/200 percent per day.
    projection = project_level_80(_days([(0, 2, 1), (100, 3, 1), (200, 4, 1)]))
    assert projection is not None
    assert projection.latest is not None and projection.earliest is not None
    assert projection.earliest <= projection.latest
    # Earliest: the tightest upper rate bound is the pair day 0 (at least
    # 10 %) / day 200 (under 40 %): under 30/200 = 0.15 %/day. From under
    # 40 % on day 200, the remaining 40 % take more than 266.7 days -> not
    # before day 466 (rounded down, the bound stays a lower bound).
    assert projection.earliest == START + timedelta(days=466)
    # Latest: rate > (30-20)/(200-0) -> 0.05 %/day; 80 - 30 = 50 % at most
    # left -> at the latest day 200 + 1000.
    assert projection.latest == START + timedelta(days=1200)


def test_worse_type_decides() -> None:
    projection = project_level_80(_days([(0, 1, 4), (100, 1, 6)]))
    only_b = project_level_80(_days([(0, None, 4), (100, None, 6)]))
    assert projection == only_b


def test_level_80_already_reached() -> None:
    projection = project_level_80(_days([(0, 9, 1)]))
    assert projection is not None
    assert projection.reached


def test_a_drop_in_level_means_a_new_module_and_restarts_the_history() -> None:
    # Old module at level 6, replaced on day 50 by a new one at level 1.
    projection = project_level_80(_days([(0, 6, 6), (49, 6, 6), (50, 1, 1), (60, 1, 1)]))
    assert projection is not None
    assert projection.insufficient  # only 10 days of the new module


def test_far_projection_is_capped_instead_of_overflowing() -> None:
    projection = project_level_80(_days([(0, 1, 1), (3000, 1, 1)]))
    assert projection is not None
    assert projection.earliest is not None
    assert projection.earliest.year < 9999


# -- average daily write volume ---------------------------------------------------


def test_average_over_the_last_complete_days() -> None:
    today = START + timedelta(days=10)
    days = [
        WearDay(day=START + timedelta(days=offset), written_bytes=offset * 1000)
        for offset in range(11)
    ]
    # Days 3..9 (seven complete days before today), today (10) excluded.
    assert average_daily_written(days, today) == sum(range(3, 10)) * 1000 // 7


def test_average_without_complete_days_is_none() -> None:
    assert average_daily_written([WearDay(day=START, written_bytes=5)], START) is None


def test_contradicting_rates_drop_the_latest_bound_instead_of_showing_the_past() -> None:
    # Level 2 -> 4 within 20 days, then 380 days without a step: no constant
    # write load fits both, so the "latest" bound (from the fast phase) would
    # lie before the last reading. Only the earliest bound stays (cross review).
    start = date(2025, 1, 1)
    days = [
        WearDay(day=start, life_time_a=2, life_time_b=1),
        WearDay(day=start + timedelta(days=20), life_time_a=4, life_time_b=1),
        WearDay(day=start + timedelta(days=400), life_time_a=4, life_time_b=1),
    ]
    projection = project_level_80(days)
    assert projection is not None
    assert projection.earliest is not None
    assert projection.earliest > start + timedelta(days=400)
    assert projection.latest is None


# -- fill level and filesystem errors as early warning (acceptance check 3.12., B2) --------


def _filled(
    report: StorageReport,
    free: int | None = 60,
    staging: int | None = 0,
    errors: int | None = 0,
) -> StorageReport:
    return report.model_copy(
        update={"data_free_percent": free, "staging_used_bytes": staging, "fs_errors": errors}
    )


@pytest.mark.parametrize(
    ("free", "light"),
    [
        (DATA_FREE_YELLOW_BELOW, WearLight.GREEN),  # exactly at the threshold: still fine
        (DATA_FREE_YELLOW_BELOW - 1, WearLight.YELLOW),
        (DATA_FREE_RED_BELOW, WearLight.YELLOW),
        (DATA_FREE_RED_BELOW - 1, WearLight.RED),
        (0, WearLight.RED),
        (None, WearLight.GREEN),  # not reported is no warning
    ],
)
def test_data_area_fill_level_drives_the_light(free: int | None, light: WearLight) -> None:
    assert wear_light(_filled(_emmc(), free=free)) is light


@pytest.mark.parametrize("medium", [StorageMedium.SD, StorageMedium.OTHER])
def test_a_full_data_area_warns_without_emmc_too(medium: StorageMedium) -> None:
    # The gray "Kein eMMC-Speicher" must not hide a nearly full disk.
    assert wear_light(_filled(StorageReport(medium=medium), free=3)) is WearLight.RED
    assert wear_light(_filled(StorageReport(medium=medium), free=50)) is WearLight.NOT_EMMC


def test_a_full_data_area_warns_when_the_module_has_no_wear_values() -> None:
    assert wear_light(_filled(_emmc(None, None, None), free=10)) is WearLight.YELLOW


@pytest.mark.parametrize(
    ("errors", "light"), [(0, WearLight.GREEN), (1, WearLight.YELLOW), (None, WearLight.GREEN)]
)
def test_filesystem_errors_above_zero_are_yellow(errors: int | None, light: WearLight) -> None:
    assert wear_light(_filled(_emmc(), errors=errors)) is light


def test_staging_larger_than_planned_is_yellow() -> None:
    # A small margin above the plan, so the warning always shows a visibly
    # larger number than "vorgesehen 2 GB" (cross review 3.12.).
    assert STAGING_WARN_ABOVE_BYTES > STAGING_PLANNED_BYTES
    assert wear_light(_filled(_emmc(), staging=STAGING_WARN_ABOVE_BYTES)) is WearLight.GREEN
    assert wear_light(_filled(_emmc(), staging=STAGING_WARN_ABOVE_BYTES + 1)) is WearLight.YELLOW


def test_findings_list_every_reason_red_first() -> None:
    report = _filled(_emmc(8, 1, 1), free=2, staging=STAGING_PLANNED_BYTES * 2, errors=3)
    findings = storage_findings(report)
    assert [(f.issue, f.red) for f in findings] == [
        (StorageIssue.DATA_FULL, True),
        (StorageIssue.WEAR, False),
        (StorageIssue.FS_ERRORS, False),
        (StorageIssue.STAGING_LARGE, False),
    ]
    assert storage_findings(_filled(_emmc())) == []
    assert storage_findings(None) == []


@pytest.mark.parametrize(
    ("moment", "day"),
    [
        # Winter (CET, UTC+1): 23:59 and 00:00 local time.
        (datetime(2026, 12, 3, 22, 59), date(2026, 12, 3)),
        (datetime(2026, 12, 3, 23, 0), date(2026, 12, 4)),
        # Summer (CEST, UTC+2): 23:59 and 00:00 local time.
        (datetime(2026, 7, 1, 21, 59), date(2026, 7, 1)),
        (datetime(2026, 7, 1, 22, 0), date(2026, 7, 2)),
        # An aware moment counts the same as naive UTC.
        (datetime(2026, 12, 3, 23, 30, tzinfo=UTC), date(2026, 12, 4)),
    ],
)
def test_wear_day_is_the_calendar_day_in_berlin(moment: datetime, day: date) -> None:
    # Acceptance check round 5, B1: the history counted days in UTC while
    # "Stand" reads Berlin time, so between 0 and 1 (summer 2) o'clock
    # "heute, bisher" meant yesterday.
    assert wear_day(moment) == day
