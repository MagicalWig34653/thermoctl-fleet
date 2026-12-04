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
converted directly) before converting to Europe/Berlin, DST included, so
a landlord reading "19:46 Uhr" never has to mentally add an hour.

`format_activity_time` and `format_stand` are the two short variants the
portfolio activity feed and the sidebar footer show ("gestern, 14:28 Uhr",
"heute, 14:32"); they read the same Berlin wall clock.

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
from datetime import UTC, date, datetime

from fleet.storage import BERLIN, naive_utc


def _berlin(moment: datetime) -> datetime:
    """`moment` (naive UTC, or already timezone-aware) on the Berlin wall
    clock, DST included. An aware value is trusted and converted directly."""

    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return aware.astimezone(BERLIN)


def format_local_datetime(moment: datetime) -> str:
    """`moment` (naive UTC, or already timezone-aware) -> German local
    date/time, e.g. `"04.10.2026, 19:46 Uhr"`. See this module's own
    docstring for the naive-UTC assumption and why Europe/Berlin."""

    return _berlin(moment).strftime("%d.%m.%Y, %H:%M") + " Uhr"


def format_activity_time(moment: datetime, now: datetime) -> str:
    """`"14:28 Uhr"` for today, `"gestern, 14:28 Uhr"`, else `"04.10., 14:28 Uhr"`
    (Europe/Berlin, like every absolute time in this UI)."""

    local = _berlin(moment)
    clock = local.strftime("%H:%M") + " Uhr"
    days = (_berlin(now).date() - local.date()).days
    if days == 0:
        return clock
    if days == 1:
        return f"gestern, {clock}"
    return local.strftime("%d.%m.") + f", {clock}"


def format_stand(now: datetime) -> str:
    """`"heute, 14:32"` -- the "Letzter Stand" line of the sidebar footer."""

    return "heute, " + _berlin(now).strftime("%H:%M")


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
_KNOWN_REASON_TRANSLATIONS: dict[str, str] = {
    "agent rejected": "Vom Agenten abgelehnt.",
    "already at the desired revision.": "Bereits auf der gewünschten Revision.",
    "pulled, verified, handed off to the watchdog.": (
        "Geladen, geprüft, an den Watchdog übergeben."
    ),
    "swap confirmed healthy.": "Wechsel bestätigt, Dienst ist gesund.",
}


def format_technical_reason(raw: str) -> str:
    """`raw` (an agent-echoed `reason`/`stopped_reason`/`error_text`, not
    a landlord-authored one) -> a known German translation for the small,
    fixed set of literal strings in `_KNOWN_REASON_TRANSLATIONS`, or the
    unmodified raw value with an explicit "technical text" marker so it is
    never mistaken for polished German UI copy. The caller decides whether
    `raw` reaches this function at all -- a human-entered "Grund" (desired
    state, rollout start/resume/cancel) never does."""

    apartment_reason = re.fullmatch(r"Wohnung '([^']+)': (.+)", raw)
    if apartment_reason is not None:
        apartment_id, reason = apartment_reason.groups()
        translated_reason = _KNOWN_REASON_TRANSLATIONS.get(reason)
        if translated_reason is not None:
            return f"Wohnung {apartment_id}: {translated_reason}"

    translated = _KNOWN_REASON_TRANSLATIONS.get(raw)
    if translated is not None:
        return translated
    return f"Technischer Hinweis (Agent): {raw}"


_AUDIT_TOOLS = {
    "grant": "Freigabe",
    "system_status": "Systemstatus",
    "services": "Dienste",
    "network": "Netzwerk",
    "zigbee": "Zigbee",
    "logs": "Logdateien",
    "connectivity_check": "Verbindungsprüfung",
    "self_test": "Selbsttest",
    "shell": "Eingeschränkte Shell",
}

_AUDIT_RESULTS = {
    "ok": "erfolgreich",
    "no_grant": "keine Freigabe",
    "timeout": "keine Antwort vom Gateway",
}

# `protocol.maintenance.RejectionReason`, as the gateway reports it.
_AUDIT_REJECTIONS = {
    "not_configured": "Gateway nicht eingerichtet",
    "bad_signature": "Signatur ungültig",
    "wrong_gateway": "Freigabe gilt für ein anderes Gateway",
    "clock_implausible": "Uhr des Gateways unplausibel",
    "not_yet_valid": "Freigabe noch nicht gültig",
    "expired": "Freigabe abgelaufen",
    "revoked": "Freigabe widerrufen",
    "class_not_granted": "Freigabe deckt dieses Werkzeug nicht ab",
    "request_expired": "Anfrage zu alt",
    "duplicate": "Anfrage doppelt",
    "no_local_log": "kein lokales Protokoll vorhanden",
    "tool_failed": "Werkzeug fehlgeschlagen",
}


def format_audit_tool(raw: str) -> str:
    """Maintenance-log "Werkzeug" column: internal tool name -> German; an
    unknown value stays as it is (never hide what was actually logged)."""

    return _AUDIT_TOOLS.get(raw, raw)


def format_audit_result(tool: str, raw: str) -> str:
    """Maintenance-log "Ergebnis" column: internal status -> German. For the
    tool `grant` the status is the grant's own event; for every other tool
    a status that is a gateway rejection reason reads "vom Gateway abgelehnt:
    ..." (`revoked` is both, hence the tool). An unknown value stays as it is."""

    if tool == "grant":
        return {"created": "erteilt", "revoked": "widerrufen"}.get(raw, raw)
    if raw in _AUDIT_RESULTS:
        return _AUDIT_RESULTS[raw]
    if raw in _AUDIT_REJECTIONS:
        return f"vom Gateway abgelehnt: {_AUDIT_REJECTIONS[raw]}"
    return raw


__all__ = [
    "BERLIN",
    "duration_text",
    "format_audit_result",
    "format_audit_tool",
    "format_activity_time",
    "format_local_date",
    "format_local_datetime",
    "format_stand",
    "format_technical_reason",
    "naive_utc",
    "relative_duration",
]
