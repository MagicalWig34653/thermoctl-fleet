"""CM5 with eMMC: the TUI leads through rpiboot and waits for the disk to appear.

No device is touched: either a mocked backend, or (E2E) the real macOS backend
against a `diskutil` stand-in on PATH.
"""

from __future__ import annotations

import asyncio
import lzma
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Input, Label, Select, Static

from tools.flash import macos
from tools.flash.core import FlashError, RemovableDisk
from tools.flash_tui import (
    DiskScreen,
    EmmcScreen,
    FlashApp,
    ImageScreen,
    ResultScreen,
    SettingsScreen,
    SummaryScreen,
    emmc_steps,
    friendly_error,
)

STICK = RemovableDisk("/dev/disk4", "/dev/rdisk4", "USB stick", 16_000_000_000)
EMMC = RemovableDisk("/dev/disk5", "/dev/rdisk5", "mass storage gadget", 62_537_072_640)
OTHER = RemovableDisk("/dev/disk6", "/dev/rdisk6", "SD card", 32_000_000_000)
HUGE = RemovableDisk("/dev/disk7", "/dev/rdisk7", "Backup drive", 2_000_000_000_000)


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EmmcScreen, "poll_seconds", 0.05)


def _text(app: FlashApp, selector: str) -> str:
    return str(app.screen.query_one(selector, Static).content)


async def _until(pilot: Pilot[None], condition: Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition never became true")


async def _press(pilot: Pilot[None], selector: str) -> None:
    pilot.app.screen.query_one(selector, Button).press()
    await pilot.pause()


async def _open_emmc(app: FlashApp, pilot: Pilot[None]) -> None:
    app.push_screen(DiskScreen())
    await pilot.pause()
    await _press(pilot, "#emmc")
    assert isinstance(app.screen, EmmcScreen)


def test_steps_name_switch_cable_and_rpiboot_command() -> None:
    for platform in ("darwin", "linux"):
        steps = emmc_steps(platform)
        assert "BOOT auf ON" in steps
        assert "nRPIBOOT" in steps
        assert "USB-C" in steps
        assert "sudo ./rpiboot -d mass-storage-gadget64" in steps
    assert "Ignorieren" in emmc_steps("darwin")
    assert "Ignorieren" not in emmc_steps("linux")
    windows = emmc_steps("win32")
    assert "rpiboot - Mass Storage Gadget" in windows
    assert "sudo" not in windows


def test_only_a_newly_appearing_disk_counts_as_the_emmc() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        disks = [STICK]
        backend.list_removable_disks.side_effect = lambda: list(disks)
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(pilot, lambda: "Warte auf die eMMC" in _text(app, "#emmc-status"))
                assert app.screen.query_one("#next-emmc", Button).disabled

                disks[:] = [STICK, HUGE]  # too large to be a CM5 eMMC
                seen = backend.list_removable_disks.call_count
                await _until(pilot, lambda: backend.list_removable_disks.call_count >= seen + 2)
                assert app.screen.query_one("#next-emmc", Button).disabled

                disks[:] = [STICK, EMMC, OTHER]
                await _until(pilot, lambda: "Mehrere neue" in _text(app, "#emmc-status"))
                assert app.screen.query_one("#next-emmc", Button).disabled

                disks[:] = [STICK, EMMC]
                await _until(pilot, lambda: "eMMC erkannt" in _text(app, "#emmc-status"))
                assert "/dev/disk5" in _text(app, "#emmc-status")
                assert not app.screen.query_one("#next-emmc", Button).disabled

                disks[:] = [STICK]  # unplugged again: no stale target
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))
                assert app.screen.query_one("#next-emmc", Button).disabled
                assert app.disk is None

    asyncio.run(run())


def test_a_known_disk_under_a_new_device_name_is_not_the_emmc() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        disks = [STICK]
        backend.list_removable_disks.side_effect = lambda: list(disks)
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))
                # replug or sleep: same stick, now /dev/disk8
                disks[:] = [replace(STICK, device="/dev/disk8", raw_device="/dev/rdisk8")]
                seen = backend.list_removable_disks.call_count
                await _until(pilot, lambda: backend.list_removable_disks.call_count >= seen + 2)
                assert "Warte" in _text(app, "#emmc-status")
                assert app.screen.query_one("#next-emmc", Button).disabled

                disks.append(replace(EMMC, volumes=(("bootfs", 1024),)))
                await _until(pilot, lambda: "eMMC erkannt" in _text(app, "#emmc-status"))
                assert "bootfs" in _text(app, "#emmc-status")

    asyncio.run(run())


def test_search_stops_once_the_wizard_has_moved_on() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        disks: list[RemovableDisk] = []
        backend.list_removable_disks.side_effect = lambda: list(disks)
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))
                disks.append(EMMC)
                await _until(pilot, lambda: "eMMC erkannt" in _text(app, "#emmc-status"))
                await _press(pilot, "#next-emmc")
                assert isinstance(app.screen, SettingsScreen)
                await pilot.pause(0.2)  # let a scan that was already running finish
                seen = backend.list_removable_disks.call_count
                await pilot.pause(0.5)
                assert backend.list_removable_disks.call_count == seen

    asyncio.run(run())


def test_scan_error_is_shown_and_the_first_good_scan_is_the_baseline() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        backend.list_removable_disks.side_effect = FlashError("diskutil list failed")
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(
                    pilot,
                    lambda: "Datenträger-Abfrage fehlgeschlagen" in _text(app, "#emmc-status"),
                )
                backend.list_removable_disks.side_effect = None
                backend.list_removable_disks.return_value = [STICK]
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))
                assert app.screen.query_one("#next-emmc", Button).disabled

                await pilot.press("r")
                await pilot.pause()
                await _press(pilot, "#back-emmc")
                assert isinstance(app.screen, DiskScreen)
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert "/dev/disk4" in app.disks
                # The plain list path is not the eMMC path.
                app.screen.query_one("#disks", Select).value = "/dev/disk4"
                await _press(pilot, "#next-disk")
                assert isinstance(app.screen, SettingsScreen)
                assert app.emmc is False

    asyncio.run(run())


def test_result_tells_how_to_boot_from_the_emmc() -> None:
    async def run() -> None:
        with patch("tools.flash_tui._backend", return_value=MagicMock(__name__="x")):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                app.emmc = True
                app.disk = EMMC
                app.push_screen(ResultScreen(None))
                await pilot.pause()
                shown = " ".join(str(item.content) for item in app.screen.query(Static))
                assert "BOOT zurück auf OFF" in shown
                assert "USB-C abziehen" in shown

    asyncio.run(run())


# A `diskutil` stand-in: the eMMC shows up once `plugged` exists next to it.
FAKE_DISKUTIL = """#!{python}
import plistlib, sys
from pathlib import Path

plugged = (Path(__file__).parent / "plugged").exists()
args = [a for a in sys.argv[1:] if a != "-plist"]
if args == ["list", "external", "physical"]:
    out = {{"WholeDisks": ["disk5"] if plugged else []}}
elif args == ["list", "disk5"] and plugged:
    out = {{"WholeDisks": ["disk5"], "AllDisksAndPartitions": [{{"Partitions": []}}]}}
elif args == ["info", "disk5"] and plugged:
    out = {{"MediaName": "mass storage gadget", "TotalSize": 62537072640,
           "IORegistryEntryName": "gadget"}}
else:
    sys.exit(1)
sys.stdout.buffer.write(plistlib.dumps(out))
"""


def test_e2e_emmc_appears_and_runs_through_to_the_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "diskutil"
    tool.write_text(FAKE_DISKUTIL.format(python=sys.executable), encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    image = tmp_path / "test.img.xz"
    image.write_bytes(lzma.compress(b"payload"))

    async def run() -> None:
        with patch("tools.flash_tui._backend", return_value=macos):
            app = FlashApp()
            async with app.run_test(size=(100, 60)) as pilot:
                assert isinstance(app.screen, ImageScreen)
                await pilot.press("d")
                app.screen.query_one("#image-path", Input).value = str(image)
                await _press(pilot, "#next-image")
                await app.workers.wait_for_complete()
                await _press(pilot, "#next-image")
                assert isinstance(app.screen, DiskScreen)
                await app.workers.wait_for_complete()
                await _press(pilot, "#emmc")
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))

                (tmp_path / "plugged").touch()  # rpiboot has exposed the eMMC
                await _until(pilot, lambda: "eMMC erkannt" in _text(app, "#emmc-status"))
                await _press(pilot, "#next-emmc")

                assert isinstance(app.screen, SettingsScreen)
                for field, value in {
                    "fleet": "https://fleet.example.invalid",
                    "code": "one-time-code",
                }.items():
                    app.screen.query_one(f"#{field}", Input).value = value
                await _press(pilot, "#next-settings")
                assert isinstance(app.screen, SummaryScreen)
                assert "/dev/disk5" in _text(app, "#summary")
                app.screen.query_one("#confirmation", Input).value = "/dev/disk5"
                await _press(pilot, "#start")
                # The screen is active before its widgets exist: wait for the widget.
                await _until(
                    pilot,
                    lambda: isinstance(app.screen, ResultScreen)
                    and bool(app.screen.query("#result")),
                )
                assert "Probelauf abgeschlossen" in _text(app, "#result")
                # Textual's Header raises if the app exits while its title
                # callbacks for the just-pushed screen are still queued.
                await app.workers.wait_for_complete()
                await pilot.pause(0.5)

    asyncio.run(run())


# Abnahme f-f5657218: B2-B8.


def test_query_error_names_the_failed_command_and_keeps_rpiboot_running() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        backend.list_removable_disks.side_effect = FlashError("diskutil list failed")
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(pilot, lambda: "fehlgeschlagen" in _text(app, "#emmc-status"))
                status = _text(app, "#emmc-status")
                assert "Befehl diskutil" in status
                assert "rpiboot offen lassen" in status
                assert "automatisch erneut" in status
                assert "Werkzeug" not in status

    asyncio.run(run())


def test_steps_name_the_board_and_the_one_time_setup() -> None:
    steps = emmc_steps("darwin")
    assert "1. Waveshare-Board: Schalter BOOT auf ON" in steps
    assert "vorher einmal einrichten: image/README.md" in steps


def test_several_new_disks_are_named() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        disks: list[RemovableDisk] = []
        backend.list_removable_disks.side_effect = lambda: list(disks)
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(100, 40)) as pilot:
                await _open_emmc(app, pilot)
                await _until(pilot, lambda: "Warte" in _text(app, "#emmc-status"))
                disks[:] = [EMMC, OTHER]
                await _until(pilot, lambda: "Mehrere neue" in _text(app, "#emmc-status"))
                status = _text(app, "#emmc-status")
                for disk in (EMMC, OTHER):
                    assert disk.device in status and disk.name in status

    asyncio.run(run())


def test_write_errors_do_not_speak_of_a_card() -> None:
    for detail in ("disk identity changed", "verification FAILED", "image is larger than target"):
        assert "Karte" not in friendly_error(FlashError(detail))


def test_r_has_one_name_and_the_footer_fits_a_narrow_window() -> None:
    async def run() -> None:
        backend = MagicMock()
        backend.__name__ = "tools.flash.macos"
        backend.list_removable_disks.return_value = []
        with patch("tools.flash_tui._backend", return_value=backend):
            app = FlashApp()
            async with app.run_test(size=(48, 40)) as pilot:
                app.push_screen(DiskScreen())
                await pilot.pause()
                for screen in (DiskScreen, EmmcScreen):
                    assert isinstance(app.screen, screen)
                    # The footer builds its keys only after the screen's bindings are in.
                    await _until(
                        pilot,
                        lambda: len(app.screen.query("FooterKey")) == 4
                        and all(key.region.width for key in app.screen.query("FooterKey")),
                    )
                    heading = str(app.screen.query_one(Label).content)
                    assert heading.endswith("r = aktualisieren") and len(heading) <= 46
                    keys = list(app.screen.query("FooterKey"))
                    assert [key.key for key in keys] == ["d", "r", "t", "q"]
                    assert max(key.region.right for key in keys) <= 48
                    if screen is DiskScreen:
                        await _press(pilot, "#emmc")
                await app.workers.wait_for_complete()
                await pilot.pause(0.3)

    asyncio.run(run())


def test_a_failed_unmount_or_missing_command_is_not_called_a_failed_query() -> None:
    for detail in ("diskutil unmountDisk failed (exit 1).", "could not unmount /dev/sda1"):
        message = friendly_error(FlashError(detail))
        assert "nicht aushängen" in message and "Abfrage" not in message
    message = friendly_error(FlashError("diskutil not found -- this tool only runs on macOS."))
    assert "diskutil nicht gefunden" in message and "neu starten" not in message
