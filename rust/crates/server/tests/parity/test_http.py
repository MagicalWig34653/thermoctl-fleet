"""The same requests to the Python and the Rust server, each on its own copy
of one database: status, the headers that matter, body and changed rows.

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        python -m pytest rust/crates/server/tests/parity
"""

from __future__ import annotations

import hashlib
import io
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyrage
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from protocol import BackupKind, CommandType, DesiredState, verification_code_for
from protocol.registration import encode_bytes
from sqlalchemy import text
from tests.conftest import set_apartment_token

import harness

A = "house7-a03"
B = "house7-a04"
TOKEN = f"agent_{A}_" + "a" * 43
COMPARED_HEADERS = (
    "content-type", "cache-control", "www-authenticate", "retry-after",
    "x-content-type-options", "content-security-policy", "x-frame-options",
    "referrer-policy", "x-accel-buffering",
)


@dataclass
class Case:
    name: str
    method: str
    path: str | Callable[[harness.Server], str]
    json: Any = None
    content: bytes | Callable[[harness.Server], bytes] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    token: str | Callable[[harness.Server], str] | None = TOKEN
    capture: Callable[[harness.Server, httpx.Response], None] | None = None
    # pydantic's wording is not reproduced.
    status_only: bool = False


@dataclass
class Action:
    run: Callable[[harness.Server], None]


def heartbeat(apartment: str = A, sent_at: str = "2026-01-05T10:00:00Z", **extra: Any) -> dict:
    return {
        "apartment": apartment,
        "sent_at": sent_at,
        "agent": "1.4.0",
        "protocol_version": 1,
        "thermoctl": {"version": "2.0.1", "reachable": True, "mode": "active"},
        "control": {
            "last_decision": sent_at, "zones": 3,
            "zones_with_heat_demand": 1, "zones_without_reading": 0,
        },
        "devices": {
            "zigbee_bridge": "online", "weakest_battery_percent": 80,
            "worst_signal_quality": 90, "silent_devices": 0,
        },
        "system": {"uptime_s": 4000, "disk_free_percent": 55, "clock_drift_s": 0.5},
        "open_faults": [{"kind": "sensor_fault", "since": sent_at, "zone": "bad"}],
        **extra,
    }


def age_file(content: bytes) -> bytes:
    out = io.BytesIO()
    recipient = pyrage.x25519.Identity.generate().to_public()
    pyrage.encrypt_io(io.BytesIO(content), out, [recipient])
    return out.getvalue()


# Fixed per run, so that both servers get the same bytes.
OPERATIONAL = age_file(b"operational data")
BUNDLE = age_file(b"bundle")
CONFIG = b'{"name": "base station"}'
RECIPIENT = str(pyrage.x25519.Identity.generate().to_public())
OTHER_RECIPIENT = str(pyrage.x25519.Identity.generate().to_public())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def public(key: Ed25519PrivateKey) -> str:
    return encode_bytes(key.public_key().public_bytes_raw())


def sign(key: Ed25519PrivateKey, domain: str, subject: str, nonce: str) -> str:
    message = f"thermoctl-fleet/{domain}/v1\0{subject}\0{nonce}".encode()
    return encode_bytes(key.sign(message))


def seed(url: str) -> dict[str, Any]:
    storage = harness.fleet_storage.create_storage(url)
    now = datetime.now(UTC)
    set_apartment_token(storage, A, TOKEN)
    property_id = storage.create_property("Parkallee 3", "Parkallee 3").id
    storage.create_apartment(
        B, property_id=property_id, label="Wohnung 02", floor=None, orientation=None,
        state="occupied", heating_circuits=2, pilot_mode=False,
    )

    def prepare(device: str) -> str:
        storage.register_device(
            device, model="rpi5", acquisition_date=date(2026, 1, 2),
            image_version="1.0.0", watchdog_version="1.0.0",
        )
        return storage.prepare_device(device, ui_username="ui", confirmed_reset=True, now=now)

    # B: a device in place, then a tenant change.
    key = Ed25519PrivateKey.generate()
    code = prepare("gateway-b")
    assert storage.record_device_report(code, public(key), verification_code_for(public(key)), now)
    external = storage.assign_registration_external_id("gateway-b", now)
    storage.confirm_device(
        "gateway-b", B, verification_code_for(public(key)), ui_user="ui", reason="install",
        replace_previous=False, previous_device_target_state=None, now=now,
    )
    nonce = encode_bytes(secrets.token_bytes(32))
    storage.issue_token_challenge(external, harness.fleet_storage.hash_token(nonce), now)
    old_token = storage.issue_device_token(external, nonce, now)
    storage.rotate_apartment_token_for_tenant_change(B, "tenant change", "ui", now)

    commands = {
        kind: storage.create_command(
            A, kind, lines=50 if kind is CommandType.FETCH_LOGS else None,
            ui_username="ui", now=now, reason="test",
        ).id
        for kind in (
            CommandType.FETCH_LOGS, CommandType.DIAGNOSTIC_BUNDLE,
            CommandType.BACKUP_NOW, CommandType.REPORT_NOW,
        )
    }
    # Another apartment's commands, which A must not be able to report on.
    for name, kind, lines in (
        ("other_logs", CommandType.FETCH_LOGS, 50), ("other_report", CommandType.REPORT_NOW, None),
    ):
        commands[name] = storage.create_command(
            B, kind, lines=lines, ui_username="ui", now=now, reason="test"
        ).id
    expired_code = prepare_expired(storage)
    service = {"image": "x/y", "version": "1.0.0", "digest": "sha256:" + "a" * 64}
    storage.create_desired_state_revision(
        A,
        DesiredState.model_validate({
            "revision": 0,
            "services": {n: service for n in ("thermoctl", "agent", "zigbee2mqtt", "mosquitto")},
            "window": {"from_": "02:00", "until": "04:00", "not_below_outdoor_temp_c": -5},
        }),
        ui_username="ui", reason="test", now=now,
    )
    storage.engine.dispose()
    return {
        "commands": commands, "key_b": key, "old_token": old_token,
        "code": prepare_new(url, "gateway-c"), "expired_code": expired_code,
    }


def prepare_expired(storage: Any) -> str:
    storage.register_device(
        "gateway-d", model="rpi5", acquisition_date=date(2026, 1, 2),
        image_version="1.0.0", watchdog_version="1.0.0",
    )
    return storage.prepare_device(
        "gateway-d", ui_username="ui", confirmed_reset=True,
        now=datetime.now(UTC) - timedelta(days=400),
    )


def change(statement: str) -> Action:
    """The same direct edit of each server's database."""

    def run(server: harness.Server) -> None:
        storage = server.storage()
        with storage.engine.begin() as connection:
            assert connection.execute(text(statement)).rowcount == 1, statement
        storage.engine.dispose()

    return Action(run)


LONG_AGO = "'2020-01-01 00:00:00.000000'"


def other_backup(kind: BackupKind, content: bytes, name: str) -> Action:
    """A backup of apartment B, newer than anything A has."""

    def run(server: harness.Server) -> None:
        path = f"{B}/{kind.value}/{name}.bin"
        target = server.directory / "backups" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        storage = server.storage()
        server.values[name] = storage.create_backup_record(
            B, kind, size_bytes=len(content), content_hash=sha(content), storage_path=path,
            now=datetime.now(UTC),
        ).backup_id
        storage.engine.dispose()

    return Action(run)


def prepare_new(url: str, device: str) -> str:
    storage = harness.fleet_storage.create_storage(url)
    storage.register_device(
        device, model="rpi5", acquisition_date=date(2026, 1, 2),
        image_version="1.0.0", watchdog_version="1.0.0",
    )
    code = storage.prepare_device(
        device, ui_username="ui", confirmed_reset=True, now=datetime.now(UTC)
    )
    storage.create_apartment(
        "house7-a05", property_id=1, label="Wohnung 03", floor=None, orientation=None,
        state="vacant", heating_circuits=1, pilot_mode=False,
    )
    storage.engine.dispose()
    return code


def remember(key: str, name: str) -> Callable[[harness.Server, httpx.Response], None]:
    def capture(server: harness.Server, response: httpx.Response) -> None:
        server.values[name] = response.json()[key]

    return capture


def cases(seeded: dict[str, Any]) -> list[Case | Action]:
    commands = seeded["commands"]
    key_c = Ed25519PrivateKey.from_private_bytes(b"\x07" * 32)
    key_b: Ed25519PrivateKey = seeded["key_b"]
    old = seeded["old_token"]
    code = seeded["code"]
    result = {
        "id": commands[CommandType.REPORT_NOW], "successful": True,
        "duration_s": 1.5, "error_text": None,
    }
    excerpt = {"command_id": commands[CommandType.FETCH_LOGS], "lines": ["a", "ü <temperatur>"],
               "dropped_lines": 0, "source": "agent", "captured_at": "2026-01-05T10:00:00Z"}
    bundle_path = f"/v1/commands/{commands[CommandType.DIAGNOSTIC_BUNDLE]}/bundle"
    out: list[Case | Action] = []

    def case(name: str, method: str, path: Any, **kwargs: Any) -> None:
        out.append(Case(name, method, path, **kwargs))

    def post(name: str, path: Any, **kwargs: Any) -> None:
        case(name, "POST", path, **kwargs)

    case("healthz", "GET", "/healthz", token=None)
    case("unknown route", "GET", "/v1/nothing")
    case("wrong method", "GET", "/v1/heartbeat")
    case("head", "HEAD", "/healthz")

    post("no token", "/v1/heartbeat", json=heartbeat(), token=None)
    post("basic scheme", "/v1/heartbeat", json=heartbeat(), token=None,
         headers={"Authorization": "Basic abc"})
    post("empty token", "/v1/heartbeat", json=heartbeat(), token=None,
         headers={"Authorization": "Bearer"})
    post("lower case scheme", "/v1/heartbeat", json=heartbeat(), token=None,
         headers={"Authorization": f"bearer {TOKEN}"})
    post("wrong token", "/v1/heartbeat", json=heartbeat(), token="nonsense")
    post("broken json, no token", "/v1/heartbeat", content=b"{", token=None,
         headers={"Content-Type": "application/json"}, status_only=True)
    post("not json content type", "/v1/heartbeat", content=b"{}", status_only=True,
         headers={"Content-Type": "text/plain"})
    post("invalid model, no token", "/v1/heartbeat", json={}, token=None)
    post("invalid model", "/v1/heartbeat", json={"apartment": A}, status_only=True)
    post("missing body", "/v1/heartbeat", status_only=True)
    post("other apartment", "/v1/heartbeat", json=heartbeat(B))
    post("heartbeat", "/v1/heartbeat", json=heartbeat())
    post("heartbeat again", "/v1/heartbeat", json=heartbeat())
    post("newer version, extra field", "/v1/heartbeat",
         json=heartbeat(sent_at="2026-01-05T10:01:00+01:00", protocol_version=9, extra=1))
    post("oversized", "/v1/heartbeat", content=b"x" * 70000,
         headers={"Content-Type": "application/json"}, token=None)
    post("empty batch", "/v1/heartbeats", json=[], status_only=True)
    post("batch too long", "/v1/heartbeats", json=[heartbeat()] * 241, status_only=True)
    post("mixed batch", "/v1/heartbeats", json=[heartbeat(), heartbeat(B)])
    post("batch", "/v1/heartbeats", json=[
        heartbeat(sent_at=f"2026-01-05T09:0{i}:00.250000Z", devices=None, control=None)
        for i in range(3)
    ] + [heartbeat()])

    event = {"schluessel": "sensor:bad", "schwere": "stoerung", "titel": "t", "text": "secret"}
    post("event", f"/v1/events/{A}", json=event)
    post("event, wrong token", f"/v1/events/{A}", json=event, token="nonsense")
    post("event for another apartment", f"/v1/events/{B}", json=event)
    post("event, unknown apartment", "/v1/events/nowhere", json=event)
    post("event, bad severity", f"/v1/events/{A}", json={**event, "schwere": "x"},
         status_only=True)

    topology = {"taken_at": "2026-01-05T10:00:00Z", "nodes": [], "links": []}
    post("topology", "/v1/zigbee-topology", json=topology)
    post("topology from the future", "/v1/zigbee-topology",
         json={**topology, "taken_at": "2099-01-01T00:00:00Z"})
    post("topology too large", "/v1/zigbee-topology", content=b" " * (256 * 1024 + 1),
         headers={"Content-Type": "application/json"})

    case("poll", "GET", "/v1/commands?wait=0",
         capture=lambda s, r: s.values.__setitem__("resume", None))
    case("poll, bad wait", "GET", "/v1/commands?wait=x", status_only=True)
    case("poll, no token", "GET", "/v1/commands?wait=0", token=None)
    case("poll, foreign resume id", "GET", "/v1/commands?wait=0",
         headers={"Last-Event-ID": "0" * 32 + ".2"})
    case("poll, garbage resume id", "GET", "/v1/commands?wait=0",
         headers={"Last-Event-ID": "2"})

    report = f"/v1/commands/{result['id']}/result"
    post("result, another apartment's command",
         f"/v1/commands/{commands['other_report']}/result",
         json={**result, "id": commands["other_report"]})
    post("logs, another apartment's command", f"/v1/commands/{commands['other_logs']}/logs",
         json={**excerpt, "command_id": commands["other_logs"]})
    post("result, id mismatch", "/v1/commands/other/result", json=result)
    post("result, unknown command", "/v1/commands/other/result",
         json={**result, "id": "other"})
    post("result", report, json=result)
    post("result repeated", report, json=result)
    post("result disagreeing", report, json={**result, "successful": False})

    logs = f"/v1/commands/{excerpt['command_id']}/logs"
    post("logs, id mismatch", "/v1/commands/other/logs", json=excerpt)
    post("logs, wrong command type", report.replace("result", "logs"),
         json={**excerpt, "command_id": result["id"]})
    post("logs", logs, json=excerpt)
    post("logs again", logs, json=excerpt)

    ok = f"{bundle_path}?content_hash={sha(BUNDLE)}"
    post("bundle, no hash", bundle_path, content=BUNDLE, status_only=True)
    post("bundle, bad hash", f"{bundle_path}?content_hash=zz", content=BUNDLE)
    post("bundle, empty", ok, content=b"")
    post("bundle, hash mismatch", ok, content=BUNDLE + b"x")
    post("bundle, plaintext", f"{bundle_path}?content_hash={sha(b'plain')}", content=b"plain")
    post("bundle, unknown command", f"/v1/commands/nope/bundle?content_hash={sha(BUNDLE)}",
         content=BUNDLE)
    post("bundle", ok, content=BUNDLE)
    post("bundle again", ok, content=BUNDLE)

    def backup(name: str, kind: str, data: bytes, digest: str | None = None,
               **kwargs: Any) -> None:
        post(name, f"/v1/backups?kind={kind}&content_hash={digest or sha(data)}",
             content=data, **kwargs)

    post("backup, no token", "/v1/backups?kind=device_config&content_hash=x", content=b"{}",
         token=None)
    backup("backup, bad kind", "other", CONFIG, status_only=True)
    backup("backup, bad hash", "device_config", CONFIG, "abc")
    backup("backup, empty", "device_config", b"")
    backup("backup, hash mismatch", "device_config", CONFIG, sha(b"other"))
    backup("backup, plaintext", "operational_data", b"tenant: somebody")
    backup("backup, header only", "operational_data", b"age-encryption.org/v1\nplain")
    backup("backup, not json", "device_config", b"not json")
    backup("backup, config", "device_config", CONFIG, sha(CONFIG).upper(),
           capture=remember("id", "config"))
    backup("backup, operational", "operational_data", OPERATIONAL,
           capture=remember("id", "operational"))

    def recipient(name: str, value: str, **kwargs: Any) -> None:
        post(name, "/v1/device/age-recipient", json={"recipient": value}, **kwargs)

    recipient("recipient, private key", "AGE-SECRET-KEY-1QQQ")
    recipient("recipient, garbage", "age1'quoted'")
    recipient("recipient, bad checksum", RECIPIENT[:-1] + ("q" if RECIPIENT[-1] != "q" else "p"))
    recipient("recipient, mixed case", RECIPIENT[:-1] + RECIPIENT[-1].upper())
    recipient("recipient", RECIPIENT)
    recipient("recipient again", RECIPIENT)
    recipient("recipient, another", OTHER_RECIPIENT)

    desired = {"revision": 1, "successful": False, "reason": "no window", "service": "agent"}
    post("desired state result", "/v1/desired-state/result", json=desired)
    post("desired state result, invalid", "/v1/desired-state/result", json={},
         status_only=True)

    case("restore, nothing", "GET", "/v1/restore")

    def pend(server: harness.Server) -> None:
        storage = server.storage()
        storage.create_pending_restore(
            A, server.values["operational"], OPERATIONAL, ui_username="ui",
            now=datetime.now(UTC), ttl_s=3600,
        )
        storage.engine.dispose()

    out.append(Action(pend))
    out.append(change("UPDATE pending_restores SET device_id = 'gateway-b'"))
    case("restore, bound to another device", "GET", "/v1/restore")
    out.append(change("DELETE FROM pending_restores"))
    out.append(Action(pend))
    out.append(change(f"UPDATE pending_restores SET expires_at = {LONG_AGO}"))
    case("restore, expired", "GET", "/v1/restore")
    out.append(Action(pend))
    out.append(other_backup(BackupKind.OPERATIONAL_DATA, OPERATIONAL, "foreign"))

    def point_at_foreign(server: harness.Server) -> None:
        storage = server.storage()
        with storage.engine.begin() as connection:
            connection.execute(
                text("UPDATE pending_restores SET backup_id = :id"),
                {"id": server.values["foreign"]},
            )
        storage.engine.dispose()

    out.append(Action(point_at_foreign))
    case("restore, another apartment's backup", "GET", "/v1/restore")
    out.append(Action(pend))
    out.append(other_backup(BackupKind.DEVICE_CONFIG, b'{"name": "other"}', "foreign_config"))
    case("restore", "GET", "/v1/restore")
    case("restore, second fetch", "GET", "/v1/restore")
    post("restore result", "/v1/restore/result", json={"success": True, "detail": "ok"},
         status_only=True)
    for detail, success in (("staged, awaiting apply", True),
                            ("staged manifest is malformed", False), ("applied", True)):
        post(f"restore result, {detail}", "/v1/restore/result",
             json={"success": success, "detail": detail}, status_only=True)
    out.append(Action(pend))
    case("restore again", "GET", "/v1/restore")
    post("restore result, applied again", "/v1/restore/result",
         json={"success": True, "detail": "applied"}, status_only=True)

    registration = {"registration_code": code, "public_key": public(key_c)}
    post("registration, low order key", "/v1/registration", token=None,
         json={**registration, "public_key": encode_bytes(b"\x01" + b"\x00" * 31)})
    post("registration, short key", "/v1/registration", token=None,
         json={**registration, "public_key": encode_bytes(b"\x01" * 31)})
    post("registration, bad recipient", "/v1/registration", token=None,
         json={**registration, "age_recipient": "age1zzz"})
    post("registration, unknown code", "/v1/registration", token=None,
         json={**registration, "registration_code": "UNKNOWN0"})
    post("registration, expired code", "/v1/registration", token=None,
         json={**registration, "registration_code": seeded["expired_code"]})
    post("registration", "/v1/registration", token=None,
         json={**registration, "age_recipient": OTHER_RECIPIENT},
         capture=remember("registration_id", "registration"))
    post("registration, code used", "/v1/registration", token=None, json=registration)

    def challenge_path(server: harness.Server) -> str:
        return f"/v1/registration/{server.values['registration']}/challenge"

    def token_path(server: harness.Server) -> str:
        return f"/v1/registration/{server.values['registration']}/token"

    post("challenge, unknown", "/v1/registration/unknown/challenge", token=None)
    post("challenge, pending", challenge_path, token=None)

    def confirm(server: harness.Server) -> None:
        storage = server.storage()
        storage.confirm_device(
            "gateway-c", "house7-a05", verification_code_for(public(key_c)), ui_user="ui",
            reason="install", replace_previous=False, previous_device_target_state=None,
            now=datetime.now(UTC),
        )
        storage.engine.dispose()

    out.append(Action(confirm))
    post("challenge", challenge_path, token=None, capture=remember("nonce", "nonce"))

    def token_body(signer: Ed25519PrivateKey) -> Callable[[harness.Server], bytes]:
        def body(server: harness.Server) -> bytes:
            signature = sign(signer, "token", server.values["registration"],
                             server.values["nonce"])
            return json.dumps({"nonce": server.values["nonce"], "signature": signature}).encode()

        return body

    as_json = {"Content-Type": "application/json"}
    out.append(change(
        f"UPDATE device_registrations SET token_nonce_expires_at = {LONG_AGO} "
        "WHERE device_id = 'gateway-c'"
    ))
    post("token, expired nonce", token_path, token=None, headers=as_json,
         content=token_body(key_c))
    post("challenge again", challenge_path, token=None, capture=remember("nonce", "nonce"))
    ended = "UPDATE assignments SET ended_at = {} WHERE device_id = 'gateway-c'"
    out.append(change(ended.format(LONG_AGO)))
    post("token, assignment ended", token_path, token=None, headers=as_json,
         content=token_body(key_c))
    out.append(change(ended.format("NULL")))
    post("token, wrong signature", token_path, token=None, headers=as_json,
         content=token_body(key_b))
    post("token", token_path, token=None, headers=as_json, content=token_body(key_c),
         capture=remember("token", "token"))
    post("token again", token_path, token=None, headers=as_json, content=token_body(key_c))
    post("challenge after token", challenge_path, token=None)
    post("new token works", "/v1/heartbeat", json=heartbeat("house7-a05"),
         token=lambda s: s.values["token"])

    post("rotated token", "/v1/heartbeat", json=heartbeat(B), token=old)
    post("rotated token, event", f"/v1/events/{B}", json=event, token=old)
    rotation = f"/v1/apartments/{B}/token-rotation"
    post("rotation, wrong token", f"{rotation}/challenge", token=TOKEN)
    post("rotation, nothing pending", f"/v1/apartments/{A}/token-rotation/challenge")
    post("rotation challenge", f"{rotation}/challenge", token=old,
         capture=remember("nonce", "rotation"))

    def rotation_body(domain: str) -> Callable[[harness.Server], bytes]:
        def body(server: harness.Server) -> bytes:
            nonce = server.values["rotation"]
            return json.dumps(
                {"nonce": nonce, "signature": sign(key_b, domain, B, nonce)}
            ).encode()

        return body

    out.append(change(
        f"UPDATE apartments SET rotation_nonce_expires_at = {LONG_AGO} WHERE id = '{B}'"
    ))
    post("rotation, expired nonce", f"{rotation}/token", token=old, headers=as_json,
         content=rotation_body("token-rotation"))
    post("rotation challenge again", f"{rotation}/challenge", token=old,
         capture=remember("nonce", "rotation"))
    post("rotation, wrong domain", f"{rotation}/token", token=old, headers=as_json,
         content=rotation_body("token"))
    post("rotation token", f"{rotation}/token", token=old, headers=as_json,
         content=rotation_body("token-rotation"), capture=remember("token", "token_b"))
    post("old token after rotation", "/v1/heartbeat", json=heartbeat(B), token=old)
    post("rotated token works", "/v1/heartbeat", json=heartbeat(B),
         token=lambda s: s.values["token_b"])

    for attempt in range(12):
        # An untrusted peer's header must not give every guess its own count.
        post(f"throttle {attempt}", "/v1/registration", token=None,
             headers={"X-Forwarded-For": f"203.0.113.{attempt}"},
             json={**registration, "registration_code": f"GUESS{attempt:03}"})
    return out


EXPECTED = {
    "heartbeat": 204, "batch": 204, "event": 204, "topology": 204, "poll": 200,
    "result": 204, "result disagreeing": 409, "logs": 204, "logs again": 409,
    "bundle": 201, "bundle again": 409, "backup, config": 201, "backup, operational": 201,
    "backup, header only": 422, "recipient": 200, "recipient, another": 409,
    "desired state result": 204, "restore": 200, "restore, second fetch": 204,
    "registration": 201, "challenge, pending": 202, "challenge": 200, "token": 200,
    "new token works": 204, "rotated token": 401, "rotation challenge": 200,
    "rotation token": 200, "rotated token works": 204, "throttle 11": 429,
    "event, wrong token": 403, "result, another apartment's command": 404,
    "logs, another apartment's command": 404, "restore, bound to another device": 204,
    "restore, expired": 204, "restore, another apartment's backup": 204,
    "registration, expired code": 400, "token, expired nonce": 404,
    "token, assignment ended": 404, "rotation, expired nonce": 404,
}


def send(server: harness.Server, case: Case) -> httpx.Response:
    headers = dict(case.headers)
    token = case.token(server) if callable(case.token) else case.token
    if token is not None and "Authorization" not in headers:
        headers["Authorization"] = f"Bearer {token}"
    path = case.path(server) if callable(case.path) else case.path
    content = case.content(server) if callable(case.content) else case.content
    response = httpx.request(
        case.method, server.base + path, headers=headers, content=content,
        json=case.json, timeout=20,
    )
    if case.capture is not None and response.status_code < 300:
        case.capture(server, response)
    return response


def comparable(case: Case, response: httpx.Response) -> tuple[Any, ...]:
    if case.status_only:
        return (response.status_code,)
    headers = {n: response.headers.get(n) for n in COMPARED_HEADERS}
    body: Any = response.text
    if response.headers.get("content-type") == "application/json" and response.content:
        body = response.json()
        if isinstance(body, dict):
            for name in ("token", "nonce", "registration_id"):
                if name in body:
                    body[name] = len(body[name])
            if "operational_backup_id" in body:
                body["device_config_backup_id"] = len(body["device_config_backup_id"])
        body = harness.normalize(body)
    return (response.status_code, headers, body)


def files(directory: Path) -> list[tuple[str, str]]:
    return sorted(
        (harness.normalize(str(p.relative_to(directory))), sha(p.read_bytes()))
        for p in directory.rglob("*")
        if p.is_file() and p.suffix != ".log"
    )


def read_events(server: harness.Server, headers: dict[str, str], count: int) -> list[str]:
    lines: list[str] = []
    events = 0
    with httpx.stream(
        "GET", server.base + "/v1/commands", timeout=10,
        headers={"Authorization": f"Bearer {TOKEN}", **headers},
    ) as response:
        lines.append(str(response.status_code))
        lines += [str(response.headers.get(n)) for n in COMPARED_HEADERS]
        for line in response.iter_lines():
            lines.append(harness.normalize(line))
            events += line == ""
            if events == count:
                break
    return lines


def test_same_requests_same_answers(tmp_path: Path) -> None:
    harness.rust_binary()
    source = tmp_path / "python.db"
    url = harness.new_database(source)
    seeded = seed(url)
    other = harness.clone(source, tmp_path / "rust.db")
    quiet = {
        name: "86400"
        for name in (
            "FLEET_ALARM_CHECK_INTERVAL_S", "FLEET_BACKUP_RETENTION_INTERVAL_S",
            "FLEET_RETENTION_INTERVAL_S", "FLEET_LOG_RETENTION_CHECK_INTERVAL_S",
            "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_CHECK_INTERVAL_S",
            "FLEET_ROLLOUT_WORKER_INTERVAL_S",
        )
    }
    quiet["FLEET_REGISTRATION_THROTTLE_THRESHOLD"] = "8"
    quiet["FLEET_COMMANDS_SSE_PING_INTERVAL_S"] = "3"
    python = harness.Server("python", url, tmp_path / "python-files", quiet)
    rust = harness.Server("rust", other, tmp_path / "rust-files", quiet)
    differences: list[str] = []
    compared = 0
    statuses: dict[str, int] = {}
    try:
        python.start()
        rust.start()
        for step in cases(seeded):
            if isinstance(step, Action):
                step.run(python)
                step.run(rust)
                continue
            expected = comparable(step, send(python, step))
            actual = comparable(step, send(rust, step))
            compared += 1
            statuses[step.name] = expected[0]
            if expected != actual:
                differences.append(f"{step.name}:\n  python {expected}\n  rust   {actual}")

        # The stream: desired state first, then the pending commands, a ping.
        for name, headers, count in (("stream", {}, 5), ("stream, resumed", None, 2)):
            seen = []
            for server in (python, rust):
                if headers is None:
                    epoch = server.values["epoch"]
                    sent = {"Last-Event-ID": f"{epoch}.3"}
                else:
                    sent = headers
                    first = httpx.stream(
                        "GET", server.base + "/v1/commands", timeout=10,
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    )
                    with first as response:
                        for line in response.iter_lines():
                            if line.startswith("id: "):
                                server.values["epoch"] = line[4:].split(".")[0]
                                break
                seen.append(read_events(server, sent, count))
            compared += 1
            if seen[0] != seen[1]:
                differences.append(f"{name}:\n  python {seen[0]}\n  rust   {seen[1]}")
    finally:
        python.stop()
        rust.stop()

    # Two equal refusals would compare as equal: the requests meant to succeed did.
    for name, status in EXPECTED.items():
        assert statuses[name] == status, f"{name}: {statuses[name]}"
    assert not differences, f"{len(differences)} of {compared}:\n" + "\n".join(differences)
    expected_rows, actual_rows = harness.dump(python.url), harness.dump(rust.url)
    for table in expected_rows:
        assert actual_rows[table] == expected_rows[table], table
    assert files(rust.directory) == files(python.directory)
    print(f"\ncompared {compared} requests, {len(expected_rows)} tables")
