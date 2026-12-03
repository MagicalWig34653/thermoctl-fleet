"""Derivations for the eMMC wear telemetry (card 027AE586; thermoctl
`docs/konzept-gateway-updates.md`, "Verschleißwerte als Telemetrie in
Fleet"): the traffic light per gateway, the daily write volume from the
agent's since-boot counter, and the projection until level 80 %.

Pure functions, no storage access -- `fleet.storage.Storage` keeps one
`storage_wear_days` row per gateway and day, `fleet.ui_apartment` and
`fleet.ui_tasks` render from these results.

**Thresholds are proposals** (concept: "Die Schwellen sind Vorschläge und
gehören nach der Pilotmessung festgezogen"): yellow from JEDEC level 8
(70-80 % of the rated write cycles used) or `PRE_EOL_INFO` "warning", red
from level 10 (90 %) or "urgent".

**The projection is an estimate with bounds, not a point.** The JEDEC
levels are 10 % steps, so a single reading only says "used is in
[(L-1)*10, L*10) %". Between two readings `i < j` the average wear rate
therefore lies between `((Lj-1)*10 - Li*10) / days` and
`(Lj*10 - (Li-1)*10) / days`. The tightest of these bounds over all
readings gives an *earliest* date for level 80 % ("frühestens", always
available after `MIN_PROJECTION_DAYS`) and, once the level rose by two
steps, a *latest* date ("spätestens"). Both assume the write load stays as
it was. A drop in level cannot happen on one module -- it means the gateway
got a new eMMC, so the history restarts there.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from protocol.heartbeat import StorageMedium, StorageReport

YELLOW_FROM_LEVEL = 8  # 70-80 % used
RED_FROM_LEVEL = 10  # 90-100 % used
PRE_EOL_WARNING = 2
PRE_EOL_URGENT = 3
TARGET_PERCENT = 80
MIN_PROJECTION_DAYS = 14
AVERAGE_DAYS = 7
# A projection further out than this is shown as "more than ..." -- and a
# date this far out stays far from `date.max`.
MAX_PROJECTION_DAYS = 50 * 365
_STEP_PERCENT = 10


class WearLight(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"
    NO_VALUES = "no_values"  # eMMC, but the module reports "not defined"
    NOT_EMMC = "not_emmc"  # SD card or SSD/NVMe: no wear registers
    NO_REPORT = "no_report"  # no heartbeat with `storage` (older agent)


@dataclass(frozen=True)
class WearDay:
    """One stored day of one gateway (last levels of the day, summed
    write volume)."""

    day: date
    life_time_a: int | None = None
    life_time_b: int | None = None
    pre_eol: int | None = None
    written_bytes: int = 0


@dataclass(frozen=True)
class WearProjection:
    reached: bool = False
    insufficient: bool = False
    earliest: date | None = None
    latest: date | None = None
    days_observed: int = 0


def wear_light(report: StorageReport | None) -> WearLight:
    if report is None:
        return WearLight.NO_REPORT
    if report.medium is not StorageMedium.EMMC:
        return WearLight.NOT_EMMC
    levels = [level for level in (report.life_time_a, report.life_time_b) if level is not None]
    if not levels and report.pre_eol is None:
        return WearLight.NO_VALUES
    worst = max(levels, default=0)
    if worst >= RED_FROM_LEVEL or report.pre_eol == PRE_EOL_URGENT:
        return WearLight.RED
    if worst >= YELLOW_FROM_LEVEL or report.pre_eol == PRE_EOL_WARNING:
        return WearLight.YELLOW
    return WearLight.GREEN


def written_delta(previous_counter: int | None, counter: int | None) -> int:
    """Bytes written since the previous heartbeat. Without a previous
    counter the value is only a baseline (0); a smaller counter means the
    device rebooted and counted from zero again."""

    if previous_counter is None or counter is None:
        return 0
    if counter >= previous_counter:
        return counter - previous_counter
    return counter


def _segment(points: list[tuple[date, int]]) -> list[tuple[date, int]]:
    """Readings since the last drop in level (a new module)."""

    start = 0
    for index in range(1, len(points)):
        if points[index][1] < points[index - 1][1]:
            start = index
    return points[start:]


def _boundaries(points: list[tuple[date, int]]) -> list[tuple[date, int]]:
    """First and last day of every level -- the only readings that can give
    the tightest bounds (see module docstring)."""

    first: dict[int, date] = {}
    last: dict[int, date] = {}
    for day, level in points:
        first.setdefault(level, day)
        last[level] = day
    return sorted(
        {(first[level], level) for level in first} | {(last[level], level) for level in last}
    )


def _project_type(points: list[tuple[date, int]]) -> WearProjection | None:
    points = _segment(points)
    if not points:
        return None
    first_day, last_day = points[0][0], points[-1][0]
    observed = (last_day - first_day).days
    if points[-1][1] * _STEP_PERCENT > TARGET_PERCENT:
        return WearProjection(reached=True, days_observed=observed)
    if observed < MIN_PROJECTION_DAYS:
        return WearProjection(insufficient=True, days_observed=observed)

    bounds = _boundaries(points)
    max_rate = math.inf
    min_rate = 0.0
    for i, (day_i, level_i) in enumerate(bounds):
        for day_j, level_j in bounds[i + 1 :]:
            days = (day_j - day_i).days
            if days <= 0:
                continue
            max_rate = min(max_rate, (level_j - (level_i - 1)) * _STEP_PERCENT / days)
            min_rate = max(min_rate, ((level_j - 1) - level_i) * _STEP_PERCENT / days)

    earliest_days = max(
        (day - last_day).days + (TARGET_PERCENT - level * _STEP_PERCENT) / max_rate
        for day, level in bounds
    )
    earliest = last_day + timedelta(days=min(math.floor(earliest_days), MAX_PROJECTION_DAYS))
    latest = None
    if min_rate > 0:
        latest_days = min(
            (day - last_day).days + (TARGET_PERCENT - (level - 1) * _STEP_PERCENT) / min_rate
            for day, level in bounds
        )
        latest = last_day + timedelta(days=min(math.ceil(latest_days), MAX_PROJECTION_DAYS))
        if latest < earliest:
            # The readings contradict a constant write load (a fast phase,
            # then a long flat one): the fast phase's bound would lie in the
            # past. `earliest` (>= last_day, the last reading is <= level 8)
            # still holds, so only it is shown.
            latest = None
    return WearProjection(earliest=earliest, latest=latest, days_observed=observed)


def project_level_80(days: Sequence[WearDay]) -> WearProjection | None:
    """Projection until level 80 % for the worse of the two eMMC areas
    (type A and B wear separately; the device reaches 80 % when the first
    of them does). `None` when the module never reported a level."""

    ordered = sorted(days, key=lambda day: day.day)
    per_type = [
        _project_type([(day.day, day.life_time_a) for day in ordered if day.life_time_a]),
        _project_type([(day.day, day.life_time_b) for day in ordered if day.life_time_b]),
    ]
    projections = [projection for projection in per_type if projection is not None]
    if not projections:
        return None
    observed = max(projection.days_observed for projection in projections)
    if any(projection.reached for projection in projections):
        return WearProjection(reached=True, days_observed=observed)
    if all(projection.insufficient for projection in projections):
        return WearProjection(insufficient=True, days_observed=observed)
    earliest = min(_dates(projection.earliest for projection in projections))
    latest_bounds = _dates(projection.latest for projection in projections)
    return WearProjection(
        earliest=earliest,
        latest=min(latest_bounds) if latest_bounds else None,
        days_observed=observed,
    )


def _dates(values: Iterable[date | None]) -> list[date]:
    return [value for value in values if value is not None]


def average_daily_written(days: Sequence[WearDay], today: date) -> int | None:
    """Average write volume of the last `AVERAGE_DAYS` complete days
    (today is still running and excluded); `None` without any."""

    window = [
        day.written_bytes for day in days if today - timedelta(days=AVERAGE_DAYS) <= day.day < today
    ]
    if not window:
        return None
    return sum(window) // len(window)
