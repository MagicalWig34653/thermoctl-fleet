"""The database schema the Rust server's tests run on, made by the Alembic
migrations -- Rust itself creates none.

    python rust/crates/server/tools/schema.py --write   # SQLite fixture
    python rust/crates/server/tools/schema.py --check   # fails on drift
    python rust/crates/server/tools/schema.py --upgrade URL
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

CRATE = Path(__file__).resolve().parents[1]
FIXTURE = CRATE / "tests" / "schema.sql"
sys.path.insert(0, str(CRATE.parents[2]))


def dump() -> str:
    from fleet.storage import upgrade

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "schema.db"
        upgrade(f"sqlite:///{path}")
        connection = sqlite3.connect(path)
        try:
            statements = [
                line
                for line in connection.iterdump()
                if line not in {"BEGIN TRANSACTION;", "COMMIT;"}
            ]
        finally:
            connection.close()
    # The migrations create some indexes in no fixed order: sort, tables first.
    statements.sort(key=lambda s: (s.startswith(("CREATE INDEX", "CREATE UNIQUE INDEX")), s))
    text = "\n".join(statements) + "\n"
    # The seed rows carry the time and a random epoch of the migration run.
    text = re.sub(r"'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{6}'", "'2026-01-01 00:00:00.000000'", text)
    return re.sub(r"'[0-9a-f]{32}'", f"'{'0' * 32}'", text)


def main() -> int:
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    action.add_argument("--upgrade", metavar="URL")
    arguments = parser.parse_args()
    if arguments.upgrade:
        from fleet.storage import upgrade

        upgrade(arguments.upgrade)
    elif arguments.write:
        FIXTURE.write_text(dump(), encoding="utf-8")
    elif FIXTURE.read_text(encoding="utf-8") != dump():
        print(f"{FIXTURE} differs from the migrations; run this tool with --write.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
