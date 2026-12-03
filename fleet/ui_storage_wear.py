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
        "Das eingebaute eMMC-Modul meldet keine Verschleißwerte. Fleet sieht nur das "
        "Schreibvolumen.",
    ),
    WearLight.NOT_EMMC: (
        "gray",
        "Kein eMMC-Speicher",
        "Diese Basisstation läuft nicht von einer eMMC. SD-Karten und SSDs melden keine "
        "Verschleißwerte, Fleet sieht nur das Schreibvolumen.",
    ),
    WearLight.NO_REPORT: (
        "gray",
        "Keine Angaben",
        "Der Agent dieser Basisstation ist älter und meldet noch keine Speicherwerte.",
    ),
}

# Short form for the "Speicher" column of the apartments list.
_LIST_LABEL: dict[WearLight, str] = {
    WearLight.GREEN: "In Ordnung",
    WearLight.YELLOW: "Austausch vormerken",
    WearLight.RED: "Austausch planen",
    WearLight.NO_VALUES: "keine Werte",
    WearLight.NOT_EMMC: "kein eMMC",
    WearLight.NO_REPORT: "keine Angaben",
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


@dataclass(frozen=True)
class WriteBar:
    """One day of the write-volume history (bar height relative to the
    busiest day shown)."""

    label: str
    text: str
    percent: int
    known: bool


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
    average_written_text: str | None = None
    fs_errors_text: str | None = None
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
        return "erreicht"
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
        label = f"{_WEEKDAYS[day.weekday()]} {day.day:02d}.{day.month:02d}."
        bars.append(
            WriteBar(
                label=label,
                text=format_bytes(written) if written is not None else "keine Meldung",
                percent=round(written * 100 / busiest) if written and busiest else 0,
                known=written is not None,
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
    return StorageWearDisplay(
        light=light.value,
        badge=badge,
        state_label=label,
        explanation=explanation,
        medium_text=_MEDIUM_TEXT[report.medium],
        show_levels=is_emmc,
        life_a_text=level_text(report.life_time_a) if is_emmc else None,
        life_b_text=level_text(report.life_time_b) if is_emmc else None,
        pre_eol_text=_pre_eol_text(report.pre_eol) if is_emmc else None,
        projection_text=_projection_text(report, days) if is_emmc else None,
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
        history=_history(days, today),
        history_complete=any(day.day < today for day in days),
    )


def list_badge(report: StorageReport | None) -> tuple[str, str]:
    """(label, badge tone) of the apartments list's "Speicher" column."""

    light = wear_light(report)
    return _LIST_LABEL[light], _LIGHT_TEXT[light][0]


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
