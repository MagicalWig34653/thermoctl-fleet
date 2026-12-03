"""German display of the eMMC wear telemetry (card 027AE586): the
"Speicherverschleiß" panel of an apartment's technical tab and the text of
its inbox entry. Derivations live in `fleet.storage_wear`; this module only
turns them into ready-to-print text (CLAUDE.md: no logic in templates)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from fleet.storage_wear import (
    MIN_PROJECTION_DAYS,
    PRE_EOL_URGENT,
    PRE_EOL_WARNING,
    WearDay,
    WearLight,
    average_daily_written,
    project_level_80,
    wear_light,
)
from protocol.heartbeat import StorageMedium, StorageReport

HISTORY_DAYS = 14

_LIGHT_TEXT: dict[WearLight, tuple[str, str, str]] = {
    WearLight.GREEN: ("", "In Ordnung", "Die eMMC ist im normalen Bereich."),
    WearLight.YELLOW: (
        "warn",
        "Austausch vormerken",
        "Mindestens 70 % der Schreibzyklen sind verbraucht oder die Reserve meldet "
        "„Warnung“. Den Austausch der Basisstation bei der nächsten Wartung vormerken.",
    ),
    WearLight.RED: (
        "error",
        "Austausch planen",
        "Mindestens 90 % der Schreibzyklen sind verbraucht oder die Reserve meldet "
        "„dringend“. Den Austausch der Basisstation vor Ort planen.",
    ),
    WearLight.NO_VALUES: (
        "gray",
        "Keine Verschleißwerte",
        "Das eingebaute eMMC-Modul meldet keine Verschleißwerte. Fleet sieht nur "
        "Schreibvolumen und Füllstand.",
    ),
    WearLight.NOT_EMMC: (
        "gray",
        "Kein eMMC-Speicher",
        "Diese Basisstation läuft nicht von einer eMMC. SD-Karten und SSDs melden keine "
        "Verschleißwerte, Fleet sieht nur Schreibvolumen und Füllstand.",
    ),
    WearLight.NO_REPORT: (
        "gray",
        "Nicht gemeldet",
        "Der Agent dieser Basisstation ist älter und meldet noch keine Speicherwerte.",
    ),
}

_MEDIUM_TEXT = {
    StorageMedium.EMMC: "eMMC",
    StorageMedium.SD: "SD-Karte",
    StorageMedium.OTHER: "SSD oder anderer Speicher",
}

_MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)
_WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
_NOT_REPORTED = "nicht gemeldet"
_REACHED = "erreicht"


@dataclass(frozen=True)
class WriteBar:
    """One day of the write-volume history (bar height relative to the
    busiest day shown)."""

    label: str
    text: str
    percent: int
    known: bool
    today: bool = False  # still running, drawn lighter so it does not read as a drop


@dataclass(frozen=True)
class StorageWearDisplay:
    light: str
    badge: str
    state_label: str
    explanation: str
    medium_text: str | None = None
    show_levels: bool = False
    life_a_text: str | None = None
    life_b_text: str | None = None
    pre_eol_text: str | None = None
    projection_text: str | None = None
    # False once level 80 % is reached: then it is a reading, not an estimate.
    projection_is_estimate: bool = True
    average_written_text: str | None = None
    fs_errors_text: str | None = None
    data_free_text: str | None = None
    staging_text: str | None = None
    history: list[WriteBar] = field(default_factory=list)
    # False while no complete day (before today) is stored: the bars would
    # only be empty stubs, so the panel says why instead of drawing them.
    history_complete: bool = False


def format_bytes(value: int) -> str:
    """Decimal units like a datasheet ("1,2 GB"), one decimal, German comma."""

    unit, divisor = ("GB", 1e9) if value >= 1e9 else ("MB", 1e6)
    number = round(value / divisor, 1)
    text = f"{number:.1f}".replace(".", ",").removesuffix(",0")
    return f"{text} {unit}"


def level_text(level: int | None) -> str:
    """JEDEC life time level as a used-up range ("10–20 %")."""

    if level is None:
        return _NOT_REPORTED
    if level == 1:
        return "unter 10 %"
    if level >= 11:
        return "über 100 %"
    return f"{(level - 1) * 10}–{level * 10} %"


def _pre_eol_text(pre_eol: int | None) -> str:
    if pre_eol is None:
        return _NOT_REPORTED
    if pre_eol == PRE_EOL_URGENT:
        return "dringend (90 % der Reserve verbraucht)"
    if pre_eol == PRE_EOL_WARNING:
        return "Warnung (80 % der Reserve verbraucht)"
    return "normal"


def _month(value: date) -> str:
    return f"{_MONTHS[value.month - 1]} {value.year}"


def _projection_text(report: StorageReport, days: Sequence[WearDay]) -> str:
    if report.life_time_a is None and report.life_time_b is None:
        return "nicht möglich, das Modul meldet keine Stufen"
    projection = project_level_80(days)
    if projection is None:
        return f"noch zu wenig Verlauf (0 von {MIN_PROJECTION_DAYS} Tagen)"
    if projection.reached:
        return _REACHED
    if projection.insufficient or projection.earliest is None:
        return f"noch zu wenig Verlauf ({projection.days_observed} von {MIN_PROJECTION_DAYS} Tagen)"
    if projection.latest is not None and _month(projection.latest) == _month(projection.earliest):
        return f"voraussichtlich {_month(projection.earliest)}"
    if projection.latest is not None:
        return f"zwischen {_month(projection.earliest)} und {_month(projection.latest)}"
    return f"frühestens {_month(projection.earliest)}"


def _history(days: Sequence[WearDay], today: date) -> list[WriteBar]:
    by_day = {day.day: day.written_bytes for day in days}
    window = [today - timedelta(days=offset) for offset in range(HISTORY_DAYS - 1, -1, -1)]
    busiest = max((by_day.get(day, 0) for day in window), default=0)
    bars = []
    for day in window:
        written = by_day.get(day)
        label = (
            "heute, bisher"
            if day == today
            else f"{_WEEKDAYS[day.weekday()]} {day.day:02d}.{day.month:02d}."
        )
        bars.append(
            WriteBar(
                label=label,
                text=format_bytes(written) if written is not None else "keine Meldung",
                percent=round(written * 100 / busiest) if written and busiest else 0,
                known=written is not None,
                today=day == today,
            )
        )
    return bars


def build_storage_wear_display(
    report: StorageReport | None, days: Sequence[WearDay], today: date
) -> StorageWearDisplay:
    """The panel for the latest heartbeat's `storage` field and the stored
    wear days of the gateway."""

    light = wear_light(report)
    badge, label, explanation = _LIGHT_TEXT[light]
    if report is None:
        return StorageWearDisplay(
            light=light.value, badge=badge, state_label=label, explanation=explanation
        )
    average = average_daily_written(days, today)
    is_emmc = report.medium is StorageMedium.EMMC
    # Without any wear value the badge and its sentence already say so; four
    # rows of "nicht gemeldet" would only repeat it.
    show_levels = is_emmc and light is not WearLight.NO_VALUES
    projection = _projection_text(report, days) if show_levels else None
    return StorageWearDisplay(
        light=light.value,
        badge=badge,
        state_label=label,
        explanation=explanation,
        medium_text=_MEDIUM_TEXT[report.medium],
        show_levels=show_levels,
        life_a_text=level_text(report.life_time_a) if show_levels else None,
        life_b_text=level_text(report.life_time_b) if show_levels else None,
        pre_eol_text=_pre_eol_text(report.pre_eol) if show_levels else None,
        projection_text=projection,
        projection_is_estimate=projection != _REACHED,
        average_written_text=(
            f"{format_bytes(average)} pro Tag"
            if average is not None
            else "noch kein vollständiger Tag"
        ),
        fs_errors_text=(
            _NOT_REPORTED
            if report.fs_errors is None
            else "keine"
            if report.fs_errors == 0
            else f"{report.fs_errors} seit Inbetriebnahme des Dateisystems"
        ),
        data_free_text=(
            _NOT_REPORTED
            if report.data_free_percent is None
            else f"{report.data_free_percent} % frei"
        ),
        staging_text=(
            _NOT_REPORTED
            if report.staging_used_bytes is None
            else "leer"
            if report.staging_used_bytes == 0
            else f"{format_bytes(report.staging_used_bytes)} belegt"
        ),
        history=_history(days, today),
        history_complete=any(day.day < today for day in days),
    )


def list_badge(report: StorageReport | None) -> tuple[str, str]:
    """(label, badge tone) of the apartments list's "Speicher" column."""

    # Same words as the panel's badge, so list and detail never disagree.
    badge, label, _explanation = _LIGHT_TEXT[wear_light(report)]
    return label, badge


def wear_task_summary(report: StorageReport) -> str:
    """Why a gateway is in the inbox (yellow or red), in one line."""

    parts = []
    for name, level in (("Bereich A", report.life_time_a), ("Bereich B", report.life_time_b)):
        if level is not None and level > 1:
            parts.append(f"{name} {level_text(level)} verbraucht")
    if report.pre_eol in (PRE_EOL_WARNING, PRE_EOL_URGENT):
        parts.append(f"Reserve {_pre_eol_text(report.pre_eol).split(' ')[0]}")
    action = (
        "Austausch planen"
        if wear_light(report) is WearLight.RED
        else "Austausch bei der nächsten Wartung vormerken"
    )
    return ", ".join(parts) + f" · {action}"
