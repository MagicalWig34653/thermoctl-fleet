"""Zigbee reception overview per apartment."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from fleet.storage import ApartmentOverview
from fleet.ui_tasks import (
    SIGNAL_WEAK_BELOW,
    _apartment_href,
    _relative_duration,
    _stale_hint,
    classify_signal,
)
from fleet.ui_zigbee import STALE_AFTER, classify_lqi, weak_summary

_LEVEL_LABELS = {"weak": "Schwach", "borderline": "Grenzwertig", "good": "Gut"}


@dataclass(frozen=True)
class SignalRow:
    apartment_id: str
    href: str
    label: str | None
    property_name: str | None
    floor: str | None
    worst_signal_quality: int
    level: str
    level_label: str
    last_contact_text: str
    stale_hint: str | None
    # Only when the heartbeat carried per-device values: how many of the
    # `devices_measured` devices are under the weak limit. `None` = unknown.
    devices_below: int | None
    devices_measured: int | None
    worst_lqi: int | None = None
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


@dataclass(frozen=True)
class SignalView:
    rows: list[SignalRow]  # weak and borderline, weakest first
    unknown_rows: list[UnknownRow]  # no values at all: "keine Angabe"
    good_count: int
    weak_count: int
    borderline_count: int
    apartment_count: int
    # Base stations that report but have sent no map: their row shows the earlier
    # measure (or counts as good), and only they get the hint to switch the map on,
    # listed by name so the operator knows where.
    without_map: list[UnknownRow] = field(default_factory=list)


def _row(overview: ApartmentOverview, now: datetime) -> SignalRow | None:
    report = overview.zigbee_topology
    if report is not None:
        lqi = report.worst_lqi
        summary = weak_summary(report)
        if lqi is None and not summary.no_path:
            return None
        level = "weak" if summary.no_path else classify_lqi(lqi if lqi is not None else 0)
        return SignalRow(
            apartment_id=overview.apartment_id,
            href=_apartment_href(overview.apartment_id) + "#zigbee-netz",
            label=overview.label,
            property_name=overview.property_name,
            floor=overview.floor,
            worst_signal_quality=round(lqi * 100 / 255) if lqi is not None else 0,
            level=level,
            level_label="Mittel" if level == "borderline" else _LEVEL_LABELS[level],
            last_contact_text=f"vor {_relative_duration(now, report.taken_at)}",
            stale_hint="Netzkarte ist veraltet" if now - report.taken_at > STALE_AFTER else None,
            devices_below=summary.weak,
            devices_measured=summary.devices,
            worst_lqi=lqi,
            no_path=summary.no_path,
        )
    if overview.latest is None:
        return None
    assert overview.latest is not None
    devices = overview.latest.heartbeat.devices
    worst = devices.worst_signal_quality
    values = [d.signal_quality for d in devices.per_device if d.signal_quality is not None]
    level = classify_signal(worst)
    return SignalRow(
        apartment_id=overview.apartment_id,
        href=_apartment_href(overview.apartment_id),
        label=overview.label,
        property_name=overview.property_name,
        floor=overview.floor,
        worst_signal_quality=worst,
        level=level,
        level_label=_LEVEL_LABELS[level],
        last_contact_text=f"vor {_relative_duration(now, overview.latest.received_at)}",
        stale_hint=_stale_hint(now, overview),
        devices_below=sum(1 for v in values if v < SIGNAL_WEAK_BELOW) if values else None,
        devices_measured=len(values) if values else None,
    )


def build_signal_view(overviews: list[ApartmentOverview], now: datetime) -> SignalView:
    """`overviews` is `Storage.get_house_overview()`; `now` is injected by the
    caller like in every other `fleet.ui_*` builder."""

    ranked: list[SignalRow] = []
    unknown: list[UnknownRow] = []
    without_map: list[UnknownRow] = []
    good = 0
    for overview in overviews:
        entry = UnknownRow(
            apartment_id=overview.apartment_id,
            href=_apartment_href(overview.apartment_id),
            label=overview.label,
            property_name=overview.property_name,
            floor=overview.floor,
            never_reported=overview.latest is None and overview.zigbee_topology is None,
        )
        if overview.latest is not None and overview.zigbee_topology is None:
            without_map.append(entry)
        row = _row(overview, now)
        if row is None:
            unknown.append(entry)
            continue
        if row.level == "good":
            good += 1
        else:
            ranked.append(row)
    ranked.sort(key=lambda row: (
        -row.no_path,
        row.worst_lqi if row.worst_lqi is not None else row.worst_signal_quality * 255 / 100,
        row.apartment_id,
    ))
    unknown.sort(key=lambda row: row.apartment_id)
    without_map.sort(key=lambda row: row.apartment_id)
    return SignalView(
        rows=ranked,
        unknown_rows=unknown,
        good_count=good,
        weak_count=sum(1 for row in ranked if row.level == "weak"),
        borderline_count=sum(1 for row in ranked if row.level == "borderline"),
        apartment_count=len(overviews),
        without_map=without_map,
    )


__all__ = ["SignalRow", "SignalView", "UnknownRow", "build_signal_view"]
