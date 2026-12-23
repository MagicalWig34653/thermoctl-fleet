#!/usr/bin/env python3
"""Runs inside the emulated gateway and only watches: it never helps the product.

Reports state on the serial port as `CM5E2E {json}` lines, once per change.
Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = json.loads((HERE / "config.json").read_text())


def emit(check: str, ok: bool, detail: str) -> None:
    line = "CM5E2E " + json.dumps({"check": check, "ok": bool(ok), "detail": detail[-700:]})
    port = os.open("/dev/console", os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        os.write(port, (line + "\n").encode(errors="replace"))
    except BlockingIOError:
        pass
    finally:
        os.close(port)


def run(command: str) -> str:
    try:
        done = subprocess.run(  # noqa: S602 -- fixed commands of this test
            command, shell=True, capture_output=True, text=True, errors="replace", timeout=90
        )
    except subprocess.TimeoutExpired:
        return "(timeout)"
    return (done.stdout + done.stderr).strip()


def facts() -> dict[str, tuple[bool, str]]:
    images = " ".join(run("docker image ls --format '{{.Repository}}:{{.Tag}}'").split())
    running = " ".join(run("docker ps --format '{{.Names}}:{{.Status}}'").split())
    boot_file = Path("/boot/firmware/agent-registration.json").read_text()
    status = Path("/var/lib/thermoctl-agent/registration_status")
    journal = run("journalctl -b --no-pager")
    units = run(
        "systemctl is-active thermoctl-usb-gadget ssh thermoctl-preload thermoctl "
        "thermoctl-register thermoctl-watchdog"
    ).split()
    jobs = run("systemctl list-jobs --no-legend --plain")
    failed = [line.split()[0] for line in run("systemctl --failed --plain --no-legend").split("\n")
              if line.strip()]  # fmt: skip
    return {
        "preloaded": (
            "thermoctl-agent:current" in images and "thermoctl:current" in images, images
        ),
        "containers": ("thermoctl-agent:Up" in running and "thermoctl:Up" in running, running),
        "units": (True, " ".join(units)),
        "failed_units": (not failed, ", ".join(failed) or "none"),
        "gadget": (units[:2] == ["active", "active"], " ".join(units[:2])),
        "user_wizard": ("userconfig" not in jobs, run("systemctl is-enabled userconfig")),
        "code_erased": (CONFIG["code"] not in boot_file, "boot file holds no code"
                        if CONFIG["code"] not in boot_file else "boot file still holds the code"),
        "code_not_logged": (CONFIG["code"] not in journal, "code not in the journal"
                            if CONFIG["code"] not in journal else "code found in the journal"),
        "verification": (status.exists(), status.read_text() if status.exists() else "none"),
        "register_log": (True, run("journalctl -b -u thermoctl-register --no-pager | tail -n 4")),
    }  # fmt: skip


def main() -> None:
    seen: dict[str, tuple[bool, str]] = {}
    while True:
        try:
            for check, value in facts().items():
                if seen.get(check) != value:
                    seen[check] = value
                    emit(check, *value)
        except Exception as error:  # noqa: BLE001 -- the host must learn why
            emit("guest_script", False, repr(error))
        time.sleep(20)


if __name__ == "__main__":
    main()
