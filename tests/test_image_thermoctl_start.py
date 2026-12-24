"""`thermoctl-start` puts an unconfirmed swap back before compose runs (card 903DF6BF)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "image/common/thermoctl/thermoctl-start.sh"

# Containers are files named after them; their content is the image.
FAKE_DOCKER = """#!/usr/bin/env bash
set -eu
case "$1 ${2:-}" in
  "container inspect") test -e "$STATE/$3" ;;
  "rm -f") rm -f "$STATE/$3" ;;
  "rename "*) test "$2" != "${FAIL_RENAME:-}"; test ! -e "$STATE/$3"; mv "$STATE/$2" "$STATE/$3" ;;
  "compose "*) ls "$STATE" >"$STATE.at-compose" ;;
  *) exit 64 ;;
esac
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ({"thermoctl": "current"}, "current"),
        ({"thermoctl-previous": "old"}, "old"),
        ({"thermoctl": "unconfirmed", "thermoctl-previous": "old"}, "old"),
    ],
)
def test_boot_leaves_exactly_the_confirmed_thermoctl(
    tmp_path: Path, before: dict[str, str], expected: str
) -> None:
    script, stubs, state = _device(tmp_path, before)

    _boot(tmp_path, script, stubs, state)

    assert (tmp_path / "state.at-compose").read_text().split() == ["thermoctl"]
    assert (state / "thermoctl").read_text() == expected


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_boot_keeps_thermoctl_when_the_previous_one_cannot_be_taken(tmp_path: Path) -> None:
    """For example because the agent puts it back at the same moment."""

    script, stubs, state = _device(
        tmp_path, {"thermoctl": "current", "thermoctl-previous": "old"}
    )

    _boot(tmp_path, script, stubs, state, FAIL_RENAME="thermoctl-previous")

    assert (state / "thermoctl").read_text() == "current"
    assert (tmp_path / "state.at-compose").exists()


def _boot(tmp_path: Path, script: Path, stubs: Path, state: Path, **extra: str) -> None:
    subprocess.run(  # noqa: S603
        ["bash", str(script)],  # noqa: S607
        env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "STATE": str(state), **extra},
        check=True,
    )


def _device(tmp_path: Path, before: dict[str, str]) -> tuple[Path, Path, Path]:
    etc, state, stubs = tmp_path / "etc", tmp_path / "state", tmp_path / "bin"
    for directory in (etc, state, stubs):
        directory.mkdir()
    for name, image in before.items():
        (state / name).write_text(image)
    for name, body in (("docker", FAKE_DOCKER), ("chown", "#!/bin/sh\n")):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    script = tmp_path / "thermoctl-start.sh"
    script.write_text(SCRIPT.read_text().replace("ETC=/etc/thermoctl-agent", f"ETC={etc}"))
    return script, stubs, state
