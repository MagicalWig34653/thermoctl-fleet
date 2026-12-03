"""Agent side of the eMMC wear telemetry (card 027AE586): reading the JEDEC
wear registers from the kernel (sysfs) or from a captured `mmc extcsd read`,
the write counter and the ext4 error counter. Written before the
implementation; the EXT_CSD fixture is real output of a Raspberry Pi CM4
(`tests/fixtures/emmc/README.md`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.storage_wear import EmmcWear, parse_mmc_extcsd, read_storage_report
from protocol.heartbeat import StorageMedium, StorageReport

FIXTURES = Path(__file__).parent / "fixtures" / "emmc"
CM4_EXTCSD = (FIXTURES / "cm4_mmc_extcsd_read.txt").read_text(encoding="utf-8")


def _block(
    sys_root: Path,
    name: str,
    *,
    card_type: str | None,
    life_time: str | None = None,
    pre_eol: str | None = None,
    sectors_written: int | None = None,
) -> None:
    block = sys_root / "block" / name
    device = block / "device"
    device.mkdir(parents=True)
    if card_type is not None:
        (device / "type").write_text(card_type + "\n")
    if life_time is not None:
        (device / "life_time").write_text(life_time)
    if pre_eol is not None:
        (device / "pre_eol_info").write_text(pre_eol)
    if sectors_written is not None:
        # /sys/block/<dev>/stat: 11+ whitespace-separated fields, the 7th is
        # "sectors written" in 512-byte units (Documentation/block/stat.rst).
        fields = [4711, 12, 98765, 3000, 2222, 33, sectors_written, 4000, 0, 5000, 7000]
        (block / "stat").write_text(" ".join(f"{value:>8}" for value in fields) + "\n")


def _ext4(sys_root: Path, name: str, errors: str) -> None:
    directory = sys_root / "fs" / "ext4" / name
    directory.mkdir(parents=True)
    (directory / "errors_count").write_text(errors)


# -- mmc-utils output (real fixture) ------------------------------------------


def test_real_cm4_extcsd_output_is_parsed() -> None:
    assert parse_mmc_extcsd(CM4_EXTCSD) == EmmcWear(life_time_a=1, life_time_b=1, pre_eol=1)


def test_extcsd_output_with_worn_values_is_parsed() -> None:
    worn = (
        CM4_EXTCSD.replace("EST_TYP_A]: 0x01", "EST_TYP_A]: 0x08")
        .replace("EST_TYP_B]: 0x01", "EST_TYP_B]: 0x0a")
        .replace("PRE_EOL_INFO]: 0x01", "PRE_EOL_INFO]: 0x02")
    )
    assert parse_mmc_extcsd(worn) == EmmcWear(life_time_a=8, life_time_b=10, pre_eol=2)


def test_extcsd_not_defined_and_reserved_values_become_none() -> None:
    undefined = (
        CM4_EXTCSD.replace("EST_TYP_A]: 0x01", "EST_TYP_A]: 0x00")
        .replace("EST_TYP_B]: 0x01", "EST_TYP_B]: 0x0c")
        .replace("PRE_EOL_INFO]: 0x01", "PRE_EOL_INFO]: 0x00")
    )
    assert parse_mmc_extcsd(undefined) == EmmcWear(None, None, None)


def test_text_without_wear_lines_yields_nothing() -> None:
    assert parse_mmc_extcsd("Extended CSD rev 1.3 (MMC 4.3)\n") == EmmcWear(None, None, None)


# -- sysfs ---------------------------------------------------------------------


def test_emmc_wear_from_sysfs(tmp_path: Path) -> None:
    _block(
        tmp_path,
        "mmcblk0",
        card_type="MMC",
        life_time="0x02 0x03\n",
        pre_eol="0x01\n",
        sectors_written=2_000_000,
    )
    _ext4(tmp_path, "mmcblk0p2", "0\n")
    _ext4(tmp_path, "mmcblk0p3", "2\n")
    # A file system on another device is not counted.
    _ext4(tmp_path, "sda1", "9\n")

    assert read_storage_report(tmp_path) == StorageReport(
        medium=StorageMedium.EMMC,
        life_time_a=2,
        life_time_b=3,
        pre_eol=1,
        written_bytes_since_boot=2_000_000 * 512,
        fs_errors=2,
    )


def test_sysfs_values_match_the_real_extcsd_dump(tmp_path: Path) -> None:
    # The kernel prints EXT_CSD bytes 269/268/267 as "0x%02x 0x%02x" and
    # "0x%02x" -- the same device's sysfs reads to the same levels as its
    # mmc-utils output.
    wear = parse_mmc_extcsd(CM4_EXTCSD)
    _block(
        tmp_path,
        "mmcblk0",
        card_type="MMC",
        life_time=f"0x{wear.life_time_a:02x} 0x{wear.life_time_b:02x}\n",
        pre_eol=f"0x{wear.pre_eol:02x}\n",
    )
    report = read_storage_report(tmp_path)
    assert (report.life_time_a, report.life_time_b, report.pre_eol) == (1, 1, 1)


def test_boot_and_rpmb_partitions_are_not_mistaken_for_the_device(tmp_path: Path) -> None:
    _block(tmp_path, "mmcblk0boot0", card_type=None)
    _block(tmp_path, "mmcblk0rpmb", card_type=None)
    _block(tmp_path, "mmcblk0", card_type="MMC", life_time="0x01 0x01\n", pre_eol="0x01\n")
    assert read_storage_report(tmp_path).medium is StorageMedium.EMMC


def test_module_reporting_not_defined_keeps_medium_but_no_levels(tmp_path: Path) -> None:
    _block(
        tmp_path,
        "mmcblk0",
        card_type="MMC",
        life_time="0x00 0x00\n",
        pre_eol="0x00\n",
        sectors_written=10,
    )
    report = read_storage_report(tmp_path)
    assert report.medium is StorageMedium.EMMC
    assert (report.life_time_a, report.life_time_b, report.pre_eol) == (None, None, None)
    assert report.written_bytes_since_boot == 5120


def test_kernel_without_sysfs_wear_falls_back_to_captured_extcsd(tmp_path: Path) -> None:
    # Some vendor kernels (e.g. Amlogic) do not expose life_time/pre_eol_info.
    _block(tmp_path, "mmcblk1", card_type="MMC", sectors_written=8)
    report = read_storage_report(tmp_path, extcsd_text=CM4_EXTCSD)
    assert (report.life_time_a, report.life_time_b, report.pre_eol) == (1, 1, 1)


def test_sysfs_wins_over_a_captured_extcsd(tmp_path: Path) -> None:
    _block(tmp_path, "mmcblk0", card_type="MMC", life_time="0x05 0x06\n", pre_eol="0x02\n")
    report = read_storage_report(tmp_path, extcsd_text=CM4_EXTCSD)
    assert (report.life_time_a, report.life_time_b, report.pre_eol) == (5, 6, 2)


def test_sd_card_reports_medium_and_counter_without_wear_levels(tmp_path: Path) -> None:
    _block(tmp_path, "mmcblk0", card_type="SD", sectors_written=4)
    _ext4(tmp_path, "mmcblk0p2", "1\n")
    assert read_storage_report(tmp_path, extcsd_text=CM4_EXTCSD) == StorageReport(
        medium=StorageMedium.SD,
        written_bytes_since_boot=2048,
        fs_errors=1,
    )


def test_emmc_is_preferred_over_an_sd_card(tmp_path: Path) -> None:
    _block(tmp_path, "mmcblk0", card_type="SD")
    _block(tmp_path, "mmcblk1", card_type="MMC", life_time="0x01 0x02\n", pre_eol="0x01\n")
    report = read_storage_report(tmp_path)
    assert report.medium is StorageMedium.EMMC
    assert report.life_time_b == 2


def test_ssd_or_nvme_base_station_is_other(tmp_path: Path) -> None:
    (tmp_path / "block" / "nvme0n1").mkdir(parents=True)
    assert read_storage_report(tmp_path) == StorageReport(medium=StorageMedium.OTHER)


def test_missing_sysfs_is_other_not_an_error(tmp_path: Path) -> None:
    assert read_storage_report(tmp_path / "missing") == StorageReport(medium=StorageMedium.OTHER)


@pytest.mark.parametrize(
    ("life_time", "pre_eol", "stat", "errors"),
    [
        ("garbage", "0xzz", "too short", "x"),
        ("0x01", "", "", ""),
        ("0x01 0x02 0x03", "0x01 0x02", "1 2 3 4 5 6 -1 8", "-3"),
    ],
)
def test_malformed_files_become_none_instead_of_raising(
    tmp_path: Path, life_time: str, pre_eol: str, stat: str, errors: str
) -> None:
    _block(tmp_path, "mmcblk0", card_type="MMC", life_time=life_time, pre_eol=pre_eol)
    (tmp_path / "block" / "mmcblk0" / "stat").write_text(stat)
    _ext4(tmp_path, "mmcblk0p1", errors)
    assert read_storage_report(tmp_path) == StorageReport(medium=StorageMedium.EMMC)


def test_unreadable_file_becomes_none(tmp_path: Path) -> None:
    _block(tmp_path, "mmcblk0", card_type="MMC")
    # A directory where a file is expected: reading raises IsADirectoryError.
    (tmp_path / "block" / "mmcblk0" / "device" / "life_time").mkdir()
    assert read_storage_report(tmp_path).life_time_a is None


# -- fill level of `data` and staging (concept: "Füllstand von data und Staging")


class _FakeStatvfs:
    f_frsize = 4096
    f_blocks = 1000
    f_bavail = 630


def test_fill_level_of_data_and_size_of_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_root = tmp_path / "sys"
    _block(sys_root, "mmcblk0", card_type="MMC", life_time="0x01 0x02\n")
    data = tmp_path / "data"
    staging = data / "staging"
    (staging / "bundle").mkdir(parents=True)
    (staging / "update.raucb.part").write_bytes(b"x" * 1500)
    (staging / "bundle" / "manifest").write_bytes(b"y" * 500)
    seen: list[str] = []

    def fake_statvfs(path: str) -> _FakeStatvfs:
        seen.append(path)
        return _FakeStatvfs()

    monkeypatch.setattr("agent.storage_wear.os.statvfs", fake_statvfs)
    report = read_storage_report(sys_root, data_path=data, staging_path=staging)

    assert seen == [str(data)]
    assert report.data_free_percent == 63
    assert report.staging_used_bytes == 2000
    assert report.life_time_b == 2


def test_fill_level_is_reported_for_an_ssd_base_station_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.storage_wear.os.statvfs", lambda _path: _FakeStatvfs())
    staging = tmp_path / "staging"
    staging.mkdir()
    report = read_storage_report(tmp_path / "sys", data_path=tmp_path, staging_path=staging)
    assert report.medium is StorageMedium.OTHER
    assert (report.data_free_percent, report.staging_used_bytes) == (63, 0)


def test_missing_paths_or_statvfs_errors_leave_the_fill_level_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_path: str) -> None:
        raise OSError("no such mount")

    monkeypatch.setattr("agent.storage_wear.os.statvfs", broken)
    report = read_storage_report(
        tmp_path / "sys", data_path=tmp_path / "nope", staging_path=tmp_path / "nope" / "staging"
    )
    assert (report.data_free_percent, report.staging_used_bytes) == (None, None)
    assert read_storage_report(tmp_path / "sys").data_free_percent is None
