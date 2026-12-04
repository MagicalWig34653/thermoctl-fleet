""""Aufgaben" -- section 9's third view (P3.4/P3.4a): "what is due: battery
rounds, updates, unconfirmed faults -- the list people actually work from."

Builds the German-language view model `fleet/templates/ui/tasks.html`
renders, from `Storage.get_house_overview`'s raw per-apartment data
(`fleet/storage.py`) -- the same read P3.1's "Das Haus" already uses, reused
here rather than adding a second, near-duplicate storage query (the work
package's own instruction: "reuse P3.1's `get_house_overview` if it has what
you need"). Deliberately its own module, next to `fleet/ui_house.py`, not
folded into `fleet/ui_routes.py` (thin HTTP layer) or into `ui_house.py`
itself (a different view, its own sorting/grouping rules).

**P3.4a (project owner decision, 2026-09-26): a silent apartment keeps its
tasks, marked stale -- superseding P3.4's original exclusion below.** P3.4
excluded any apartment with a currently open "not reporting" alarm from
every group, reasoning that its last-known battery/fault/version values
were stale by definition and would duplicate the alarm already shown on
"Das Haus". In practice this made a real, still-applicable task (a weak
battery, an open fault) disappear from the one list people actually work
from the moment the apartment went silent -- exactly when a landlord
visiting to investigate the silence could also bring batteries or check the
fault. Decided instead: an apartment with an open "not reporting" alarm
**stays** in every task group its last known heartbeat still qualifies it
for, each such row carrying a `stale` flag, the age of the underlying
heartbeat, and how long the alarm has been open, rendered as a literal
German hint (`fleet/templates/ui/tasks.html`, e.g. "... Wohnung meldet sich
nicht"), not colour alone (accessibility). An apartment that has **never**
reported (`ApartmentOverview.latest is None`) stays excluded -- there is no
heartbeat to read a battery/fault/version value from in the first place, so
there is structurally nothing to compute a task from, not merely nothing
worth showing; this part of `_eligible` is unchanged from P3.4.

**Fault age for a stale row is still measured against `now`, not against
the heartbeat's own `received_at`** (`_fault_overdue`/`_fault_task` below,
unchanged from P3.4): section 8's "Fault open: ... longer than 2 h" is a
rule about how long the fault has been open in wall-clock time, not about
how fresh the report reading it came from is -- a fault that was already
9 h old at last contact and the apartment has been silent for another 3 h
since is 12 h open now, and showing it as merely "9 h" would understate
exactly the entry this group exists to surface. The heartbeat's own age is
carried separately (`stale_hint`, see below), so both numbers are visible
without conflating them.

**Sorting is unchanged; stale rows sort together with fresh ones, not
after them (decided while building this package).** For the battery round,
the percentage itself is the more useful ordering signal for someone
about to do a battery round -- a apartment at 3% that has since gone quiet
is not a *lower* priority than a fresh one at 15%, it is arguably a higher
one (nobody has been able to check on it since). Segregating stale rows to
the bottom would bury exactly the entries this decision was made to keep
visible. `stale` is therefore not part of any group's sort key, only a
per-row flag the template renders a hint from.

**Three thresholds, each a named constant citing its own row of section 8's
alarm table (`docs/specification.md`) -- no threshold invented beyond what
that table gives:**

- `BATTERY_LOW_PERCENT = 20` -- "Battery low: weakest cell under 20%".
- `FAULT_OPEN_THRESHOLD = timedelta(hours=2)` -- "Fault open: one of the six
  kinds, longer than 2 h".
- The "Updates" group uses `LatestHeartbeat.outdated` (P2.1, section 18.2)
  directly -- section 8's own "Version gap" row ("more than two versions
  behind") needs a notion of the *current* agent/thermoctl release this
  service does not have anywhere yet (there is no "latest known release"
  concept in `protocol/` or `fleet/storage.py`); inventing one here would be
  exactly the guess CLAUDE.md warns against. See `docs/STATUS.md`'s P3.4
  section for this and the other open points (fault acknowledgement, the
  version-gap reference).

**`silent_devices > 0` is deliberately left out of the "Batterierunde"
group** -- see `docs/STATUS.md`'s P3.4 section for why (short version: it is
a Zigbee-network signal, not a battery attribute, and section 8 gives it no
threshold or grouping of its own to reuse here).

**Section 6/9 stays out**, same guarantee as `fleet/ui_house.py`: no room
temperature, setpoint, schedule, or tenant data is read from a `Heartbeat`
here, and no event `titel`/`text` is read at all (not stored since P1.3).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from fleet.storage import ApartmentOverview, Storage
from fleet.storage_wear import WearLight, wear_light
from fleet.ui_house import FAULT_KIND_LABELS
from fleet.ui_storage_wear import wear_task_summary, wear_task_title
from fleet.ui_zigbee import STALE_AFTER, classify_lqi, weak_summary
from protocol.heartbeat import OpenFault

# Section 8: "Battery low: weakest cell under 20%, collected until the
# battery round" -- strictly under, matching the table's own wording.
BATTERY_LOW_PERCENT = 20

# Section 8: "Fault open: one of the six kinds, longer than 2 h" -- strictly
# longer than, matching the table's own wording (exactly 2 h is not yet
# "longer than").
FAULT_OPEN_THRESHOLD = timedelta(hours=2)

# Funkempfang (Karte "Zigbee-Netzkarte", Schritt Fleet). `worst_signal_quality`
# is thermoctl's own aggregate over all Zigbee devices of an apartment, 0-100
# (`protocol.heartbeat.DeviceState`) -- not a raw LQI. Specification section 8
# ("Signal quality dropping: worst value under 30") already names 30 as the
# value that is worth an alarm, so "weak" is strictly under 30. 30-49 is
# "borderline": still working, but one more wall away from a dropout, shown
# on the Funkempfang page only and deliberately *not* an inbox item (it would
# bury the real tasks). 50 and above is "good" and only counted.
SIGNAL_WEAK_BELOW = 30
SIGNAL_BORDERLINE_BELOW = 50


def classify_signal(worst_signal_quality: int) -> str:
    """`"weak"` (< 30), `"borderline"` (30-49) or `"good"` (>= 50)."""

    if worst_signal_quality < SIGNAL_WEAK_BELOW:
        return "weak"
    if worst_signal_quality < SIGNAL_BORDERLINE_BELOW:
        return "borderline"
    return "good"


def _naive_utc(value: datetime) -> datetime:
    """Mirrors `fleet.storage._naive_utc`/`fleet.ui_house._naive_utc` -- see
    either original for the reasoning (a small, private duplicate rather
    than importing a leading-underscore helper across module boundaries)."""

    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _relative_duration(now: datetime, moment: datetime) -> str:
    """Mirrors `fleet.ui_house._relative_duration` (same private-duplicate
    reasoning as `_naive_utc` above) -- `"< 1 Min."`, `"3 Min."`, `"2 Std."`,
    or `"5 Tagen"`, clamped to zero for a clock that moved backwards."""

    seconds = max((_naive_utc(now) - _naive_utc(moment)).total_seconds(), 0.0)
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


@dataclass(frozen=True)
class BatteryTask:
    apartment_id: str
    apartment_href: str
    battery_percent: int
    last_contact_text: str
    stale: bool
    stale_hint: str | None


@dataclass(frozen=True)
class WeakSignalTask:
    apartment_id: str
    apartment_href: str
    worst_signal_quality: int
    last_contact_text: str
    stale: bool
    stale_hint: str | None
    worst_lqi: int | None = None
    # Devices without a path to the coordinator (weak like in thermoctl).
    no_path: int = 0
    # The weak signal comes from the gateway's Zigbee map (link to it).
    from_map: bool = False


@dataclass(frozen=True)
class UpdateTask:
    apartment_id: str
    apartment_href: str
    agent_version: str
    thermoctl_version: str | None
    stale: bool
    stale_hint: str | None


@dataclass(frozen=True)
class FaultTask:
    apartment_id: str
    apartment_href: str
    kind_label: str
    zone: str
    since_text: str
    stale: bool
    stale_hint: str | None


@dataclass(frozen=True)
class StorageWearTask:
    """Card 027AE586: a gateway whose storage (wear, fill level, filesystem
    errors) is yellow or red."""

    apartment_id: str
    apartment_href: str
    red: bool
    title: str
    summary: str
    stale: bool
    stale_hint: str | None


@dataclass(frozen=True)
class TaskOverview:
    """Everything `fleet/templates/ui/tasks.html` renders -- three already
    sorted, already German-rendered lists, one per task kind. An empty list
    is rendered by the template as "Nichts fällig." (P3.1's "whoever has
    nothing to do sees a quiet surface", carried into this view too)."""

    battery_rounds: list[BatteryTask]
    updates: list[UpdateTask]
    unconfirmed_faults: list[FaultTask]
    weak_signals: list[WeakSignalTask] = field(default_factory=list)
    storage_wear: list[StorageWearTask] = field(default_factory=list)


def _apartment_href(apartment_id: str) -> str:
    """`/ui/apartments/{id}`, `id` URL-encoded as a path segment -- the work
    package's own requirement, so an apartment id containing `/` or other
    reserved characters does not corrupt the link. P3.2 builds the route
    itself; this module only ever builds the link text."""

    return f"/ui/apartments/{quote(apartment_id, safe='')}"


def _eligible(overview: ApartmentOverview) -> bool:
    """P3.4a: only "never reported" excludes an apartment now -- an open
    "not reporting" alarm no longer does (see this module's own docstring
    for the superseded P3.4 reasoning and the 2026-09-26 decision)."""

    return overview.latest is not None


def _stale_hint(now: datetime, overview: ApartmentOverview) -> str | None:
    """`None` for a fresh apartment. For one with a currently open "not
    reporting" alarm (P2.2), a literal German hint -- not colour alone
    (accessibility) -- carrying both the age of the heartbeat the row's
    value was read from and how long the alarm has been open, per the
    2026-09-26 decision (see this module's own docstring)."""

    if overview.open_alarm is None:
        return None
    assert overview.latest is not None  # _eligible already checked this
    heartbeat_age = _relative_duration(now, overview.latest.received_at)
    alarm_age = _relative_duration(now, overview.open_alarm.raised_at)
    return (
        f"Wohnung meldet sich nicht (seit {alarm_age}) – "
        f"Stand der letzten Meldung vor {heartbeat_age}"
    )


def _battery_task(overview: ApartmentOverview, now: datetime) -> BatteryTask | None:
    assert overview.latest is not None  # _eligible already checked this
    devices = overview.latest.heartbeat.devices
    battery_percent = devices.weakest_battery_percent if devices else None
    if battery_percent is None or battery_percent >= BATTERY_LOW_PERCENT:
        return None
    return BatteryTask(
        apartment_id=overview.apartment_id,
        apartment_href=_apartment_href(overview.apartment_id),
        battery_percent=battery_percent,
        last_contact_text=f"vor {_relative_duration(now, overview.latest.received_at)}",
        stale=overview.open_alarm is not None,
        stale_hint=_stale_hint(now, overview),
    )


def _weak_signal_task(overview: ApartmentOverview, now: datetime) -> WeakSignalTask | None:
    topology = overview.zigbee_topology
    if topology is not None:
        lqi = topology.worst_lqi
        no_path = weak_summary(topology).no_path
        lqi_weak = lqi is not None and classify_lqi(lqi) == "weak"
        if not lqi_weak and not no_path:
            return None
        stale = now - topology.taken_at > STALE_AFTER
        return WeakSignalTask(
            apartment_id=overview.apartment_id,
            apartment_href=_apartment_href(overview.apartment_id) + "#zigbee-netz",
            worst_signal_quality=round(lqi * 100 / 255) if lqi_weak and lqi is not None else 0,
            last_contact_text=f"vor {_relative_duration(now, topology.taken_at)}",
            stale=stale,
            stale_hint="Netzkarte ist veraltet" if stale else None,
            worst_lqi=lqi,
            no_path=no_path,
            from_map=True,
        )
    if not _eligible(overview) or overview.latest is None:
        return None
    devices = overview.latest.heartbeat.devices
    worst = devices.worst_signal_quality if devices else None
    if worst is None or classify_signal(worst) != "weak":
        return None
    return WeakSignalTask(
        apartment_id=overview.apartment_id,
        apartment_href=_apartment_href(overview.apartment_id),
        worst_signal_quality=worst,
        last_contact_text=f"vor {_relative_duration(now, overview.latest.received_at)}",
        stale=overview.open_alarm is not None,
        stale_hint=_stale_hint(now, overview),
    )


def _update_task(overview: ApartmentOverview, now: datetime) -> UpdateTask | None:
    assert overview.latest is not None  # _eligible already checked this
    if not overview.latest.outdated:
        return None
    heartbeat = overview.latest.heartbeat
    return UpdateTask(
        apartment_id=overview.apartment_id,
        apartment_href=_apartment_href(overview.apartment_id),
        agent_version=heartbeat.agent,
        thermoctl_version=heartbeat.thermoctl.version,
        stale=overview.open_alarm is not None,
        stale_hint=_stale_hint(now, overview),
    )


def _storage_wear_task(overview: ApartmentOverview, now: datetime) -> StorageWearTask | None:
    """From yellow on (concept: "Gelb erzeugt einen Eintrag im
    Aufgaben-Posteingang, ausdrücklich ohne automatische Wirkung am Gerät")."""

    assert overview.latest is not None  # _eligible already checked this
    report = overview.latest.heartbeat.storage
    light = wear_light(report)
    if report is None or light not in (WearLight.YELLOW, WearLight.RED):
        return None
    return StorageWearTask(
        apartment_id=overview.apartment_id,
        apartment_href=_apartment_href(overview.apartment_id),
        red=light is WearLight.RED,
        title=wear_task_title(report),
        summary=wear_task_summary(report),
        stale=overview.open_alarm is not None,
        stale_hint=_stale_hint(now, overview),
    )


def _fault_overdue(fault: OpenFault, now: datetime) -> bool:
    age = _naive_utc(now) - _naive_utc(fault.since)
    return age > FAULT_OPEN_THRESHOLD


def _is_acknowledged(
    overview: ApartmentOverview,
    fault: OpenFault,
    acknowledged_keys: frozenset[tuple[str, str, str, datetime]],
) -> bool:
    """`True` if this exact occurrence (P6.3 -- see
    `fleet.storage.FaultAcknowledgementRecord`'s own docstring for what
    "occurrence" means) was already acknowledged in the UI. A fault with
    the same `kind`/`zone` but a *different* `since` (i.e. it cleared and
    reopened) is a new occurrence and is never matched here, per the
    2026-10-01 owner decision ("if the same fault recurs, it shows
    again")."""

    return (
        overview.apartment_id,
        str(fault.kind),
        fault.zone,
        _naive_utc(fault.since),
    ) in acknowledged_keys


def _overdue_faults(
    overview: ApartmentOverview,
    now: datetime,
    acknowledged_keys: frozenset[tuple[str, str, str, datetime]],
) -> list[tuple[ApartmentOverview, OpenFault]]:
    assert overview.latest is not None  # _eligible already checked this
    return [
        (overview, fault)
        for fault in overview.latest.heartbeat.open_faults
        if _fault_overdue(fault, now) and not _is_acknowledged(overview, fault, acknowledged_keys)
    ]


def _fault_task(overview: ApartmentOverview, fault: OpenFault, now: datetime) -> FaultTask:
    # `since_text` is measured against `now`, not against the heartbeat's own
    # `received_at`, even for a stale row -- see this module's own docstring
    # ("Fault age for a stale row is still measured against `now`").
    return FaultTask(
        apartment_id=overview.apartment_id,
        apartment_href=_apartment_href(overview.apartment_id),
        kind_label=FAULT_KIND_LABELS[fault.kind],
        zone=fault.zone,
        since_text=f"seit {_relative_duration(now, fault.since)}",
        stale=overview.open_alarm is not None,
        stale_hint=_stale_hint(now, overview),
    )


def build_task_overview(storage: Storage, now: datetime) -> TaskOverview:
    """`Storage.get_house_overview` plus P3.4's three groupings and German
    rendering, in one call for `fleet/ui_routes.py::tasks` -- `now` is
    always injected by the caller (same pattern as `fleet/alarms.py`/
    `fleet/ui_house.py`), so tests control battery-round/fault-age
    boundaries exactly, without waiting on a real clock."""

    overviews = storage.get_house_overview(include_zigbee=True)
    eligible = [overview for overview in overviews if _eligible(overview)]
    acknowledged_keys = frozenset(storage.list_all_fault_acknowledgement_keys())

    battery_rounds = sorted(
        (task for task in (_battery_task(overview, now) for overview in eligible) if task),
        key=lambda task: (task.battery_percent, task.apartment_id),
    )
    updates = sorted(
        (task for task in (_update_task(overview, now) for overview in eligible) if task),
        key=lambda task: task.apartment_id,
    )
    overdue_faults = sorted(
        (
            pair
            for overview in eligible
            for pair in _overdue_faults(overview, now, acknowledged_keys)
        ),
        # Oldest (longest still open) first -- the same "worst first" reading
        # `fleet/ui_house.py` already applies to open faults on "Das Haus",
        # here read as "longest overdue" rather than "most faults". Sorted
        # on the actual `since` timestamp, not the rendered text (a string
        # like "3 Std." does not sort correctly against "50 Min.").
        key=lambda pair: (_naive_utc(pair[1].since), pair[0].apartment_id, pair[1].zone),
    )
    unconfirmed_faults = [
        _fault_task(overview, fault, now) for overview, fault in overdue_faults
    ]
    weak_signals = sorted(
        (task for task in (_weak_signal_task(overview, now) for overview in overviews) if task),
        key=lambda task: (task.worst_signal_quality, task.apartment_id),
    )
    storage_wear = sorted(
        (task for task in (_storage_wear_task(overview, now) for overview in eligible) if task),
        key=lambda task: (not task.red, task.apartment_id),
    )
    return TaskOverview(
        storage_wear=storage_wear,
        weak_signals=weak_signals,
        battery_rounds=battery_rounds,
        updates=updates,
        unconfirmed_faults=unconfirmed_faults,
    )


__all__ = [
    "BATTERY_LOW_PERCENT",
    "FAULT_OPEN_THRESHOLD",
    "SIGNAL_BORDERLINE_BELOW",
    "SIGNAL_WEAK_BELOW",
    "BatteryTask",
    "FaultTask",
    "StorageWearTask",
    "TaskOverview",
    "UpdateTask",
    "WeakSignalTask",
    "build_task_overview",
    "classify_signal",
]
