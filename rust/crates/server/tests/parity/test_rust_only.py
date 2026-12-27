"""Behaviour of the Rust server alone, over real connections: there is
nothing in the Python server to compare it with."""

from __future__ import annotations

import errno
import hashlib
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from protocol import BackupKind, CommandType
from sqlalchemy import text
from tests.conftest import set_apartment_token

import harness

A = "house7-a03"
TOKEN = f"agent_{A}_" + "a" * 43
AGE = b"age-encryption.org/v1\n-> X25519 test\nbody"


def wait_for(found: Callable[[], Any], what: str) -> Any:
    deadline = time.monotonic() + 10
    while not (result := found()):
        assert time.monotonic() < deadline, what
        time.sleep(0.02)
    return result


@pytest.fixture
def server(tmp_path: Path) -> Iterator[harness.Server]:
    harness.rust_binary()
    url = harness.new_database(tmp_path / "fleet.db")
    storage = harness.fleet_storage.create_storage(url)
    set_apartment_token(storage, A, TOKEN)
    storage.engine.dispose()
    # One worker: a blocked async thread then shows as a server that is gone.
    running = harness.Server("rust", url, tmp_path / "rust", {"TOKIO_WORKER_THREADS": "1"})
    running.start()
    try:
        yield running
    finally:
        running.stop()


def locked(url: str, table: str) -> Callable[[], None]:
    """Makes writes to `table` wait while reads go on; returns the release."""

    if url.startswith("sqlite"):
        connection = sqlite3.connect(url.removeprefix("sqlite:///"), isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")

        def release() -> None:
            connection.rollback()
            connection.close()

        return release
    engine = harness.engine(url)
    held = engine.connect()
    mysql = url.startswith("mysql")
    held.exec_driver_sql(
        f"LOCK TABLES {table} READ" if mysql else f"LOCK TABLE {table} IN SHARE MODE"
    )

    def unlock() -> None:
        if mysql:
            held.exec_driver_sql("UNLOCK TABLES")
        held.rollback()
        held.close()
        engine.dispose()

    return unlock


def count(url: str, table: str) -> int:
    engine = harness.engine(url)
    try:
        with engine.connect() as connection:
            return int(connection.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one())
    finally:
        engine.dispose()


@pytest.mark.parametrize("upload", ["backups", "diagnostic_bundles"])
def test_an_upload_whose_client_leaves_keeps_file_and_row_together(
    server: harness.Server, upload: str
) -> None:
    digest = hashlib.sha256(AGE).hexdigest()
    if upload == "backups":
        path = f"/v1/backups?kind=operational_data&content_hash={digest}"
        root = server.directory / "backups"
    else:
        storage = server.storage()
        command = storage.create_command(
            A, CommandType.DIAGNOSTIC_BUNDLE, lines=None, ui_username="ui",
            now=datetime.now(UTC), reason="test",
        ).id
        storage.engine.dispose()
        path = f"/v1/commands/{command}/bundle?content_hash={digest}"
        root = server.directory / "bundles"

    def stored() -> list[Path]:
        return [p for p in root.rglob("*") if p.is_file() and p.suffix != ".tmp"]

    release = locked(server.url, upload)
    try:
        head = (
            f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n"
            f"Content-Length: {len(AGE)}\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
            sock.sendall(head.encode() + AGE)
            wait_for(stored, "the upload got no file")
        # The server has to notice that the client left before the row can be written.
        time.sleep(1)
    finally:
        release()
    time.sleep(1)
    assert count(server.url, upload) == len(stored()) == 1


def test_reading_a_blob_does_not_hold_up_other_requests(server: harness.Server) -> None:
    storage = server.storage()
    backup = storage.create_backup_record(
        A, BackupKind.OPERATIONAL_DATA, size_bytes=len(AGE),
        content_hash=hashlib.sha256(AGE).hexdigest(), storage_path=f"{A}/slow.bin",
        now=datetime.now(UTC),
    )
    storage.create_pending_restore(
        A, backup.backup_id, b"block", ui_username="ui", now=datetime.now(UTC), ttl_s=600
    )
    storage.engine.dispose()
    # A pipe nobody has written to yet stands for a slow disk.
    pipe = server.directory / "backups" / A / "slow.bin"
    pipe.parent.mkdir(parents=True)
    os.mkfifo(pipe)

    answers: list[int] = []
    request = threading.Thread(
        target=lambda: answers.append(
            httpx.get(
                f"{server.base}/v1/restore", headers={"Authorization": f"Bearer {TOKEN}"},
                timeout=30,
            ).status_code
        )
    )
    request.start()

    def writer() -> int | None:
        try:
            return os.open(pipe, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            assert error.errno == errno.ENXIO, error  # no reader yet
            return None

    handle = wait_for(writer, "the server never opened the blob")
    try:
        assert httpx.get(f"{server.base}/healthz", timeout=5).status_code == 200
    finally:
        os.write(handle, AGE)
        os.close(handle)
        request.join(timeout=30)
    assert answers == [200]


def test_a_stream_ends_once_its_token_no_longer_counts(server: harness.Server) -> None:
    storage = server.storage()
    with httpx.stream(
        "GET", server.base + "/v1/commands", timeout=10,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as response:
        assert response.status_code == 200
        set_apartment_token(storage, A, f"agent_{A}_" + "b" * 43)
        for _line in response.iter_lines():
            pass  # a stream that stays open runs into the read timeout
