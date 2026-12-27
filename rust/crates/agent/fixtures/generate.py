"""Records what the Python agent does, for the Rust tests to compare against.

Run from the repository root: `python rust/crates/agent/fixtures/generate.py`.
The outputs are produced by the real modules and are never edited by hand.
"""

from __future__ import annotations

import inspect
import itertools
import json
import os
import random
import sys
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx
from httpx_sse import EventSource

ROOT = Path(__file__).resolve().parents[4]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent import (  # noqa: E402
    commands_channel,
    gateway_config,
    heartbeat_sender,
    log_filter,
    loop,
    reauth_backoff,
    registration,
    sources,
    storage_wear,
    thermoctl_reader,
)
from protocol.desired_state import DesiredStateEvent, Z2mExternalConfig  # noqa: E402
from protocol.heartbeat import Heartbeat  # noqa: E402
from protocol.registration import AgentRegistrationFile  # noqa: E402
from protocol.version import PROTOCOL_VERSION  # noqa: E402


def write(name: str, cases: list) -> None:
    lines = [json.dumps(case, ensure_ascii=True, separators=(",", ":")) for case in cases]
    (OUT / name).write_text("[" + ",\n".join(lines) + "]\n", encoding="ascii")
    print(f"{name}: {len(cases)} cases")


def recorded_log_inputs() -> list[list[str]]:
    """Every input the Python filter tests use, captured while they run."""
    import tests.test_log_filter as module

    seen: list[list[str]] = []
    real = log_filter.filter_log_lines

    def record(lines):
        seen.append(list(lines))
        return real(lines)

    module.filter_log_lines = record
    for name, test in vars(module).items():
        if not name.startswith("test_") or not callable(test):
            continue
        marks = [m for m in getattr(test, "pytestmark", []) if m.name == "parametrize"]
        if not marks:
            if not inspect.signature(test).parameters:
                test()
            continue
        names = marks[0].args[0]
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
        for values in marks[0].args[1]:
            values = getattr(values, "values", values)
            if len(names) == 1 and not isinstance(values, tuple):
                values = (values,)
            test(**dict(zip(names, values, strict=True)))
    return seen


def log_cases() -> list:
    rng = random.Random(7)  # noqa: S311 -- reproducible cases
    base = [line for group in recorded_log_inputs() for line in group]
    pieces = [
        " | ", "=", " ", "topic=", "zone_id=", "schluessel=", "host=", "port=", "bind=", "name=",
        "extra=", "\u00e4", "\u0663", "\u00b2", "\u0301", "\u203f", "\u200d", "\x1c", "\x85",
        "\u2028", "\t", "\n", ":", "/", "<", "\u00b0C", "18", "-", "_", ".", "\u00df", "Mia",
        "a/zones/1/command/mode/3", "a/zones/1/command/parameter/pi_enabled",
        "a/zones/1/command/boost", "heizung/thermostate/3/preset_mode/get", "stoerung",
    ]
    mutated = []
    for _ in range(2000):
        line = rng.choice(base)
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(line) + 1)
            kind = rng.randrange(4)
            if kind == 0:
                line = line[:at] + rng.choice(pieces) + line[at:]
            elif kind == 1:
                line = line[:at] + line[at + rng.randint(1, 5) :]
            elif kind == 2:
                other = rng.choice(base)
                line = line[:at] + other[rng.randrange(len(other) + 1) :]
            else:
                line = line + " | " + rng.choice(pieces) + rng.choice(pieces) + rng.choice(pieces)
        mutated.append(line)
    cases = []
    for line in base + mutated:
        result = log_filter.filter_log_lines([line])
        cases.append({"line": line, "kept": result.lines, "dropped": result.dropped})
    return cases


def source_cases() -> list:
    rng = random.Random(11)  # noqa: S311 -- reproducible cases
    heads = ["", "ghcr.io/", "docker.io/", "index.docker.io/", "localhost/", "GHCR.IO/", "a.b/",
             "-a.b/", "a..b/", "a-.b/", "koenkk/", "library/", "/", "//", " "]
    middles = ["magicalwig34653/", "koenkk/", "library/", "", "a__b/", "a___b/", "a.-b/", "x--y/"]
    tails = ["thermoctl", "thermoctl-agent", "zigbee2mqtt", "eclipse-mosquitto", "foo", "",
             "thermoctl/", "thermoctl:1", "thermoctl@sha256:00", "thermoctl ", "thermoctl\n",
             "\u00e4", "thermoctl\x1c", "Thermoctl", "\u0410", "a..b"]
    images = sorted({a + b + c for a, b, c in itertools.product(heads, middles, tails)})
    images += ["".join(rng.choice("ab.-_/:@ A\u00e40") for _ in range(rng.randrange(12)))
               for _ in range(1000)]
    return [
        {
            "image": image,
            "normalized": sources.normalize_repository(image),
            "services": [s for s in sources.ALLOWED_SOURCES
                         if sources.image_repo_matches_source(s, image)],
        }
        for image in images
    ]


def gateway_cases() -> list:
    rng = random.Random(13)  # noqa: S311 -- reproducible cases
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        release = Path(directory) / "hosts"
        hosts_files = ["", "broker.example\n", "# x\n  Broker.Example  # y\n", "10.0.0.5\x1c",
                       "a\u2028broker.example", "broker.example extra\n", "#broker.example"]
        paths = [None, "/run/secrets/pw", "/run/secrets/sub/ca", "/etc/passwd", "/run/secretsx"]
        mounts_list = [[], ["/run/secrets/pw"], ["/run/secrets"], ["/run/secrets/"], ["/"],
                       ["/run/secrets/sub"]]
        for _ in range(400):
            host = rng.choice(["broker.example", "BROKER.example", "10.0.0.5", "other", ""])
            data: dict = {"host": host}
            if host:
                data.update(
                    port=rng.choice([1, 1883, 8883]), tls=rng.random() < 0.5,
                    allow_switching=rng.random() < 0.5,
                    devices=rng.choice([[], ["a", "B \u00e4\"\\"], ["\U0001f600\u2028"]]),
                )
                for key in ("ca_cert", "password_file"):
                    value = rng.choice(paths)
                    if value:
                        data[key] = value
                for key in ("username", "client_id"):
                    if rng.random() < 0.3:
                        data[key] = "u=1"
            config = Z2mExternalConfig.model_validate(data)
            hosts = rng.choice(hosts_files)
            mounts = rng.choice(mounts_list)
            current = rng.sample(
                ["A=1", "THERMOCTL_Z2M_EXTERNAL_HOST=old", "THERMOCTL_Z2M_EXTERNAL_PASSWORD=p",
                 "THERMOCTL_Z2M_EXTERNAL_PORT=1", "NOEQUALS", "THERMOCTL_Z2M_EXTERNAL_TLS",
                 "B=x=y"],
                rng.randrange(6),
            )
            release.write_bytes(hosts.encode())
            try:
                gateway_config.check_config(config, mounts=mounts, hosts_release_path=release)
                allowed = True
            except gateway_config.GatewayConfigRejected:
                allowed = False
            env = gateway_config.managed_env(config)
            cases.append({
                "config": data, "hosts": hosts, "mounts": mounts, "current": current,
                "allowed": allowed, "env": env,
                "of": gateway_config.managed_env_of(current),
                "merged": gateway_config.merge_env(current, env),
            })
    return cases


def text_cases() -> list:
    rng = random.Random(17)  # noqa: S311 -- reproducible cases
    alphabet = "a \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\u2028\u2029\u200b="
    samples = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(8))) for _ in range(500)]
    return [{"text": s, "lines": s.splitlines(), "stripped": s.strip()} for s in samples]


def demux_cases() -> list:
    rng = random.Random(19)  # noqa: S311 -- reproducible cases
    cases = []
    for _ in range(300):
        raw = b""
        for _ in range(rng.randrange(5)):
            alphabet = b"ab\n\r \xc3\xa4\xff\x00"
            payload = bytes(rng.choice(alphabet) for _ in range(rng.randrange(12)))
            raw += bytes([rng.randrange(3), 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload
        if rng.random() < 0.4:
            raw = raw[: rng.randrange(len(raw) + 1)]
        cases.append({"raw": raw.hex(), "lines": loop._demultiplex_docker_log_stream(raw)})
    return cases


def retry_after_cases() -> list:
    values = [None, "", "0", "1", "5", "60", "300", "301", "-5", "nan", "inf", "-inf", "abc",
              " 7 ", "1_0", "_1", "1__0", "1e2", "0x10", "+3", "3.5", ".5", "5.", "Infinity",
              "9999999999999999999999", "\u0663", "7\n", "1_0.5_5", "1e1_0"]
    return [
        {"raw": v, "default": d, "value": registration._parse_and_clamp_retry_after(v, d)}
        for v in values
        for d in (60.0, 0.1, 1000.0)
    ]


def token_cases() -> list:
    r = "A" * 43
    tokens = ["", "agent_", f"agent_a_{r}", f"agent_{r}", f"agent__{r}", f"agent_a_b_{r}",
              f"agent_a{r}", f"agent_a_{r[:-1]}", f"agent_a_{r}B", f"x_a_{r}", f"agent_a_{r}\n",
              f"agent_\u00e4_{r}", f"agent_a_{'_' * 43}", f"agent_a_{r[:-1]}=", f"agent_a/b_{r}",
              f"agent_a b_{r}"]
    return [{"token": t, "apartment": registration.apartment_id_from_token(t)} for t in tokens]


def backoff_cases() -> list:
    now = datetime(2026, 12, 23, 10, 0, 0, 250000, tzinfo=UTC)
    ahead = ["2026-12-23T10:00:00.250000+00:00", "2026-12-23T10:30:00+00:00",
             "2026-12-23T11:00:00.250000+00:00", "2026-12-23T11:00:00.250001+00:00",
             "9999-12-31T23:59:59+00:00", "2020-01-01T00:00:00+00:00",
             "2026-12-23T12:30:00+02:00", "2026-12-23 10:01:00Z", "nonsense", ""]
    intervals = ["60.0", "0", "-1", "90.5", "1800", "3600.0", "3600.1", "nan", "inf", " 120 ", "x"]
    contents = [f"next_attempt_at={a}\ninterval_s={i}\n" for a in ahead for i in intervals]
    contents += ["", "interval_s=60\n", "next_attempt_at=2026-12-23T10:00:00+00:00\n",
                 "junk\nnext_attempt_at=2026-12-23T10:01:00+00:00\ninterval_s=60\nx=1\n"]
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reauth_backoff"
        for content in contents:
            path.write_text(content, encoding="utf-8")
            slept: list[float] = []
            reauth_backoff.wait_if_needed(path, now, slept.append)
            reauth_backoff.record_failure(path, now)
            cases.append({"content": content, "slept": slept,
                          "written": path.read_text(encoding="utf-8")})
        path.unlink()
        reauth_backoff.record_failure(path, now.replace(microsecond=0))
        cases.append({"content": None, "slept": [],
                      "written": path.read_text(encoding="utf-8")})
    return cases


def make_tree(root: Path, tree: dict[str, str]) -> None:
    for name, content in tree.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def storage_cases() -> list:
    rng = random.Random(23)  # noqa: S311 -- reproducible cases
    values = {
        "device/type": ["MMC\n", "SD\n", "SDIO\n", "", "  \n"],
        "device/life_time": ["0x01 0x02\n", "0x0B 0x0C\n", "0x00 0x0a\n", "1 2", "0x01\n",
                             "zz 01", "+1 0_2", "-1 1", "0X05 0X06", "0x_1 1"],
        "device/pre_eol_info": ["0x01\n", "0x03", "0x04", "0x00", "x", "1 1", ""],
        "stat": ["1 2 3 4 5 6 700 8\n", "1 2", "a b c d e f g", "0 0 0 0 0 0 -5", ""],
    }
    extcsd = [None, "eMMC Life Time Estimation A [EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_A]: 0x02\n"
              "[EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_B]: 0x0c\n x [EXT_CSD_PRE_EOL_INFO]: 0x02\n",
              "[EXT_CSD_PRE_EOL_INFO]: 0x2", "nothing"]
    cases = []
    for _ in range(250):
        tree: dict[str, str] = {}
        for device in rng.sample(["mmcblk0", "mmcblk1", "mmcblk0boot0", "sda"], rng.randrange(4)):
            for name, choices in values.items():
                if rng.random() < 0.85:
                    tree[f"block/{device}/{name}"] = rng.choice(choices)
            tree.setdefault(f"block/{device}/size", "1")
        for partition in rng.sample(["mmcblk0p1", "mmcblk0p2", "mmcblk1p1", "sda1"],
                                    rng.randrange(4)):
            tree[f"fs/ext4/{partition}/errors_count"] = rng.choice(["0", "3\n", "x", ""])
        text = rng.choice(extcsd)
        with tempfile.TemporaryDirectory() as directory:
            make_tree(Path(directory), tree)
            report = storage_wear.read_storage_report(Path(directory), extcsd_text=text)
        cases.append({"tree": tree, "extcsd": text, "report": report.model_dump(mode="json")})
    return cases


def thermoctl_cases() -> list:
    good = {
        "version": "1.2.3", "mode": "live",
        "control": {"last_decision": "2026-12-23T09:59:00+01:00", "zones": 4,
                    "zones_with_heat_demand": 1, "zones_without_reading": 0},
        "devices": {"zigbee_bridge": "online", "weakest_battery_percent": 40,
                    "worst_signal_quality": 90, "silent_devices": 0,
                    "per_device": [{"device_id": "0x00158d0001a2b3c4", "battery_percent": 40}]},
        "open_faults": [{"kind": "sensor_fault", "since": "2026-12-23T08:00:00Z", "zone": "1"},
                        {"kind": "from_the_future", "since": "x", "zone": "1"}, 5],
    }
    bodies: list[tuple[int, str]] = [(200, json.dumps(good))]
    for key in good:
        bodies.append((200, json.dumps({k: v for k, v in good.items() if k != key})))
        for value in (None, 5, "x", [], {}, -1, True):
            bodies.append((200, json.dumps({**good, key: value})))
    bodies += [(200, "not json"), (200, "[]"), (200, "null"), (200, '"x"'), (401, "{}"),
               (403, ""), (404, ""), (500, ""), (204, ""), (302, "")]
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        token = Path(directory) / "token"
        token.write_text("tok\n", encoding="ascii")
        for status, body in bodies:
            transport = httpx.MockTransport(
                lambda request, s=status, b=body: httpx.Response(s, content=b.encode()))
            snapshot = thermoctl_reader.read_thermoctl(
                "http://127.0.0.1:1", token, transport=transport)
            cases.append({
                "status": status, "body": body,
                "thermoctl": snapshot.thermoctl.model_dump(mode="json"),
                "control": snapshot.control and snapshot.control.model_dump(mode="json"),
                "devices": snapshot.devices and snapshot.devices.model_dump(mode="json"),
                "open_faults": [f.model_dump(mode="json") for f in snapshot.open_faults],
            })
    return cases


def system_cases() -> list:
    rng = random.Random(29)  # noqa: S311 -- reproducible cases
    uptimes = ["123.45 1.0\n", "0.9", "", "x y", "-0.5 0", "1_000.5 2", None]
    cases = []
    for _ in range(120):
        total = rng.choice([0, 8, 200, 1000, 3_884_000])
        available = rng.randrange(total + 1) if total else 0
        meminfo = f"MemTotal: {total} kB\nMemFree: 1 kB\nMemAvailable:   {available} kB\n"
        meminfo = rng.choice([meminfo, meminfo, "MemTotal: x kB\n", "", "MemTotal: 5\n"])
        uptime = rng.choice(uptimes)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "meminfo").write_text(meminfo)
            if uptime is not None:
                (root / "uptime").write_text(uptime)
            state = thermoctl_reader.read_system_state(
                proc_root=root, data_path=root / "missing", clock_drift_s=None)
        cases.append({"uptime": uptime, "meminfo": meminfo, "state": state.model_dump(mode="json")})
    return cases


def buffer_cases() -> list:
    """The heartbeat buffer file as Python writes it."""
    beat = {
        "apartment": "flat-1", "sent_at": "2026-12-23T10:00:00.123456Z", "agent": "0.1.0-dev",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"version": None, "reachable": False, "mode": None},
        "control": None, "devices": None,
        "system": {"uptime_s": 1, "memory_free_percent": 2, "disk_free_percent": None,
                   "clock_drift_s": -0.5},
        "open_faults": [{"kind": "stuck_sensor", "since": "2026-12-23T08:00:00+01:00",
                         "zone": "K\u00fcche"}],
        "fleet_path": {"active": "primary", "primary": "ok", "fallback": None},
        "storage": {"medium": "other"},
    }
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "buffer"
        heartbeat_sender._save_buffer(path, [Heartbeat.model_validate(beat)] * 2)
        return [{"file": path.read_text(encoding="utf-8")}]


def sse_cases() -> list:
    """Chunked byte streams and the events httpx_sse makes of them."""
    rng = random.Random(31)  # noqa: S311 -- reproducible cases
    pieces = [b"data: a", b"data:b", b"data", b"event: desired_state", b"event:", b"id: 1.2",
              b"id:", b"id: x\0y", b": ping", b"retry: 5", b"retry: x", b"junk: 1", b"data:  two ",
              "data: K\u00fcche \u2028 end".encode(), b"\xff\xfe", b""]
    ends = [b"\n", b"\n", b"\r\n", b"\r", b"\n\n", b""]
    cases = []
    for _ in range(600):
        stream = b"".join(rng.choice(pieces) + rng.choice(ends) for _ in range(rng.randrange(12)))
        cuts = sorted(rng.randrange(len(stream) + 1) for _ in range(rng.randrange(5)))
        spans = zip([0, *cuts], [*cuts, len(stream)], strict=True)
        chunks = [stream[a:b] for a, b in spans if a < b]
        response = httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=iter(chunks))
        events = [[e.event if e.event != "message" else "", e.data, e.id]
                  for e in EventSource(response).iter_sse()]
        cases.append({"chunks": [c.hex() for c in chunks], "events": events})
    return cases


def command_event_cases() -> list:
    """What the command channel makes of the `data:` of one event."""
    good = {"id": "c1", "command": "report_now", "issued_at": "2026-12-23T10:00:00Z",
            "expires_at": "2026-12-23T10:15:00Z",
            "protocol_version": PROTOCOL_VERSION}
    raws = [json.dumps(good), "", "x", "[]", "null", "1", '"id"', '{"id": 5}', '{"id": "only"}']
    for key in good:
        raws.append(json.dumps({k: v for k, v in good.items() if k != key}))
        for value in (None, 0, 5, "x", "open_access", "reboot", 999, [], True):
            raws.append(json.dumps({**good, key: value}))
    for extra in ({"lines": 5}, {"lines": 0}, {"lines": 501}, {"command": "fetch_logs"},
                  {"command": "fetch_logs", "lines": 500}, {"unknown": 1}):
        raws.append(json.dumps({**good, **extra}))
    cases = []
    for raw in raws:
        item = commands_channel._parse_event_data(raw)
        rejected = isinstance(item, commands_channel.RejectedCommand)
        cases.append({"raw": raw, "rejected": rejected, "id": item.id,
                      "command": None if rejected else item.model_dump(mode="json")})
    return cases


def state_file_cases() -> list:
    """The bytes Python writes into its state files."""
    digest = "sha256:" + "ab" * 32
    service = {"image": "ghcr.io/x/y", "version": "1.0 \u00e4", "digest": digest}
    event = {"desired_state": {
        "revision": 7,
        "services": dict.fromkeys(("thermoctl", "zigbee2mqtt", "mosquitto", "agent"), service),
        "window": {"from_": "10:00", "until": "16:30:05", "not_below_outdoor_temp_c": -5},
        "z2m_external": None}, "pilot_mode": True}
    gateway = {"host": "broker.lan", "port": 8883, "tls": True, "devices": ["K\u00fcche"]}
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "file"
        for z2m in (None, gateway):
            event["desired_state"]["z2m_external"] = z2m
            loop._save_held_desired_state(path, DesiredStateEvent.model_validate(event))
            cases.append({"kind": "held", "file": path.read_text(encoding="utf-8")})
        loop._save_failed_rollback(path, loop._FailedRollback(7, "mosquitto", digest))
        cases.append({"kind": "rollback", "revision": 7, "service": "mosquitto",
                      "digest": digest, "file": path.read_text()})
        for since in (1766484000.0, 1766484000.123456, 0.1):
            loop._save_pending_swap(path, loop.PendingSwap("thermoctl", digest, digest, since))
            cases.append({"kind": "swap", "since": since, "digest": digest,
                          "file": path.read_text()})
    now = datetime(2026, 12, 23, 11, 0, 0, 5, tzinfo=timezone(timedelta(hours=1)))
    for apartment in ("flat-1", 'a "quoted" \u00e4\n\x7f\x01 flat'):
        for watchdog in (None, ("sha256:aa", "sha256:bb")):
            with tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "state.env"
                if watchdog:
                    state.write_text(f"desired={watchdog[0]}\nproven={watchdog[1]}\n")
                payload = loop._build_device_config_snapshot(apartment, "0.1.0-dev", now, state)
            cases.append({"kind": "device_config", "apartment": apartment,
                          "watchdog": watchdog, "file": payload.decode("utf-8")})
    return cases


def maintenance_cases() -> list:
    """The real `MaintenanceExecutor` answering a sequence of requests: the
    security boundary, decision by decision. Only the public key is recorded."""
    import socket as sockets
    import uuid

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from agent import maintenance
    from fleet.maintenance_signer import sign_grant
    from protocol import maintenance as wire

    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    public = wire.encode_signature(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    base = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    digest = "sha256:" + "ab" * 32
    files = {
        "proc/uptime": "3601.75 100.00\n",
        "proc/loadavg": "0.42 0.30 0.20 1/100 999\n",
        "proc/meminfo": "MemTotal:        1000 kB\nMemFree: 1 kB\nMemAvailable:     500 kB\n",
        "thermal": "48312\n",
        "throttled": "throttled=0x50005\n",
        "resolv.conf": "nameserver 192.0.2.1\nsearch x.invalid\nnameserver 192.0.2.2\n",
        "route": "Iface\tDestination\tGateway\neth0\t00000000\t0100A8C0\n",
        "net/eth0/operstate": "up\n",
        "net/wlan0/operstate": "dormant\n",
        "net/wg0/operstate": "unknown\n",
        "net/wwan0/operstate": "down\n",
        "net/br-1/operstate": "up\n",
        "net/lo/operstate": "unknown\n",
        "rtc0": "",
        "zigbee.json": json.dumps({
            "taken_at": "2026-12-03T11:00:00Z",
            "nodes": [{"role": "coordinator", "depth": 0, "lqi": None},
                      {"role": "router", "depth": 1, "lqi": 200},
                      {"role": "end_device", "depth": None, "lqi": 40}],
            "links": [{"source": 1, "target": 0, "lqi": 200},
                      {"source": 2, "target": 1, "lqi": 40}],
        }),
    }
    logs = [
        "2026-12-03 10:00:00,000 INFO thermoctl.control zone=Secret temperature=21.5",
        "2026-12-03 10:00:01,000 ERROR thermoctl.zigbee device 0x00124b0012345678 gone",
        "Traceback (most recent call last):",
    ]
    inspect = {
        "thermoctl": {"Image": digest, "RestartCount": 2,
                      "State": {"Status": "running", "Health": {"Status": "healthy"}}},
        "mosquitto": {"Image": "not-a-digest", "RestartCount": -1,
                      "State": {"Status": "weird"}},
        "zigbee2mqtt": {"Image": digest, "RestartCount": 0,
                        "State": {"Status": "exited", "Health": {"Status": "odd"}}},
    }

    def state_of(name: str) -> dict:
        data = inspect[name]
        health = data["State"].get("Health") or {}
        return {"status": data["State"].get("Status"), "started_at": None,
                "restart_count": data.get("RestartCount"), "health": health.get("Status"),
                "image": data.get("Image")}

    def hexid() -> str:
        return uuid.uuid4().hex

    def signed(classes, *, start=-60, end=3000, apartment="flat-1", by=key, grant_id=None):
        grant = wire.MaintenanceGrant(
            grant_id=grant_id or hexid(), apartment_id=apartment, classes=classes,
            person="technician", reason="parity",
            not_before=base + timedelta(seconds=start),
            expires_at=base + timedelta(seconds=end),
        )
        return sign_grant(by, grant)

    def call(tool, grant, *, expires=120, **extra):
        return wire.MaintenanceRequest(
            request_id=hexid(), expires_at=base + timedelta(seconds=expires),
            tool=tool, grant=grant, **extra,
        )

    def revoke(grant_id):
        return wire.MaintenanceRequest(
            request_id=hexid(), expires_at=base + timedelta(seconds=120),
            revoke_grant_id=grant_id,
        )

    steps: list[dict] = []

    def step(request, *, at=0, **flags):
        steps.append({"request": request, "at": at, **flags})

    see = signed(["see"])
    for tool in ("system_status", "services", "network", "zigbee", "logs",
                 "control_probe_status"):
        step(call(tool, see))
    step(call("logs", see, lines=1))
    check_grant = signed(["check"])
    step(call("self_test", check_grant))
    step(call("connectivity_check", check_grant))
    step(call("self_test", see))
    first = call("system_status", see)
    step(first)
    step(first, at=1)
    step(first, at=2, restart=True)
    step(call("system_status", see, expires=0))
    step(call("system_status", signed(["see"], by=other)))
    tampered = signed(["see"])
    step(call("system_status", tampered.model_copy(
        update={"payload": tampered.payload.replace("technician", "somebody..")})))
    step(call("system_status", signed(["see"], apartment="flat-2")))
    step(call("system_status", signed(["see"], start=301)))
    step(call("system_status", signed(["see"], start=300)))
    step(call("system_status", signed(["see"], start=-600, end=0)))
    step(call("system_status", see, expires=10**8), at=-(400 * 86400))
    revoked_id = hexid()
    revocation = revoke(revoked_id)
    step(revocation)
    step(revocation, at=1)
    step(call("system_status", signed(["see"], grant_id=revoked_id)), at=2)
    step(call("system_status", signed(["see"], grant_id=revoked_id)), at=3, restart=True)
    step(call("shell", signed(["shell"], end=3), command="true"))
    step(call("shell", signed(["shell"]), command='printf "\\n\u00e4"'))
    step(call("shell", see, command="true"))
    step(call("control_probe", signed(["fix"]), output=7))
    step(call("self_test", check_grant), broken_log=True)
    step(call("shell", signed(["shell"]), command="true"), broken_log=True)
    step(call("system_status", see), broken_log=True)
    step(call("system_status", see), no_key=True)
    step(revoke(hexid()), at=-(400 * 86400))
    step(call("system_status", see), corrupt_state=True)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name, content in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(content, encoding="utf-8")
        listener = sockets.socket(sockets.AF_UNIX)
        listener.bind(str(root / "docker.sock"))
        state_dir = root / "state"
        state_dir.mkdir()
        log = state_dir / "agent.log"
        sources = maintenance.MaintenanceSources(
            state_dir=state_dir, agent_version="0.1.0-dev",
            zigbee_snapshot_path=root / "zigbee.json",
            log_reader=lambda container, lines: logs[-lines:],
            container_state_reader=state_of,
            shell_runner=lambda command, timeout: maintenance.run_shell_via_socket(
                command, timeout, root / "no-shell.sock"),
            sys_class_net=root / "net", resolv_conf=root / "resolv.conf",
            proc_route=root / "route", proc_dir=root / "proc", thermal_path=root / "thermal",
            throttled_path=root / "throttled", rtc_path=root / "rtc0",
            docker_socket=root / "docker.sock",
        )
        now = [base]

        def executor(with_key=True):
            return maintenance.MaintenanceExecutor(
                apartment_id="flat-1", public_key=key.public_key() if with_key else None,
                state_path=state_dir / "maintenance_state.json", local_log_path=log,
                sources=sources, now=lambda: now[0],
            )

        current = executor()
        recorded = []
        written: list[str] = []
        for item in steps:
            now[0] = base + timedelta(seconds=item["at"])
            if item.get("restart"):
                current = executor()
            if item.get("broken_log"):
                if log.is_file():
                    written += log.read_text(encoding="utf-8").splitlines()
                    log.unlink()
                log.mkdir(exist_ok=True)
            elif log.is_dir():
                log.rmdir()
            if item.get("corrupt_state"):
                (state_dir / "maintenance_state.json").write_text('{"seen": []}')
            user = executor(with_key=False) if item.get("no_key") else current
            result = user.handle(item["request"])
            recorded.append({
                "request": json.loads(item["request"].model_dump_json()),
                "at": now[0].isoformat(),
                "flags": sorted(k for k in item if k not in ("request", "at")),
                "result": json.loads(result.model_dump_json()),
                "state": json.loads((state_dir / "maintenance_state.json").read_text()),
            })
        written += log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        listener.close()
    return [{
        "public_key": public, "files": files, "logs": logs, "inspect": inspect,
        "steps": recorded,
        "local_log": [line.split(" ", 1)[1] for line in written],
    }]


def cli_cases() -> list:
    """What argparse hands to `_run_agent`/`_run_register` for these arguments."""
    from agent import __main__ as cli

    seen: dict = {}

    def capture(args):
        seen.update({k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()})
        return 0

    real = cli._run_agent, cli._run_register
    cli._run_agent = cli._run_register = capture
    saved = os.environ.pop("THERMOCTL_URL", None)
    vectors = [
        ["register"],
        ["register", "--data-dir", "/d", "--registration-file=/r.json"],
        ["run"],
        ["run", "--apartment-id", "flat-1", "--apartment-id=flat-2", "--data-dir", "/d"],
        ["run", "--restore-poll-interval-s", " 1_0.5 ", "--thermoctl-url", "http://127.0.0.1:9"],
    ]
    run_options = [
        "registration-file", "watchdog-state-file", "led-status-file", "health-report-file",
        "backup-recipients-file", "backup-staging-dir", "zigbee-snapshot-file",
        "thermoctl-token-file", "thermoctl-db-file", "zigbee2mqtt-dir", "restore-staging-dir",
        "restore-mover-status-file", "maintenance-public-key",
    ]
    vectors += [["run", f"--{name}", f"/x/{name}"] for name in run_options]
    cases = []
    try:
        for env in (None, "http://127.0.0.1:7"):
            for vector in vectors:
                if env is None:
                    os.environ.pop("THERMOCTL_URL", None)
                else:
                    os.environ["THERMOCTL_URL"] = env
                seen.clear()
                cli.main(vector)
                cases.append({"argv": vector, "env": env, "parsed": dict(seen)})
    finally:
        cli._run_agent, cli._run_register = real
        os.environ.pop("THERMOCTL_URL", None)
        if saved is not None:
            os.environ["THERMOCTL_URL"] = saved
    return cases


def registration_file_cases() -> list:
    """Which registration files Python reads, and as what."""
    good = {"fleet_address": "https://fleet.example.org", "registration_code": "code"}
    spare = {**good, "fallback_fleet_address": "https://spare.example.net"}
    documents: list = [good, spare, {**good, "fallback_fleet_address": None},
                       {**good, "apartment": "flat-1", "valid_until": "x", "unknown": [1]},
                       {}, [], "code", 5, None]
    # Fields an older card was written with.
    for old in ("certificate_fingerprint", "fallback_certificate_fingerprint"):
        for value in ("sha256:" + "0" * 64, "", "nonsense", None, 5, {}):
            documents += [{**good, old: value}, {**spare, old: value}]
    for key in ("fleet_address", "registration_code"):
        documents.append({k: v for k, v in good.items() if k != key})
        documents += [{**good, key: value} for value in ("", None, 5, True, [], {})]
    for address in ("", 5, "http://spare.example.net", "https://FLEET.example.org:8443",
                    "https://", "spare.example.net", "https://spare.example.net/api"):
        documents.append({**good, "fallback_fleet_address": address})
    documents.append({**good, "fleet_address": "https://fleet.example.org/api",
                      "fallback_fleet_address": "https://spare.example.net/api/"})
    cases = []
    for text in [json.dumps(d) for d in documents] + ["", "{", "{} x", '{"a":1,}']:
        try:
            parsed = AgentRegistrationFile.model_validate_json(text).model_dump(mode="json")
        except ValueError:
            parsed = None
        cases.append({"text": text, "parsed": parsed})
    return cases


def pending_cases() -> list:
    """What Python resumes from `registration_pending`."""
    digest = "d" * 64
    good = {"registration_id": "r1", "code_sha256": digest}
    contents: list = [json.dumps(good), "", "x", "[]", "null", "5", '"r1"', "{}",
                      json.dumps({**good, "extra": 1}), json.dumps(good)[:-3]]
    for key in good:
        contents.append(json.dumps({k: v for k, v in good.items() if k != key}))
    for value in ("", "other", None, 5, []):
        contents.append(json.dumps({**good, "code_sha256": value}))
    for value in ("", "r/\u00fc", 7, -3, 10**30):
        contents.append(json.dumps({**good, "registration_id": value}))
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        data = Path(directory)
        cases.append({"content": None, "id": registration._load_pending(data, digest)})
        for content in contents:
            (data / "registration_pending").write_text(content, encoding="utf-8")
            cases.append({"content": content, "digest": digest,
                          "id": registration._load_pending(data, digest)})
    return cases


if __name__ == "__main__":
    write("maintenance.json", maintenance_cases())
    write("cli.json", cli_cases())
    write("log_filter.json", log_cases())
    write("sources.json", source_cases())
    write("gateway_config.json", gateway_cases())
    write("text.json", text_cases())
    write("demux.json", demux_cases())
    write("retry_after.json", retry_after_cases())
    write("tokens.json", token_cases())
    write("backoff.json", backoff_cases())
    write("state_files.json", state_file_cases())
    write("sse.json", sse_cases())
    write("command_events.json", command_event_cases())
    write("storage.json", storage_cases())
    write("thermoctl.json", thermoctl_cases())
    write("system.json", system_cases())
    write("registration_file.json", registration_file_cases())
    write("pending.json", pending_cases())
    write("heartbeat_buffer.json", buffer_cases())
