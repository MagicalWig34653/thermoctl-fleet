""" "Übersicht" -- the fleet UI's new start page (UI-redesign stage 2),
replacing the separate "Das Haus" (P3.1, `fleet/ui_house.py`) and "Aufgaben"
(P3.4, `fleet/ui_tasks.py`) views with one page that answers the single
question the owner's rebuilt information architecture asks of a start
page: "which apartment needs me right now, and what do I do about it?"

Deliberately a thin combining layer, not a third parallel derivation of
`Storage.get_house_overview`: every number and every row on this page is
built by calling `fleet.ui_house.build_house_overview`/
`group_tiles_by_property` and `fleet.ui_tasks.build_task_overview` and then
re-shaping their already-German, already-sorted output into one ordered
"action inbox" plus the unchanged building/site-map visual. No new
heartbeat/fault/alarm derivation logic lives here -- see those two modules'
own docstrings for the ordering and section-6/9 reasoning this page
inherits. One addition: red rows come before amber ones across kinds.

**What goes into the inbox, and why each kind is sourced where it is**
(avoiding double-counting the same underlying problem from two different
builders):

- **Absence alarm** and **never reported** -- read directly from
  `ApartmentTile.status` (`fleet.ui_house`), categories `alarm`/
  `never_reported`. These two categories have no equivalent row in
  `TaskOverview` at all, so there is no overlap to avoid.
- **Open fault**, **battery low**, **outdated version** -- read from
  `TaskOverview.unconfirmed_faults`/`battery_rounds`/`updates`
  (`fleet.ui_tasks`), which already carries the per-fault/per-apartment
  detail (zone, battery percentage, which two versions) that
  `ApartmentTile.status` only summarizes as "fault"/"outdated" at the
  whole-apartment level -- using the tile's own `fault`/`outdated`
  categories here as well would show the same underlying problem twice,
  once vague and once precise.
- **Weak radio reception** -- read from `TaskOverview.weak_signals`
  (`fleet.ui_tasks`, `worst_signal_quality` under 30). It is a different
  problem from every other kind here (the tile's `fault`/`outdated` and the
  battery rows say nothing about the Zigbee link), so it adds a row without
  double-counting; the apartment still counts once in the headline. Only
  "weak" is an inbox item -- "borderline" (30-49) lives on `/ui/funk` alone.
- **Rollout waiting for a decision** -- a `stopped` rollout
  (`fleet.ui_rollout.RolloutListEntry.state == "stopped"`, i.e.
  `can_resume`) is, by `fleet.rollout`'s own state machine, paused because
  the pilot apartment's outcome needs a human decision (resume or cancel)
  before it continues -- exactly "waiting for a decision" in the owner's
  own words for this inbox.
- **Failed command**, deliberately left out of this first build: there is
  no existing fleet-wide "every apartment's most recent failed command"
  query (`fleet/storage.py` only offers `list_commands_for_apartment`, one
  apartment at a time) -- adding one means a new, not-yet-reviewed storage
  query and index question, which CLAUDE.md's "don't guess" instinct says
  does not belong in the same change as this page's own IA work. See
  `docs/STATUS.md`'s dated entry for this change -- left as an open point,
  not silently dropped.

**No inline action form is cloned from `fleet/ui_apartment.py`'s pages
onto this one.** Every inbox row's primary action is a *link* to the exact
place the real action already lives (the apartment's "Überblick" tab for a
fault's "Quittieren" form, a rollout's own detail page for "fortsetzen"/
"abbrechen") -- re-deriving the raw, untyped-safe fields a cloned
`<form>` would need here (e.g. a fault's exact `since` timestamp) out of
`FaultTask`'s already-rendered `since_text` would mean either widening
`fleet.ui_tasks`'s dataclasses just for this page or hand-rebuilding the
occurrence key from scratch -- both are a second, competing path to the
exact same CSRF-checked, re-validated `fault_acknowledge_submit` route
`fleet/ui_apartment.py`'s own page already calls safely. A link costs one
extra click; a second form implementation of the same state-changing
action is the kind of duplication that quietly drifts out of sync.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import quote

from fleet.alarms import ALARM_TEXTS, AlarmKind, Urgency, urgency_of
from fleet.permissions import Permission
from fleet.storage import Storage
from fleet.ui_apartment import ALARM_KIND_LABELS
from fleet.ui_format import relative_duration
from fleet.ui_house import (
    INACTIVE_STATUSES,
    STATUS_LABELS,
    ApartmentTile,
    PropertyGroup,
    build_house_overview,
    group_tiles_by_property,
    place_name,
)
from fleet.ui_inventory import apartment_href
from fleet.ui_portfolio import (
    ActivityEntry,
    BuildingCard,
    PortfolioMetrics,
    RolloutCard,
    active_rollout_count,
    build_activity,
    build_building_cards,
    build_metrics,
    build_rollout_card,
)
from fleet.ui_rollout import RolloutListEntry, build_rollout_list
from fleet.ui_tasks import (
    BatteryTask,
    FaultTask,
    StorageWearTask,
    TaskOverview,
    UpdateTask,
    WeakSignalTask,
    build_task_overview,
)
from protocol.zigbee_topology import WEAK_BELOW

# One label per inbox item kind -- used only for the item's CSS class
# (`.inbox-item--{{ item.kind }}`), never printed as text itself (every row
# already carries its own plain-language `title`).
_KIND_ALARM = "alarm"
_KIND_UNREACHABLE = "unreachable"
_KIND_STALLED = "stalled"
_KIND_FAULT = "fault"
_KIND_BATTERY = "battery"
_KIND_UPDATE = "update"
_KIND_NEVER_REPORTED = "never_reported"
_KIND_ROLLOUT = "rollout"
_KIND_WEAK_SIGNAL = "weak_signal"
_KIND_STORAGE_WEAR = "storage_wear"
_KIND_OPEN_ALARM = "open_alarm"


@dataclass(frozen=True)
class InboxItem:
    """One row of the action inbox -- what, which apartment (or rollout),
    since when, and the one link that leads to the matching action.
    For battery and radio rows `since_text` is the age of the reading
    ("Stand vor …"), not the start of the problem ("seit …"); it is `None`
    for a kind with neither."""

    kind: str
    title: str
    subtitle: str
    since_text: str | None
    action_label: str
    action_href: str
    stale_hint: str | None = None
    # Draft look of the card: which line icon, and amber ("warn") instead
    # of red. `warn` also orders the inbox (red rows first, see
    # `build_overview`); it decides nothing else.
    icon: str = "alert"
    warn: bool = False
    # What the label promises beyond looking; without it the card says "Ansehen".
    action_permission: Permission | None = None
    # The apartment the row is about (None for a rollout row).
    apartment_id: str | None = None
    # The long part of the card, shown on the task page only.
    detail: str | None = None


@dataclass(frozen=True)
class OverviewData:
    """Everything `fleet/templates/ui/index.html` (Übersicht) renders. The
    one-sentence headline, the ordered inbox, and the unchanged
    building/site-map grouping -- a healthy apartment appears only in
    `property_groups`, never in `inbox` (brief: "Healthy apartments appear
    only in the map")."""

    headline: str
    inbox: list[InboxItem]
    property_groups: list[PropertyGroup]
    apartment_count: int
    # Phase-1 rebuild (draft design): everything below is derived from the
    # same data as above plus a few read-only storage queries -- see
    # `fleet.ui_portfolio`. `kind_counts` maps an inbox kind to its number
    # of items; `active_rollouts` feeds the "Updates" navigation badge.
    metrics: PortfolioMetrics
    kind_counts: dict[str, int]
    buildings: list[BuildingCard]
    activity: list[ActivityEntry]
    rollout: RolloutCard | None
    active_rollouts: int
    property_count: int
    tiles: list[ApartmentTile]


def _ansicht_href(apartment_id: str, ansicht: str) -> str:
    return f"{apartment_href(apartment_id)}?ansicht={ansicht}"


# One symbol per disorder, the same one the apartment page's notice uses.
_TILE_ICONS = {
    "alarm": "offline",
    "unreachable": "unplug",
    "stalled": "alert",
    "never_reported": "clock",
}


def _tile_item(tile: ApartmentTile) -> InboxItem:
    assert tile.status in _TILE_ICONS
    label = place_name(tile)
    since_text = tile.alarm_since_text if tile.status == _KIND_ALARM else tile.last_contact_text
    if tile.status == _KIND_UNREACHABLE:
        since_text = f"gemeldet {tile.last_contact_text}"
    if tile.status == _KIND_STALLED:
        since_text = tile.stalled_since_text
    return InboxItem(
        kind=tile.status,
        title=tile.status_label,
        subtitle=label,
        apartment_id=tile.apartment_id,
        since_text=since_text,
        action_label="Ansehen",
        action_href=_ansicht_href(tile.apartment_id, ansicht="ueberblick"),
        icon=_TILE_ICONS[tile.status],
        warn=tile.status == _KIND_NEVER_REPORTED,
    )


def _fault_item(task: FaultTask, names: dict[str, str]) -> InboxItem:
    return InboxItem(
        kind=_KIND_FAULT,
        title=task.kind_label,
        subtitle=" – ".join(
            filter(None, (names.get(task.apartment_id, task.apartment_id), task.zone))
        ),
        apartment_id=task.apartment_id,
        since_text=task.since_text,
        action_label="Ansehen und quittieren",
        action_permission=Permission.FAULTS_ACKNOWLEDGE,
        action_href=_ansicht_href(task.apartment_id, ansicht="ueberblick"),
        stale_hint=task.stale_hint,
        icon="alert",
    )


def _battery_item(task: BatteryTask, names: dict[str, str]) -> InboxItem:
    return InboxItem(
        kind=_KIND_BATTERY,
        title=ALARM_TEXTS[AlarmKind.BATTERY_LOW].title,
        subtitle=f"{names.get(task.apartment_id, task.apartment_id)} – {task.battery_percent} %",
        apartment_id=task.apartment_id,
        since_text=f"Stand {task.last_contact_text}",
        action_label="Ansehen",
        action_href=_ansicht_href(task.apartment_id, ansicht="ueberblick"),
        stale_hint=task.stale_hint,
        icon="battery",
        warn=True,
    )


def _weak_signal_item(task: WeakSignalTask, names: dict[str, str]) -> InboxItem:
    readings = []
    if task.worst_lqi is not None and (task.worst_lqi < WEAK_BELOW or not task.no_path):
        readings.append(f"LQI {task.worst_lqi}")
    if task.no_path:
        devices = "Gerät" if task.no_path == 1 else "Geräten"
        readings.append(f"Kein Pfad bei {task.no_path} {devices}")
    if not task.from_map:
        readings.append(f"Signal {task.worst_signal_quality} von 100")
    reading = " · ".join(readings)
    return InboxItem(
        kind=_KIND_WEAK_SIGNAL,
        title="Schwacher Funkempfang",
        subtitle=f"{names.get(task.apartment_id, task.apartment_id)} – {reading}",
        detail=ALARM_TEXTS[AlarmKind.SIGNAL_WEAK].on_page,
        apartment_id=task.apartment_id,
        since_text=f"Stand {task.last_contact_text}",
        action_label="Zigbee-Netz ansehen",
        action_href=task.apartment_href if task.from_map else "/ui/funk",
        stale_hint=task.stale_hint,
        icon="network",
        warn=True,
    )


def _update_item(task: UpdateTask, names: dict[str, str]) -> InboxItem:
    return InboxItem(
        kind=_KIND_UPDATE,
        title="Veraltete Protokollversion",
        subtitle=names.get(task.apartment_id, task.apartment_id),
        detail=(
            f"Programm auf der Basisstation {task.agent_version}, "
            f"thermoctl {task.thermoctl_version or 'unbekannt'}"
        ),
        apartment_id=task.apartment_id,
        since_text=None,
        action_label="Ansehen",
        action_href=_ansicht_href(task.apartment_id, ansicht="technik"),
        stale_hint=task.stale_hint,
        icon="update",
        warn=True,
    )


def _storage_wear_item(task: StorageWearTask, names: dict[str, str]) -> InboxItem:
    return InboxItem(
        kind=_KIND_STORAGE_WEAR,
        title=task.title,
        subtitle=names.get(task.apartment_id, task.apartment_id),
        detail=task.summary,
        apartment_id=task.apartment_id,
        since_text=None,
        action_label="Ansehen",
        # Straight to the panel, the technical tab is long (acceptance check B10).
        action_href=_ansicht_href(task.apartment_id, ansicht="technik") + "#speicher",
        stale_hint=task.stale_hint,
        icon="server",
        warn=not task.red,
    )


# Which row of the list already is about an open alarm. An open fault has its
# own rows (acknowledged ones stay off the list), "not reporting" its tile row.
# A control alarm can outlive its tile status (after a reboot the heartbeat
# cannot tell), then it gets a row here.
_ALARM_ROW_KINDS = {
    AlarmKind.THERMOCTL_UNREACHABLE: _KIND_UNREACHABLE,
    AlarmKind.CONTROL_STALLED: _KIND_STALLED,
    AlarmKind.BATTERY_LOW: _KIND_BATTERY,
    AlarmKind.SIGNAL_WEAK: _KIND_WEAK_SIGNAL,
    AlarmKind.DISK_FULL: _KIND_STORAGE_WEAR,
    AlarmKind.CLOCK_DRIFT: None,
    AlarmKind.VERSION_GAP: None,
}


def _add_alarm_items(
    inbox: list[InboxItem],
    storage: Storage,
    names: dict[str, str],
    now: datetime,
) -> None:
    """Every open alarm has a row under its own name: an existing row about the
    same thing is renamed, otherwise one is added."""

    for apartment_id, alarms in storage.get_open_other_alarms().items():
        if apartment_id not in names:  # out of operation
            continue
        for alarm in alarms:
            # A kind written by a newer release (rollback) still gets a row.
            kind = AlarmKind(alarm.kind) if alarm.kind in AlarmKind else None
            if kind is not None and kind not in _ALARM_ROW_KINDS:
                continue
            title = ALARM_TEXTS[kind].title if kind else STATUS_LABELS["alarm_open"]
            warn = kind is not None and urgency_of(kind) is Urgency.LOW
            for index, item in enumerate(inbox):
                if (
                    kind is None
                    or item.apartment_id != apartment_id
                    or item.kind != _ALARM_ROW_KINDS[kind]
                ):
                    continue
                # A storage row may be about wear or file system errors instead.
                if kind is AlarmKind.DISK_FULL and item.title != title:
                    continue
                inbox[index] = replace(item, title=title, warn=item.warn and warn)
                break
            else:
                inbox.append(
                    InboxItem(
                        kind=_KIND_OPEN_ALARM,
                        title=title,
                        subtitle=names[apartment_id],
                        detail=ALARM_TEXTS[kind].on_page if kind else None,
                        apartment_id=apartment_id,
                        since_text=f"seit {relative_duration(now, alarm.raised_at)}",
                        action_label="Ansehen",
                        action_href=_ansicht_href(apartment_id, ansicht="ueberblick"),
                        warn=warn,
                    )
                )


def _rollout_item(entry: RolloutListEntry) -> InboxItem:
    return InboxItem(
        kind=_KIND_ROLLOUT,
        title="Rollout wartet auf Entscheidung",
        subtitle=f"{entry.service_label} {entry.version}",
        since_text=f"seit {entry.created_text}" if entry.created_text else None,
        action_label="Ansehen und entscheiden",
        action_permission=Permission.ROLLOUTS_MANAGE,
        action_href=f"/ui/rollouts/{quote(entry.rollout_id, safe='')}",
        stale_hint=entry.stopped_reason,
        icon="update",
        warn=True,
    )


def _headline(inbox_count: int, apartment_count: int) -> str:
    if inbox_count == 0:
        return "Alles in Ordnung."
    if apartment_count == 1:
        return "1 Wohnung braucht Sie jetzt."
    return f"{apartment_count} Wohnungen brauchen Sie jetzt."


def build_overview(storage: Storage, now: datetime) -> OverviewData:
    """Builds the Übersicht's view model -- `now` is always injected by the
    caller (same pattern every other `fleet.ui_*` builder already uses), so
    tests control every age/threshold boundary without waiting on a real
    clock."""

    tiles = build_house_overview(storage, now)
    property_groups = group_tiles_by_property(tiles)
    task_overview: TaskOverview = build_task_overview(storage, now)
    rollouts = build_rollout_list(storage)

    names = {tile.apartment_id: place_name(tile) for tile in tiles}
    inbox: list[InboxItem] = []
    inbox.extend(_tile_item(tile) for tile in tiles if tile.status == _KIND_ALARM)
    inbox.extend(_tile_item(tile) for tile in tiles if tile.status == _KIND_UNREACHABLE)
    inbox.extend(_tile_item(tile) for tile in tiles if tile.status == _KIND_STALLED)
    inbox.extend(_fault_item(task, names) for task in task_overview.unconfirmed_faults)
    inbox.extend(_update_item(task, names) for task in task_overview.updates)
    inbox.extend(_battery_item(task, names) for task in task_overview.battery_rounds)
    inbox.extend(_weak_signal_item(task, names) for task in task_overview.weak_signals)
    inbox.extend(_storage_wear_item(task, names) for task in task_overview.storage_wear)
    # Only apartments in operation: others have no alarm to act on.
    _add_alarm_items(
        inbox,
        storage,
        {t.apartment_id: names[t.apartment_id] for t in tiles if t.status not in INACTIVE_STATUSES},
        now,
    )
    inbox.extend(_tile_item(tile) for tile in tiles if tile.status == _KIND_NEVER_REPORTED)
    inbox.extend(_rollout_item(entry) for entry in rollouts if entry.state == "stopped")
    # Red before amber, whatever the kind; the stable sort keeps the kind
    # order above within one colour. Without it a red "Datenbereich fast
    # voll" sat below an amber battery card (self-acceptance 3.12., card
    # 027AE586).
    inbox.sort(key=lambda item: item.warn)

    # "2 Wohnungen brauchen Sie" counts apartments, not inbox rows -- an
    # apartment with two overdue faults is still one apartment to visit,
    # not two. A rollout is not an apartment, so it never contributes to
    # this count (its own row still appears in the inbox).
    affected_apartments = {item.apartment_id for item in inbox if item.apartment_id is not None}

    kind_counts: dict[str, int] = {}
    for item in inbox:
        kind_counts[item.kind] = kind_counts.get(item.kind, 0) + 1

    return OverviewData(
        headline=_headline(len(inbox), len(affected_apartments)),
        inbox=inbox,
        property_groups=property_groups,
        apartment_count=len(tiles),
        metrics=build_metrics(
            tiles, property_groups, storage.latest_backup_at_by_apartment(), now
        ),
        kind_counts=kind_counts,
        buildings=build_building_cards(property_groups, inbox),
        activity=build_activity(storage, tiles, now),
        rollout=build_rollout_card(rollouts),
        active_rollouts=active_rollout_count([entry.state for entry in rollouts]),
        property_count=len(property_groups),
        tiles=tiles,
    )


__all__ = [
    "InboxItem",
    "OverviewData",
    "build_overview",
]


# -- alarm messages that did not get out (card B1C6A570) ----------------------------

# A cleared alarm never retries its raise message, so it must age out.
UNDELIVERED_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class UndeliveredAlarm:
    text: str
    href: str


def build_undelivered_alarms(storage: Storage, now: datetime) -> list[UndeliveredAlarm]:
    alarms = storage.list_undelivered_alarms(now - UNDELIVERED_WINDOW)
    if not alarms:
        return []
    properties = {entry.id: entry.name for entry in storage.list_properties()}
    names = {
        entry.id: " · ".join(
            filter(None, (entry.label or entry.id, properties.get(entry.property_id or 0)))
        )
        for entry in storage.list_apartments()
    }
    idle = storage.get_inactive_apartments()
    result: list[UndeliveredAlarm] = []
    for alarm in alarms:
        # Removed apartments have no page left to link to.
        if alarm.apartment_id in idle or alarm.apartment_id not in names:
            continue
        kind = ALARM_KIND_LABELS.get(alarm.kind, STATUS_LABELS["alarm_open"])
        if alarm.cleared_at is not None and alarm.raise_notified:
            kind = f"Entwarnung: {kind}"
        result.append(
            UndeliveredAlarm(
                text=f"{names[alarm.apartment_id]}: {kind}",
                href=_ansicht_href(alarm.apartment_id, ansicht="ueberblick") + "#alarms-heading",
            )
        )
    return result
