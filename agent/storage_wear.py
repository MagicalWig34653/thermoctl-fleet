"""Reads the base station's storage wear values for the heartbeat's
`storage` field (card 027AE586; thermoctl `docs/konzept-gateway-updates.md`,
"Verschleißwerte als Telemetrie in Fleet").

Source is the kernel's sysfs, readable from inside the agent container
without any device access: `/sys/block/mmcblkN/device/life_time` and
`pre_eol_info` are the eMMC's EXT_CSD bytes 268/269 and 267
(`DEVICE_LIFE_TIME_EST_TYP_A/B`, `PRE_EOL_INFO`, JEDEC eMMC 5.0+), `type`
tells eMMC (`MMC`) from an SD card, `/sys/block/<dev>/stat` carries the
host-side write counter and `/sys/fs/ext4/<partition>/errors_count` the
file system error counter. The fill level is `statvfs` on the `data`
mount and the summed file sizes below `data/staging`; both paths are
passed in by the caller (the agent's mount layout, not hard-coded here).
Some vendor kernels do not expose the two wear
attributes; for them a captured `mmc extcsd read` (mmc-utils) can be passed
in as `extcsd_text` and is used only where sysfs has nothing.

Every read is best effort: a missing, unreadable or malformed file yields
`None` for that value, never an exception -- a heartbeat must not fail
because of a telemetry extra. Only levels and counters leave the device,
never a model name, serial number or kernel message (section 6).

`collect_heartbeat` (`agent.loop`) is still the deferred P2.3 stub; whoever
builds it passes `read_storage_report()` into `Heartbeat.storage`, like
`FleetConnection.report()` for `fleet_path`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from protocol.heartbeat import StorageMedium, StorageReport

# JEDEC levels on the wire: 0x01..0x0B; 0x00 "not defined", 0x0C+ reserved.
_LIFE_TIME_LEVELS = range(1, 12)
_PRE_EOL_LEVELS = range(1, 4)
_SECTOR_BYTES = 512  # /sys/block/<dev>/stat counts 512-byte sectors, always.
_SECTORS_WRITTEN_FIELD = 6
_DEVICE_NAME = re.compile(r"^mmcblk\d+$")
_EXTCSD_LINE = re.compile(r"\[(EXT_CSD_[A-Z_]+)\]:\s*0x([0-9a-fA-F]{2})\b")


@dataclass(frozen=True)
class EmmcWear:
    """The three wear registers, already mapped to protocol levels."""

    life_time_a: int | None
    life_time_b: int | None
    pre_eol: int | None


def _level(value: int | None, levels: range) -> int | None:
    return value if value is not None and value in levels else None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def _hex_values(text: str | None, count: int) -> list[int] | None:
    if text is None:
        return None
    parts = text.split()
    if len(parts) != count:
        return None
    try:
        return [int(part, 16) for part in parts]
    except ValueError:
        return None


def _non_negative_int(text: str | None, field: int = 0) -> int | None:
    if text is None:
        return None
    parts = text.split()
    if len(parts) <= field or not parts[field].isdigit():
        return None
    return int(parts[field])


def parse_mmc_extcsd(text: str) -> EmmcWear:
    """The wear registers from `mmc extcsd read` output (mmc-utils prints
    e.g. `eMMC Pre EOL information [EXT_CSD_PRE_EOL_INFO]: 0x01`)."""

    registers = {match[1]: int(match[2], 16) for match in _EXTCSD_LINE.finditer(text)}
    return EmmcWear(
        life_time_a=_level(registers.get("EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_A"), _LIFE_TIME_LEVELS),
        life_time_b=_level(registers.get("EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_B"), _LIFE_TIME_LEVELS),
        pre_eol=_level(registers.get("EXT_CSD_PRE_EOL_INFO"), _PRE_EOL_LEVELS),
    )


def _sysfs_wear(device: Path) -> EmmcWear:
    life_time = _hex_values(_read(device / "life_time"), 2)
    pre_eol = _hex_values(_read(device / "pre_eol_info"), 1)
    return EmmcWear(
        life_time_a=_level(life_time[0], _LIFE_TIME_LEVELS) if life_time else None,
        life_time_b=_level(life_time[1], _LIFE_TIME_LEVELS) if life_time else None,
        pre_eol=_level(pre_eol[0], _PRE_EOL_LEVELS) if pre_eol else None,
    )


def _fs_errors(sys_root: Path, device_name: str) -> int | None:
    ext4 = sys_root / "fs" / "ext4"
    try:
        partitions = sorted(ext4.iterdir())
    except OSError:
        return None
    counts = [
        _non_negative_int(_read(partition / "errors_count"))
        for partition in partitions
        if partition.name.startswith(f"{device_name}p")
    ]
    known = [count for count in counts if count is not None]
    return sum(known) if known else None


def _mmc_devices(sys_root: Path) -> list[tuple[Path, str | None]]:
    try:
        names = sorted(entry for entry in (sys_root / "block").iterdir())
    except OSError:
        return []
    devices: list[tuple[Path, str | None]] = []
    for block in names:
        if _DEVICE_NAME.match(block.name):
            card_type = _read(block / "device" / "type")
            devices.append((block, card_type.strip() if card_type else None))
    return devices


def _free_percent(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        stat = os.statvfs(str(path))
    except OSError:
        return None
    if stat.f_blocks <= 0:
        return None
    return max(0, min(100, round(stat.f_bavail * 100 / stat.f_blocks)))


def _tree_size(path: Path | None) -> int | None:
    if path is None or not path.is_dir():
        return None
    try:
        return sum(entry.stat().st_size for entry in path.rglob("*") if entry.is_file())
    except OSError:
        return None


def read_storage_report(
    sys_root: Path = Path("/sys"),
    *,
    extcsd_text: str | None = None,
    data_path: Path | None = None,
    staging_path: Path | None = None,
) -> StorageReport:
    """The `storage` heartbeat field for this base station. An eMMC wins
    over an SD card (the base station boots from its eMMC when it has one);
    without either -- an amd64 base station with SSD/NVMe -- the medium is
    `other` with no wear values. The fill level is reported for every
    medium."""

    fill = {
        "data_free_percent": _free_percent(data_path),
        "staging_used_bytes": _tree_size(staging_path),
    }
    return _medium_report(sys_root, extcsd_text).model_copy(update=fill)


def _medium_report(sys_root: Path, extcsd_text: str | None) -> StorageReport:
    devices = _mmc_devices(sys_root)
    emmc = [block for block, card_type in devices if card_type == "MMC"]
    sd = [block for block, card_type in devices if card_type == "SD"]
    if emmc:
        block, medium = emmc[0], StorageMedium.EMMC
    elif sd:
        block, medium = sd[0], StorageMedium.SD
    else:
        return StorageReport(medium=StorageMedium.OTHER)

    written_sectors = _non_negative_int(_read(block / "stat"), _SECTORS_WRITTEN_FIELD)
    report = StorageReport(
        medium=medium,
        written_bytes_since_boot=(
            written_sectors * _SECTOR_BYTES if written_sectors is not None else None
        ),
        fs_errors=_fs_errors(sys_root, block.name),
    )
    if medium is not StorageMedium.EMMC:
        return report

    wear = _sysfs_wear(block / "device")
    fallback = parse_mmc_extcsd(extcsd_text) if extcsd_text is not None else None
    if fallback is not None:
        wear = EmmcWear(
            life_time_a=wear.life_time_a if wear.life_time_a is not None else fallback.life_time_a,
            life_time_b=wear.life_time_b if wear.life_time_b is not None else fallback.life_time_b,
            pre_eol=wear.pre_eol if wear.pre_eol is not None else fallback.pre_eol,
        )
    return report.model_copy(
        update={
            "life_time_a": wear.life_time_a,
            "life_time_b": wear.life_time_b,
            "pre_eol": wear.pre_eol,
        }
    )
