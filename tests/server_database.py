"""Runs the test suite against a database server instead of SQLite files.

Every test builds its database from a URL of the form
`sqlite:///<tmp_path>/<name>.db` and hands it to `fleet.storage.upgrade`/
`create_storage`/`create_engine_from_url`. With `FLEET_TEST_DATABASE_URL`
set to a server URL **without** a database name, for example

    mysql+pymysql://root:pw@127.0.0.1:33306/?charset=utf8mb4
    postgresql+psycopg://postgres:pw@127.0.0.1:35432/postgres

those three entry points are wrapped so that every distinct SQLite file
path becomes its own fresh, empty database on that server (`ft_<hash>`).
Two `Storage` objects on the same file still share one database, exactly
like two engines on the same SQLite file do. Nothing else changes: the
migrations, the ORM queries and the dialect branches in `fleet/storage.py`
run for real against MariaDB or PostgreSQL.

Tests that open the SQLite file directly (`sqlite3.connect`, PRAGMA, file
copies) or start a separate process with a SQLite URL are marked
`sqlite_only` and skipped in a server run -- they test SQLite itself, not
the storage layer.

Databases created during a test are dropped after it; the rest (module or
session fixtures) at the end of the session.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, MetaData, create_engine, select, text
from sqlalchemy.engine import make_url

import fleet.storage as fleet_storage

ENV = "FLEET_TEST_DATABASE_URL"
_PREFIX = "ft_"

_server_url = os.environ.get(ENV) or None
_admin_engine: Engine | None = None
_databases: dict[str, str] = {}  # sqlite path -> server database name
_engines: dict[str, list[Engine]] = {}  # database name -> engines handed out


def active() -> bool:
    return _server_url is not None


def backend() -> str:
    """`sqlite`, `mysql` or `postgresql` -- what the suite runs against."""

    if _server_url is None:
        return "sqlite"
    return "postgresql" if make_url(_server_url).get_backend_name() == "postgresql" else "mysql"


def _admin() -> Engine:
    global _admin_engine
    if _admin_engine is None:
        assert _server_url is not None
        _admin_engine = create_engine(_server_url, isolation_level="AUTOCOMMIT")
    return _admin_engine


def _drop(name: str) -> None:
    for engine in _engines.pop(name, []):
        engine.dispose()
    with _admin().connect() as connection:
        if backend() == "postgresql":
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        else:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))


def _create(name: str) -> None:
    with _admin().connect() as connection:
        if backend() == "postgresql":
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            connection.execute(text(f'CREATE DATABASE "{name}" ENCODING \'UTF8\''))
        else:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
            connection.execute(
                text(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            )


def translate(url: str) -> str:
    """Maps a SQLite file URL to its server database URL; anything else is
    returned unchanged."""

    if _server_url is None or not url.startswith("sqlite:///"):
        return url
    path = os.path.abspath(url.removeprefix("sqlite:///"))
    name = _databases.get(path)
    if name is None:
        name = _PREFIX + hashlib.sha256(path.encode()).hexdigest()[:24]
        _create(name)
        _databases[path] = name
    return make_url(_server_url).set(database=name).render_as_string(hide_password=False)


def _wrap_engine(original: Callable[[str], Engine]) -> Callable[[str], Engine]:
    def create_engine_from_url(url: str) -> Engine:
        translated = translate(url)
        engine = original(translated)
        if translated != url:
            _engines.setdefault(make_url(translated).database or "", []).append(engine)
        return engine

    return create_engine_from_url


def _wrap_config(original: Callable[[str], Any]) -> Callable[[str], Any]:
    def _alembic_config(url: str) -> Any:
        return original(translate(url))

    return _alembic_config


def install() -> None:
    """Patches `fleet.storage` before any test module imports from it."""

    if _server_url is None:
        return
    fleet_storage.create_engine_from_url = _wrap_engine(  # type: ignore[assignment]
        fleet_storage.create_engine_from_url
    )
    fleet_storage._alembic_config = _wrap_config(  # type: ignore[assignment]
        fleet_storage._alembic_config
    )


def snapshot() -> set[str]:
    return set(_databases.values())


def drop_new(before: set[str], under: str) -> None:
    """Drops the databases created since `before` whose SQLite path lies
    under `under` (the test's own `tmp_path`)."""

    under = os.path.abspath(under)
    for path, name in list(_databases.items()):
        if name not in before and path.startswith(under + os.sep):
            _drop(name)
            del _databases[path]


def drop_all() -> None:
    if _server_url is None:
        return
    for name in list(_databases.values()):
        _drop(name)
    _databases.clear()
    if _admin_engine is not None:
        _admin_engine.dispose()


_KEY_COLUMNS = frozenset({"open_key", "active_key"})


def _partial_index_names() -> set[str]:
    return {
        index.name
        for table in fleet_storage.Base.metadata.tables.values()
        for index in table.indexes
        if index.name and index.dialect_options["sqlite"].get("where") is not None
    }


def compare_opts() -> dict[str, Any]:
    """`MigrationContext.configure(..., opts=compare_opts())` for the
    "migrations match the ORM model" tests. On MariaDB a partial unique
    index is emulated (`fleet.db_dialect.create_partial_unique_index`): a
    generated key column plus a unique index over it, which the ORM model
    deliberately does not describe. Those objects -- and only those -- are
    left out of the comparison there; the emulation itself is exercised by
    the storage tests that rely on the uniqueness (alarms, assignments,
    registrations) running against MariaDB."""

    if backend() != "mysql":
        return {}
    names = _partial_index_names()

    def include_object(
        obj: Any, name: str | None, type_: str, reflected: bool, other: Any
    ) -> bool:
        if type_ == "index" and name in names:
            return False
        return not (
            type_ == "column" and reflected and other is None and name in _KEY_COLUMNS
        )

    return {"include_object": include_object}


def stored_bytes(url: str) -> bytes:
    """Everything the test database holds, as bytes, for "this secret never
    reaches the database" checks. SQLite: the raw file (including free
    pages, so a value that was written and deleted again is still found).
    Server: every value of every row of every table -- the server's own
    files are out of reach, but every value a query can return is here."""

    if _server_url is None:
        return Path(url.removeprefix("sqlite:///")).read_bytes()
    engine = fleet_storage.create_engine_from_url(url)
    try:
        chunks: list[bytes] = []
        metadata = MetaData()
        with engine.connect() as connection:
            metadata.reflect(connection)
            for table in metadata.sorted_tables:
                for row in connection.execute(select(table)):
                    for value in row:
                        if isinstance(value, bytes | bytearray | memoryview):
                            chunks.append(bytes(value))
                        elif value is not None:
                            chunks.append(str(value).encode("utf-8"))
        return b"\n".join(chunks)
    finally:
        engine.dispose()
