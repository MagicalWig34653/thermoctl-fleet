"""The body caps with their real values, against both servers over a bare
socket: a declared length is refused without a byte of body, a chunked body
as soon as it passes the cap."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from protocol import MAX_BACKUP_UPLOAD_BYTES, MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES
from tests.conftest import set_apartment_token

import harness

APARTMENT = "house7-a03"
TOKEN = f"agent_{APARTMENT}_" + "a" * 43
HASH = "0" * 64
BACKUP = f"/v1/backups?kind=operational_data&content_hash={HASH}"
BUNDLE = f"/v1/commands/{'0' * 32}/bundle?content_hash={HASH}"
HEARTBEAT_CAP = 64 * 1024
BATCH_CAP = 4 * 1024 * 1024

DECLARED = [
    (BACKUP, MAX_BACKUP_UPLOAD_BYTES),
    (BUNDLE, MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES),
    ("/v1/heartbeat", HEARTBEAT_CAP),
    ("/v1/heartbeats", BATCH_CAP),
]
# The backup cap is 200 MB; streaming it would only repeat the bundle's path.
CHUNKED = DECLARED[1:]


def exchange(port: int, path: str, framing: str, body: bytes) -> tuple[int, bytes]:
    head = (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        f"Content-Type: application/octet-stream\r\nConnection: close\r\n{framing}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=30) as sock:
        sock.sendall(head.encode() + body)
        received = b""
        while chunk := sock.recv(65536):
            received += chunk
    top, _, payload = received.partition(b"\r\n\r\n")
    return int(top.split()[1]), payload


@pytest.fixture(scope="module")
def servers(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("limits")
    seed = harness.new_database(root / "seed.db")
    storage = harness.fleet_storage.create_storage(seed)
    set_apartment_token(storage, APARTMENT, TOKEN)
    storage.engine.dispose()  # PostgreSQL copies only a database nobody is connected to.
    running = []
    try:
        for kind in ("python", "rust"):
            url = harness.clone(root / "seed.db", root / f"{kind}.db")
            server = harness.Server(kind, url, root / kind, {})
            server.start()
            running.append(server)
        yield running
    finally:
        for server in running:
            server.stop()


@pytest.mark.parametrize(("path", "cap"), DECLARED)
def test_a_declared_length_over_the_cap(servers, path: str, cap: int) -> None:
    python, rust = (
        exchange(server.port, path, f"Content-Length: {cap + 1}", b"") for server in servers
    )
    assert python[0] == 413
    assert rust == python


@pytest.mark.parametrize(("path", "cap"), CHUNKED)
def test_a_chunked_body_over_the_cap(servers, path: str, cap: int) -> None:
    # One chunk, never terminated: the answer has to come from the count.
    body = f"{cap + 1:x}\r\n".encode() + b"x" * (cap + 1)
    python, rust = (
        exchange(server.port, path, "Transfer-Encoding: chunked", body) for server in servers
    )
    assert python[0] == 413
    assert rust == python
