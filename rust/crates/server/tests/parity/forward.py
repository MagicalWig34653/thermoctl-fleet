"""Pytest plugin: the existing Python HTTP tests, answered by the Rust server.

Every `/v1` and `/healthz` request a `TestClient` makes to `fleet.app.app` goes
to a Rust server on the same database and storage directories instead; the
tests set up and inspect that database with the Python code as usual.

    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
    PYTHONPATH=rust/crates/server/tests/parity \
        python -m pytest -p forward --no-cov tests/test_fleet.py
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fleet.app import app
from fleet.backup_storage import get_backup_storage
from fleet.bundle_storage import get_bundle_storage
from fleet.storage import get_storage
from sqlalchemy import text
from starlette import testclient

import forwarded
import harness

_servers: dict[tuple[Any, ...], harness.Server] = {}
_original = testclient._TestClientTransport.handle_request


# Tests send from several threads; one server per database, not one per thread.
_lock = threading.Lock()


def _wait_for_startup_jobs(server: harness.Server) -> None:
    """The server runs every job once when it starts. Left running next to a
    test, the alarm job can raise the test's alarm first, without the test's
    notifier."""
    deadline = time.monotonic() + 30
    while "Startup jobs finished." not in server.log.read_text():
        if time.monotonic() > deadline:
            raise RuntimeError(server.log.read_text())
        time.sleep(0.01)


def _server_for_app() -> harness.Server:
    overrides = app.dependency_overrides
    storage = overrides.get(get_storage, get_storage)()
    url = storage.engine.url.render_as_string(hide_password=False)
    env = {k: v for k, v in os.environ.items() if k.startswith("FLEET_")}
    for name, dependency in (
        ("FLEET_BACKUP_STORAGE_DIR", get_backup_storage),
        ("FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR", get_bundle_storage),
    ):
        if dependency in overrides:
            env[name] = str(overrides[dependency]()._root)
    # The jobs are the tests' own to run.
    for name in (
        "FLEET_ALARM_CHECK_INTERVAL_S", "FLEET_BACKUP_RETENTION_INTERVAL_S",
        "FLEET_RETENTION_INTERVAL_S", "FLEET_LOG_RETENTION_CHECK_INTERVAL_S",
        "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_CHECK_INTERVAL_S", "FLEET_ROLLOUT_WORKER_INTERVAL_S",
    ):
        env[name] = "86400"
    key = (url, tuple(sorted(env.items())))
    server = _servers.get(key)
    if server is None:
        root = Path(os.environ["FORWARD_DIR"])
        directory = root / str(len(os.listdir(root)))
        server = harness.Server("rust", url, directory, env)
        server.environment.update(env)
        epoch = storage.get_epoch()
        server.start()
        _wait_for_startup_jobs(server)
        # A TestClient runs no lifespan, so the tests expect the epoch they read.
        with storage.engine.begin() as connection:
            connection.execute(text("UPDATE fleet_epoch SET epoch = :epoch"), {"epoch": epoch})
        _servers[key] = server
    return server


def _handle(transport: Any, request: Any) -> Any:
    path = request.url.path
    if transport.app is not app or not (path == "/healthz" or path.startswith("/v1/")):
        return _original(transport, request)
    with _lock:
        server = _server_for_app()
    headers = [
        (k, v) for k, v in request.headers.raw if k.lower() not in (b"host", b"connection")
    ]
    request.read()
    with httpx.Client(timeout=30) as client:
        answer = client.request(
            request.method,
            server.base + request.url.raw_path.decode("ascii"),
            headers=headers,
            content=request.content,
        )
    # Starlette may build on a fork of httpx; the answer has to be of its types.
    return testclient.httpx.Response(
        answer.status_code,
        headers=list(answer.headers.raw),
        stream=testclient.httpx.ByteStream(answer.content),
        request=request,
    )


testclient._TestClientTransport.handle_request = _handle  # type: ignore[method-assign]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    listed = set(forwarded.EXPECTED_FAILURES) | set(forwarded.SKIPPED)
    for item in items:
        if reason := forwarded.EXPECTED_FAILURES.get(item.nodeid):
            item.add_marker(pytest.mark.xfail(reason=reason, strict=True))
        if reason := forwarded.SKIPPED.get(item.nodeid):
            item.add_marker(pytest.mark.skip(reason=reason))
    # A renamed test must not stay on the list unnoticed.
    missing = listed - {item.nodeid for item in items}
    if missing and os.environ.get("FORWARDED_LIST_COMPLETE"):
        raise pytest.UsageError(f"listed in forwarded.py but not collected: {sorted(missing)}")


@pytest.fixture(autouse=True, scope="session")
def _forward_directory(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    os.environ["FORWARD_DIR"] = str(tmp_path_factory.mktemp("forward"))
    yield


@pytest.fixture(autouse=True)
def _stop_servers() -> Iterator[None]:
    yield
    while _servers:
        _servers.popitem()[1].stop()
