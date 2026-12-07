"""Helpers for the "Was ist neu" tests: a throwaway git history and its image label.

`scripts/image-changes.sh` is run against a real (temporary) repository, the way
the Docker workflow runs it, so the tests read what the CI would write.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash") or "/bin/bash"
GIT = shutil.which("git") or "git"
CHANGES_LABEL = "org.thermoctl-fleet.changes"
REVISION_LABEL = "org.opencontainers.image.revision"


class History:
    """A small repository: `running` is the revision of the old image, `new` of the new one."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self._git("init", "-q", "-b", "main")
        self._count = 0

    def _git(self, *args: str) -> str:
        done = subprocess.run(  # noqa: S603 -- fixed argument list
            [GIT, "-C", str(self.path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout.strip()

    def commit(self, name: str, subject: str, body: str = "") -> str:
        self._count += 1
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as handle:
            handle.write(f"{self._count}\n")
        self._git("add", "-A")
        message = [subject, *(["-m", body] if body else [])]
        self._git("commit", "-q", "-m", *message)
        return self.head()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD")

    def label(self, *args: str) -> str:
        """The label value the Docker workflow would write (gzip + base64, one line)."""
        done = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(ROOT / "scripts" / "image-changes.sh"), *args, "--label"],
            cwd=self.path, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout.strip()

    def markdown(self, *args: str) -> str:
        done = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(ROOT / "scripts" / "image-changes.sh"), *args],
            cwd=self.path, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout


def typical_history(path: Path) -> tuple[History, str]:
    """History after the running image: a test-only and a docs commit, then two visible ones."""
    history = History(path)
    history.commit("fleet/a.py", "Ancient change before the running image")
    running = history.commit("fleet/b.py", "Running image change")
    history.commit("tests/test_c.py", "Cover the export with a test")
    history.commit("docs/STATUS.md", "docs: status [skip ci]")
    history.commit(
        "fleet/d.py",
        "Show the export button",
        "Neu: Export als CSV im Projektmenü\nNeu: Export merkt sich das letzte Format",
    )
    history.commit("fleet/e.py", "ABCD1234 Fix the date parser for leap years")
    return history, running
