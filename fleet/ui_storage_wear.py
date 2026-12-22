"""German display of the eMMC wear telemetry (card 027AE586): the
"Speicherverschleiß" panel of an apartment's technical tab and the text of
its inbox entry. Derivations live in `fleet.storage_wear`; this module only
turns them into ready-to-print text (CLAUDE.md: no logic in templates)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from fleet.alarms import ALARM_TEXTS, DISK_FULL_BELOW_PERCENT, AlarmKind
from fleet.storage_wear import (
    DATA_FREE_RED_BELOW,
    DATA_FREE_YELLOW_BELOW,
    MIN_PROJECTION_DAYS,
    PRE_EOL_URGENT,
    PRE_EOL_WARNING,
    STAGING_PLANNED_BYTES,
    StorageFinding,
    StorageIssue,
    WearDay,
    WearLight,
    average_daily_written,
    project_level_80,
    storage_findings,
    wear_light,
)
from fleet.ui_format import format_local_datetime
from protocol.heartbeat import StorageMedium, StorageReport

HISTORY_DAYS = 14

_LIGHT_TEXT: dict[WearLight, tuple[str, str, str]] = {
    WearLight.GREEN: ("", "In Ordnung", "Der Speicherchip ist im normalen Bereich."),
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
        "Der eingebaute Speicherchip meldet keine Verschleißwerte. Fleet sieht nur "
        "Schreibvolumen und Füllstand.",
    ),
    WearLight.NOT_EMMC: (
        "gray",
        "Kein eingebauter Speicherchip",
        "Diese Basisstation läuft nicht von einem eingebauten Speicherchip. SD-Karten und SSDs "
        "melden keine Verschleißwerte, Fleet sieht nur Schreibvolumen und Füllstand.",
    ),
    WearLight.NO_REPORT: (
        "gray",
        "Nicht gemeldet",
        "Das Programm auf der Basisstation ist älter und meldet noch keine Speicherwerte. "
        "Nächster Schritt: Programm aktualisieren, dann erscheinen die Werte hier.",
    ),
}

_MEDIUM_TEXT = {
    StorageMedium.EMMC: "Speicherchip",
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
    # When Fleet received the values ("Stand ..."), and whether the gateway
    # has gone silent since (open absence alarm): then this is an old state.
    reported_text: str | None = None
    stale: bool = False
    # Rows a finding points at are drawn as a badge in its tone.
    fs_errors_tone: str = ""
    data_free_tone: str = ""
    staging_tone: str = ""
    # False while no complete day (before today) is stored: the bars would
    # only be empty stubs, so the panel says why instead of drawing them.
    history_complete: bool = False


def format_bytes(value: int) -> str:
    """Decimal units like a datasheet ("1,2 GB"), one decimal, German comma.

    A no-break space joins number and unit, so a narrow column never wraps
    between "2" and "GB" (acceptance check round 4, B1)."""

    unit, divisor = ("GB", 1e9) if value >= 1e9 else ("MB", 1e6)
    number = round(value / divisor, 1)
    text = f"{number:.1f}".replace(".", ",").removesuffix(",0")
    return f"{text}\u00a0{unit}"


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


def _planned_staging_text() -> str:
    return format_bytes(STAGING_PLANNED_BYTES)


def _staging_used(report: StorageReport) -> str:
    return format_bytes(report.staging_used_bytes or 0)


def _staging_text(report: StorageReport) -> str:
    """Used size with its reference: "1,9 GB von 2 GB" while within the
    plan, "3,4 GB (vorgesehen 2 GB)" above it -- "3,4 von 2" reads wrong."""

    used = report.staging_used_bytes or 0
    if used > STAGING_PLANNED_BYTES:
        return f"{_staging_used(report)} (vorgesehen {_planned_staging_text()})"
    return f"{_staging_used(report)} von {_planned_staging_text()}"


def _row_tone(findings: Sequence[StorageFinding], issue: StorageIssue) -> str:
    """Badge tone of the row a finding points at ("" = plain value)."""

    for finding in findings:
        if finding.issue is issue:
            return "error" if finding.red else "warn"
    return ""


def data_full_label(report: StorageReport) -> str:
    """Below the alarm threshold the alarm's own name, above it the early warning."""

    free = report.data_free_percent
    if free is not None and free < DISK_FULL_BELOW_PERCENT:
        return ALARM_TEXTS[AlarmKind.DISK_FULL].title
    return "Speicher der Basisstation wird knapp"


def _finding_label(finding: StorageFinding, report: StorageReport) -> str:
    match finding.issue:
        case StorageIssue.WEAR:
            return "Austausch planen" if finding.red else "Austausch vormerken"
        case StorageIssue.DATA_FULL:
            return data_full_label(report)
        case StorageIssue.FS_ERRORS:
            return "Dateisystemfehler"
        case StorageIssue.STAGING_LARGE:
            return "Zwischenspeicher zu groß"


def _finding_sentence(finding: StorageFinding, report: StorageReport) -> str:
    match finding.issue:
        case StorageIssue.WEAR:
            return _LIGHT_TEXT[WearLight.RED if finding.red else WearLight.YELLOW][2]
        case StorageIssue.DATA_FULL:
            return (
                f"Im Datenbereich sind nur noch {report.data_free_percent} % frei (Gelb unter "
                f"{DATA_FREE_YELLOW_BELOW} %, Rot unter {DATA_FREE_RED_BELOW} %). Läuft er voll, "
                "scheitern Updates und die Datenbank kann nicht mehr schreiben."
            )
        case StorageIssue.FS_ERRORS:
            return (
                f"Das Dateisystem meldet {report.fs_errors} Fehler. Das kann ein früher Hinweis "
                "auf einen ausfallenden Speicher sein; bei der nächsten Wartung prüfen. Der "
                "Zähler bleibt stehen, bis eine Dateisystemprüfung ihn zurücksetzt."
            )
        case StorageIssue.STAGING_LARGE:
            return (
                f"Im Zwischenspeicher liegen {_staging_used(report)}, vorgesehen sind etwa "
                f"{_planned_staging_text()}. Vermutlich ist ein Update-Download liegen "
                "geblieben; er belegt Platz im Datenbereich."
            )


def _month(value: date) -> str:
    return f"{_MONTHS[value.month - 1]} {value.year}"


def _too_short_text(days_observed: int) -> str:
    """No-break spaces keep "(0 von 14 Tagen)" together: a narrow value
    column wrapped it after "(0" (acceptance check round 5, B3)."""

    return f"noch zu wenig Verlauf ({days_observed}\u00a0von {MIN_PROJECTION_DAYS}\u00a0Tagen)"


def _projection_text(report: StorageReport, days: Sequence[WearDay]) -> str:
    if report.life_time_a is None and report.life_time_b is None:
        return "nicht möglich, das Modul meldet keine Stufen"
    projection = project_level_80(days)
    if projection is None:
        return _too_short_text(0)
    if projection.reached:
        return _REACHED
    if projection.insufficient or projection.earliest is None:
        return _too_short_text(projection.days_observed)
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


def _headline(report: StorageReport | None) -> tuple[WearLight, str, str, str]:
    """(light, badge, label, explanation): the worst finding names the
    badge, the explanation lists every finding, worst first."""

    light = wear_light(report)
    findings = storage_findings(report)
    if report is None or not findings:
        badge, label, explanation = _LIGHT_TEXT[light]
        return light, badge, label, explanation
    badge = _LIGHT_TEXT[light][0]
    sentences = [_finding_sentence(finding, report) for finding in findings]
    # A finding takes over the badge; why there are no wear values (SD card,
    # module without values) still belongs into the sentence.
    if _has_no_wear_values(report):
        sentences.append(_LIGHT_TEXT[_gray_state(report)][2])
    return light, badge, _finding_label(findings[0], report), " ".join(sentences)


def _has_no_wear_values(report: StorageReport) -> bool:
    return report.medium is not StorageMedium.EMMC or (
        report.life_time_a is None and report.life_time_b is None and report.pre_eol is None
    )


def _gray_state(report: StorageReport) -> WearLight:
    return WearLight.NOT_EMMC if report.medium is not StorageMedium.EMMC else WearLight.NO_VALUES


# `Heartbeat.storage` exists since protocol 14; an agent of that version or newer
# is current, so "update the agent" would be the wrong advice.
_STORAGE_PROTOCOL_VERSION = 14


def build_storage_wear_display(
    report: StorageReport | None,
    days: Sequence[WearDay],
    today: date,
    *,
    reported_at: datetime | None = None,
    stale: bool = False,
    protocol_version: int | None = None,
) -> StorageWearDisplay:
    """The panel for the latest heartbeat's `storage` field and the stored
    wear days of the gateway. `reported_at` is when Fleet received that
    heartbeat, `stale` whether the gateway has gone silent since."""

    light, badge, label, explanation = _headline(report)
    if report is None:
        if protocol_version is not None and protocol_version >= _STORAGE_PROTOCOL_VERSION:
            explanation = "Diese Meldung enthält keine Speicherwerte."
        return StorageWearDisplay(
            light=light.value, badge=badge, state_label=label, explanation=explanation
        )
    findings = storage_findings(report)
    average = average_daily_written(days, today)
    is_emmc = report.medium is StorageMedium.EMMC
    # Without any wear value the badge and its sentence already say so; four
    # rows of "nicht gemeldet" would only repeat it.
    # From the values themselves, not the light: a fill level finding turns
    # the light yellow without giving the module any wear value.
    show_levels = is_emmc and not _has_no_wear_values(report)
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
            else f"{report.fs_errors} seit der letzten Prüfung"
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
            else _staging_text(report)
        ),
        history=_history(days, today),
        history_complete=any(day.day < today for day in days),
        reported_text=(
            f"Stand {format_local_datetime(reported_at)}" if reported_at is not None else None
        ),
        stale=stale,
        fs_errors_tone=_row_tone(findings, StorageIssue.FS_ERRORS),
        data_free_tone=_row_tone(findings, StorageIssue.DATA_FULL),
        staging_tone=_row_tone(findings, StorageIssue.STAGING_LARGE),
    )


def list_badge(report: StorageReport | None) -> tuple[str, str]:
    """(label, badge tone) of the apartments list's "Speicher" column."""

    # Same words as the panel's badge, so list and detail never disagree.
    _light, badge, label, _explanation = _headline(report)
    return label, badge


def wear_task_title(report: StorageReport) -> str:
    """Inbox title after the worst finding (yellow or red only)."""

    finding = storage_findings(report)[0]
    match finding.issue:
        case StorageIssue.WEAR:
            return "Speicherchip fast verbraucht" if finding.red else "Speicherchip verschleißt"
        case StorageIssue.DATA_FULL:
            return data_full_label(report)
        case StorageIssue.FS_ERRORS:
            return "Dateisystemfehler gemeldet"
        case StorageIssue.STAGING_LARGE:
            return "Zwischenspeicher größer als vorgesehen"


def _summary_parts(finding: StorageFinding, report: StorageReport) -> list[str]:
    match finding.issue:
        case StorageIssue.WEAR:
            parts = [
                f"{name} {level_text(level)} verbraucht"
                for name, level in (
                    ("Bereich A", report.life_time_a),
                    ("Bereich B", report.life_time_b),
                )
                if level is not None and level > 1
            ]
            if report.pre_eol in (PRE_EOL_WARNING, PRE_EOL_URGENT):
                parts.append(f"Reserve {_pre_eol_text(report.pre_eol).split(' ')[0]}")
            return parts
        case StorageIssue.DATA_FULL:
            return [f"Datenbereich nur noch {report.data_free_percent} % frei"]
        case StorageIssue.FS_ERRORS:
            return [f"{report.fs_errors} Dateisystemfehler"]
        case StorageIssue.STAGING_LARGE:
            return [f"Zwischenspeicher {_staging_text(report)}"]


def _action(finding: StorageFinding) -> str:
    match finding.issue:
        case StorageIssue.WEAR:
            return (
                "Austausch planen"
                if finding.red
                else "Austausch bei der nächsten Wartung vormerken"
            )
        case StorageIssue.DATA_FULL:
            return "Platz im Datenbereich schaffen"
        case StorageIssue.FS_ERRORS:
            return "Dateisystem bei der nächsten Wartung prüfen"
        case StorageIssue.STAGING_LARGE:
            return "liegen gebliebenen Download prüfen"


def wear_task_summary(report: StorageReport) -> str:
    """Why a gateway is in the inbox (yellow or red), in one line: every
    finding, then what to do about the worst one."""

    findings = storage_findings(report)
    parts = [part for finding in findings for part in _summary_parts(finding, report)]
    return ", ".join(parts) + f" · {_action(findings[0])}"
