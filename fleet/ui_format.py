"""Shared, single-source formatting for user-facing dates/times across the
fleet UI (text-hygiene pass, UI-redesign stage 2 polish).

Before this module existed, three different places
(`fleet/ui_apartment.py`, `fleet/ui_rollout.py`, `fleet/ui_routes.py`,
`fleet/ui_inventory.py`) each rendered an absolute timestamp a landlord
sees either as a raw UTC ISO string (`datetime.isoformat()`) or as
`"%Y-%m-%d %H:%M UTC"` -- technically correct, but not the "local German
date/time" a non-technical landlord reads at a glance (CLAUDE.md: this is
a caretaker's clipboard, not a developer tool). This module is the one
place every *absolute* timestamp goes through from here on, so the format
only ever needs deciding once.

Every stored timestamp in this codebase is naive UTC (see
`fleet/storage.py`'s own module docstring) -- `format_local_datetime`
attaches UTC to a naive value (an already-aware value is trusted and
converted directly) before converting to the display zone (Europe/Berlin by
default), DST included, so
a landlord reading "19:46 Uhr" never has to mentally add an hour.

`format_activity_time` and `format_stand` are the two short variants the
portfolio activity feed and the sidebar footer show ("gestern, 14:28 Uhr",
"heute, 14:32"); they read the same display time zone.

**Durations** ("< 1 Min.", "2 Std.", "5 Tagen") come from `duration_text`
and `relative_duration` here too, so house view, tasks and apartment page
cannot drift apart in wording (docs/entflechten-2026-12-04.md, L2). Callers
attach their own "vor"/"seit"/"von ... bis".

`naive_utc` and `BERLIN` are re-exported from `fleet.storage`, which owns
the stored-time convention: storage must not depend on a `ui_*` module,
so the direction is UI -> storage, never the other way round.

`format_local_date` is the calendar-date counterpart (no time-of-day, no
timezone conversion -- a `date` has no timezone to convert from) for the
one place a landlord sees a bare date (device acquisition date,
`fleet/ui_inventory.py`).
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fleet.storage import BERLIN, aware_utc, naive_utc

display_timezone: ContextVar[ZoneInfo] = ContextVar("fleet_display_timezone", default=BERLIN)


def _local(moment: datetime) -> datetime:
    """Converts stored UTC to the requested display time zone."""

    return aware_utc(moment).astimezone(display_timezone.get())


def format_local_datetime(moment: datetime) -> str:
    """`moment` (naive UTC, or already timezone-aware) -> German local
    date/time, e.g. `"04.10.2026, 19:46 Uhr"`. See this module's own
    docstring for the naive-UTC assumption and why Europe/Berlin."""

    return _local(moment).strftime("%d.%m.%Y, %H:%M") + " Uhr"


def format_activity_time(moment: datetime, now: datetime) -> str:
    """`"14:28 Uhr"` for today, `"gestern, 14:28 Uhr"`, else `"04.10., 14:28 Uhr"`
    (in the display time zone)."""

    local = _local(moment)
    clock = local.strftime("%H:%M") + " Uhr"
    days = (_local(now).date() - local.date()).days
    if days == 0:
        return clock
    if days == 1:
        return f"gestern, {clock}"
    return local.strftime("%d.%m.") + f", {clock}"


def format_stand(now: datetime) -> str:
    """`"heute, 14:32"` -- the "Letzter Stand" line of the sidebar footer."""

    return "heute, " + _local(now).strftime("%H:%M")


def duration_text(seconds: float) -> str:
    """The bare duration text (`"< 1 Min."`, `"14 Min."`, `"2 Std."`,
    `"1 Tag"`, `"5 Tagen"`) for a number of seconds -- no `"vor"`/`"seit"`
    prefix, callers attach their own. Negative input (a clock that moved
    backwards, the class of issue `fleet/alarms.py`'s "clock going
    backwards" guard addresses) is clamped to zero rather than shown as a
    negative age."""

    seconds = max(seconds, 0.0)
    minutes = int(seconds // 60)
    if minutes < 1:
        return "< 1 Min."
    if minutes < 60:
        return f"{minutes} Min."
    hours = int(seconds // 3600)
    if hours < 24:
        return f"{hours} Std."
    days = int(seconds // 86400)
    return f"{days} Tag{'en' if days != 1 else ''}"


def relative_duration(now: datetime, moment: datetime) -> str:
    """`duration_text` of `now - moment` -- the age of `moment` as seen from
    `now`. Either side may be naive UTC (as stored) or aware. Also used for
    a plain duration between two given moments (a gap's end and start in
    the apartment's reachability timeline): "how long ago was X" and "how
    long did X to Y last" are the same subtraction."""

    return duration_text((naive_utc(now) - naive_utc(moment)).total_seconds())


def format_temperature(value: float) -> str:
    """ "−40,0": real minus sign and decimal comma."""
    return f"{value:.1f}".replace("-", "−").replace(".", ",")


def format_local_date(value: date) -> str:
    """`value` -> German calendar date, e.g. `"01.05.2024"`. No timezone
    conversion -- a bare `date` carries no time-of-day to convert."""

    return value.strftime("%d.%m.%Y")


# Text-hygiene pass (UI-redesign stage 2 polish): `reason`/`stopped_reason`/
# `last_outcome_reason` fields that end up on screen are not always
# landlord-authored German (the desired-state "Grund" field a human typed
# into a form) -- some are echoed verbatim from the *agent's* own
# `ReconcileOutcome.reason`/`DesiredStateOutcome.reason` (`agent/loop.py`),
# which is free-form, often English, operational text written for a log
# file, not for a non-technical landlord (CLAUDE.md: "not a second
# controller", but definitely not a copywriter either). `agent/` and
# `protocol/` are out of scope for a fleet-UI text pass (CLAUDE.md:
# "nothing hard-coded except the security principles", and rewording the
# agent's own log text is a cross-cutting change that touches a second
# component's own review surface for a UI polish task) -- so this module
# translates only the handful of *literal, fixed* strings the agent is
# known to send (checked against the demo seed data in
# `tools/docs_screenshots.py` and the storage tests that exercise this
# path), and for anything else makes the raw value unmistakably marked as
# a technical, unmodified pass-through rather than a polished German
# sentence -- never silently prints English prose as if it were UI copy.
_RETRY = "Bitte noch einmal versuchen."

_KNOWN_REASON_TRANSLATIONS: dict[str, str] = {
    "agent rejected": "Vom Programm auf der Basisstation abgelehnt.",
    "already at the desired revision.": "Bereits auf der gewünschten Revision.",
    "pulled, verified, handed off to the watchdog.": (
        "Geladen, geprüft, an den Watchdog übergeben."
    ),
    "swap confirmed healthy.": "Wechsel bestätigt, Dienst ist gesund.",
    # Command results of agents that are not updated yet.
    "abgelaufen": f"Der Auftrag kam zu spät an und wurde nicht mehr ausgeführt. {_RETRY}",
    # Already German, written by the fleet's own rollout code.
    "Kein aktueller Sollzustand mehr vorhanden.": "Kein aktueller Sollzustand mehr vorhanden.",
    "Zeitüberschreitung: keine bestätigte Rückmeldung.": (
        "Zeitüberschreitung: keine bestätigte Rückmeldung."
    ),
}

_COMMAND_REJECTED = (
    "Die Basisstation hat den Auftrag nicht verstanden und nicht ausgeführt. "
    "Ihr Programm ist vermutlich veraltet und muss aktualisiert werden."
)

# The agent's rejections carry variable details; matched by their fixed beginning.
_KNOWN_REASON_PREFIXES: dict[str, str] = {
    "pilot_mode is not set for this apartment": (
        "Die Wohnung ist nicht im Pilotbetrieb "
        "(Einrichtung → Wohnung bearbeiten)."
    ),
    "thermoctl control health could not be confirmed": (
        "Ob die Heizungssteuerung läuft, ließ sich nicht prüfen."
    ),
    "outdoor temperature could not be read": (
        "Die Außentemperatur ließ sich nicht lesen."
    ),
    # Command results of agents that are not updated yet (card 5295138B).
    "Herzschlag-Versand ": (
        "Der Versand der Statusmeldung ist auf diesem Gerät nicht eingerichtet."
    ),
    "Herzschlag nicht zugestellt": (
        "Die Statusmeldung wurde nicht zugestellt; sie wird nachgeliefert."
    ),
    "agent_restart abgelehnt: Watchdog-Zustand unbekannt": (
        "Neustart abgelehnt: Der Stand der Basisstation ist unbekannt."
    ),
    "agent_restart abgelehnt: ein Agent-Swap": (
        "Neustart abgelehnt: Ein Programmwechsel ist noch nicht abgeschlossen."
    ),
    "agent_restart abgelehnt: die Sperre": (
        "Neustart abgelehnt: Ein Programmwechsel oder eine Sicherung läuft noch."
    ),
    "backup_now abgelehnt: keine Backup-Konfiguration": (
        "Sicherung abgelehnt: Auf der Basisstation ist keine Sicherung eingerichtet."
    ),
    "diagnostic_bundle abgelehnt: keine Backup-Konfiguration": (
        "Diagnosepaket abgelehnt: Auf der Basisstation ist keine Sicherung eingerichtet."
    ),
    "diagnostic_bundle abgelehnt: kein Fleet-Client": (
        "Diagnosepaket abgelehnt: Auf der Basisstation ist die Verbindung zu Fleet "
        "nicht eingerichtet."
    ),
    "diagnostic_bundle fehlgeschlagen": "Das Diagnosepaket ließ sich nicht erstellen.",
    "diagnostic_bundle: Upload": "Das Diagnosepaket ließ sich nicht hochladen.",
    "fetch_logs abgelehnt: kein Fleet-Client": (
        "Protokoll nicht abgerufen: Auf der Basisstation ist die Verbindung zu Fleet "
        "nicht eingerichtet."
    ),
    "fetch_logs: Log konnte nicht gelesen werden": (
        "Das Protokoll der Heizungssteuerung ließ sich nicht lesen."
    ),
    "fetch_logs: Hochladen": "Das Protokoll ließ sich nicht hochladen.",
    "Diagnosepaket hochgeladen (": "Diagnosepaket hochgeladen.",
    "Neustart abgelehnt: Der Stand der Basisstation ist unbekannt (": (
        "Neustart abgelehnt: Der Stand der Basisstation ist unbekannt, "
        "ein Neustart wäre nicht sicher."
    ),
    "agent_restart abgelehnt": "Neustart abgelehnt.",
    "unerwarteter Fehler bei der Ausführung": (
        f"Der Auftrag ist auf der Basisstation unerwartet gescheitert. {_RETRY}"
    ),
    "command protocol_version": _COMMAND_REJECTED,
    "malformed command or unknown command type": _COMMAND_REJECTED,
}

_OLD_LOG_SUMMARY = re.compile(r"(\d+) Zeile\(n\) übertragen, \d+ Zeile\(n\) entfernt\.")
# An older agent joins both backup results, each with the raw error, in one text.
_OLD_BACKUP_PART = re.compile(
    r"(Gerätekonfiguration|Betriebsdaten): "
    r"(Upload fehlgeschlagen \(|fehlgeschlagen \(|\d+ Bytes hochgeladen)"
)


def _translate_old_backup(raw: str) -> str | None:
    parts = list(_OLD_BACKUP_PART.finditer(raw))
    if not parts or parts[0].start() != 0:
        return None
    sentences = []
    retry = False
    for index, part in enumerate(parts):
        label, outcome = part.groups()
        end = parts[index + 1].start() if index + 1 < len(parts) else len(raw)
        if outcome.startswith("Upload"):
            retry = True
            sentences.append(f"{label}: nicht hochgeladen.")
        elif outcome.startswith("fehlgeschlagen"):
            keys = (
                " Auf der Basisstation fehlen die Schlüssel zum Verschlüsseln."
                if "recipient" in raw[part.end() : end]
                else ""
            )
            retry = True
            sentences.append(f"{label}: nicht gesichert.{keys}")
        else:
            sentences.append(f"{label}: gesichert.")
    # Retrying does not help while the keys are missing, so do not suggest it then.
    if retry and not any("Schlüssel" in part for part in sentences):
        sentences.append(_RETRY)
    return " ".join(sentences)


def _translate_reason(reason: str) -> str | None:
    log = _OLD_LOG_SUMMARY.fullmatch(reason)
    if log is not None:
        return "1 Zeile übertragen." if log[1] == "1" else f"{log[1]} Zeilen übertragen."
    backup = _translate_old_backup(reason)
    if backup is not None:
        return backup
    for prefix, translated in _KNOWN_REASON_PREFIXES.items():
        if reason.startswith(prefix):
            return translated
    return _KNOWN_REASON_TRANSLATIONS.get(reason)


def plain_command_text(raw: str) -> str:
    """A command's result text, with an older agent's wording replaced."""

    return _translate_reason(raw) or raw


def format_technical_reason(raw: str) -> str:
    """`raw` (an agent-echoed `reason`/`stopped_reason`/`error_text`, not
    a landlord-authored one) -> a known German translation for the small,
    fixed set of literal strings in `_KNOWN_REASON_TRANSLATIONS`, or the
    unmodified raw value marked as quoted verbatim so it is
    never mistaken for polished German UI copy. The caller decides whether
    `raw` reaches this function at all -- a human-entered "Grund" (desired
    state, rollout start/resume/cancel) never does."""

    apartment_reason = re.fullmatch(r"Wohnung '([^']+)': (.+)", raw)
    if apartment_reason is not None:
        apartment_id, reason = apartment_reason.groups()
        translated_reason = _translate_reason(reason)
        if translated_reason is not None:
            return f"Wohnung {apartment_id}: {translated_reason}"

    translated = _translate_reason(raw)
    if translated is not None:
        return translated
    return f"Meldung im Wortlaut: {raw}"


__all__ = [
    "BERLIN",
    "duration_text",
    "format_activity_time",
    "format_local_date",
    "format_local_datetime",
    "format_stand",
    "format_technical_reason",
    "naive_utc",
    "plain_command_text",
    "relative_duration",
]
