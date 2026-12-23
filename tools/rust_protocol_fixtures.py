"""Conformance fixtures for the Rust port of `protocol/` (card D17F92A0).

`--write` runs the real pydantic models and writes what they accept, dump and
reject to `rust/fixtures/protocol/<module>.json`; `--check` fails when those
files no longer match. All data is synthetic.

Large values are stored compactly and expanded by both readers:
`{"$str": [char, n]}`, `{"$list": [item, n]}` (`{"$i": k}` inside `item` is the
index plus `k`, `"{i}"` inside a string is the index) and `{"$pairs": n}`
(`n` distinct Zigbee links).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import itertools
import json
import sys
import tokenize
import typing
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OUTPUT = ROOT / "rust" / "fixtures" / "protocol"
# Removed from the product (owner decision), so deliberately not ported.
SKIPPED_MODULES = {"__init__", "certificate_fingerprint"}
PIN_FIELDS = ("certificate_fingerprint", "fallback_certificate_fingerprint")

HEX32 = "0123456789abcdef" * 2
DIGEST = "sha256:" + "ab" * 32
WHEN = "2026-01-02T03:04:05Z"
LATER = "2026-01-02T04:04:05Z"
SERVICE = {"image": "registry.example/thermoctl", "version": "1.0.0", "digest": DIGEST}
SERVICES = dict.fromkeys(("thermoctl", "zigbee2mqtt", "mosquitto", "agent"), SERVICE)
WINDOW = {"from_": "02:00", "until": "04:00", "not_below_outdoor_temp_c": 5.0}
DESIRED = {"revision": 1, "services": SERVICES, "window": WINDOW}
GRANT = {
    "grant_id": HEX32,
    "apartment_id": "house1-a01",
    "classes": ["see"],
    "person": "Synthetic Person",
    "reason": "synthetic reason",
    "not_before": WHEN,
    "expires_at": LATER,
}
SIGNED = {"payload": json.dumps(GRANT), "signature": "A" * 86}
THERMOCTL = {"version": "1.0.0", "reachable": True, "mode": "dry run"}
CONTROL = {"zones": 3, "zones_with_heat_demand": 1, "zones_without_reading": 0}
DEVICE_ID = "0x00124b0012345678"
DEVICES = {"zigbee_bridge": "connected", "silent_devices": 0}
HEARTBEAT = {
    "apartment": "house1-a01",
    "sent_at": WHEN,
    "agent": "1.0.0",
    "protocol_version": 17,
    "thermoctl": THERMOCTL,
    "control": CONTROL,
    "devices": DEVICES,
    "system": {},
}
NODE = {"role": "router", "depth": 1, "lqi": 100}
COORDINATOR = {"role": "coordinator", "depth": 0, "lqi": None}
CHECK = {"name": "fleet_dns", "ok": True}
PUBLIC_KEY = "A" * 43

BASES: dict[str, dict[str, Any]] = {
    "backups.BackupUploadAccepted": {
        "id": "b1",
        "kind": "device_config",
        "received_at": WHEN,
        "size_bytes": 10,
        "content_hash": "a" * 64,
    },
    "commands.Command": {
        "id": "c1",
        "command": "fetch_logs",
        "expires_at": WHEN,
        "protocol_version": 17,
    },
    "commands.CommandResult": {"id": "c1", "successful": True, "duration_s": 1.5},
    "commands.LogExcerpt": {
        "command_id": "c1",
        "lines": ["line"],
        "dropped_lines": 0,
        "source": "thermoctl",
        "captured_at": WHEN,
    },
    "desired_state.ServiceState": SERVICE,
    "desired_state.Services": SERVICES,
    "desired_state.UpdateWindow": WINDOW,
    "desired_state.Z2mExternalConfig": {"host": "broker.example"},
    "desired_state.DesiredState": DESIRED,
    "desired_state.DesiredStateEvent": {"desired_state": DESIRED, "pilot_mode": False},
    "desired_state.DesiredStateOutcomeReport": {"revision": 1, "successful": True, "reason": "ok"},
    "diagnostics.DiagnosticBundleUploadAccepted": {
        "id": "d1",
        "command_id": "c1",
        "received_at": WHEN,
        "size_bytes": 10,
        "content_hash": "a" * 64,
    },
    "events.Event": {"schluessel": "fenster:1", "schwere": "stoerung", "titel": "t", "text": "x"},
    "events.FaultEvent": {"key": "fenster:1", "timestamp": WHEN, "message": "m"},
    "external.ExternalPairRequest": {
        "pairing_code": "ABCD-EFGH-JK23",
        "thermoctl_version": "1.0.0",
        "platform": "home_assistant",
    },
    "external.ExternalPairAccepted": {"instance_id": 1, "token": "synthetic"},
    "external.ExternalStatusReport": {
        "thermoctl_version": "1.0.0",
        "platform": "standalone",
        "health": "ok",
        "room_count": 3,
    },
    "external.ExternalBackupRequestState": {"requested": True},
    "external.ExternalBackupAccepted": {
        "id": "b1",
        "received_at": WHEN,
        "size_bytes": 10,
        "content_hash": "a" * 64,
    },
    "heartbeat.OpenFault": {"kind": "sensor_fault", "since": WHEN, "zone": "1"},
    "heartbeat.ThermoctlState": THERMOCTL,
    "heartbeat.ControlState": CONTROL,
    "heartbeat.PerDeviceState": {"device_id": DEVICE_ID},
    "heartbeat.DeviceState": {**DEVICES, "per_device": [{"device_id": DEVICE_ID}]},
    "heartbeat.SystemState": {},
    "heartbeat.FleetPathReport": {"active": "primary", "primary": "ok"},
    "heartbeat.StorageReport": {"medium": "emmc"},
    "heartbeat.Heartbeat": HEARTBEAT,
    "inventory.Property": {"name": "Synthetic House", "address": "synthetic address"},
    "inventory.Apartment": {
        "id": "house1-a01",
        "label": "A01",
        "state": "vacant",
        "heating_circuits": 2,
    },
    "inventory.Device": {
        "id": "serial-1",
        "model": "Pi 5",
        "acquisition_date": "2026-01-02",
        "public_key_fingerprint": "synthetic",
        "image_version": "1",
        "watchdog_version": "1",
        "state": "registered",
    },
    "inventory.Assignment": {
        "device_id": "serial-1",
        "apartment_id": "house1-a01",
        "from_": WHEN,
        "reason": "synthetic",
    },
    "maintenance.MaintenanceGrant": GRANT,
    "maintenance.SignedGrant": SIGNED,
    "maintenance.MaintenanceRequest": {
        "request_id": HEX32,
        "expires_at": WHEN,
        "tool": "system_status",
        "grant": SIGNED,
    },
    "maintenance.ServiceState": {"name": "agent", "present": True},
    "maintenance.ServicesOutput": {"services": [{"name": "agent", "present": True}]},
    "maintenance.SystemStatusOutput": {
        "agent_version": "1.0.0",
        "clock_utc": WHEN,
        "clock_plausible": True,
        "rtc_present": False,
    },
    "maintenance.NetworkInterface": {"kind": "ethernet", "up": True},
    "maintenance.NetworkOutput": {"interfaces": [], "default_route": True, "dns_servers": 1},
    "maintenance.ZigbeeNode": {"number": 0, "role": "coordinator"},
    "maintenance.ZigbeeOutput": {
        "snapshot_taken_at": WHEN,
        "coordinator_present": True,
        "routers": 1,
        "end_devices": 0,
        "weak_links": 0,
        "nodes": [{"number": 0, "role": "coordinator"}],
    },
    "maintenance.LogsOutput": {"source": "thermoctl", "lines": ["line"], "dropped_lines": 0},
    "maintenance.CheckItem": CHECK,
    "maintenance.CheckOutput": {"kind": "self_test", "checks": [CHECK]},
    "maintenance.ShellOutput": {
        "exit_code": 0,
        "timed_out": False,
        "truncated": False,
        "duration_ms": 5,
        "output": "out",
    },
    "maintenance.ControlProbeOutput": {"accepted": True, "rejection": None, "ends_at": WHEN},
    "maintenance.ControlProbeStatusOutput": {
        "outputs": [1],
        "active_output": None,
        "active_until": None,
        "last_switch": None,
    },
    "maintenance.MaintenanceResult": {"request_id": HEX32, "ok": True},
    "registration.AgentRegistrationFile": {
        "fleet_address": "https://fleet.example/api",
        "registration_code": "synthetic-code",
    },
    "registration.RegistrationRequest": {
        "registration_code": "synthetic-code",
        "public_key": PUBLIC_KEY,
    },
    "registration.RegistrationConfirmation": {"verification_code": "0000-0000"},
    "registration.RegistrationAccepted": {"registration_id": "r1"},
    "registration.TokenChallenge": {"nonce": "A" * 43, "expires_at": WHEN},
    "registration.TokenRequest": {"nonce": "A" * 43, "signature": "A" * 86},
    "registration.TokenIssued": {"token": "synthetic"},
    "restore.AgeRecipientReport": {"recipient": "age1synthetic"},
    "restore.PendingRestore": {
        "key_block_b64": "AAAA",
        "operational_backup_id": "b1",
        "operational_data_b64": "AAAA",
    },
    "restore.RestoreResult": {"success": True, "detail": "ok"},
    "zigbee_topology.TopologyNode": NODE,
    "zigbee_topology.TopologyLink": {"source": 0, "target": 1, "lqi": 100},
    "zigbee_topology.ZigbeeTopology": {
        "taken_at": WHEN,
        "nodes": [COORDINATOR, NODE],
        "links": [{"source": 0, "target": 1, "lqi": 100}],
    },
}


def with_(model: str, **changes: Any) -> dict[str, Any]:
    return {**BASES[model], **changes}


def extra_cases() -> dict[str, dict[str, Any]]:
    """Validator borders that the per-field sweep cannot derive."""

    z2m = "desired_state.Z2mExternalConfig"
    request = "maintenance.MaintenanceRequest"
    grant = "maintenance.MaintenanceGrant"
    agent_file = "registration.AgentRegistrationFile"
    registration = "registration.RegistrationRequest"
    cases: dict[str, dict[str, Any]] = {}

    def add(model: str, field: str, *values: Any) -> None:
        for value in values:
            label = f"{field}={json.dumps(value, ensure_ascii=True)[:80]}"
            cases.setdefault(model, {})[label] = with_(model, **{field: value})

    def whole(model: str, name: str, value: Any) -> None:
        cases.setdefault(model, {})[name] = value

    add(
        z2m,
        "host",
        "",
        "10.0.0.1",
        "::1",
        "fe80::1%eth0",
        "fe80::1%",
        "[::1]",
        "a.b-c.d",
        "-a",
        "a-",
        "a..b",
        "a b",
        "host:1883",
        "a_b",
        "010.0.0.1",
        "a.",
        "ü.example",
        "a" * 63,
        "a" * 64,
        ".".join(["a" * 63] * 3 + ["a" * 61]),
        ".".join(["a" * 63] * 3 + ["a" * 62]),
    )
    for field in ("ca_cert", "password_file"):
        add(z2m, field, "/a", "a", "/a/../b", "/a/..b", "/..", "/a\n", "/a\x7f", "/" + "é" * 254,
            "/" + "é" * 255)
    for field in ("username", "client_id"):
        add(z2m, field, "a b", "a\tb", "a\x00", "a\x7f", "a\x80")
    add(z2m, "base_topic", "a/b", "a//b", "/a", "a/", "a#", "a+", "a b", "a\n", "é/ß")
    add(z2m, "devices", ["a", "b"], ["a", "a"], [""], ["a\n"], ["é" * 128], ["é" * 129], [1])
    add(z2m, "password", "synthetic")
    off = {"host": ""}
    for field, value in {
        "port": 1884, "tls": True, "ca_cert": "/a", "username": "u", "password_file": "/a",
        "client_id": "c", "base_topic": "x", "devices": ["a"], "allow_switching": True,
    }.items():
        whole(z2m, f"off_with_{field}", {**off, field: value})
    whole(z2m, "off_with_explicit_defaults", {**off, "port": 1883, "tls": False, "devices": []})

    add("desired_state.ServiceState", "digest", "sha256:" + "a" * 63, "sha256:" + "a" * 65,
        "sha256:" + "A" * 64, "sha512:" + "a" * 64, DIGEST + "\n", " " + DIGEST)
    add("external.ExternalPairRequest", "pairing_code", "abcd efgh jk23", "ABCDEFGHJK23",
        "ABCD\tEFGH\nJK23", "ABCD\u00a0EFGH\u2003JK23", "ABCD\x1cEFGH\x1fJK23",
        "ABCD_EFGH_JK23", "ABCD-EFGH-JK2", "ABCD-EFGH-JK234", "ABCD-EFGH-JK20",
        "ABCD-EFGH-JK2O", "ABCD-EFGH-JK2I", "ABCD-EFGH-JK21", "ABCD-EFGH-JK\u017f")
    add("heartbeat.PerDeviceState", "device_id", "0x" + "0" * 15, "0x" + "0" * 17,
        "0x" + "A" * 16, "0X" + "a" * 16, DEVICE_ID + "\n", "Kitchen")
    add("heartbeat.PerDeviceState", "name", "Kitchen")

    for name in ("grant_id",):
        add(grant, name, "a" * 31, "a" * 33, "A" * 32, "g" * 32, HEX32 + "\n")
    add(grant, "classes", ["see", "check"], ["see", "see"], ["shell"], ["shell", "see"],
        ["see", "shell"], ["fix"], ["see", "check", "fix"], ["nope"])
    start = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    for label, classes in (("plain", ["see"]), ("shell", ["shell"]), ("fix", ["fix"])):
        for hours in (-1, 0, 1, 24):
            for extra in (0, 1):
                end = start + timedelta(hours=hours, microseconds=extra)
                whole(grant, f"{label}_lasting_{hours}h_{extra}us",
                      with_(grant, classes=classes, expires_at=end.isoformat()))
    add(grant, "expires_at", "2026-01-02T05:04:05+02:00", "2026-01-02T06:04:05+02:00")

    signed_call = {"request_id": HEX32, "expires_at": WHEN}
    revoke = {**signed_call, "revoke_grant_id": HEX32}
    tool = {**signed_call, "tool": "logs", "grant": SIGNED}
    whole(request, "revocation", revoke)
    whole(request, "nothing", signed_call)
    whole(request, "tool_without_grant", {**signed_call, "tool": "logs"})
    whole(request, "grant_without_tool", {**signed_call, "grant": SIGNED})
    whole(request, "call_and_revocation", {**tool, "revoke_grant_id": HEX32})
    whole(request, "revocation_with_tool", {**revoke, "tool": "logs"})
    whole(request, "revocation_with_grant", {**revoke, "grant": SIGNED})
    whole(request, "revocation_with_lines", {**revoke, "lines": 1})
    for lines in (0, 1, 200, 201):
        whole(request, f"logs_lines_{lines}", {**tool, "lines": lines})
    add(request, "lines", 1)
    for label, command in {
        "plain": "ls -l", "tab": "a\tb", "newline": "a\nb", "trailing_newline": "a\n",
        "nul": "a\x00", "escape": "a\x1b", "delete": "a\x7f", "c1": "a\x9b", "nbsp": "a\u00a0",
        "lrm": "a\u200e", "embedding": "a\u202a", "isolate": "a\u2066", "umlaut": "é",
        "empty": "", "max": "é" * 2000, "over": "é" * 2001,
    }.items():
        whole(request, f"shell_{label}",
              {**signed_call, "tool": "shell", "grant": SIGNED, "command": command})
    whole(request, "shell_without_command", {**signed_call, "tool": "shell", "grant": SIGNED})
    add(request, "command", "ls")
    probe = {**signed_call, "tool": "control_probe", "grant": SIGNED}
    for output in (0, 1, 2**31 - 1, 2**31):
        whole(request, f"probe_output_{output}", {**probe, "output": output})
    whole(request, "probe_without_output", probe)
    add(request, "output", 1)

    for name, value in {
        "services": {"kind": "services", "services": []},
        "system_status": {**BASES["maintenance.SystemStatusOutput"], "kind": "system_status"},
        "network": {**BASES["maintenance.NetworkOutput"], "kind": "network"},
        "zigbee": {**BASES["maintenance.ZigbeeOutput"], "kind": "zigbee"},
        "logs": {**BASES["maintenance.LogsOutput"], "kind": "logs"},
        "connectivity": {"kind": "connectivity_check", "checks": []},
        "self_test": BASES["maintenance.CheckOutput"],
        "shell": {**BASES["maintenance.ShellOutput"], "kind": "shell"},
        "probe": {**BASES["maintenance.ControlProbeOutput"], "kind": "control_probe"},
        "probe_status": {
            **BASES["maintenance.ControlProbeStatusOutput"], "kind": "control_probe_status"},
        "no_tag": {"services": []},
        "unknown_tag": {"kind": "nope"},
        "wrong_body": {"kind": "network", "services": []},
        "not_an_object": [],
    }.items():
        add("maintenance.MaintenanceResult", "output", value)
        whole("maintenance.MaintenanceResult", f"output_{name}",
              with_("maintenance.MaintenanceResult", output=value))
    whole("maintenance.MaintenanceResult", "failed_with_reason",
          {"request_id": HEX32, "ok": False, "rejection": "expired"})
    whole("maintenance.MaintenanceResult", "failed_without_reason",
          {"request_id": HEX32, "ok": False})
    add("maintenance.MaintenanceResult", "rejection", "expired")

    probe_output = "maintenance.ControlProbeOutput"
    whole(probe_output, "refused", {"accepted": False, "rejection": "pause", "ends_at": None})
    add(probe_output, "rejection", "pause")
    add(probe_output, "accepted", False)
    add("maintenance.ControlProbeStatusOutput", "outputs", [1] * 256, [1] * 257, [0], [2**31])
    add("maintenance.SystemStatusOutput", "agent_version", None, "1.0.0+b-1", "-1", "1 0",
        "a" * 40, "a" * 41, "1.0\n")
    add("maintenance.ServiceState", "image_digest", DIGEST, DIGEST[:-1], DIGEST + "0")
    add("maintenance.SignedGrant", "payload", "{}", "[]")

    fallback = "https://other.example/api"
    for label, address in {
        "ok": fallback, "trailing_slash": fallback + "/", "http": "http://other.example/api",
        "upper_scheme": "HTTPS://other.example/api", "no_host": "https:///api",
        "no_scheme": "other.example/api", "same_host": "https://fleet.example/api",
        "same_host_port": "https://FLEET.example:8443/api",
        "userinfo": "https://user@fleet.example/api", "other_path": "https://other.example/v2",
        "no_path": "https://other.example", "query": fallback + "?a=1", "fragment": fallback + "#a",
        "ipv6": "https://[::1]:443/api", "open_bracket": "https://[::1/api",
        "bad_bracket": "https://[nope]/api", "empty_port": "https://other.example:/api",
        "only_port": "https://:443/api", "leading_space": " " + fallback,
        "embedded_newline": "https://oth\ner.example/api", "empty": "",
    }.items():
        whole(agent_file, f"fallback_{label}", with_(agent_file, fallback_fleet_address=address))
    whole(agent_file, "fallback_bare_primary_path",
          {**BASES[agent_file], "fleet_address": "https://fleet.example/",
           "fallback_fleet_address": "https://other.example"})

    add(registration, "age_recipient", "age1abc", "AGE1abc", "ssh-ed25519", "age1AGE-SECRET-KEY-1",
        "age1" + "a" * 196, "age1" + "a" * 197)

    add("commands.LogExcerpt", "dropped_lines", "0_", "-0_.00", "0-0", "0-5", "0-", "0-05",
        "00-1_0", "0+5", "-0-5", "0-.0", "00-", "0-_1", "0-1.0")
    add("commands.CommandResult", "duration_s", " 1_0", "1_0 ", "._5 ")
    add("events.FaultEvent", "timestamp", "-1.25", "1.E0", "1.e3", ".5e1", "1.e", "5.inf",
        "17000000000.12", -14469993689.528027, 18762944652.02195,
        -20160847347.3125, -1.0000005, -1.0000015, -2.5e-06, -20000000001.0005, "-20160847347.3125",
        -2.4507075, -0.8739955, -30000000001.5, -20160847347.0005, -4361327644579)
    add(agent_file, "fallback_fleet_address", "https://[::1]1/api", "https://a[::1]:1/api",
        "https://[::1]]:1/api", "https://[:@1]:1/api", "https://[10.0.0.1]/api",
        "https://[v1.x]/api", "https://[::1%eth0]/api")

    add("desired_state.UpdateWindow", "from_", 5e-07, 2.0000025, 3.9857725, 1.4877995)
    topology = "zigbee_topology.ZigbeeTopology"
    for label, links in {
        "self": [{"source": 1, "target": 1, "lqi": 1}],
        "out_of_range": [{"source": 0, "target": 2, "lqi": 1}],
        "duplicate": [{"source": 0, "target": 1, "lqi": 1}] * 2,
        "reversed_duplicate": [{"source": 0, "target": 1, "lqi": 1},
                               {"source": 1, "target": 0, "lqi": 2}],
        "reversed": [{"source": 1, "target": 0, "lqi": 1}],
    }.items():
        whole(topology, f"link_{label}", with_(topology, links=links))
    for count in (5000, 5001):
        whole(topology, f"links_{count}",
              with_(topology, nodes={"$list": [NODE, 500]}, links={"$pairs": count}))
    return cases


# -- per-field sweep -----------------------------------------------------------

COMMON: list[Any] = [None, True, 1, 1.5, "", "x", [], {}]
BY_TYPE: dict[type, list[Any]] = {
    int: [0, -1, 1.0, "1", " 1 ", "1.0", "1.", ".0", "1_000", "1__0", "0__1", "+_1", "-01", "0.0",
          "1e3", "\u00a01", "\x1c1", 2**31],
    float: [0, -1, "1.5", " 2 ", "nan", "inf", "-Infinity", "1_0", "+_1", "_1", "1_", "5.", ".5",
            "1e3", "0x1"],
    bool: [False, 0, 2, 0.0, 1.0, 0.5, "true", "TRUE", "yes", "off", "t", "n", " true", "1.0"],
    str: ["é", "a\x00b"],
}
DATETIMES: list[Any] = [
    "2026-01-02", "2026-01-02T03:04", "2026-01-02T03", "2026-01-02 03:04:05",
    "2026-01-02_03:04:05z", "2026-01-02t03:04:05", "2026-01-02T03:04:05+02:00",
    "2026-01-02T03:04:05-0130", "2026-01-02T03:04:05\u221202:00", "2026-01-02T03:04:05-00:00",
    "2026-01-02T03:04:05+23:59", "2026-01-02T03:04:05+24:00", "2026-01-02T03:04:05+01:60",
    "2026-01-02T03:04:05+02", "2026-01-02T03:04:05 Z", "2026-01-02T03:04:05Z ",
    "2026-01-02T03:04:05.1Z", "2026-01-02T03:04:05,5Z", "2026-01-02T03:04:05.123456789Z",
    "2026-01-02T03:04:05.Z", "2026-01-02T03:04:60Z", "2026-01-02T24:00:00Z",
    "2026-02-29T00:00:00Z", "2024-02-29T00:00:00Z", "2026-01-02Z", "0000-01-01T00:00:00Z",
    "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z", "20260102T030405Z", "+2026-01-02T03:04:05Z",
    0, -1, 1.5, -1.5, 0.9999999, 1700000000, 1700000000123, 1700000000.1234567, 20000000000,
    20000000001, -20000000001, -62135596800000, -62135596800001, 253402300799, 253402300800000,
    1e20, "1700000000", "1700000000.5", "1700000000.", ".5", "-.5", "+5", "007", "1e3", "1.5.5",
    " 1", "1_000", "nan", False,
]
TIMES: list[Any] = [
    "03:04", "03", "3:04", "03:04:05", "03:04:05.5", "03:04:05.1234567", "03:04:05,5", "03:04z",
    "03:04+02:00", "03:04:05-0130", "03:04\u221202:00", "03:04+23:59", "03:04+24:00", "24:00",
    "23:59:59.999999", "23:59:60", "03:60", "03:04:05.Z", "03:04.5", "T03:04", "03:04 ", "3600",
    0, 3600, 86399, 86399.9999999, 86400, -1, -0.5, 1.5,
]
DATES: list[Any] = [
    "2026-01-02T00:00:00", "2026-01-02T00:00", "2026-01-02 00:00:00+02:00",
    "2026-01-02T00:00:00.000Z", "2026-01-02T00:00:00.000001Z", "2026-01-02T01:00:00",
    "2026-01-02T00Z", "2026-1-2", "2026-02-30", "2024-02-29", "0000-01-01", "0001-01-01",
    0, 86400, 86400.0, 86401, -86400, -1, 1700006400, 1700006400000, "86400", "86400.0",
    "-86400", -62135596800000, 1e20,
]
# The full datetime/time/date grammar once each; other fields get COMMON only.
SPECIAL = {
    ("commands.Command", "expires_at"): DATETIMES,
    ("maintenance.MaintenanceGrant", "not_before"): DATETIMES,
    ("desired_state.UpdateWindow", "from_"): TIMES,
    ("inventory.Device", "acquisition_date"): DATES,
}


def leaf_types(annotation: Any) -> list[type]:
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return leaf_types(typing.get_args(annotation)[0])
    if origin is list:
        return [list]
    if origin is typing.Literal:
        return []
    args = typing.get_args(annotation)
    if args:
        return [leaf for arg in args for leaf in leaf_types(arg)]
    return [annotation] if isinstance(annotation, type) else []


def constraints(annotation: Any, metadata: list[Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for item in metadata:
        for name in ("min_length", "max_length", "ge", "le", "gt", "lt"):
            if getattr(item, name, None) is not None:
                found[name] = getattr(item, name)
        found.update(constraints(None, getattr(item, "metadata", [])))
    if typing.get_origin(annotation) is typing.Annotated:
        found = {**constraints(None, list(typing.get_args(annotation)[1:])), **found}
    else:
        for arg in typing.get_args(annotation):
            found = {**constraints(arg, []), **found}
    return found


def list_item(annotation: Any) -> Any:
    if typing.get_origin(annotation) is list:
        return typing.get_args(annotation)[0]
    for arg in typing.get_args(annotation):
        if (item := list_item(arg)) is not None:
            return item
    return None


def sweep(key: str, model: type[BaseModel]) -> dict[str, Any]:
    base = BASES[key]
    cases: dict[str, Any] = {"base": base, "not_an_object": [base], "null": None}
    cases["unknown_field"] = {**base, "unknown_field": "x"}
    for name, field in model.model_fields.items():
        if name in PIN_FIELDS:
            continue  # covered by the ignored_* cases
        cases[f"{name} missing"] = {k: v for k, v in base.items() if k != name}
        leaves = leaf_types(field.annotation)
        values = list(COMMON)
        for leaf in leaves:
            values += BY_TYPE.get(leaf, [])
            if issubclass(leaf, Enum):
                values += [member.value for member in leaf]
                values.append({next(iter(leaf)).value: None})
        values += SPECIAL.get((key, name), [])
        if typing.get_origin(field.annotation) is typing.Literal:
            values += list(typing.get_args(field.annotation))
        limits = constraints(field.annotation, field.metadata)
        is_list = list in leaves
        for bound, limit in limits.items():
            if bound in ("min_length", "max_length"):
                for size in (limit - 1, limit, limit + 1):
                    if size < 0:
                        continue
                    if not is_list:
                        values += [{"$str": ["a", size]}, {"$str": ["é", size]}]
                        continue
                    item = list_item(field.annotation)
                    element: Any = base.get(name) or []
                    element = element[0] if element else None
                    if typing.get_args(item):
                        item = typing.get_args(item)[0]
                    if element is None:
                        element = sample_item(item)
                    if element == "a":
                        element = "a{i}"
                    values.append({"$list": [element, size]})
            else:
                values += [limit - 1, limit, limit + 1]
        for index, value in enumerate(values):
            label = json.dumps(value, ensure_ascii=True)[:60]
            cases[f"{name}={label} #{index}"] = {**base, name: value}
        if is_list:
            item = list_item(field.annotation)
            limit = constraints(item, []).get("max_length")
            if limit is not None and item is not str:
                for size in (limit, limit + 1):
                    cases[f"{name} item of {size}"] = {**base, name: [{"$str": ["é", size]}]}
    return cases


def sample_item(item: Any) -> Any:
    samples: dict[str, Any] = {
        "PerDeviceState": {"device_id": DEVICE_ID},
        "NetworkInterface": {"kind": "wifi", "up": False},
        "CheckItem": CHECK,
        "TopologyNode": NODE,
    }
    if item is str:
        return "a"
    if item is int:
        return 1
    if isinstance(item, type) and issubclass(item, Enum):
        return next(iter(item)).value
    return samples.get(getattr(item, "__name__", ""), "line")


# -- encoding ------------------------------------------------------------------


def expand(value: Any, index: int = 0) -> Any:
    if isinstance(value, dict):
        if "$str" in value:
            return value["$str"][0] * value["$str"][1]
        if "$list" in value:
            return [expand(value["$list"][0], i) for i in range(value["$list"][1])]
        if "$i" in value:
            return index + value["$i"]
        if "$pairs" in value:
            pairs = itertools.combinations(range(500), 2)
            return [
                {"source": a, "target": b, "lqi": 1}
                for a, b in itertools.islice(pairs, value["$pairs"])
            ]
        return {k: expand(v, index) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, index) for v in value]
    if isinstance(value, str):
        return value.replace("{i}", str(index))
    return value


def compact(value: Any) -> Any:
    if isinstance(value, str) and len(value) > 32 and len(set(value)) == 1:
        return {"$str": [value[0], len(value)]}
    if isinstance(value, dict):
        return {k: compact(v) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) > 8 and all(item == value[0] for item in value):
            return {"$list": [compact(value[0]), len(value)]}
        return [compact(v) for v in value]
    return value


def run(key: str, model: type[BaseModel], data: Any) -> tuple[bool, Any]:
    pinned = data
    if key == "registration.AgentRegistrationFile" and isinstance(data, dict):
        # Rust drops certificate pinning, so the pins pydantic still demands are
        # supplied here and removed from its dump.
        pinned = {**data, PIN_FIELDS[0]: "synthetic"}
        if data.get("fallback_fleet_address") is not None:
            pinned[PIN_FIELDS[1]] = "synthetic"
    try:
        # Through JSON text, because that is how every document arrives.
        instance = model.model_validate(json.loads(json.dumps(pinned)))
    except ValidationError:
        return False, None
    dumped = json.loads(instance.model_dump_json())
    if key == "registration.AgentRegistrationFile":
        for field in PIN_FIELDS:
            dumped.pop(field)
    return True, dumped


def model_section(key: str, model: type[BaseModel], extra: dict[str, Any]) -> dict[str, Any]:
    accepted: list[Any] = []
    rejected: list[Any] = []
    inputs = {**sweep(key, model), **extra}
    if key == "registration.AgentRegistrationFile":
        base = BASES[key]
        for label, value in {"old_pins": "sha256:" + "a" * 64, "odd_pins": 5, "null": None}.items():
            inputs[f"ignored_{label}"] = {**base, **dict.fromkeys(PIN_FIELDS, value)}
    for name, data in inputs.items():
        if key == "registration.AgentRegistrationFile" and name.startswith("ignored_"):
            ok, dumped = run(key, model, {k: v for k, v in data.items() if k not in PIN_FIELDS})
        else:
            ok, dumped = run(key, model, expand(data))
        if not ok:
            rejected.append({"name": name, "input": data})
        elif dumped == expand(data) and json.dumps(dumped, sort_keys=True) == json.dumps(
            expand(data), sort_keys=True
        ):
            accepted.append({"name": name, "input": data, "same": True})
        else:
            accepted.append({"name": name, "input": data, "output": compact(dumped)})
    if not accepted or not rejected:
        raise AssertionError(f"{key} needs accepted and rejected cases")
    return {"accepted": accepted, "rejected": rejected}


def jsonable(value: Any) -> Any:
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    if isinstance(value, bytes):
        return value.decode("ascii")
    if isinstance(value, dict):
        return {jsonable(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (str, int, float)):
        return value
    raise TypeError(type(value))


def function_cases(module: str) -> dict[str, list[dict[str, Any]]]:
    """`{function: [{"args": [...], "result": ...}]}`; an error is `"error": true`."""

    calls: dict[str, tuple[Any, list[list[Any]]]] = {}
    mod = importlib.import_module(f"protocol.{module}")
    if module == "external":
        codes = ["abcd-efgh-jk23", " ABCD EFGH JK23 ", "ABCD\x1cEFGHJK23", "ABCDEFGHJK2",
                 "ABCDEFGHJK20", "", "ABCD_EFGH_JK23", "abcdefghjk\u017f3"]
        calls["normalize_pairing_code"] = (mod.normalize_pairing_code, [[c] for c in codes])
        calls["format_pairing_code"] = (
            mod.format_pairing_code, [["ABCDEFGHJK23"], ["ABCDE"], [""]])
    elif module == "events":
        keys = ["zigbee2mqtt:bridge", "tenant-report:1", "fenster:1", "schaltbefehl:1", "sensor:1",
                "other", "Fenster:1"]
        calls["fault_kind_from_key"] = (mod.fault_kind_from_key, [[k] for k in keys])
        event = {"schluessel": "", "schwere": "s", "titel": "t", "text": "x"}
        calls["fault_event_from_event"] = (
            lambda e, received: mod.fault_event_from_event(
                mod.Event.model_validate(e),
                TypeAdapter(datetime).validate_python(received),
            ).model_dump(mode="json"),
            [[{**event, "schluessel": k}, WHEN] for k in keys],
        )
    elif module == "registration":
        raws = [b"", b"\x00", b"\xfb\xff", bytes(range(32)), bytes(range(64))]
        calls["encode_bytes"] = (
            lambda hexed: mod.encode_bytes(bytes.fromhex(hexed)), [[r.hex()] for r in raws])
        encoded = [mod.encode_bytes(r) for r in raws] + [
            "AA==", "AA=", "AAA=", "AB", "+/8", "-_8", "A", "AAAAA", "!!!!", "AA AA", "=AAA",
            "AAAA====", "AA=A", "é"]
        calls["decode_bytes"] = (lambda s: mod.decode_bytes(s).hex(), [[e] for e in encoded])
        keys_ = [mod.encode_bytes(bytes([n]) * 32) for n in (0, 1, 127, 255)] + ["!"]
        calls["verification_code_for"] = (mod.verification_code_for, [[k] for k in keys_])
    elif module == "maintenance":
        raws = [b"", b"\xfb\xff", bytes(range(64))]
        calls["encode_signature"] = (
            lambda hexed: mod.encode_signature(bytes.fromhex(hexed)), [[r.hex()] for r in raws])
        calls["decode_signature"] = (
            lambda s: mod.decode_signature(s).hex(),
            [[mod.encode_signature(r)] for r in raws] + [["A"], ["AAAAA"]])
        calls["grant_signing_message"] = (
            lambda p: mod.grant_signing_message(p).decode("utf-8"), [["{}"], ["é"]])
        calls["SignedGrant.grant"] = (
            lambda p: mod.SignedGrant(payload=p, signature="A" * 86)
            .grant()
            .model_dump(mode="json"),
            [[json.dumps(GRANT)], ["{}"], ["no json"], [json.dumps({**GRANT, "classes": []})]])
    elif module == "desired_state":
        calls["Z2mExternalConfig.enabled"] = (
            lambda host: mod.Z2mExternalConfig(host=host).enabled, [[""], ["a"]])
    elif module == "zigbee_topology":
        base = BASES["zigbee_topology.ZigbeeTopology"]
        documents = [base, {**base, "nodes": [], "links": []},
                     {**base, "nodes": [COORDINATOR, NODE, {**NODE, "lqi": 3}]}]
        for name in ("measured_lqi", "worst_lqi"):
            calls[f"ZigbeeTopology.{name}"] = (
                lambda d, n=name: getattr(mod.ZigbeeTopology.model_validate(d), n),
                [[d] for d in documents])
    result: dict[str, list[dict[str, Any]]] = {}
    for name, (function, argument_lists) in calls.items():
        result[name] = []
        for args in argument_lists:
            try:
                result[name].append({"args": args, "result": function(*args)})
            except ValueError:
                result[name].append({"args": args, "error": True})
    return result


def source_digest(path: Path) -> str:
    """Hash of the code without comments, docstrings and layout, so that any
    behaviour change in a Python module turns the check red."""

    skip = {tokenize.COMMENT, tokenize.NL}
    starts = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
    previous = tokenize.ENCODING
    docstring = False
    digest = hashlib.sha256()
    for token in tokenize.tokenize(io.BytesIO(path.read_bytes()).readline):
        if token.type in skip:
            continue
        if docstring and token.type == tokenize.NEWLINE:
            docstring = False
            previous = token.type
            continue
        docstring = token.type == tokenize.STRING and previous in starts
        previous = token.type
        if not docstring:
            text = "" if token.type in starts else token.string
            digest.update(f"{tokenize.tok_name[token.type]} {text}\n".encode())
    return digest.hexdigest()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def render(module: str) -> str:
    mod = importlib.import_module(f"protocol.{module}")
    extras = extra_cases()
    models = {
        name: obj
        for name, obj in vars(mod).items()
        if isinstance(obj, type)
        and issubclass(obj, BaseModel)
        and obj.__module__ == mod.__name__
        and not name.startswith("_")
    }
    constants = {
        name: jsonable(value)
        for name, value in vars(mod).items()
        if name.isupper() and not name.startswith("_") and name not in ("UTC",)
    }
    enums = {
        name: [member.value for member in obj]
        for name, obj in vars(mod).items()
        if isinstance(obj, type) and issubclass(obj, Enum) and obj.__module__ == mod.__name__
    }
    lines = [
        "{",
        f'"source_digest":{dumps(source_digest(ROOT / "protocol" / f"{module}.py"))},',
        f'"constants":{dumps(constants)},',
        f'"enums":{dumps(enums)},',
        f'"functions":{dumps(function_cases(module))},',
        '"models":{',
    ]
    blocks = []
    for name, model in models.items():
        key = f"{module}.{name}"
        section = model_section(key, model, extras.get(key, {}))
        parts = [
            f'"{kind}":[\n' + ",\n".join(dumps(case) for case in cases) + "\n]"
            for kind, cases in section.items()
        ]
        blocks.append(f'"{name}":{{' + ",\n".join(parts) + "}")
    lines.append(",\n".join(blocks))
    lines.append("}}")
    return "\n".join(lines) + "\n"


def modules() -> list[str]:
    return sorted(
        path.stem for path in (ROOT / "protocol").glob("*.py") if path.stem not in SKIPPED_MODULES
    )


def stale_files(output: Path = OUTPUT) -> list[str]:
    wanted = {f"{module}.json": render(module) for module in modules()}
    present = {p.name: p.read_text(encoding="utf-8") for p in output.glob("*.json")}
    return sorted(n for n in wanted.keys() | present.keys() if wanted.get(n) != present.get(n))


def write(output: Path = OUTPUT) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for path in output.glob("*.json"):
        path.unlink()
    for module in modules():
        (output / f"{module}.json").write_text(render(module), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true")
    group.add_argument("--check", action="store_true")
    if parser.parse_args(argv).write:
        write()
        return 0
    stale = stale_files()
    if stale:
        print(
            "Rust protocol fixtures are stale: "
            + ", ".join(stale)
            + "\nRun tools/rust_protocol_fixtures.py --write, then port the change to "
            "rust/crates/protocol.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
