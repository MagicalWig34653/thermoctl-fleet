"""The heartbeat: `POST /v1/heartbeat`, every 120 s.

Field names and nesting taken literally from docs/specification.md section 5, so
that the example there serves unchanged as test data. What section 6 explicitly
does not transmit (room temperatures, setpoints, schedules, absence periods, tenant
data) deliberately does not appear here -- adding a field for that would be a
silent expansion of the privacy scope and does not belong in a model change that
"only" touches the scaffold.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

# Section 5: "the agent sends the buffered heartbeats (at most the last 240,
# i.e. eight hours) on next contact, in one batch". A module constant, not a
# model field -- the catch-up limit is not part of the wire contract of a
# single `Heartbeat`, it is a property of the buffer that produces a batch of
# them (`POST /v1/heartbeats`, P2.1b) and of the agent-side buffer that will
# fill it (P2.3, deferred).
MAX_CATCH_UP_HEARTBEATS = 240

# P6.3 (section 12's "Decided afterward", 2026-10-01: "Battery and signal per
# device may be transmitted: a list of device id, battery percent and signal
# quality only -- no device names ..., no measured values"). A Zigbee IEEE
# address, e.g. `0x00124b0012345678` -- 16 lowercase hex digits after the
# `0x` prefix, the opaque identifier Zigbee2MQTT already uses for every
# device on the network. Deliberately **not** a free-text identifier: a
# free-text field here would eventually carry a device's friendly name,
# exactly what the owner decision forbids ("they may contain room names").
# Refusing anything that does not match this pattern at the model boundary
# (not merely "by convention" in the agent) is what makes that forbidden
# case structurally unrepresentable, not just unlikely.
_DEVICE_ID_PATTERN = r"^0x[0-9a-f]{16}$"

# A generous upper bound on the number of Zigbee devices one apartment's
# network can have -- far more than a real installation needs (a handful of
# thermostats/sensors per zone), but still a hard cap on the payload size a
# heartbeat may carry, per the general "keep the wire contract bounded"
# principle every other list in this module already follows
# (`MAX_CATCH_UP_HEARTBEATS` above, `protocol.commands.LogExcerpt`'s own line
# cap, etc.).
MAX_PER_DEVICE_ENTRIES = 128

# Upper bound for every free-text heartbeat field (sim findings 22/23): a
# heartbeat carries a few hundred bytes, so a padded string is abuse, not data.
# Only a constraint on existing fields -- no field is added.
MAX_TEXT_LENGTH = 128


class FaultKind(StrEnum):
    """The six fault kinds thermoctl already knows today (section 5)."""

    SENSOR_FAULT = "sensor_fault"
    BRIDGE_FAULT = "bridge_fault"
    COMMAND_FAILURE = "command_failure"
    STUCK_SENSOR = "stuck_sensor"
    WINDOW_ALARM = "window_alarm"
    TENANT_REPORT = "tenant_report"


class OpenFault(BaseModel):
    kind: FaultKind
    since: datetime
    zone: str = Field(max_length=MAX_TEXT_LENGTH)


class ThermoctlState(BaseModel):
    # PROTOCOL_VERSION 15 (card 0DC50CB8): whatever the agent could not read is
    # `None`, never a made-up value. With `reachable=False` that is everything.
    version: str | None = Field(default=None, max_length=MAX_TEXT_LENGTH)
    reachable: bool
    # The three operating levels from thermoctl's README ("dry run", "armed
    # without restart", "armed and restarted") are not modeled there as a closed
    # enumeration -- hence deliberately free text here instead of an invented
    # enum. Whoever needs a fixed list defines it together with the thermoctl
    # counterpart (section 10).
    mode: str | None = Field(default=None, max_length=MAX_TEXT_LENGTH)


class ControlState(BaseModel):
    # `None`: no control decision yet (PROTOCOL_VERSION 15).
    last_decision: datetime | None = None
    zones: int = Field(ge=0)
    zones_with_heat_demand: int = Field(ge=0)
    zones_without_reading: int = Field(ge=0)


class PerDeviceState(BaseModel):
    """One Zigbee device's battery/signal reading (P6.3, section 12's
    "Decided afterward", 2026-10-01). **Only** these three fields -- no
    device name, no room, no measured value (temperature, humidity, ...).

    `model_config = ConfigDict(extra="forbid")` makes this a *structural*
    guarantee, not a convention an agent could accidentally violate: a
    heartbeat carrying `{"device_id": ..., "name": "Küche"}` is rejected by
    Pydantic at validation time (422), before any fleet code ever sees the
    extra field, let alone stores or renders it. Section 6 stays intact the
    same way `Heartbeat` itself already keeps it intact for every other
    field in this module.
    """

    model_config = ConfigDict(extra="forbid")

    device_id: str = Field(pattern=_DEVICE_ID_PATTERN)
    battery_percent: int | None = Field(default=None, ge=0, le=100)
    signal_quality: int | None = Field(default=None, ge=0, le=100)


class DeviceState(BaseModel):
    # Deliberately free text, no enum: the specification names "connected" only as
    # an example, not a closed list, for lack of a section 10 in thermoctl.
    zigbee_bridge: str = Field(max_length=MAX_TEXT_LENGTH)
    # `None`: no device reports it (PROTOCOL_VERSION 15).
    weakest_battery_percent: int | None = Field(default=None, ge=0, le=100)
    worst_signal_quality: int | None = Field(default=None, ge=0, le=100)
    silent_devices: int = Field(ge=0)
    # Optional (P2.3, the agent-side collector, is deferred -- an agent that
    # cannot yet fill this list simply omits it, same as any other
    # not-yet-implemented optional field in this protocol). Bounded by
    # `MAX_PER_DEVICE_ENTRIES` above. The aggregates above stay exactly as
    # they are -- this list is additive, not a replacement for them (a
    # fleet-wide "weakest battery" summary is still cheaper to read at a
    # glance than scanning a per-device list).
    per_device: list[PerDeviceState] = Field(
        default_factory=list, max_length=MAX_PER_DEVICE_ENTRIES
    )


class SystemState(BaseModel):
    # `None`: not readable on this device (PROTOCOL_VERSION 15).
    uptime_s: int | None = Field(default=None, ge=0)
    memory_free_percent: int | None = Field(default=None, ge=0, le=100)
    disk_free_percent: int | None = Field(default=None, ge=0, le=100)
    # Finite only (sim finding 24): NaN/inf would be stored as JSON `null` and
    # make the stored row unreadable.
    clock_drift_s: float | None = Field(default=None, allow_inf_nan=False)


class FleetPath(StrEnum):
    """Which of the two independent fleet addresses the agent currently uses
    (card B307C101)."""

    PRIMARY = "primary"
    FALLBACK = "fallback"


class PathState(StrEnum):
    """Result of the agent's own last checks of one path: `unknown` until the
    first check, then `ok` or `failing`."""

    OK = "ok"
    FAILING = "failing"
    UNKNOWN = "unknown"


class FleetPathReport(BaseModel):
    """Which fleet path the agent uses and how both paths look from the
    apartment (card B307C101: "state and active path visible in Fleet").
    `fallback` is `None` when the device has no second address configured.
    Only the path *role* is reported, never an address."""

    active: FleetPath
    primary: PathState
    fallback: PathState | None = None


class StorageMedium(StrEnum):
    """What the base station's system storage is (card 027AE586). Only
    `emmc` carries the JEDEC wear registers; an SD card or an SSD/NVMe
    (amd64 base stations) reports the host-side write counter at most."""

    EMMC = "emmc"
    SD = "sd"
    OTHER = "other"


class StorageReport(BaseModel):
    """eMMC wear telemetry (card 027AE586; thermoctl
    `docs/konzept-gateway-updates.md`, "Verschleißwerte als Telemetrie in
    Fleet"). Register levels and counters only, never a kernel message,
    path, serial number or model name (section 6, `extra="forbid"`).

    `life_time_a`/`life_time_b`: JEDEC `DEVICE_LIFE_TIME_EST_TYP_A/B`
    (EXT_CSD bytes 268/269), `1` = 0-10 % of the rated write cycles used up
    ... `10` = 90-100 %, `11` = exceeded. `None` when the module reports
    "not defined" (0x00) or a reserved value, or the medium is no eMMC.
    `pre_eol`: `PRE_EOL_INFO` (byte 267), `1` normal, `2` warning (80 % of
    the reserve blocks used), `3` urgent (90 %).
    `written_bytes_since_boot`: host-side write counter of the device
    (`/sys/block/<dev>/stat`), resets on reboot; Fleet forms the daily
    volume from consecutive heartbeats. `fs_errors`: ext4 error counter of
    the device's file systems. `data_free_percent`: free share of the
    `data` partition (`statvfs`, space available to unprivileged writers);
    `staging_used_bytes`: size of `data/staging`, where downloaded update
    bundles wait (thermoctl `docs/konzept-gateway-updates.md`: "Füllstand
    von data und Staging"). Both `None` when the agent could not read them."""

    model_config = ConfigDict(extra="forbid")

    medium: StorageMedium
    life_time_a: int | None = Field(default=None, ge=1, le=11)
    life_time_b: int | None = Field(default=None, ge=1, le=11)
    pre_eol: int | None = Field(default=None, ge=1, le=3)
    written_bytes_since_boot: int | None = Field(default=None, ge=0)
    fs_errors: int | None = Field(default=None, ge=0)
    data_free_percent: int | None = Field(default=None, ge=0, le=100)
    staging_used_bytes: int | None = Field(default=None, ge=0)


class Heartbeat(BaseModel):
    """A single heartbeat, as the agent sends it every 120 s.

    When catching up (section 5, "at most the last 240"), the agent sends several
    of these in one batch via `POST /v1/heartbeats` (P2.1b) -- a plain JSON list
    of this model, at least one and at most `MAX_CATCH_UP_HEARTBEATS` entries.

    `protocol_version` (section 18.2): the agent sends it with every heartbeat.
    Structurally, this model checks nothing against `PROTOCOL_VERSION` -- whether a
    reported version is "outdated" and the apartment is flagged accordingly is
    application logic of the fleet service (not yet implemented), not a validation
    rule here: "The fleet service accepts an older version as long as it
    understands its fields ... It does not reject it."
    """

    apartment: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    sent_at: datetime
    agent: str = Field(max_length=MAX_TEXT_LENGTH)
    protocol_version: int = Field(ge=1)
    thermoctl: ThermoctlState
    # `None` when thermoctl could not be read (PROTOCOL_VERSION 15).
    control: ControlState | None = None
    devices: DeviceState | None = None
    system: SystemState
    open_faults: list[OpenFault] = Field(default_factory=list)
    # PROTOCOL_VERSION 10 (card B307C101): additive, absent from older agents.
    fleet_path: FleetPathReport | None = None
    # PROTOCOL_VERSION 14 (card 027AE586): additive, absent from older agents.
    storage: StorageReport | None = None
