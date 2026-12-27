"""View models for the portfolio widgets of "Übersicht" (UI rebuild, phase 1):
the four metric cards, the building cards ("Ihre Liegenschaften"), the
"Zuletzt passiert" feed and the "Softwareverteilung" card.

Everything here is derived from data that really exists in storage --
`ApartmentTile`s (`fleet.ui_house`), backups, alarm rows, fault events and
rollouts. Nothing is invented: when a source has no rows the corresponding
widget says so or disappears (CLAUDE.md "not a data collector": no room
temperatures, setpoints, schedules, tenant names or contacts appear here --
only apartment ids/labels, property names and states).

`now` is always injected by the caller (same pattern as every `fleet.ui_*`
builder), so tests control every age boundary.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote

from fleet.alarms import ALARM_TEXTS, AlarmKind
from fleet.storage import Storage, aware_utc
from fleet.ui_format import format_activity_time
from fleet.ui_house import (
    FAULT_KIND_LABELS,
    INACTIVE_STATUSES,
    ApartmentTile,
    PropertyGroup,
    place_name,
    status_tone,
)
from fleet.ui_inventory import apartment_href
from fleet.ui_rollout import RolloutListEntry
from protocol.heartbeat import FaultKind

if TYPE_CHECKING:  # ui_overview imports this module
    from fleet.ui_overview import InboxItem

# A backup counts as "recent" for the metric when it is younger than this.
RECENT_BACKUP_MAX_AGE = timedelta(hours=24)

# Tile statuses (fleet.ui_house) an apartment does not count as "Erreichbar" for.
_UNREACHABLE_STATUSES = frozenset(
    {"alarm", "unreachable", "never_reported", "awaiting_report"}
)

_MAX_WINDOWS_PER_ROW = 4
# Window colours, worst last.
TONE_RANK = {"gray": 0, "": 0, "warn": 1, "error": 2}
_HOUSE_VARIANTS = ("", "two", "three")


def plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def german_percent(part: int, whole: int) -> str:
    """`"93,8"`, `"100"`, `"0"` -- one decimal, German comma, no `",0"`."""

    if whole <= 0:
        return "0"
    value = round(part * 100 / whole, 1)
    if value == int(value):
        return str(int(value))
    return f"{value:.1f}".replace(".", ",")


# -- building cards ------------------------------------------------------------


@dataclass(frozen=True)
class WindowView:
    href: str
    state: str  # "", "warn" or "error" -- the CSS modifier of `.window`
    label: str  # accessible name, also the tooltip


@dataclass(frozen=True)
class BuildingCard:
    name: str
    subtitle: str
    href: str
    count_text: str
    badge_text: str
    badge_class: str  # "", "warn" or "error" -- the CSS modifier of `.badge`
    reason: str  # the worst entry, named for a phone without tooltips; "" when fine
    rows: list[list[WindowView]]  # top floor first
    variant: str  # "", "two", "three" -- the house silhouette
    dense: bool
    tall: bool
    segments: list[str]  # one CSS modifier per apartment, for the status bar


def task_tone(item: InboxItem) -> str:
    """The colour of a row of the task list."""

    return "warn" if item.warn else "error"


# Task list kinds that have no tile status of their own, so the sign names them.
_SIGN_TASK_KINDS = ("storage_wear", "battery", "weak_signal", "open_alarm")
_DISK_FULL_TITLE = ALARM_TEXTS[AlarmKind.DISK_FULL].title


@dataclass(frozen=True)
class ApartmentSign:
    """The badge of an apartment: words and colour, the same on the list and on
    the apartment page (card 995FADF5). `task` is the open task that sets them,
    `None` while the status itself is the worse one. `tasks` are all open tasks
    the sign can name, red first: the apartment page lists every one of them."""

    label: str
    tone: str
    task: InboxItem | None = None
    tasks: tuple[InboxItem, ...] = ()


def apartment_sign(status: str, status_label: str, tasks: Sequence[InboxItem]) -> ApartmentSign:
    """An open task colours the sign like the task list does (cards 1C9ECCA2,
    995FADF5); a status at least as bad (alarm, fault, outdated) keeps its own
    words. `tasks` is in the list's order (red first), so `max` picks the first
    worst. "In Ordnung" beside an open storage task contradicted itself (card
    027AE586, B4)."""

    tone = status_tone(status)
    open_tasks = sorted(
        (t for t in tasks if t.kind in _SIGN_TASK_KINDS), key=lambda t: -TONE_RANK[task_tone(t)]
    )
    if open_tasks:
        worst = max(open_tasks, key=lambda t: TONE_RANK[task_tone(t)])
        if TONE_RANK[task_tone(worst)] > TONE_RANK[tone]:
            # A full disk keeps its alarm name; wear and errors are "check the disk".
            generic = worst.kind == "storage_wear" and worst.title != _DISK_FULL_TITLE
            return ApartmentSign(
                "Datenträger prüfen" if generic else worst.title,
                task_tone(worst),
                worst,
                tuple(open_tasks),
            )
    return ApartmentSign(status_label, tone, tasks=tuple(open_tasks))


def _window(tile: ApartmentTile, tasks: Sequence[InboxItem]) -> WindowView:
    """One apartment as a window: as bad as its worst row in the task list or
    its own status, whichever is worse (card 5445E825). A never reported
    apartment is amber, like its row in that list."""

    name = place_name(tile)
    floor = f", {tile.floor}" if tile.floor else ""
    own_state = "warn" if tile.status == "never_reported" else status_tone(tile.status)
    task_state = max(
        (task_tone(t) for t in tasks), key=TONE_RANK.__getitem__, default=""
    )
    titles = list(dict.fromkeys(t.title for t in tasks))
    # The status is named unless one of the rows is about it (a fresh or
    # acknowledged fault has none).
    status_kind = "update" if tile.status == "outdated" else tile.status
    if not titles or (
        tile.status != "ok"
        and tile.status_label not in titles
        and all(t.kind != status_kind for t in tasks)
    ):
        titles.insert(0, tile.status_label)
    return WindowView(
        href=apartment_href(tile.apartment_id),
        state=(
            own_state
            if own_state == "gray"
            else max(own_state, task_state, key=TONE_RANK.__getitem__)
        ),
        label=f"{name}{floor}: {', '.join(titles)}",
    )


def _chunk(items: list[WindowView], size: int) -> list[list[WindowView]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _summary(
    tiles: Sequence[ApartmentTile],
    states: Sequence[str],
    tasks: Mapping[str, Sequence[InboxItem]],
) -> tuple[str, str, str]:
    """Badge text, badge class and reason line of one building. The badge
    counts in the unit of the task list (its rows); a red apartment without a
    red row (a fault too fresh for the list, or acknowledged) is added as a
    "Störung" (card 5445E825)."""

    rows: list[tuple[int, str, str]] = []  # (order, title, apartment)
    silent: list[tuple[int, str, str]] = []
    for tile, state in zip(tiles, states, strict=True):
        own = tasks.get(tile.apartment_id, [])
        name = tile.label or tile.apartment_id
        rows.extend((2 if item.warn else 0, item.title, name) for item in own)
        if state == "error" and all(item.warn for item in own):
            silent.append((1, tile.status_label, name))
    entries = sorted(rows + silent, key=lambda entry: entry[0])  # red rows first
    if not entries:
        if states and all(state == "gray" for state in states):
            return "– Nicht in Betrieb", "gray", ""
        return "✓ Alles in Ordnung", "", ""
    reason = f"{entries[0][1]}: {entries[0][2]}"
    tone = "error" if "error" in states else "warn"
    parts = []
    if silent:
        parts.append(plural(len(silent), "Störung", "Störungen"))
    if rows:
        kinds = {item.kind for tile in tiles for item in tasks.get(tile.apartment_id, [])}
        if tone == "warn" and kinds == {"update"}:
            parts.append(f"{plural(len(rows), 'Version', 'Versionen')} veraltet")
        else:
            offen = "" if silent else " offen"
            parts.append(f"{plural(len(rows), 'Aufgabe', 'Aufgaben')}{offen}")
    if len(parts) > 1:  # a narrow phone column breaks at the dot, not inside a part
        parts = [part.replace(" ", "\u00a0") for part in parts]
    return f"{'!' if tone == 'error' else '◔'} {' · '.join(parts)}", tone, reason


def build_building_cards(
    groups: list[PropertyGroup], inbox: Sequence[InboxItem]
) -> list[BuildingCard]:
    """`inbox` is the task list of the same page: a building never looks
    better than the rows about its apartments."""

    tasks: dict[str, list[InboxItem]] = {}
    for item in inbox:
        if item.apartment_id is not None:
            tasks.setdefault(item.apartment_id, []).append(item)
    cards = []
    for index, group in enumerate(groups):
        tiles = [tile for floor in group.floors for tile in floor.tiles]
        windows = {t.apartment_id: _window(t, tasks.get(t.apartment_id, [])) for t in tiles}
        if group.has_floor_data:
            rows = []
            for floor in group.floors:
                rows.extend(
                    _chunk([windows[t.apartment_id] for t in floor.tiles], _MAX_WINDOWS_PER_ROW)
                )
        else:
            rows = _chunk(list(windows.values()), 2)
        states = [w.state for w in windows.values()]
        badge_text, badge_class, reason = _summary(tiles, states, tasks)
        if group.property_id is None:
            name, href = "Ohne Liegenschaft", "/ui/apartments"
        else:
            name = group.property_name or "Liegenschaft"
            href = f"/ui/apartments?property={group.property_id}"
        cards.append(
            BuildingCard(
                name=name,
                subtitle=group.property_address or "",
                href=href,
                count_text=plural(len(tiles), "Wohnung", "Wohnungen"),
                badge_text=badge_text,
                badge_class=badge_class,
                reason=reason,
                rows=rows,
                variant=_HOUSE_VARIANTS[index % len(_HOUSE_VARIANTS)],
                dense=len(rows) > 3,
                tall=len(rows) > 5,
                segments=states,
            )
        )
    return cards


# -- metrics -------------------------------------------------------------------

@dataclass(frozen=True)
class PortfolioMetrics:
    apartment_count: int
    # Apartments in operation: the base of every ratio and of the calm text.
    monitored_count: int
    property_text: str
    reachable_count: int
    reachable_foot: str
    reachable_ok: bool
    backup_count: int
    backup_foot: str
    backup_ok: bool


def build_metrics(
    tiles: list[ApartmentTile],
    groups: list[PropertyGroup],
    backup_times: dict[str, datetime],
    now: datetime,
) -> PortfolioMetrics:
    monitored = [t for t in tiles if t.status not in INACTIVE_STATUSES]
    total = len(monitored)
    idle = len(tiles) - total
    reachable = sum(1 for t in monitored if t.status not in _UNREACHABLE_STATUSES)
    aware_now = aware_utc(now)
    known = {t.apartment_id for t in monitored}
    recent = sum(
        1
        for apartment_id, created in backup_times.items()
        if apartment_id in known and aware_now - created <= RECENT_BACKUP_MAX_AGE
    )
    none_text = "Keine Wohnung in Betrieb" if tiles else "Noch keine Wohnung"
    if total == 0:
        backup_foot, backup_ok = none_text, False
    elif recent == total:
        backup_foot, backup_ok = "Alle unter 24 Stunden", True
    elif not known & backup_times.keys():
        backup_foot, backup_ok = "Noch keine Sicherung", False
    else:
        backup_foot, backup_ok = f"{total - recent} ohne Sicherung unter 24 Stunden", False
    return PortfolioMetrics(
        apartment_count=len(tiles),
        monitored_count=total,
        property_text="in "
        + plural(len(groups), "Liegenschaft", "Liegenschaften")
        + (f" · {idle} nicht in Betrieb" if idle else ""),
        reachable_count=reachable,
        reachable_foot=(
            f"{german_percent(reachable, total)} % verbunden" if total else none_text
        ),
        reachable_ok=total > 0 and reachable == total,
        backup_count=recent,
        backup_foot=backup_foot,
        backup_ok=backup_ok,
    )


# -- "Zuletzt passiert" --------------------------------------------------------


@dataclass(frozen=True)
class ActivityEntry:
    moment: datetime
    icon: str
    tone: str  # "", "warn" or "error"
    title: str
    subtitle: str
    time_text: str


def _location(tiles_by_id: dict[str, ApartmentTile], apartment_id: str) -> str:
    tile = tiles_by_id.get(apartment_id)
    if tile is None:
        return apartment_id
    return place_name(tile)


# Alarm kind -> (icon when raised, icon when cleared); the titles come from
# `fleet.alarms.ALARM_TEXTS`.
_ACTIVITY_ICONS: dict[AlarmKind, tuple[str, str]] = {
    AlarmKind.NOT_REPORTING: ("offline", "wifi"),
    AlarmKind.THERMOCTL_UNREACHABLE: ("unplug", "wifi"),
    AlarmKind.CONTROL_STALLED: ("alert", "check"),
    AlarmKind.FAULT_OPEN: ("alert", "check"),
    AlarmKind.BATTERY_LOW: ("battery", "check"),
    AlarmKind.DISK_FULL: ("box", "check"),
    AlarmKind.CLOCK_DRIFT: ("alert", "check"),
    AlarmKind.SIGNAL_WEAK: ("network", "check"),
    AlarmKind.VERSION_GAP: ("update", "check"),
}


def build_activity(
    storage: Storage, tiles: list[ApartmentTile], now: datetime, limit: int = 5
) -> list[ActivityEntry]:
    tiles_by_id = {t.apartment_id: t for t in tiles}
    entries: list[ActivityEntry] = []

    def add(moment: datetime, icon: str, tone: str, title: str, apartment_id: str) -> None:
        aware = aware_utc(moment)
        entries.append(
            ActivityEntry(
                moment=aware,
                icon=icon,
                tone=tone,
                title=title,
                subtitle=_location(tiles_by_id, apartment_id),
                time_text=format_activity_time(aware, now),
            )
        )

    for apartment_id, backup in storage.list_recent_backups(limit):
        add(backup.created_at, "check", "", "Sicherung erfolgreich", apartment_id)
    # An apartment out of operation has no alarms and faults to tell about --
    # and its ended alarm did not "report again".
    idle = {t.apartment_id for t in tiles if t.status in INACTIVE_STATUSES}
    for alarm in storage.list_recent_alarm_changes(limit, exclude=idle):
        try:
            kind = AlarmKind(alarm.kind)
        except ValueError:
            continue
        text = ALARM_TEXTS.get(kind)
        if text is None:
            continue
        raised_icon, cleared_icon = _ACTIVITY_ICONS[kind]
        if alarm.cleared_at is not None:
            add(alarm.cleared_at, cleared_icon, "", text.cleared_title, alarm.apartment_id)
        else:
            add(alarm.raised_at, raised_icon, "error", text.title, alarm.apartment_id)
    for event in storage.list_recent_fault_events(limit, exclude=idle):
        if event.fault_kind is None:  # pragma: no cover -- the query only returns mapped kinds
            continue
        try:
            label = FAULT_KIND_LABELS[FaultKind(event.fault_kind)]
        except ValueError:  # pragma: no cover -- storage only holds values FaultKind derived
            continue
        add(event.received_at, "alert", "warn", f"{label} gemeldet", event.apartment_id)

    entries.sort(key=lambda entry: entry.moment, reverse=True)
    return entries[:limit]


# -- "Softwareverteilung" ------------------------------------------------------


@dataclass(frozen=True)
class RolloutCard:
    title: str
    text: str
    converged: int
    total: int
    percent: int
    href: str
    waiting: bool  # stopped: needs a human decision


def build_rollout_card(entries: list[RolloutListEntry]) -> RolloutCard | None:
    """The newest rollout (`entries` is newest first) that is still in flight
    (`running`) or waiting for a decision (`stopped`); `None` -- card
    hidden -- when there is none."""

    for entry in entries:
        if entry.state not in ("running", "stopped"):
            continue
        percent = (
            round(entry.converged_apartments * 100 / entry.total_apartments)
            if (entry.total_apartments)
            else 0
        )
        title = (
            "Ein Update läuft." if entry.state == "running" else "Rollout wartet auf Entscheidung."
        )
        return RolloutCard(
            title=title,
            text=(
                f"{entry.service_label} {entry.version} wird schrittweise "
                "auf die ausgewählten Wohnungen verteilt."
            ),
            converged=entry.converged_apartments,
            total=entry.total_apartments,
            percent=percent,
            href=f"/ui/rollouts/{quote(entry.rollout_id, safe='')}",
            waiting=entry.state == "stopped",
        )
    return None


def active_rollout_count(states: list[str]) -> int:
    """Rollouts that are running or waiting for a decision -- the "Updates"
    badge of the sidebar navigation. `states` are the rollouts' states."""

    return sum(1 for state in states if state in ("running", "stopped"))


__all__ = [
    "ActivityEntry",
    "BuildingCard",
    "PortfolioMetrics",
    "RolloutCard",
    "WindowView",
    "active_rollout_count",
    "build_activity",
    "build_building_cards",
    "build_metrics",
    "build_rollout_card",
    "german_percent",
    "plural",
]
