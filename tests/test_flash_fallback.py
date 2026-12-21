"""The flash tool writes the second fleet address onto the card (card
B307C101): `agent-registration.json` with `fallback_*`, validated as strictly
as the agent will later check it. Written before the implementation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from protocol.registration import AgentRegistrationFile
from tests.test_flash_image import _flash_args, _safe_disk, _write_image
from tools.flash import macos as _macos_backend
from tools.flash.core import validate_settings, write_registration_file
from tools.flash_image import main

PIN_A = "sha256:" + "a" * 64
PIN_B = "sha256:" + "b" * 64
MAIN = "https://fleet.example.invalid"
SPARE = "https://spare.example.net"


def _validate(**overrides: str) -> None:
    values = {
        "fleet_address": MAIN,
        "certificate_fingerprint": PIN_A,
        "registration_code": "PLATZHALTER",
        "backup_recipients": [],
        "wifi_ssid": "",
        "wifi_password": "",
    }
    values.update(overrides)  # type: ignore[arg-type]
    validate_settings(**values)  # type: ignore[arg-type]


def test_no_fallback_is_still_valid() -> None:
    _validate()


def test_a_complete_fallback_is_valid() -> None:
    _validate(fallback_fleet_address=SPARE, fallback_certificate_fingerprint=PIN_B)


@pytest.mark.parametrize(
    "fields",
    [
        {"fallback_fleet_address": SPARE},
        {"fallback_certificate_fingerprint": PIN_B},
    ],
)
def test_an_incomplete_fallback_is_refused(fields: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="Ersatz"):
        _validate(**fields)


@pytest.mark.parametrize(
    "address",
    ["http://spare.example.net", "spare.example.net", "https://", MAIN, "https://FLEET.example.invalid:8443"],
)
def test_a_bad_or_dependent_fallback_address_is_refused(address: str) -> None:
    with pytest.raises(ValueError):
        _validate(fallback_fleet_address=address, fallback_certificate_fingerprint=PIN_B)


@pytest.mark.parametrize("pin", ["sha256:00", "sha256:" + "B" * 64, "md5:" + "b" * 64])
def test_a_malformed_fallback_pin_is_refused_like_the_primary_one(pin: str) -> None:
    with pytest.raises(ValueError, match="Ersatz"):
        _validate(fallback_fleet_address=SPARE, fallback_certificate_fingerprint=pin)


def test_registration_file_contains_the_fallback_and_the_agent_reads_it(tmp_path: Path) -> None:
    path = write_registration_file(
        tmp_path,
        fleet_address=MAIN,
        certificate_fingerprint=PIN_A,
        registration_code="abc",
        fallback_fleet_address=SPARE,
        fallback_certificate_fingerprint=PIN_B,
    )
    loaded = AgentRegistrationFile.model_validate_json(path.read_text(encoding="utf-8"))
    assert loaded.fallback_fleet_address == SPARE
    assert loaded.fallback_certificate_fingerprint == PIN_B


def test_registration_file_without_fallback_has_exactly_the_three_old_fields(
    tmp_path: Path,
) -> None:
    path = write_registration_file(
        tmp_path, fleet_address=MAIN, certificate_fingerprint=PIN_A, registration_code="abc"
    )
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {
        "fleet_address",
        "certificate_fingerprint",
        "registration_code",
    }


def test_cli_dry_run_reports_the_fallback_and_refuses_a_half_configured_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image_path = tmp_path / "image.img.xz"
    _write_image(image_path, b"image")
    with (
        patch("tools.flash_image._backend", return_value=_macos_backend),
        patch("tools.flash.macos.list_removable_disks", return_value=[_safe_disk()]),
        patch("subprocess.run", side_effect=AssertionError("dry run reached a disk")),
        patch("subprocess.Popen", side_effect=AssertionError("dry run reached a disk")),
    ):
        ok = main(
            _flash_args(
                image_path,
                "--dry-run",
                "--yes",
                "--fallback-fleet-address",
                SPARE,
                "--fallback-certificate-fingerprint",
                PIN_B,
            )
        )
        out = capsys.readouterr().out
        half = main(
            _flash_args(image_path, "--dry-run", "--yes", "--fallback-fleet-address", SPARE)
        )
        err = capsys.readouterr().err
    assert ok == 0
    assert f"fallback fleet address: {SPARE}" in out
    assert half == 1
    assert "Ersatz" in err


def test_cli_flash_writes_the_fallback_onto_the_boot_partition(tmp_path: Path) -> None:
    image_path = tmp_path / "image.img.xz"
    _write_image(image_path, b"image")
    # CI runs on Linux: pin the macOS backend like tests/test_flash_image.py does,
    # otherwise the patched macOS functions below are not the ones called.
    with (
        patch("tools.flash_image._backend", return_value=_macos_backend),
        patch("tools.flash.macos.list_removable_disks", return_value=[_safe_disk()]),
        patch("tools.flash.macos.validate_disk_identity"),
        patch("tools.flash.macos.unmount_disk"),
        patch("tools.flash.macos.flash_image", return_value="digest"),
        patch("tools.flash.macos.verify_disk", return_value=True),
        patch("tools.flash.macos.mount_boot_partition", return_value=tmp_path),
    ):
        code = main(
            _flash_args(
                image_path,
                "--yes",
                "--i-know-this-erases-the-disk",
                "--fallback-fleet-address",
                SPARE,
                "--fallback-certificate-fingerprint",
                PIN_B,
            )
        )
    assert code == 0
    loaded = AgentRegistrationFile.model_validate_json(
        (tmp_path / "agent-registration.json").read_text(encoding="utf-8")
    )
    assert loaded.fallback_fleet_address == SPARE
