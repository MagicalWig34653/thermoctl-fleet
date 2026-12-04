"""N-1 check for `fleet/migrations`: does the code of the previous release run on
the database the *current* migrations produced?

Rule (transferred from thermoctl, card 59CE18DD): a migration may only add.
Removing, renaming and narrowing follow one release later. After a failed
update the watchdog swaps the previous image back (section 18.3) and that image
finds an already migrated database.

Flow, end to end, no registry and no Docker needed:

1. Export the previous release (`git archive <tag> fleet protocol`) into a
   temporary directory: its real source, not a re-implementation.
2. Empty database (SQLite file, or `--server-url` for a fresh database on a
   MariaDB/PostgreSQL server) migrated to `head` with the migrations of *this* state,
   filled with the current code (property, apartment).
3. Optional `--extra-migration` files are applied after the filling (the red
   proof in the tests: a rename must turn the check red).
4. The previous release, in its own process and with its own code, reads every
   model it knows completely over its ORM, writes (property, apartment) and is
   started as a real `uvicorn` process whose `/healthz` must answer.

Step 4 failing while a revision unknown to the predecessor carries
`n_minus_1_ausnahme = "reason"` counts as a deliberate exception: reported,
exit 0 (rollback is then only possible via a data point). Disclosed limit: until
the next release the exception also excuses every further, unmarked migration;
all revisions unknown to the predecessor are therefore named.

    python -m tools.n_minus_1_check --predecessor v0.1.0 [--server-url URL]
        [--extra-migration FILE ...]
"""

from __future__ import annotations

import argparse
import io
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent
WAIT_SECONDS = 60

# Runs in the process of the predecessor, with *its* code (cwd = its export).
_PREDECESSOR_SCRIPT = """
import os, sys
from pathlib import Path
import fleet
assert Path(fleet.__file__).resolve().is_relative_to(Path(os.environ["N1_OLD"]).resolve()), (
    "the predecessor's own code must run, not the current one"
)
from sqlalchemy import select
from sqlalchemy.orm import Session
from fleet.storage import Base, create_storage

storage = create_storage(os.environ["FLEET_DATABASE_URL"])
classes = sorted({m.class_ for m in Base.registry.mappers}, key=lambda k: k.__name__)
rows = 0
with Session(storage.engine) as session:
    for cls in classes:
        rows += len(session.scalars(select(cls)).unique().all())
print(f"{len(classes)} models, {rows} rows read through the predecessor's models")
prop = storage.create_property("n1-predecessor", "n1 street 1")
storage.create_apartment(
    "n1-old", property_id=prop.id, label="n1", floor=None, orientation=None,
    state="pilot", heating_circuits=1, pilot_mode=False,
)
print("predecessor wrote property and apartment")
"""


class CheckFailed(Exception):
    """The predecessor does not run on the migrated database."""


def _git_export(ref: str, target: Path) -> None:
    run = subprocess.run(  # noqa: S603 -- fixed command, ref from our own CLI
        ["git", "archive", ref, "fleet", "protocol"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    if run.returncode != 0:
        raise RuntimeError(f"git archive {ref} failed: {run.stderr.decode().strip()}")
    with tarfile.open(fileobj=io.BytesIO(run.stdout)) as archive:
        archive.extractall(target, filter="data")


def _config(url: str, migrations: Path) -> Config:
    from fleet.storage import _alembic_config

    config = _alembic_config(url)
    config.set_main_option("script_location", str(migrations))
    return config


def _fill(url: str) -> None:
    from fleet.storage import create_storage

    storage = create_storage(url)
    try:
        prop = storage.create_property("n1-current", "n1 street 2")
        storage.create_apartment(
            "n1-new",
            property_id=prop.id,
            label="n1",
            floor=None,
            orientation=None,
            state="pilot",
            heating_circuits=1,
            pilot_mode=False,
        )
    finally:
        storage.engine.dispose()


def _unknown_revisions(current: Path, old_migrations: Path) -> list[tuple[str, str | None]]:
    """Revisions the predecessor does not know, with their exception reason."""
    old_cfg = Config()
    old_cfg.set_main_option("script_location", str(old_migrations))
    (old_head,) = ScriptDirectory.from_config(old_cfg).get_heads()
    cur_cfg = Config()
    cur_cfg.set_main_option("script_location", str(current))
    directory = ScriptDirectory.from_config(cur_cfg)
    (head,) = directory.get_heads()
    return [
        (rev.revision, getattr(rev.module, "n_minus_1_ausnahme", None))
        for rev in directory.iterate_revisions(head, old_head)
    ]


def _run_predecessor(old: Path, url: str) -> list[str]:
    env = {**os.environ, "FLEET_DATABASE_URL": url, "N1_OLD": str(old)}
    env.pop("PYTHONPATH", None)
    script = subprocess.run(  # noqa: S603 -- fixed command
        [sys.executable, "-c", _PREDECESSOR_SCRIPT],
        cwd=old,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if script.returncode != 0:
        raise CheckFailed(script.stderr.strip()[-3000:])
    evidence = script.stdout.strip().splitlines()

    port = _free_port()
    server = subprocess.Popen(  # noqa: S603 -- fixed command
        [
            sys.executable,
            "-m",
            "uvicorn",
            "fleet.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=old,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            if server.poll() is not None:
                output = server.stdout.read() if server.stdout else ""
                raise CheckFailed(f"predecessor exited:\n{output[-3000:]}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                    if r.status == 200:
                        evidence.append("/healthz of the predecessor: 200")
                        return evidence
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise CheckFailed("/healthz of the predecessor not reached")
            time.sleep(0.5)
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover -- hung server
            server.kill()
        if server.stdout:
            server.stdout.close()


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _server_database(server_url: str) -> Iterator[str]:
    """A fresh, empty database on a MariaDB/PostgreSQL server; dropped afterwards."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    name = f"n1_{secrets.token_hex(4)}"
    base = make_url(server_url)
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name}"))
        admin.dispose()


def check(predecessor: str, server_url: str | None, extra: list[Path]) -> int:
    with _server_database(server_url) if server_url else nullcontext(None) as database_url:
        return _check(predecessor, database_url, extra)


def _check(predecessor: str, database_url: str | None, extra: list[Path]) -> int:
    print(f"== N-1 check: release {predecessor} on a database migrated by this state")
    with tempfile.TemporaryDirectory(prefix="fleet-n1-") as folder:
        work = Path(folder).resolve()
        old = work / "old"
        old.mkdir()
        _git_export(predecessor, old)
        migrations = work / "migrations"
        shutil.copytree(
            ROOT / "fleet" / "migrations", migrations, ignore=shutil.ignore_patterns("__pycache__")
        )
        url = database_url or f"sqlite:///{work / 'fleet.db'}"
        command.upgrade(_config(url, migrations), "head")
        _fill(url)
        for file in extra:
            shutil.copy(file, migrations / "versions" / file.name)
        if extra:
            command.upgrade(_config(url, migrations), "head")
        unknown = _unknown_revisions(migrations, old / "fleet" / "migrations")
        print(f"-- revisions unknown to the predecessor: {[r for r, _ in unknown] or 'none'}")
        try:
            evidence = _run_predecessor(old, url)
        except CheckFailed as error:
            print(f"N-1 check failed: {error}")
            print(f"Revisions unknown to the predecessor: {', '.join(r for r, _ in unknown)}")
            excepted = [(r, why) for r, why in unknown if why]
            for revision, why in excepted:
                print(f"deliberate exception: {revision} ({why})")
            if excepted:
                print(
                    f"== N-1 check: deliberate exception, rollback only via data point: "
                    f"{predecessor}"
                )
                return 0
            print(
                "Make the migration rollback-safe (Expand/Contract, remove one release later) "
                'or mark it with n_minus_1_ausnahme = "reason".'
            )
            return 1
        for line in evidence:
            print(f"-- {line}")
    print(f"== N-1 check passed: {predecessor}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--predecessor", required=True, help="git ref of the previous release")
    parser.add_argument(
        "--server-url",
        help="MariaDB/PostgreSQL server URL without database name; default: SQLite file",
    )
    parser.add_argument("--extra-migration", type=Path, action="append", default=[])
    args = parser.parse_args(argv)
    return check(args.predecessor, args.server_url, args.extra_migration)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
