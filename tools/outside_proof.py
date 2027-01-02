#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Lets a pull request run leave out `check (3.13)` when a machine of the owner already ran it.

That machine checks out exactly the pushed commit, runs tools/check.sh and writes the summary into a
commit status. Only accounts with write access can set one; a pull request from a fork cannot.

    outside_proof.py summary REPORT.xml         the text of the commit status
    outside_proof.py accept                     writes `tests=<digest, or nothing>` to GITHUB_OUTPUT
    outside_proof.py compare DIGEST REPORT.xml  writes `same=true` or `same=false`

`accept` names nothing, and GitHub runs the part itself, unless the newest status of this context is
green, less than a day old and set by the owner's own account, and the run tests exactly that commit
(the branch contains main). `compare` runs in `check (3.14)`, which always runs on GitHub: both have
to pass the same tests. If they did not, the job `check-again` runs the part on GitHub after all.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.green_tree import github

CONTEXT = "outside / check (3.13)"
SUMMARY = re.compile(
    r"[1-9]\d* passed, \d+ skipped, tests ([0-9a-f]{16}), x86_64, Python 3\.13\.\d+(, \d+ min)?"
)
MAX_AGE = timedelta(hours=24)


def tests(report: Path) -> tuple[int, int, str]:
    """How many tests passed and were skipped, and a digest of the names of those that passed."""

    passed, skipped = [], 0
    for case in ElementTree.parse(report).getroot().iter("testcase"):  # noqa: S314
        if case.find("failure") is not None or case.find("error") is not None:
            raise SystemExit(f"not green: {case.get('name')}")
        if case.find("skipped") is not None:
            skipped += 1
        else:
            passed.append(f"{case.get('classname')}::{case.get('name')}")
    digest = hashlib.sha256("\n".join(sorted(passed)).encode()).hexdigest()[:16]
    return len(passed), skipped, digest


def summary(report: Path) -> str:
    passed, skipped, digest = tests(report)
    machine, python = platform.machine(), platform.python_version()
    return f"{passed} passed, {skipped} skipped, tests {digest}, {machine}, Python {python}"


def accepted(statuses: list[Any], owner: str, now: datetime) -> str:
    """The digest from the newest status of CONTEXT, or an empty string."""

    # GitHub lists the newest first. An older green one does not count once a newer one is red.
    status = next((entry for entry in statuses if entry["context"] == CONTEXT), None)
    if status is None or status["state"] != "success":
        return ""
    creator = status["creator"] or {}
    if str(creator.get("id")) != owner or creator.get("type") != "User":
        return ""
    if now - datetime.fromisoformat(status["created_at"]) > MAX_AGE:
        return ""
    found = SUMMARY.fullmatch(status["description"] or "")
    return found[1] if found else ""


def git(*arguments: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def tested_commit(pull_request: Any, repository: str) -> str:
    """The head commit if the merge that this run tests has exactly its files, or nothing."""

    head = str(pull_request["head"]["sha"])
    if (pull_request["head"]["repo"] or {}).get("full_name") != repository:
        return ""
    same = git("rev-parse", "HEAD^2") == head
    same = same and git("rev-parse", "HEAD^{tree}") == git("rev-parse", f"{head}^{{tree}}")
    return head if same else ""


def accept() -> str:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        repository = os.environ["GITHUB_REPOSITORY"]
        commit = tested_commit(event["pull_request"], repository)
        if not commit:
            return ""
        statuses = github(f"/repos/{repository}/commits/{commit}/statuses?per_page=100")
        return accepted(statuses, os.environ["GITHUB_REPOSITORY_OWNER_ID"], datetime.now(UTC))
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"The commit status could not be read: {error!r}")
        return ""


def output(line: str) -> None:
    print(line)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as file:
        file.write(line + "\n")


def main(arguments: list[str]) -> None:
    match arguments:
        case ["summary", report]:
            print("outside-proof:", summary(Path(report)))
        case ["accept"]:
            output(f"tests={accept()}")
        case ["compare", digest, report]:
            output(f"same={str(tests(Path(report))[2] == digest).lower()}")
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
