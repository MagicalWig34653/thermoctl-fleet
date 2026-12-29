"""Zigbee reception overview per apartment.

Graded (weak/borderline/good) by one measure only: the LQI of the base station's
Zigbee map, like thermoctl. The earlier measure (`devices.worst_signal_quality`,
0-100 from the heartbeat) is not comparable to LQI and grades nothing here; an
apartment that reports without a map is listed under "Ohne Netzkarte" with that
raw value, marked only where it is under the alarm limit of specification
section 8, which still raises the inbox item linking to this page.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime

from fleet.storage import ApartmentOverview
from fleet.ui_format import relative_duration
from fleet.ui_house import awaits_report
from fleet.ui_inventory import apartment_href
from fleet.ui_tasks import (
    SIGNAL_WEAK_BELOW,
    _stale_hint,
)
from fleet.ui_zigbee import STALE_AFTER, classify_lqi, weak_summary

_LEVEL_LABELS = {"weak": "Schwach", "borderline": "Mittel", "good": "Gut"}


@dataclass(frozen=True)
class SignalRow:
    apartment_id: str
    href: str
    label: str | None
    property_name: str | None
    floor: str | None
    level: str
    level_label: str
    last_contact_text: str
    stale_hint: str | None
    devices_below: int
    devices_measured: int
    # `None` only when the map's single weak sign is a device without a path.
    worst_lqi: int | None
    # Devices the map shows without a path to the coordinator; they count as weak.
    no_path: int = 0


@dataclass(frozen=True)
class UnknownRow:
    apartment_id: str
    href: str
    label: str | None
    property_name: str | None
    floor: str | None
    # No heartbeat and no map ever: the setup is the cause, not the map setting.
    never_reported: bool = False
    # Just after a tenant change: missing data is expected.
    awaiting_report: bool = False
    # Only under "Ohne Netzkarte": the earlier measure as a raw value, and whether it
    # is under the alarm limit of specification section 8 (no grade of its own).
    signal_quality: int | None = None
    signal_alarm: bool = False
    # Only under "Ohne Netzkarte" with an open "not reporting" alarm: the inbox's
    # words plus the age of the heartbeat the raw value is from, so an old value is
    # not read as a current finding.
    stale_hint: str | None = None


@dataclass(frozen=True)
class SignalView:
    rows: list[SignalRow]  # every apartment graded by its map, weakest first
    unknown_rows: list[UnknownRow]  # no values at all: "keine Angabe"
    good_count: int
    weak_count: int
    borderline_count: int
    apartment_count: int
    # Base stations that report but have sent no map: not graded, listed by name with
    # the earlier measure, and only they get the hint to switch the map on.
    without_map: list[UnknownRow] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """The headline: every number is a count of rows in the table or in the
        section of the same name below it."""

        parts: list[str] = []
        if self.rows:
            if self.weak_count or self.borderline_count:
                parts.append(f"{self.weak_count} schwach")
                parts.append(f"{self.borderline_count} mittel")
            else:
                parts.append("Kein schwacher Empfang")
            parts.append(f"{self.good_count} gut")
        if self.without_map:
            parts.append(f"{len(self.without_map)} ohne Netzkarte")
        if self.unknown_rows:
            parts.append(f"{len(self.unknown_rows)} keine Angabe")
        return " · ".join(parts) or "Noch keine Messwerte"


def _row(overview: ApartmentOverview, now: datetime) -> SignalRow | None:
    report = overview.zigbee_topology
    if report is None:
        return None
    lqi = report.worst_lqi
    summary = weak_summary(report)
    if lqi is None and not summary.no_path:
        return None
    level = "weak" if summary.no_path else classify_lqi(lqi if lqi is not None else 0)
    return SignalRow(
        apartment_id=overview.apartment_id,
        href=apartment_href(overview.apartment_id) + "#zigbee-netz",
        label=overview.label,
        property_name=overview.property_name,
        floor=overview.floor,
        level=level,
        level_label=_LEVEL_LABELS[level],
        last_contact_text=f"vor {relative_duration(now, report.taken_at)}",
        stale_hint="Netzkarte ist veraltet" if now - report.taken_at > STALE_AFTER else None,
        devices_below=summary.weak,
        devices_measured=summary.devices,
        worst_lqi=lqi,
        no_path=summary.no_path,
    )


def build_signal_view(overviews: list[ApartmentOverview], now: datetime) -> SignalView:
    """`overviews` is `Storage.get_house_overview(include_zigbee=True)`; `now` is
    injected by the caller like in every other `fleet.ui_*` builder."""

    overviews = [o for o in overviews if o.inactive is None]
    ranked: list[SignalRow] = []
    unknown: list[UnknownRow] = []
    without_map: list[UnknownRow] = []
    for overview in overviews:
        entry = UnknownRow(
            apartment_id=overview.apartment_id,
            href=apartment_href(overview.apartment_id),
            label=overview.label,
            property_name=overview.property_name,
            floor=overview.floor,
            never_reported=overview.latest is None and overview.zigbee_topology is None,
            awaiting_report=overview.latest is None
            and awaits_report(overview.tenant_changed_at, now),
        )
        if overview.zigbee_topology is None and overview.latest is not None:
            devices = overview.latest.heartbeat.devices
            worst = devices.worst_signal_quality if devices else None
            without_map.append(replace(
                entry, signal_quality=worst,
                signal_alarm=worst is not None and worst < SIGNAL_WEAK_BELOW,
                stale_hint=_stale_hint(now, overview),
            ))
            continue
        row = _row(overview, now)
        if row is None:
            unknown.append(entry)
        else:
            ranked.append(row)
    ranked.sort(key=lambda row: (
        -row.no_path,
        row.worst_lqi if row.worst_lqi is not None else 0,
        row.apartment_id,
    ))
    unknown.sort(key=lambda row: row.apartment_id)
    without_map.sort(key=lambda row: (row.signal_quality or 0, row.apartment_id))
    return SignalView(
        rows=ranked,
        unknown_rows=unknown,
        good_count=sum(1 for row in ranked if row.level == "good"),
        weak_count=sum(1 for row in ranked if row.level == "weak"),
        borderline_count=sum(1 for row in ranked if row.level == "borderline"),
        apartment_count=len(overviews),
        without_map=without_map,
    )


__all__ = ["SignalRow", "SignalView", "UnknownRow", "build_signal_view"]
