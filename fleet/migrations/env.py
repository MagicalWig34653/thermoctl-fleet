"""Alembic environment for `fleet/migrations` (P1.3).

Configured **programmatically** by `fleet/storage.py::upgrade` via
`alembic.config.Config()` -- never from a repository-root `alembic.ini`,
which would not exist in the fleet Docker image (`docker/Dockerfile.fleet`
only `COPY`s `fleet/`). `config.config_file_name` is therefore always `None`
when this module runs, so the `fileConfig` step below is a no-op guard, kept
for parity with a conventional Alembic setup (and with thermoctl's own
`migrations/env.py`, same guard, same reason) rather than because it ever
fires here.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from fleet.db_dialect import engine_options, prepare_engine
from fleet.storage import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)  # pragma: no cover -- never set, see above

target_metadata = Base.metadata


def run_migrations_offline() -> None:  # pragma: no cover -- not exercised by tests
    """`alembic upgrade --sql` style, without a live connection. Unused by
    `fleet.storage.upgrade` (which always runs online), kept for anyone
    invoking `alembic` directly on the command line."""

    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None  # always set by `fleet.storage._alembic_config`
    # Same per-dialect options and session settings as the running service
    # (`fleet.db_dialect`: on MariaDB strict mode, UTC, utf8mb4) -- the DDL
    # must run under the same rules as the later writes.
    connectable = prepare_engine(
        create_engine(url, poolclass=pool.NullPool, **engine_options(url))
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # SQLite has no `ALTER TABLE` for constraints -- Alembic instead
            # rebuilds the table. Harmless for other dialects, required here.
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():  # pragma: no cover -- not exercised by tests
    run_migrations_offline()
else:
    run_migrations_online()
