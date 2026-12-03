"""`fleet.db_dialect`: the dialect-specific statements and session settings.

The statement helpers run against whatever the suite runs on (SQLite, or the
server named by `FLEET_TEST_DATABASE_URL`, `tests/server_database.py`), so
the same assertions hold on SQLite, PostgreSQL and MariaDB. Checks that only
make sense on MariaDB (session settings, strict mode, collation) skip
elsewhere; the DDL type mapping is checked by compiling against the MySQL
dialect, which needs no server.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.schema import CreateTable

from fleet import db_dialect
from fleet.storage import create_engine_from_url
from tests import server_database


class _Base(DeclarativeBase):
    pass


class _Counter(_Base):
    __tablename__ = "dialect_counter"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(sa.String(32), nullable=False, unique=True)
    hits: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    previous: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    closed_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)


class _Throttle(_Base):
    """Composite primary key, like `device_registration_throttle`."""

    __tablename__ = "dialect_throttle"

    ip: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    purpose: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    failures: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[sa.Engine]:
    engine = create_engine_from_url(f"sqlite:///{tmp_path}/dialect.db")
    _Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _rows(engine: sa.Engine) -> list[tuple[str, int, int]]:
    with Session(engine) as session:
        return [
            (row.name, row.hits, row.previous)
            for row in session.scalars(sa.select(_Counter).order_by(_Counter.name))
        ]


# -- engine options and session settings ---------------------------------------


def test_engine_options_per_backend() -> None:
    assert db_dialect.engine_options("sqlite:////tmp/x.db") == {"connect_args": {"timeout": 30}}
    maria = db_dialect.engine_options("mysql+pymysql://u:p@db:3306/fleet")
    assert maria["connect_args"] == {"charset": "utf8mb4"}
    assert maria["pool_pre_ping"] is True
    assert maria["pool_recycle"] == 3600
    assert db_dialect.engine_options("mariadb+pymysql://u:p@db/fleet") == maria
    assert db_dialect.engine_options("postgresql+psycopg://u:p@db/fleet") == {"pool_pre_ping": True}


class _FakeCursor:
    def __init__(self, version: str) -> None:
        self.version = version
        self.executed: list[str] = []
        self.closed = False

    def execute(self, statement: str) -> None:
        self.executed.append(statement)

    def fetchone(self) -> tuple[str]:
        return (self.version,)

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _FakeCursor:
        return self._cursor


def test_plain_mysql_is_refused_at_connect_time() -> None:
    """Fleet relies on MariaDB's `SIMULTANEOUS_ASSIGNMENT`; a MySQL server
    must fail loudly on connect instead of silently computing other values."""

    cursor = _FakeCursor("8.4.3")
    with pytest.raises(RuntimeError, match="MySQL, not MariaDB"):
        db_dialect._configure_mysql_connection(_FakeConnection(cursor), None)
    assert cursor.closed
    assert not any("sql_mode" in s for s in cursor.executed)


def test_mariadb_connection_gets_strict_mode_utc_and_binary_collation() -> None:
    cursor = _FakeCursor("11.4.4-MariaDB-ubu2404")
    db_dialect._configure_mysql_connection(_FakeConnection(cursor), None)
    (settings,) = [s for s in cursor.executed if s.startswith("SET SESSION")]
    assert "STRICT_ALL_TABLES" in settings
    assert "SIMULTANEOUS_ASSIGNMENT" in settings
    assert "time_zone = '+00:00'" in settings
    assert "utf8mb4_nopad_bin" in settings
    assert cursor.closed


def test_prepare_engine_registers_the_listener_only_for_mariadb() -> None:
    sqlite_engine = sa.create_engine("sqlite://")
    assert db_dialect.prepare_engine(sqlite_engine) is sqlite_engine
    assert not sa.event.contains(sqlite_engine, "connect", db_dialect._configure_mysql_connection)
    maria_engine = sa.create_engine("mysql+pymysql://u:p@127.0.0.1:1/fleet")
    db_dialect.prepare_engine(maria_engine)
    assert sa.event.contains(maria_engine, "connect", db_dialect._configure_mysql_connection)


# -- DDL types on MariaDB -------------------------------------------------------


def _mysql_ddl(*columns: sa.Column[Any]) -> str:
    table = sa.Table("t", sa.MetaData(), *columns)
    return str(CreateTable(table).compile(dialect=mysql.dialect()))


def test_mariadb_ddl_types() -> None:
    ddl = _mysql_ddl(
        sa.Column("at", sa.DateTime()),
        sa.Column("name", sa.String(64)),
        sa.Column("body", sa.Text()),
        sa.Column("blob", sa.LargeBinary()),
        sa.Column("key", sa.LargeBinary(length=1023)),
    )
    assert "at DATETIME(6)" in ddl
    assert "name VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin" in ddl
    assert "body LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin" in ddl
    assert "`blob` LONGBLOB" in ddl
    assert "`key` VARBINARY(1023)" in ddl


def test_mariadb_ddl_keeps_an_explicit_collation() -> None:
    ddl = _mysql_ddl(
        sa.Column("name", sa.String(64, collation="utf8mb4_unicode_ci")),
        sa.Column("body", sa.Text(collation="utf8mb4_unicode_ci")),
    )
    assert "body LONGTEXT COLLATE utf8mb4_unicode_ci" in ddl
    assert "COLLATE utf8mb4_unicode_ci" in ddl
    assert "utf8mb4_nopad_bin" not in ddl


def test_every_indexed_string_column_fits_innodbs_key_limit() -> None:
    """InnoDB refuses index keys over 3072 bytes; utf8mb4 needs 4 bytes per
    character. Checked over the whole ORM model, so a later migration that
    indexes a long column fails here, not on a production MariaDB."""

    from fleet.storage import Base

    for table in Base.metadata.tables.values():
        keys = [list(index.columns) for index in table.indexes]
        keys += [list(c.columns) for c in table.constraints if isinstance(c, sa.UniqueConstraint)]
        keys.append(list(table.primary_key.columns))
        for columns in keys:
            size = sum(
                4 * (column.type.length or 0)
                for column in columns
                if isinstance(column.type, sa.String)
            )
            assert size <= 3072, (table.name, [c.name for c in columns], size)


# -- statements (every backend) -------------------------------------------------


def test_insert_skip_duplicates_keeps_the_first_row(engine: sa.Engine) -> None:
    with Session(engine) as session, session.begin():
        db_dialect.insert_skip_duplicates(
            session,
            _Counter.__table__,
            [{"name": "a", "hits": 1}, {"name": "b", "hits": 2}],
            ["name"],
        )
    with Session(engine) as session, session.begin():
        db_dialect.insert_skip_duplicates(
            session, _Counter.__table__, {"name": "a", "hits": 99}, ["name"]
        )
    assert _rows(engine) == [("a", 1, 0), ("b", 2, 0)]


def test_insert_skip_duplicates_still_raises_other_errors(engine: sa.Engine) -> None:
    """Not `INSERT IGNORE`: a NOT NULL violation stays an error."""

    with pytest.raises(DBAPIError), Session(engine) as session, session.begin():
        db_dialect.insert_skip_duplicates(
            session, _Counter.__table__, {"name": None, "hits": 1}, ["name"]
        )


def test_upsert_inserts_then_updates(engine: sa.Engine) -> None:
    for hits in (1, 5):
        with Session(engine) as session, session.begin():
            db_dialect.upsert(
                session, _Counter.__table__, {"name": "a", "hits": hits}, ["name"], {"hits": hits}
            )
    assert _rows(engine) == [("a", 5, 0)]


def test_guarded_update_returns_the_new_values_or_none(engine: sa.Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add(_Counter(name="a", hits=3, previous=0))
    with Session(engine) as session, session.begin():
        row = db_dialect.guarded_update(
            session,
            _Counter,
            [_Counter.name == "a", _Counter.closed_at.is_(None)],
            {"hits": _Counter.hits + 1, "previous": _Counter.hits},
            [_Counter.hits, _Counter.previous],
        )
    # `previous` reads the *old* `hits` on every backend (SQL standard; on
    # MariaDB thanks to SIMULTANEOUS_ASSIGNMENT).
    assert tuple(row) == (4, 3)
    with Session(engine) as session, session.begin():
        missing = db_dialect.guarded_update(
            session, _Counter, [_Counter.name == "nope"], {"hits": 0}, [_Counter.hits]
        )
    assert missing is None
    assert _rows(engine) == [("a", 4, 3)]


def test_guarded_update_with_a_composite_primary_key(engine: sa.Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                _Throttle(ip="10.0.0.1", purpose="register", failures=1),
                _Throttle(ip="10.0.0.1", purpose="token", failures=7),
            ]
        )
    with Session(engine) as session, session.begin():
        row = db_dialect.guarded_update(
            session,
            _Throttle,
            [_Throttle.ip == "10.0.0.1", _Throttle.purpose == "register"],
            {"failures": _Throttle.failures + 1},
            [_Throttle.failures],
        )
    assert tuple(row) == (2,)
    with Session(engine) as session:
        failures = dict(session.execute(sa.select(_Throttle.purpose, _Throttle.failures)).all())
    assert failures == {"register": 2, "token": 7}


def test_insert_returning_id_unless_duplicate(tmp_path: Path) -> None:
    """Against the real alarms table (partial unique index, emulated on
    MariaDB): the second open alarm of a kind is refused, a cleared one no
    longer counts, and a different error still raises."""

    from fleet.storage import AlarmRecord, upgrade

    url = f"sqlite:///{tmp_path}/alarms.db"
    upgrade(url)
    engine = create_engine_from_url(url)
    now = datetime(2026, 12, 3, 10, 0, 0, 123456)
    values: dict[str, object] = {
        "apartment_id": "house7-a03",
        "kind": "absence",
        "urgency": "urgent",
        "raised_at": now,
        "raise_notified": False,
        "clear_notified": False,
    }

    def insert(**changes: object) -> Any:
        with Session(engine) as session, session.begin():
            return db_dialect.insert_returning_id_unless_duplicate(
                session,
                AlarmRecord,
                {**values, **changes},
                ["apartment_id", "kind"],
                "cleared_at IS NULL",
            )

    first = insert()
    assert first is not None
    assert insert() is None
    with Session(engine) as session, session.begin():
        session.execute(sa.update(AlarmRecord).values(cleared_at=now))
    second = insert()
    assert second is not None and second != first
    with pytest.raises(IntegrityError):
        insert(urgency=None)
    with Session(engine) as session:
        stored = session.get(AlarmRecord, second)
        assert stored is not None
        # DATETIME(6) on MariaDB: microseconds survive.
        assert stored.raised_at == now
    engine.dispose()


# -- MariaDB only ---------------------------------------------------------------


def _mariadb_only() -> None:
    if server_database.backend() != "mysql":
        pytest.skip("MariaDB only (FLEET_TEST_DATABASE_URL=mysql+pymysql://...)")


def test_mariadb_strict_mode_rejects_an_overlong_value(engine: sa.Engine) -> None:
    _mariadb_only()
    with pytest.raises(DBAPIError), Session(engine) as session, session.begin():
        session.add(_Counter(name="x" * 33))


def test_mariadb_unique_strings_compare_exactly(engine: sa.Engine) -> None:
    """`utf8mb4_nopad_bin`: case, accents and trailing blanks are
    different values, as on SQLite and PostgreSQL."""

    _mariadb_only()
    with Session(engine) as session, session.begin():
        session.add_all([_Counter(name="admin"), _Counter(name="Admin"), _Counter(name="admin ")])
        session.add(_Counter(name="ädmin"))
    with Session(engine) as session:
        assert session.scalar(sa.select(sa.func.count()).where(_Counter.name == "admin")) == 1


def test_mariadb_session_runs_in_utc_with_strict_mode(engine: sa.Engine) -> None:
    _mariadb_only()
    with engine.connect() as connection:
        sql_mode, time_zone = connection.execute(
            sa.text("SELECT @@SESSION.sql_mode, @@SESSION.time_zone")
        ).one()
    assert "STRICT_ALL_TABLES" in sql_mode
    assert "SIMULTANEOUS_ASSIGNMENT" in sql_mode
    assert time_zone == "+00:00"
