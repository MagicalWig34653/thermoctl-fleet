"""Mixed operation: the Python agent registers, reports and works a command
against the Rust server, then the Python server takes over the same database
and the same agent goes on."""

from __future__ import annotations

import json
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
from agent.commands_channel import receive_commands, report_result
from agent.heartbeat_sender import send_heartbeat
from agent.registration import register
from agent.transport import build_client
from protocol import (
    CommandResult,
    CommandType,
    Heartbeat,
    verification_code_for,
)
from tests.tls_support import write_tls_files

import harness

APARTMENT = "house7-a03"


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


@contextmanager
def tls_front(cert: Path, key: Path, backend: list[int]) -> Iterator[int]:
    """What a reverse proxy does in front of the service: ends TLS and passes
    the bytes to whichever server `backend[0]` names at that moment."""

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    listener = socket.create_server(("127.0.0.1", 0))

    def serve(raw: socket.socket) -> None:
        try:
            client = context.wrap_socket(raw, server_side=True)
            upstream = socket.create_connection(("127.0.0.1", backend[0]))
        except OSError:
            raw.close()
            return
        threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
        _pipe(upstream, client)

    def accept() -> None:
        while True:
            try:
                raw, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(raw,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()


def heartbeat() -> Heartbeat:
    now = datetime.now(UTC).isoformat()
    return Heartbeat.model_validate({
        "apartment": APARTMENT, "sent_at": now, "agent": "1.0.0", "protocol_version": 1,
        "thermoctl": {"version": "2.0.0", "reachable": True, "mode": "active"},
        "control": None, "devices": None, "system": {}, "open_faults": [],
    })


def test_python_agent_against_rust_then_python_server(tmp_path: Path) -> None:
    harness.rust_binary()
    url = harness.new_database(tmp_path / "fleet.db")
    storage = harness.fleet_storage.create_storage(url)
    now = datetime.now(UTC)
    property_id = storage.create_property("Parkallee 3", "Parkallee 3").id
    storage.create_apartment(
        APARTMENT, property_id=property_id, label="Wohnung 02", floor=None,
        orientation=None, state="vacant", heating_circuits=2, pilot_mode=False,
    )
    storage.register_device(
        "gateway", model="rpi5", acquisition_date=date(2026, 1, 2),
        image_version="1.0.0", watchdog_version="1.0.0",
    )
    code = storage.prepare_device("gateway", ui_username="ui", confirmed_reset=True, now=now)

    ca, cert, key, fingerprint = write_tls_files(tmp_path / "tls", "", "127.0.0.1")
    rust = harness.Server("rust", url, tmp_path / "server", {})
    python = harness.Server("python", url, tmp_path / "server", {})
    data_dir = tmp_path / "agent"
    buffer = tmp_path / "buffer.json"
    outbox = tmp_path / "outbox.json"
    last_id = tmp_path / "last-event-id"
    backend = [rust.port]

    with tls_front(cert, key, backend) as port:
        address = f"https://127.0.0.1:{port}"
        registration_file = tmp_path / "agent-registration.json"
        registration_file.write_text(json.dumps({
            "fleet_address": address, "registration_code": code,
            "certificate_fingerprint": fingerprint,
        }))

        def landlord_confirms(_seconds: float) -> None:
            public_key = storage.get_active_registration_for_device("gateway").public_key
            storage.confirm_device(
                "gateway", APARTMENT, verification_code_for(public_key), ui_user="ui",
                reason="install", replace_previous=False, previous_device_target_state=None,
                now=datetime.now(UTC),
            )

        def client(token: str) -> httpx.Client:
            made = build_client(address, fingerprint, ca_file=ca)
            made.headers["Authorization"] = f"Bearer {token}"
            return made

        def work_one_command(token: str, kind: CommandType) -> str:
            command = storage.create_command(
                APARTMENT, kind, lines=None, ui_username="ui", now=datetime.now(UTC),
                reason="test",
            )
            with client(token) as http:
                stream = receive_commands(http, last_id)
                received = next(stream)
                stream.close()
                assert received.id == command.id
                report_result(
                    http,
                    CommandResult(id=received.id, successful=True, duration_s=0.1),
                    outbox_path=outbox,
                )
            record = next(
                r for r in storage.list_commands_for_apartment(APARTMENT)
                if r.command_id == command.id
            )
            assert record.successful is True
            return storage.get_epoch()

        rust.start()
        try:
            outcome = register(
                registration_file, data_dir, max_polls=5, ca_file=ca, sleep=landlord_confirms
            )
            token = outcome.token
            with client(token) as http:
                assert send_heartbeat(http, heartbeat(), apartment=APARTMENT, buffer_path=buffer)
            assert storage.get_latest_heartbeat(APARTMENT) is not None
            epoch_of_rust = work_one_command(token, CommandType.REPORT_NOW)
        finally:
            rust.stop()

        # Down: the heartbeat is buffered and sent with the next one.
        with client(token) as http:
            assert not send_heartbeat(
                http, heartbeat(), apartment=APARTMENT, buffer_path=buffer
            )

        backend[0] = python.port
        python.start()
        try:
            assert register(registration_file, data_dir, ca_file=ca).already_registered
            with client(token) as http:
                assert send_heartbeat(http, heartbeat(), apartment=APARTMENT, buffer_path=buffer)
            epoch_of_python = work_one_command(token, CommandType.REPORT_NOW)
        finally:
            python.stop()

        # And back again.
        backend[0] = rust.port
        rust.start()
        try:
            with client(token) as http:
                assert send_heartbeat(http, heartbeat(), apartment=APARTMENT, buffer_path=buffer)
            work_one_command(token, CommandType.BACKUP_NOW)
        finally:
            rust.stop()

    with storage.engine.connect() as connection:
        from sqlalchemy import text

        assert connection.execute(text("SELECT COUNT(*) FROM heartbeats")).scalar() == 4
    # Every start rotates the epoch, so no resume point survives a change of server.
    assert epoch_of_rust != epoch_of_python
    storage.engine.dispose()
