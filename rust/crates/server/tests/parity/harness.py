"""Shared pieces of the parity and mixed-operation tests: both servers as
real processes, each on its own copy of one seeded database."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

REPOSITORY = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(REPOSITORY))

from tests import server_database  # noqa: E402

server_database.install()

import fleet.storage as fleet_storage  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

BINARY_ENV = "FLEET_RUST_SERVER_BIN"


def rust_binary() -> str:
    binary = os.environ.get(BINARY_ENV)
    if not binary:
        pytest.skip(f"{BINARY_ENV} is not set")
    return binary


def database_url(path: Path) -> str:
    """The URL both servers get: a SQLite file, or its server database."""

    return server_database.translate(f"sqlite:///{path}")


def new_database(path: Path) -> str:
    url = f"sqlite:///{path}"
    fleet_storage.upgrade(url)
    return database_url(path)


def engine(url: str) -> Any:
    return fleet_storage.create_engine_from_url(url)


def clone(source: Path, target: Path) -> str:
    """A second database with the same rows."""

    if not server_database.active():
        shutil.copyfile(source, target)
        return f"sqlite:///{target}"
    target_url = new_database(target)
    name = make_url(database_url(source)).database
    handle = engine(target_url)
    try:
        inspector = inspect(handle)
        with handle.begin() as connection:
            if server_database.backend() == "mysql":
                connection.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
                for table in inspector.get_table_names():
                    columns = ", ".join(
                        f"`{c['name']}`"
                        for c in inspector.get_columns(table)
                        if not c.get("computed")
                    )
                    connection.execute(text(f"DELETE FROM `{table}`"))
                    connection.execute(
                        text(
                            f"INSERT INTO `{table}` ({columns}) "
                            f"SELECT {columns} FROM `{name}`.`{table}`"
                        )
                    )
                connection.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
    finally:
        handle.dispose()
    if server_database.backend() == "postgresql":
        # A template copy keeps the sequences; it needs both databases idle.
        # Not every engine is known here, so the server ends the connections.
        copy = make_url(target_url).database
        admin = server_database._admin()
        with admin.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                    "WHERE datname = :name"
                ),
                {"name": name},
            )
            connection.execute(text(f'DROP DATABASE "{copy}" WITH (FORCE)'))
            connection.execute(text(f'CREATE DATABASE "{copy}" TEMPLATE "{name}"'))
    return target_url


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, kind: str, url: str, directory: Path, env: dict[str, str]) -> None:
        self.kind = kind
        self.url = url
        self.directory = directory
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        directory.mkdir(parents=True, exist_ok=True)
        self.environment = {
            **{k: v for k, v in os.environ.items() if not k.startswith("FLEET_")},
            "FLEET_DATABASE_URL": url,
            "FLEET_BACKUP_STORAGE_DIR": str(directory / "backups"),
            "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR": str(directory / "bundles"),
            **env,
        }
        self.log = directory / f"{kind}.log"
        self.process: subprocess.Popen[bytes] | None = None
        self.values: dict[str, Any] = {}

    def command(self) -> list[str]:
        if self.kind == "rust":
            return [rust_binary(), "--port", str(self.port)]
        return [
            sys.executable, "-m", "uvicorn", "fleet.app:app",
            "--host", "127.0.0.1", "--port", str(self.port),
            # Otherwise uvicorn itself believes X-Forwarded-For from 127.0.0.1;
            # what is compared is the application's own trusted-proxy rule.
            "--no-proxy-headers",
        ]

    def start(self) -> None:
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                self.command(), cwd=REPOSITORY, env=self.environment, stdout=log, stderr=log
            )
        deadline = time.monotonic() + 90
        while True:
            try:
                httpx.get(f"{self.base}/healthz", timeout=1).raise_for_status()
                return
            except httpx.HTTPError:
                if self.process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(self.log.read_text()) from None
                time.sleep(0.05)

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            finally:
                if self.process.poll() is None:
                    self.process.kill()
            self.process = None

    def storage(self) -> Any:
        return fleet_storage.create_storage(self.url)


_DATETIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)?")


def shape_recent(value: str) -> str:
    """Digits of a date-time the server itself took become zeros; one that
    came from a request is compared as it is."""

    def replace(match: re.Match[str]) -> str:
        found = match.group(0)
        moment = datetime.fromisoformat(found.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        if abs(moment - datetime.now(UTC)) < timedelta(hours=6):
            return re.sub(r"\d", "0", found)
        return found

    return _DATETIME.sub(replace, value)


def normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, str):
        return shape_recent(re.sub(r"\b[0-9a-f]{32}\b", "<id>", value))
    return value


# Values each server draws itself.
_RANDOM_COLUMNS = {
    "token_hash", "reauth_old_token_hash", "rotation_nonce_hash", "token_nonce_hash",
    "external_id", "epoch", "backup_id", "bundle_id", "storage_path",
}


def cell(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in _RANDOM_COLUMNS:
        return "<random>"
    if isinstance(value, datetime):
        value = value.isoformat()
    if isinstance(value, bytes | memoryview):
        value = bytes(value).hex()
    if isinstance(value, str) and column.endswith("_json"):
        return normalize(json.loads(value))
    if isinstance(value, str):
        return normalize(value)
    return value


def dump(url: str) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table, comparable between the two servers."""

    handle = engine(url)
    try:
        inspector = inspect(handle)
        tables: dict[str, list[dict[str, Any]]] = {}
        with handle.connect() as connection:
            for table in sorted(inspector.get_table_names()):
                key = inspector.get_pk_constraint(table)["constrained_columns"]
                order = f" ORDER BY {', '.join(key)}" if key else ""
                rows = connection.execute(text(f"SELECT * FROM {table}{order}")).mappings()
                tables[table] = [
                    {column: cell(column, value) for column, value in row.items()} for row in rows
                ]
        return tables
    finally:
        handle.dispose()
