"""Database dialect support: SQLite (default), PostgreSQL and MariaDB.

Everything dialect-specific the storage layer and the migrations need lives
here, so `fleet/storage.py` keeps one code path per operation and only asks
"which statement for this dialect?".

**MariaDB** (`mysql+pymysql://user:pass@host:3306/fleet?charset=utf8mb4`,
also `mariadb+pymysql://...`), tested against 11.4 LTS. Plain MySQL is
refused at connect time: the storage layer relies on MariaDB's
`SIMULTANEOUS_ASSIGNMENT` mode (below), which MySQL does not have.

What differs from SQLite/PostgreSQL and how it is closed:

- **Types (DDL only).** A generic `DateTime()` becomes `DATETIME(6)`
  (microseconds, values are naive UTC as everywhere in this package, the
  session runs with `time_zone = '+00:00'`), `Text()` becomes `LONGTEXT`,
  `LargeBinary()` becomes `LONGBLOB` (or `VARBINARY(n)` when a length is
  given, which is what a binary primary key needs). Every string column gets
  `utf8mb4` with the `utf8mb4_nopad_bin` collation: exact, case- and
  accent-sensitive comparison without trailing-space padding -- the same
  equality SQLite and PostgreSQL apply, so a unique username, token hash or
  serial number means the same on all three. Indexed `VARCHAR` columns stay
  below InnoDB's 3072-byte key limit (longest key here: 255 characters x 4
  bytes).
- **Strict mode.** Every session sets `STRICT_ALL_TABLES` (plus the zero-date
  guards): an over-long value raises like on PostgreSQL instead of being
  silently cut, `SIMULTANEOUS_ASSIGNMENT` makes `UPDATE ... SET a = ..., b =
  <expr using a>` read the old row like the SQL standard (MariaDB otherwise
  evaluates assignments left to right).
- **Insert, skip duplicates.** No `ON CONFLICT`: `INSERT ... ON DUPLICATE KEY
  UPDATE <key> = <key>` as a no-op. Deliberately not `INSERT IGNORE`, which
  also turns other errors (over-long text, NOT NULL) into warnings.
- **Partial unique indexes** (`... WHERE cleared_at IS NULL`) do not exist:
  a stored generated column that is `1` while the row counts and `NULL`
  otherwise, plus a unique index over `(columns..., that column)`. NULLs
  never collide in a unique index, so closed rows stay unconstrained.
- **`UPDATE ... RETURNING`** does not exist (INSERT/DELETE RETURNING do):
  `guarded_update` locks the matching rows with `SELECT ... FOR UPDATE`,
  updates exactly those and reads the result back inside the same
  transaction -- the same "guard and write atomically" guarantee.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

import sqlalchemy as sa
from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.compiler import TypeCompiler

MYSQL_DIALECTS = frozenset({"mysql", "mariadb"})
MYSQL_COLLATION = "utf8mb4_nopad_bin"
MYSQL_SQL_MODE = (
    "STRICT_ALL_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,"
    "NO_ENGINE_SUBSTITUTION,SIMULTANEOUS_ASSIGNMENT"
)


def is_mysql(dialect_name: str) -> bool:
    return dialect_name in MYSQL_DIALECTS


# -- DDL types on MariaDB ------------------------------------------------------


def _collated(rendered: str) -> str:
    if "COLLATE" in rendered:
        return rendered
    return f"{rendered} CHARACTER SET utf8mb4 COLLATE {MYSQL_COLLATION}"


_Fn = TypeVar("_Fn", bound=Callable[..., str])


def _register(type_: type[Any]) -> Callable[[_Fn], _Fn]:
    def decorator(fn: _Fn) -> _Fn:
        for name in MYSQL_DIALECTS:
            compiles(type_, name)(fn)
        return fn

    return decorator


@_register(sa.DateTime)
def _datetime(type_: sa.DateTime, compiler: TypeCompiler, **kw: Any) -> str:
    return "DATETIME(6)"


@_register(sa.Text)
def _text(type_: sa.Text, compiler: TypeCompiler, **kw: Any) -> str:
    if type_.collation:
        return f"LONGTEXT COLLATE {type_.collation}"
    return _collated("LONGTEXT")


@_register(sa.String)
def _string(type_: sa.String, compiler: TypeCompiler, **kw: Any) -> str:
    return _collated(compiler.process(sa.VARCHAR(type_.length, collation=type_.collation), **kw))


@_register(sa.LargeBinary)
def _binary(type_: sa.LargeBinary, compiler: TypeCompiler, **kw: Any) -> str:
    if type_.length:
        return f"VARBINARY({type_.length})"
    return "LONGBLOB"


# -- engines -------------------------------------------------------------------


def engine_options(url: str) -> dict[str, Any]:
    """`create_engine` keyword arguments for `url` (all dialects)."""

    backend = make_url(url).get_backend_name()
    if backend == "sqlite":
        # SQLite serializes writers at the file level; its default busy
        # timeout is 0, so a second writer that arrives while another
        # transaction is still committing fails immediately with "database
        # is locked" instead of waiting briefly for its turn (P2.1b review).
        return {"connect_args": {"timeout": 30}}
    if is_mysql(backend):
        # `pool_pre_ping`/`pool_recycle`: MariaDB closes idle connections
        # after `wait_timeout`; without them the first request after a quiet
        # night fails with "server has gone away".
        return {
            "connect_args": {"charset": "utf8mb4"},
            "pool_pre_ping": True,
            "pool_recycle": 3600,
        }
    return {"pool_pre_ping": True}


def prepare_engine(engine: Engine) -> Engine:
    """Session settings every MariaDB connection needs (no-op elsewhere)."""

    if is_mysql(engine.dialect.name):
        event.listen(engine, "connect", _configure_mysql_connection)
    return engine


def _configure_mysql_connection(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SELECT VERSION()")
        version = str(cursor.fetchone()[0])
        if "mariadb" not in version.lower():
            raise RuntimeError(
                f"Database server {version!r} is MySQL, not MariaDB -- fleet supports "
                "MariaDB (10.6 or newer, tested with 11.4) only, see fleet/db_dialect.py."
            )
        cursor.execute(
            f"SET SESSION sql_mode = '{MYSQL_SQL_MODE}', time_zone = '+00:00', "
            f"collation_connection = '{MYSQL_COLLATION}'"
        )
    finally:
        cursor.close()


# -- statements ----------------------------------------------------------------


def _dialect_insert(session: Session, table: Any) -> tuple[str, Any]:
    name = session.get_bind().dialect.name
    if name == "sqlite":
        from sqlalchemy.dialects import sqlite

        return name, sqlite.insert(table)
    if name == "postgresql":
        from sqlalchemy.dialects import postgresql

        return name, postgresql.insert(table)
    if is_mysql(name):
        from sqlalchemy.dialects import mysql

        return name, mysql.insert(table)
    raise NotImplementedError(f"Unsupported SQLAlchemy dialect {name!r}.")  # pragma: no cover


def insert_skip_duplicates(
    session: Session,
    table: Any,
    rows: Mapping[str, object] | Sequence[Mapping[str, object]],
    index_elements: Sequence[str],
) -> None:
    """`INSERT`, silently skipping rows that collide with the unique index
    over `index_elements` -- atomic in the database, no check-then-insert.

    On MariaDB the no-op `ON DUPLICATE KEY UPDATE` applies to any unique key
    of the table; callers only use it on tables whose only other unique key
    is the generated primary key."""

    name, statement = _dialect_insert(session, table)
    statement = statement.values(rows)
    if is_mysql(name):
        key = index_elements[0]
        statement = statement.on_duplicate_key_update({key: statement.table.c[key]})
    else:
        statement = statement.on_conflict_do_nothing(index_elements=list(index_elements))
    session.execute(statement)


def upsert(
    session: Session,
    table: Any,
    values: Mapping[str, object],
    index_elements: Sequence[str],
    set_: Mapping[str, object],
) -> None:
    """`INSERT`, or on a collision with the unique index over
    `index_elements` update `set_` on the existing row."""

    name, statement = _dialect_insert(session, table)
    statement = statement.values(**values)
    if is_mysql(name):
        statement = statement.on_duplicate_key_update(dict(set_))
    else:
        statement = statement.on_conflict_do_update(
            index_elements=list(index_elements), set_=dict(set_)
        )
    session.execute(statement)


def guarded_update(
    session: Session,
    model: Any,
    where: Sequence[Any],
    values: Mapping[str, Any],
    returning: Sequence[Any],
) -> Any:
    """`UPDATE model SET values WHERE where RETURNING returning`, first row
    only (`None` if nothing matched).

    SQLite/PostgreSQL: exactly that one statement. MariaDB has no `UPDATE
    ... RETURNING`: the matching rows are locked first (`SELECT pk ... FOR
    UPDATE`, which reads the latest committed version), then updated by
    primary key and read back inside the same transaction. A concurrent
    caller blocks on the lock and afterwards no longer matches `where` -- the
    same single-winner guarantee the one-statement form gives."""

    if not is_mysql(session.get_bind().dialect.name):
        return session.execute(
            sa.update(model).where(*where).values(**values).returning(*returning)
        ).first()

    # Single or composite primary key (the registration throttle is keyed
    # by `(ip, purpose)`): a row-value `IN` matches exactly the locked rows.
    key = sa.tuple_(*sa.inspect(model).primary_key)
    ids = [
        tuple(row)
        for row in session.execute(sa.select(*key.clauses).where(*where).with_for_update())
    ]
    if not ids:
        return None
    session.execute(
        sa.update(model).where(key.in_(ids)).values(**values),
        execution_options={"synchronize_session": False},
    )
    return session.execute(sa.select(*returning).where(key.in_(ids))).first()


# -- migrations ----------------------------------------------------------------


def create_partial_unique_index(
    op: Any,
    name: str,
    table: str,
    columns: Sequence[str],
    where: str,
    key_column: str,
) -> None:
    """Unique index over `columns`, restricted to rows matching `where`.

    SQLite/PostgreSQL: a real partial index. MariaDB: a stored generated
    column `key_column` (`1` where `where` holds, else `NULL`) and a unique
    index over `(columns..., key_column)`. Several indexes with the same
    `where` on one table may share `key_column`."""

    if is_mysql(op.get_bind().dialect.name):
        existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        if key_column not in existing:
            op.add_column(
                table,
                sa.Column(
                    key_column,
                    sa.SmallInteger(),
                    sa.Computed(f"CASE WHEN {where} THEN 1 ELSE NULL END", persisted=True),
                    nullable=True,
                ),
            )
        op.create_index(name, table, [*columns, key_column], unique=True)
        return
    op.create_index(
        name,
        table,
        list(columns),
        unique=True,
        sqlite_where=sa.text(where),
        postgresql_where=sa.text(where),
    )


_MYSQL_DUPLICATE_KEY = 1062


def insert_returning_id_unless_duplicate(
    session: Session,
    model: Any,
    values: Mapping[str, object],
    index_elements: Sequence[str],
    index_where: str,
) -> Any:
    """Inserts one row and returns its primary key, or `None` if it collides
    with the partial unique index over `index_elements` `WHERE index_where`.

    SQLite/PostgreSQL: `ON CONFLICT (...) WHERE ... DO NOTHING RETURNING`.
    MariaDB: a plain `INSERT ... RETURNING` inside a savepoint; only a
    duplicate-key error (1062) means "already there", every other error
    still raises."""

    pk = sa.inspect(model).primary_key[0]
    name, statement = _dialect_insert(session, model)
    statement = statement.values(**values)
    if not is_mysql(name):
        return session.execute(
            statement.on_conflict_do_nothing(
                index_elements=list(index_elements), index_where=sa.text(index_where)
            ).returning(pk)
        ).scalar()
    try:
        with session.begin_nested():
            return session.execute(statement.returning(pk)).scalar()
    except sa.exc.IntegrityError as error:
        if getattr(error.orig, "args", (None,))[0] != _MYSQL_DUPLICATE_KEY:
            raise
        return None
