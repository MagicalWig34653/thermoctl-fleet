"""Pure logic of the CM5 gateway setup emulation (tools/cm5_e2e); the VM run itself is manual."""

from __future__ import annotations

import struct

import pytest

from tools.cm5_e2e import firmware, journey


def test_partition_offsets_reads_primary_entries() -> None:
    mbr = bytearray(512)
    mbr[446:462] = struct.pack("<8BII", 0, 0, 0, 0, 0x0C, 0, 0, 0, 16384, 1048576)
    mbr[462:478] = struct.pack("<8BII", 0, 0, 0, 0, 0x83, 0, 0, 0, 1064960, 5685248)
    mbr[510:512] = b"\x55\xaa"
    assert firmware.partition_offsets(bytes(mbr)) == [8388608, 545259520]


def test_partition_offsets_rejects_non_mbr() -> None:
    with pytest.raises(ValueError, match="MBR"):
        firmware.partition_offsets(bytes(512))


def test_kernel_cmdline_maps_the_serial_console_and_keeps_the_rest() -> None:
    cmdline = "console=serial0,115200 console=tty1 root=PARTUUID=d38b493a-02 rootwait resize\n"
    assert firmware.kernel_cmdline(cmdline) == (
        "console=ttyAMA1,115200 root=PARTUUID=d38b493a-02 rootwait resize"
    )


def test_results_collects_marked_lines_only() -> None:
    log = (
        "[  1.0] boot noise\r\n"
        'CM5E2E {"check": "gadget", "ok": true, "detail": "172.30.7.1/28"}\r\n'
        '[  2.0] CM5E2E {"check": "ssh", "ok": false, "detail": "refused"}\n'
        "CM5E2E {broken\n"
    )
    assert [(r["check"], r["ok"]) for r in firmware.results(log)] == [
        ("gadget", True),
        ("ssh", False),
    ]


def test_report_fails_when_a_required_check_is_missing() -> None:
    rows = [{"check": "gadget", "ok": True, "detail": ""}]
    lines, ok = firmware.report(rows, required=("gadget", "ssh"))
    assert not ok
    assert any(line.startswith("MISSING ssh") for line in lines)


def test_every_accepted_failed_unit_is_named_with_its_reason() -> None:
    ok, detail = journey.describe_failed_units(
        ["rpi-eeprom-update.service", "thermoctl-usb-gadget.service"]
    )
    assert ok
    assert detail == (
        "failed: rpi-eeprom-update.service (no Pi EEPROM in the VM), "
        "thermoctl-usb-gadget.service (no USB device controller in the VM)"
    )


def test_an_unknown_failed_unit_fails_the_check() -> None:
    assert journey.describe_failed_units(["docker.service"]) == (
        False,
        "failed: docker.service (not expected)",
    )
    assert journey.describe_failed_units([]) == (True, "failed: none")
