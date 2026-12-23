#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""thermoctl-register -- registers a freshly written base station with Fleet.

Run by thermoctl-register.service at every boot. Reads the file the
preparation tool wrote to the boot partition, runs `agent register` in the
agent image (which waits until the landlord has confirmed the device in
Fleet), then overwrites the one-time code and starts the agent. A non-zero
exit makes systemd try again: no network yet, Fleet unreachable.

The code is never printed. Standard library only.
"""

from __future__ import annotations

# Fixed docker commands, nothing from outside.
# ruff: noqa: S603, S607
import json
import os
import subprocess
import sys
from pathlib import Path

REGISTRATION_FILE = Path(
    os.environ.get("THERMOCTL_REGISTRATION_FILE", "/boot/firmware/agent-registration.json")
)
DATA_DIR = Path(os.environ.get("THERMOCTL_DATA_DIR", "/var/lib/thermoctl-agent"))
COMPOSE = ["docker", "compose", "-f", "/etc/thermoctl-agent/compose.yml"]
# The field must stay non-empty (protocol.registration.AgentRegistrationFile):
# the agent reads this file on every start.
USED = "used"
CONTAINER = "thermoctl-register"


def erase_code(content: dict[str, object]) -> None:
    """Overwrites the file in place (FAT32), padded to its old length, so the
    code's bytes do not survive in the same blocks."""

    content["registration_code"] = USED
    data = json.dumps(content, indent=2).encode() + b"\n"
    with REGISTRATION_FILE.open("r+b") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(0)
        handle.write(data.ljust(size, b" "))
        handle.flush()
        os.fsync(handle.fileno())


def main() -> int:
    try:
        content = json.loads(REGISTRATION_FILE.read_text(encoding="utf-8"))
        code = content["registration_code"]
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        # No details: a parser message can quote the file.
        print("thermoctl-register: the registration file is unreadable.", file=sys.stderr)
        return 1

    token = DATA_DIR / "agent_token"
    if not token.exists() or token.stat().st_size == 0:
        token.unlink(missing_ok=True)  # empty: cut off by a power loss, never valid
        if code in ("", USED):
            print("thermoctl-register: this card was not prepared in Fleet.", file=sys.stderr)
            return 0
        # Left over if the last attempt was cut off by a power loss.
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
        done = subprocess.run(
            [*COMPOSE, "run", "--rm", "--no-deps", "-T", "--name", CONTAINER, "agent",
             "python", "-m", "agent", "register"],
            check=False,
        )  # fmt: skip
        if done.returncode != 0:
            return 1

    if code not in ("", USED):
        try:
            erase_code(content)
        except OSError:
            # Used up already; the gateway must run all the same.
            print("thermoctl-register: the code could not be erased.", file=sys.stderr)
    up = [*COMPOSE, "up", "-d", "--pull", "never", "agent"]
    return subprocess.run(up, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
