""""Funkempfang" -- which apartments have weak Zigbee reception, weakest first
(card "Zigbee-Netzkarte", step Fleet).

Built **only** from fields every heartbeat already carries
(`devices.worst_signal_quality`, 0-100, and the optional
`devices.per_device[].signal_quality` -- anonymous `device_id` plus a number).
No protocol change, no new field, no command, no device name or room
(specification section 6): the page names apartments the same way every
other fleet page does, never a device.

Thresholds and their reasoning live in `fleet.ui_tasks`
(`SIGNAL_WEAK_BELOW`, `SIGNAL_BORDERLINE_BELOW`), next to the inbox rule that
uses the same "weak" limit -- one definition for the page and the inbox.

An apartment that never reported has no value at all: it is listed apart
under "keine Angabe", not mixed into the ranking. An apartment with an open
"not reporting" alarm keeps its last value in the ranking, marked with the
same stale hint the Aufgaben rows use.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from fleet.storage import ApartmentOverview
from fleet.ui_tasks import (
    SIGNAL_WEAK_BELOW,
    _apartment_href,
    _relative_duration,
    _stale_hint,
    classify_signal,
)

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


@dataclass(frozen=True)
class UnknownRow:
    apartment_id: str
    href: str
    label: str | None
    property_name: str | None
    floor: str | None


@dataclass(frozen=True)
class SignalView:
    rows: list[SignalRow]  # weak and borderline, weakest first
    unknown_rows: list[UnknownRow]  # never reported: "keine Angabe"
    good_count: int
    weak_count: int
    borderline_count: int
    apartment_count: int


def _row(overview: ApartmentOverview, now: datetime) -> SignalRow:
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
    good = 0
    for overview in overviews:
        if overview.latest is None:
            unknown.append(
                UnknownRow(
                    apartment_id=overview.apartment_id,
                    href=_apartment_href(overview.apartment_id),
                    label=overview.label,
                    property_name=overview.property_name,
                    floor=overview.floor,
                )
            )
            continue
        row = _row(overview, now)
        if row.level == "good":
            good += 1
        else:
            ranked.append(row)
    ranked.sort(key=lambda row: (row.worst_signal_quality, row.apartment_id))
    unknown.sort(key=lambda row: row.apartment_id)
    return SignalView(
        rows=ranked,
        unknown_rows=unknown,
        good_count=good,
        weak_count=sum(1 for row in ranked if row.level == "weak"),
        borderline_count=sum(1 for row in ranked if row.level == "borderline"),
        apartment_count=len(overviews),
    )


__all__ = ["SignalRow", "SignalView", "UnknownRow", "build_signal_view"]
