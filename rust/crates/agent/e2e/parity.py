"""End-to-end parity: the real Python fleet server on 127.0.0.1 with a temporary
database, driven against the Rust agent, then the Python agent on the data
directory the Rust agent left behind, then the Rust agent again.

    PYTHONPATH=. python rust/crates/agent/e2e/parity.py rust/target/release/thermoctl-agent

Everything (CA, keys, database, state) is created in a temporary directory.
There is no container engine: nothing here reaches a point that needs one.
"""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import pyrage

from agent import sources
from fleet.storage import create_storage, upgrade
from protocol.commands import CommandType
from protocol.desired_state import DesiredState
from tools.test_tls import generate_ca_and_leaf

APARTMENT = "flat-parity"
DEVICE = "sn-parity"
USER = "parity"

checks = 0


def check(condition: object, what: str) -> None:
    global checks
    if not condition:
        raise AssertionError(what)
    checks += 1
    print(f"  ok {what}", flush=True)


def wait_for(probe: Callable[[], object], what: str, timeout: float = 200.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = probe()
        if found:
            check(True, what)
            return found
        time.sleep(0.5)
    raise AssertionError(f"timed out: {what}")


class Fleet:
    def __init__(self, root: Path) -> None:
        bundle = generate_ca_and_leaf(["127.0.0.1"])
        self.ca, cert, key = root / "ca.pem", root / "cert.pem", root / "key.pem"
        self.ca.write_bytes(bundle.ca_pem)
        cert.write_bytes(bundle.cert_pem)
        key.write_bytes(bundle.key_pem)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"https://127.0.0.1:{port}"
        self.database = root / "fleet.db"
        url = f"sqlite:///{self.database}"
        upgrade(url)
        self.storage = create_storage(url)
        self.log = (root / "fleet.log").open("ab")
        self.env = dict(
            os.environ,
            FLEET_DATABASE_URL=url,
            FLEET_TOTP_KEY=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
            FLEET_BACKUP_STORAGE_DIR=str(root / "blobs"),
            FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR=str(root / "bundles"),
        )
        self.command = [
            sys.executable, "-m", "uvicorn", "fleet.app:app",
            "--host", "127.0.0.1", "--port", str(port),
            "--ssl-certfile", str(cert), "--ssl-keyfile", str(key),
            "--timeout-graceful-shutdown", "2",
        ]
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self.process = subprocess.Popen(self.command, env=self.env, stdout=self.log,  # noqa: S603 -- the server under test
                                        stderr=self.log)
        context = ssl.create_default_context(cafile=str(self.ca))

        def up() -> bool:
            try:
                urllib.request.urlopen(f"{self.url}/healthz", context=context, timeout=1)  # noqa: S310 -- https on 127.0.0.1
                return True
            except OSError:
                return False

        wait_for(up, "fleet server is up", 30)

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None

    def rows(self, query: str, *values: object) -> list[tuple]:
        connection = sqlite3.connect(self.database, timeout=10)
        try:
            return connection.execute(query, values).fetchall()
        finally:
            connection.close()

    def command_result(self, kind: CommandType, lines: int | None = None) -> str:
        return self.storage.create_command(
            APARTMENT, kind, lines=lines, ui_username=USER, now=datetime.now(UTC)
        ).id

    def result_of(self, command_id: str) -> tuple | None:
        found = self.rows(
            "select successful, error_text from commands where command_id = ? "
            "and successful is not null",
            command_id,
        )
        return found[0] if found else None


class Device:
    def __init__(self, root: Path, fleet: Fleet, rust: str) -> None:
        self.root, self.fleet, self.rust = root, fleet, rust
        self.data = root / "data"
        root.mkdir(exist_ok=True)
        self.run_dir = root / "run"
        self.run_dir.mkdir()
        self.source = root / "live"
        (self.source / "z2m").mkdir(parents=True)
        connection = sqlite3.connect(self.source / "thermoctl.db")
        connection.execute("create table rooms (name text)")
        connection.execute("insert into rooms values ('parity')")
        connection.commit()
        connection.close()
        (self.source / "z2m" / "database.db").write_bytes(b"device table")
        (self.source / "z2m" / "coordinator_backup.json").write_bytes(b'{"k":1}')
        self.keys = [pyrage.x25519.Identity.generate() for _ in range(2)]
        self.recipients = root / "recipients.txt"
        self.recipients.write_text("".join(f"{k.to_public()}\n" for k in self.keys))
        self.env = dict(os.environ, SSL_CERT_FILE=str(fleet.ca), PYTHONUNBUFFERED="1")

    def program(self, implementation: str) -> list[str]:
        return [self.rust] if implementation == "rust" else [sys.executable, "-m", "agent"]

    def register_command(self, implementation: str) -> list[str]:
        return self.program(implementation) + [
            "register", "--registration-file", str(self.root / "agent-registration.json"),
            "--data-dir", str(self.data),
        ]

    def verification_code(self) -> str | None:
        for path in self.data.glob("*status*"):
            for line in path.read_text().splitlines():
                if line.startswith("verification_code="):
                    return line.split("=", 1)[1]
        return None

    def register_file(self, code: str) -> Path:
        path = self.root / "agent-registration.json"
        path.write_text(json.dumps({
            "apartment": APARTMENT,
            "fleet_address": self.fleet.url,
            "registration_code": code,
            "valid_until": "2099-01-01T00:00:00Z",
            "fallback_fleet_address": None,
        }))
        return path

    def start(self, implementation: str, name: str, live: Path | None = None) -> Agent:
        live = live or self.source
        arguments = {
            "registration-file": self.root / "agent-registration.json",
            "data-dir": self.data,
            "watchdog-state-file": self.run_dir / "state.env",
            "led-status-file": self.run_dir / "led-status.env",
            "health-report-file": self.run_dir / "health.env",
            "backup-recipients-file": self.recipients,
            "backup-staging-dir": self.data / "backup-staging",
            "zigbee-snapshot-file": self.run_dir / "zigbee.json",
            "thermoctl-url": "http://127.0.0.1:9",
            "thermoctl-db-file": live / "thermoctl.db",
            "zigbee2mqtt-dir": live / "z2m",
            "restore-poll-interval-s": 3,
            "restore-staging-dir": self.data / "pending-restore",
            "restore-mover-status-file": self.run_dir / "mover.json",
            "maintenance-public-key": self.root / "no-maintenance-key",
        }
        command = self.program(implementation) + ["run"]
        for option, value in arguments.items():
            command += [f"--{option}", str(value)]
        return Agent(command, self.env, self.root / f"{name}.log")


class Agent:
    def __init__(self, command: list[str], env: dict[str, str], log: Path) -> None:
        self.log = log
        with log.open("ab") as output:
            self.process = subprocess.Popen(command, env=env, stdout=output, stderr=output)  # noqa: S603 -- the agent under test

    def text(self) -> str:
        return self.log.read_text(errors="replace")

    def memory(self) -> dict[str, str]:
        status = Path(f"/proc/{self.process.pid}/status").read_text()
        wanted = ("VmRSS", "VmHWM", "Threads")
        return {
            key: value.strip()
            for key, value in (line.split(":", 1) for line in status.splitlines())
            if key in wanted
        }

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(timeout=15)


def running(agent: Agent, tracebacks_expected: bool = False) -> None:
    check(agent.process.poll() is None, "agent is still running")
    text = agent.text()
    check("panicked" not in text, "no panic")
    if not tracebacks_expected:
        check("Traceback" not in text, "no traceback")


def traced(device: Device, directory: Path, argv: list[str]) -> tuple[list[str], int]:
    done = subprocess.run(  # noqa: S603 -- our own tracer
        [sys.executable, str(Path(__file__).with_name("trace.py")), str(directory), *argv],
        env=device.env, capture_output=True, text=True, timeout=180, check=True,
    )
    found = json.loads(done.stdout)
    return found["operations"], found["code"]


def write_of(operations: list[str], name: str) -> list[str]:
    """The steps that put `name` on disk, up to the sync of its directory."""
    first = next(i for i, step in enumerate(operations) if f"/{name}" in step)
    last = operations.index("fsync ", first)
    return [step.replace(name, "FILE") for step in operations[first:last + 1]
            if not step.startswith("chmod")]


def durability_round(fleet: Fleet, device: Device) -> list[str]:
    """Key and age identity are written before anything is contacted, so a
    fleet that is not there is enough to watch them. Returns how Python puts a
    private file on disk."""
    reference = device.root / "reference"
    reference.mkdir()
    steps = {}
    for function, name in (("agent.registration._write_private_file", "private"),
                           ("agent.safe_io.write_bytes_safe", "state")):
        module, attribute = function.rsplit(".", 1)
        script = (f"import pathlib, {module} as m;"
                  f"m.{attribute}(pathlib.Path({str(reference / name)!r}), b'x')")
        operations, code = traced(device, reference, [sys.executable, "-c", script])
        check(code == 0, f"Python writes a {name} file under the tracer")
        steps[name] = write_of(operations, name)

    scratch = device.root / "scratch"
    scratch.mkdir(mode=0o700)
    nowhere = device.root / "nowhere.json"
    nowhere.write_text(json.dumps({"fleet_address": "https://127.0.0.1:1",
                                   "registration_code": "parity"}))
    operations, code = traced(device, scratch, [
        device.rust, "register", "--registration-file", str(nowhere),
        "--data-dir", str(scratch),
    ])
    check(code == 1, "Rust register fails without a fleet")
    check(write_of(operations, "device_private_key.pem") == steps["private"],
          f"the key is put on disk like Python does: {operations}")
    check(write_of(operations, "age_identity.txt") == steps["state"],
          f"the age identity is put on disk like Python does: {operations}")
    return steps["private"]


def interrupted_registration(fleet: Fleet, device: Device, agents: list[Agent],
                             first: str) -> None:
    """One implementation starts waiting and loses power."""
    register = Agent(device.register_command(first), device.env,
                     device.root / f"register-{first}.log")
    agents.append(register)
    wait_for(device.verification_code, f"{first} shows the verification code")
    register.process.kill()
    register.process.wait()
    pending = json.loads((device.data / "registration_pending").read_text())
    check(set(pending) == {"registration_id", "code_sha256"}, f"{first} remembers the wait")


def confirm(fleet: Fleet, device: Device, serial: str, apartment: str) -> None:
    fleet.storage.confirm_device(
        serial, apartment, device.verification_code(), ui_user=USER, reason="parity",
        replace_previous=False, previous_device_target_state=None, now=datetime.now(UTC),
    )


def registered(device: Device) -> None:
    check((device.data / "agent_token").stat().st_mode & 0o777 == 0o600, "token mode 600")
    check(not (device.data / "registration_pending").exists(), "nothing left pending")


def resumed_the_other_way(fleet: Fleet, device: Device, agents: list[Agent]) -> None:
    """Rust starts waiting, Python finishes."""
    other = Device(device.root / "second", fleet, device.rust)
    storage = fleet.storage
    property_ = storage.create_property("Other house", "Sample Street 2")
    storage.create_apartment("flat-resume", property_id=property_.id, label="B", floor=None,
                             orientation=None, state="occupied", heating_circuits=1,
                             pilot_mode=False)
    storage.register_device("sn-resume", model="Pi 5", acquisition_date=date(2026, 1, 1),
                            image_version="2026.1", watchdog_version="0.1.0")
    code = storage.prepare_device("sn-resume", ui_username=USER, confirmed_reset=False,
                                  now=datetime.now(UTC))
    other.register_file(code)
    other.data.mkdir(mode=0o700)
    interrupted_registration(fleet, other, agents, "rust")
    confirm(fleet, other, "sn-resume", "flat-resume")
    resumed = Agent(other.register_command("python"), other.env, other.root / "resume.log")
    agents.append(resumed)
    check(resumed.process.wait(timeout=150) == 0, "python resumes the wait rust began")
    registered(other)


def commands_round(fleet: Fleet, device: Device) -> str:
    """report_now, fetch_logs without an engine, backup_now. Returns the id of
    the operational-data backup."""
    before = len(fleet.rows("select id from heartbeats"))
    report = fleet.command_result(CommandType.REPORT_NOW)
    result = wait_for(lambda: fleet.result_of(report), "report_now is answered")
    check(result[0] == 1, f"report_now succeeded: {result}")
    check(len(fleet.rows("select id from heartbeats")) > before, "its heartbeat arrived")

    logs = fleet.command_result(CommandType.FETCH_LOGS, lines=10)
    result = wait_for(lambda: fleet.result_of(logs), "fetch_logs is answered")
    check(result[0] == 0, "fetch_logs fails honestly without a container engine")

    before = len(fleet.rows("select id from backups"))
    backup = fleet.command_result(CommandType.BACKUP_NOW)
    result = wait_for(lambda: fleet.result_of(backup), "backup_now is answered")
    check(tuple(result) == (1, "Gerätekonfiguration: gesichert. Betriebsdaten: gesichert."),
          f"backup_now text: {result}")
    check(len(fleet.rows("select id from backups")) == before + 2, "two backups stored")
    newest = [b for b in fleet.storage.list_backups_for_apartment(APARTMENT)
              if str(b.kind) == "operational_data"]
    newest.sort(key=lambda b: b.created_at)
    return newest[-1].backup_id


def desired_round(fleet: Fleet) -> None:
    services = {
        name: {"image": sources.ALLOWED_SOURCES[name], "version": "1",
               "digest": "sha256:" + "a" * 64}
        for name in ("thermoctl", "mosquitto", "zigbee2mqtt", "agent")
    }
    desired = DesiredState.model_validate({
        "revision": 1,
        "services": services,
        "window": {"from_": "00:00", "until": "23:59", "not_below_outdoor_temp_c": -5.0},
    })
    record = fleet.storage.create_desired_state_revision(
        APARTMENT, desired, ui_username=USER, reason="parity", now=datetime.now(UTC)
    )
    found = wait_for(
        lambda: fleet.rows(
            "select successful, reason from desired_state_outcomes where revision = ?",
            record.revision,
        ),
        f"revision {record.revision} is answered",
    )
    check(found[0][0] == 0 and found[0][1].startswith("pilot_mode is not set"),
          f"rejected without pilot_mode: {found[0][1][:40]}")


def restore_round(fleet: Fleet, device: Device, implementation: str, backup_id: str,
                  name: str) -> None:
    staging = device.data / "pending-restore"
    if staging.exists():
        for path in sorted(staging.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
    empty = device.root / f"empty-{name}"
    (empty / "z2m").mkdir(parents=True)
    agent = device.start(implementation, name, live=empty)
    try:
        recipient = wait_for(
            lambda: fleet.rows(
                "select age_recipient from devices where age_recipient is not null"),
            "the device's age recipient is known",
        )[0][0]
        key_block = pyrage.encrypt(
            str(device.keys[0]).encode(), [pyrage.x25519.Recipient.from_str(recipient)]
        )
        fleet.storage.create_pending_restore(
            APARTMENT, backup_id, key_block, ui_username=USER, now=datetime.now(UTC),
            ttl_s=600,
        )
        database = wait_for(
            lambda: next(iter(staging.rglob("thermoctl.db")), None) if staging.exists() else None,
            "the restore is staged",
        )
        wait_for(lambda: any(staging.rglob("*manifest*")), "with its manifest")
        time.sleep(1)
        connection = sqlite3.connect(f"file:{database}?mode=ro&immutable=1", uri=True)
        check(connection.execute("select name from rooms").fetchall() == [("parity",)],
              "staged database holds the backed up row")
        connection.close()
        z2m = next(iter(staging.rglob("database.db")))
        check(z2m.read_bytes() == b"device table", "staged device table is identical")
        # The live directory is empty on purpose: Python's daily backup says so
        # with a traceback.
        running(agent, tracebacks_expected=implementation == "python")
    finally:
        agent.stop()


def operational_backup_is_readable(fleet: Fleet, device: Device) -> None:
    blobs = [p for p in (fleet.database.parent / "blobs").rglob("*") if p.is_file()]
    readable = 0
    for blob in blobs:
        data = blob.read_bytes()
        if data.startswith(b"age-encryption.org/"):
            for key in device.keys:
                with tarfile.open(fileobj=io.BytesIO(pyrage.decrypt(data, [key]))) as archive:
                    check("thermoctl/thermoctl.db" in archive.getnames(),
                          "either landlord key opens the operational backup")
            readable += 1
            break
    check(readable == 1, "operational backup is encrypted")


def main(rust: str) -> None:
    rust = str(Path(rust).resolve())
    with tempfile.TemporaryDirectory(prefix="parity-") as directory:
        root = Path(directory)
        fleet = Fleet(root)
        device = Device(root, fleet, rust)
        agents: list[Agent] = []
        try:
            run(fleet, device, agents)
        except BaseException:
            for log in sorted(root.glob("*.log")):
                print(f"--- {log.name}\n{log.read_text(errors='replace')[-4000:]}")
            raise
        finally:
            for agent in agents:
                agent.stop()
            fleet.stop()
    print(f"parity: {checks} checks passed")


def run(fleet: Fleet, device: Device, agents: list[Agent]) -> None:
    now = datetime.now(UTC)
    storage = fleet.storage
    property_ = storage.create_property("House", "Sample Street 1")
    storage.create_apartment(APARTMENT, property_id=property_.id, label="A", floor=None,
                             orientation=None, state="occupied", heating_circuits=1,
                             pilot_mode=False)
    storage.register_device(DEVICE, model="Pi 5", acquisition_date=date(2026, 1, 1),
                            image_version="2026.1", watchdog_version="0.1.0")
    code = storage.prepare_device(DEVICE, ui_username=USER, confirmed_reset=False, now=now)

    print("phase: files are on disk the way Python puts them there")
    private_steps = durability_round(fleet, device)

    print("phase: Python begins to register, Rust resumes")
    fleet.start()
    device.register_file(code)
    device.data.mkdir(mode=0o700)
    interrupted_registration(fleet, device, agents, "python")
    confirm(fleet, device, DEVICE, APARTMENT)
    operations, code = traced(device, device.data, device.register_command("rust"))
    check(code == 0, "rust resumes the wait python began, without a second code")
    registered(device)
    check(write_of(operations, "agent_token") == private_steps,
          f"the token is put on disk like Python does: {operations}")

    print("phase: Rust begins to register, Python resumes")
    resumed_the_other_way(fleet, device, agents)

    print("phase: Rust agent, fleet down and back")
    fleet.stop()
    state = device.run_dir / "state.env"
    digest = "sha256:" + "d" * 64
    state.write_text(f"desired={digest}\nproven={digest}\n")
    agent = device.start("rust", "rust-1")
    agents.append(agent)
    buffer = device.data / "heartbeat-buffer.json"
    wait_for(buffer.exists, "heartbeat is buffered while fleet is down", 30)
    fleet.start()
    backup_id = commands_round(fleet, device)
    check(len(fleet.rows("select id from heartbeats")) >= 2, "buffered heartbeat was delivered")
    operational_backup_is_readable(fleet, device)
    desired_round(fleet)
    time.sleep(20)
    print(f"  Rust agent idle: {agent.memory()}")
    running(agent)
    restart = fleet.command_result(CommandType.AGENT_RESTART)
    check(agent.process.wait(timeout=200) == 0, "agent_restart ends the process")
    check(tuple(fleet.result_of(restart)) == (1, None), "after reporting success")
    executed = (device.data / "executed_command_ids").read_text().split()
    check(restart in executed, "executed ids are on disk")
    restore_round(fleet, device, "rust", backup_id, "rust-restore")

    for implementation, name in (("python", "python"), ("rust", "rust-2")):
        print(f"phase: {implementation} agent on the same data directory")
        agent = device.start(implementation, name)
        agents.append(agent)
        backup_id = commands_round(fleet, device)
        desired_round(fleet)
        time.sleep(20)
        print(f"  {implementation} agent idle: {agent.memory()}")
        running(agent)
        later = (device.data / "executed_command_ids").read_text().split()
        check(later[: len(executed)] == executed, "earlier executed ids are kept")
        executed = later

        # A tenant change: the device key in the data directory signs.
        token = (device.data / "agent_token").read_text()
        # The open command stream keeps its authentication; end it. The token is
        # revoked while fleet is down, so that no rotation is cut off half way.
        fleet.stop()
        storage.rotate_apartment_token_for_tenant_change(
            APARTMENT, "parity", USER, datetime.now(UTC)
        )
        fleet.start()
        wait_for(lambda token=token: (device.data / "agent_token").read_text() != token,
                 "token is rotated with the stored device key")
        report = fleet.command_result(CommandType.REPORT_NOW)
        wait_for(lambda report=report: fleet.result_of(report), "and the new token works")
        executed = (device.data / "executed_command_ids").read_text().split()
        # Python logs a traceback for every 401 its threads see during a rotation.
        running(agent, tracebacks_expected=implementation == "python")
        agent.stop()
        restore_round(fleet, device, implementation, backup_id, f"{name}-restore")


if __name__ == "__main__":
    main(sys.argv[1])
