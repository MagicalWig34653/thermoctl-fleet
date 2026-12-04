"""N-1 check for `fleet/migrations`: the code of the previous release runs against
the database the current migrations produced (card 8A8DB16F, transferred from
thermoctl's `tests/test_vorgaenger_abbild.py`, card 59CE18DD).

Why: after a failed update the watchdog swaps the previous fleet image back
(section 18.3) -- it then meets a database that the newer image already migrated.
A migration may therefore only *add* (Expand); removing, renaming and narrowing
follow one release later (Contract), or carry `n_minus_1_ausnahme = "reason"`.

End to end: the previous release is the real source tree of the last `v*` tag
(`git archive`), started as a real `uvicorn` process on the migrated and filled
database. The tests here run the check tool as a subprocess; three of them are the
red proof (a column rename, a new NOT NULL column without default and an excused
variant) -- a check that cannot fail proves nothing.

They need git history with the release tag (CI: `fetch-depth: 0`) and are skipped
without it; the CI job `n-minus-1` treats a skip as a failure.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent
TOOL = ["-m", "tools.n_minus_1_check"]


def _tag() -> str:
    run = subprocess.run(  # noqa: S603 -- fixed command
        ["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD^"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return run.stdout.strip()


PREDECESSOR = _tag()
# CI job on MariaDB: `FLEET_N1_SERVER_URL` is a server URL without database name.
SERVER = (
    ["--server-url", os.environ["FLEET_N1_SERVER_URL"]]
    if os.environ.get("FLEET_N1_SERVER_URL")
    else []
)
pytestmark = pytest.mark.skipif(not PREDECESSOR, reason="no release tag in the git history")


def _head() -> str:
    config = Config()
    config.set_main_option("script_location", str(ROOT / "fleet" / "migrations"))
    (head,) = ScriptDirectory.from_config(config).get_heads()
    return head


def _check(*extra: str) -> subprocess.CompletedProcess[str]:
    run = subprocess.run(  # noqa: S603 -- fixed command
        [sys.executable, *TOOL, "--predecessor", PREDECESSOR, *SERVER, *extra],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    print(run.stdout + run.stderr)  # evidence in the CI log, also when green
    return run


def _migration(
    target: Path,
    body: str,
    *,
    revision: str,
    down: str,
    exception: str | None = None,
) -> Path:
    marker = f"n_minus_1_ausnahme = {exception!r}\n" if exception else ""
    file = target / f"{revision}_test.py"
    file.write_text(
        "import sqlalchemy as sa\n"
        "from alembic import op\n\n"
        f'revision = "{revision}"\n'
        f'down_revision = "{down}"\n'
        "branch_labels = None\n"
        "depends_on = None\n"
        f"{marker}\n\n"
        f"def upgrade() -> None:\n{body}\n\n\n"
        "def downgrade() -> None:\n    pass\n",
        encoding="utf-8",
    )
    return file


_RENAME = (
    '    with op.batch_alter_table("apartments") as batch:\n'
    '        batch.alter_column("label", new_column_name="display_label",\n'
    "                           existing_type=sa.String(length=255), existing_nullable=False)\n"
)


def test_current_migrations_run_under_the_previous_release(tmp_path: Path) -> None:
    run = _check()
    assert run.returncode == 0, run.stdout + run.stderr
    assert "N-1 check passed" in run.stdout
    # The evidence lines: not only "exit 0" but what ran.
    assert "/healthz" in run.stdout
    assert re.search(r"\d+ models, \d+ rows read", run.stdout)


def test_a_renamed_column_turns_the_check_red(tmp_path: Path) -> None:
    file = _migration(tmp_path, _RENAME, revision="ffff00000001", down=_head())
    run = _check("--extra-migration", str(file))
    assert run.returncode == 1, run.stdout + run.stderr
    assert "ffff00000001" in run.stdout
    assert "n_minus_1_ausnahme" in run.stdout  # tells how to proceed


def test_an_excepted_rename_is_reported_not_failed(tmp_path: Path) -> None:
    file = _migration(
        tmp_path,
        _RENAME,
        revision="ffff00000001",
        down=_head(),
        exception="rename, rollback only via data point",
    )
    run = _check("--extra-migration", str(file))
    assert run.returncode == 0, run.stdout + run.stderr
    assert "deliberate exception: ffff00000001" in run.stdout


def test_an_exception_also_excuses_a_further_unmarked_migration(tmp_path: Path) -> None:
    """Disclosed limit of the exception window (docs/STATUS.md): until the next
    release one marked migration excuses every unmarked one, but all of them
    are named."""
    marked = _migration(
        tmp_path,
        '    op.add_column("apartments", sa.Column("n1_a", sa.String(length=8), nullable=True))\n',
        revision="ffff00000001",
        down=_head(),
        exception="deliberate",
    )
    bad = _migration(tmp_path, _RENAME, revision="ffff00000002", down="ffff00000001")
    run = _check("--extra-migration", str(marked), "--extra-migration", str(bad))
    assert run.returncode == 0, run.stdout + run.stderr
    assert "ffff00000001" in run.stdout and "ffff00000002" in run.stdout


def test_a_new_not_null_column_without_default_breaks_the_old_insert(tmp_path: Path) -> None:
    """The predecessor *writes* too: a NOT NULL column it does not know about,
    without a default, makes its INSERT fail -- reading alone would not notice."""
    body = (
        '    op.add_column("apartments", sa.Column("n1_probe", sa.String(length=16),\n'
        "                                          nullable=False, server_default=None))\n"
    )
    file = _migration(tmp_path, body, revision="ffff00000001", down=_head())
    run = _check("--extra-migration", str(file))
    assert run.returncode == 1, run.stdout + run.stderr
    assert "n1_probe" in run.stdout + run.stderr
