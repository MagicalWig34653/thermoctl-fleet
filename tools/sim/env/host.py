"""What the sim's start scripts do on the host: private state files and compose commands."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from tools.sim.env.config import ROOT


def write_private_text(path: Path, content: str) -> None:
    """Write `content` to `path`; a new file is readable by its owner only (0600)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(content)


def run_checked(
    cmd: list[str], env: Mapping[str, str]
) -> object:  # pragma: no cover - needs Docker
    """Run `cmd` in the repository; raises CalledProcessError if it fails."""
    return subprocess.run(cmd, check=True, env=dict(env), cwd=ROOT)  # noqa: S603
