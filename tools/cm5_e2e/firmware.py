"""What the Pi firmware does for us in QEMU, and how the guest reports back."""

from __future__ import annotations

import json
import struct
from typing import Any

MARKER = "CM5E2E "


def partition_offsets(mbr: bytes) -> list[int]:
    """Byte offsets of the used primary partitions of an MBR image."""
    if len(mbr) < 512 or mbr[510:512] != b"\x55\xaa":
        raise ValueError("not an MBR image")
    offsets = []
    for index in range(4):
        entry = mbr[446 + 16 * index : 462 + 16 * index]
        start = struct.unpack_from("<I", entry, 8)[0]
        if entry[4] and start:
            offsets.append(start * 512)
    return offsets


def kernel_cmdline(cmdline_txt: str) -> str:
    """cmdline.txt as QEMU's raspi4b needs it: the firmware's serial0 is ttyAMA1 there."""
    words = [word for word in cmdline_txt.split() if word != "console=tty1"]
    return " ".join(
        "console=ttyAMA1,115200" if word.startswith("console=serial0") else word for word in words
    )


def results(serial_log: str) -> list[dict[str, Any]]:
    """The guest's `CM5E2E {json}` lines, in order; damaged lines are dropped."""
    found = []
    for line in serial_log.splitlines():
        _, marker, payload = line.partition(MARKER)
        if not marker:
            continue
        try:
            found.append(json.loads(payload.strip()))
        except ValueError:
            continue
    return found


def report(
    rows: list[dict[str, Any]],
    *,
    required: tuple[str, ...],
    known_gaps: tuple[str, ...] = (),
) -> tuple[list[str], bool]:
    """One line per check. A known gap stays visible but does not fail the run."""
    lines = []
    ok = True
    for row in rows:
        if row["ok"]:
            state = "PASS"
        elif row["check"] in known_gaps:
            state = "GAP "
        else:
            state = "FAIL"
            ok = False
        lines.append(f"{state} {row['check']}: {row['detail']}")
    seen = {row["check"] for row in rows}
    for name in required:
        if name not in seen:
            lines.append(f"MISSING {name}: the guest never reported it")
            ok = False
    return lines, ok
