"""Per-device emergency key for the technician account.

Decision of the project owner (2026-12-01, board question EA358503):
"Notschlüssel je Gerät, versiegelt im Kasten (nur USB-C/Konsole)". Every
base station gets its own random key when its image is written; the person
preparing it writes the key onto the sealed sheet in the enclosure. Only a
SHA-512-crypt *hash* travels on the boot partition; on first boot it becomes
the password of the `techniker` account and the file is erased. The key opens
a login only on a serial console -- the USB-C gadget's `ttyGS0` or the GPIO
UART -- never over SSH (certificates only) and never over Ethernet.

These tests run the real flash helpers, the real first-boot script against a
stub `usermod`, and the real `image/common/install.sh` in a dry run.
"""

from __future__ import annotations

import hashlib
import lzma
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tools.flash import core
from tools.flash.core import RemovableDisk, execute_flash
from tools.flash_image import main as flash_main

REPO_ROOT = Path(__file__).resolve().parent.parent
TECH_DIR = REPO_ROOT / "image" / "common" / "technician"
INSTALL_SH = REPO_ROOT / "image" / "common" / "install.sh"
FIRSTBOOT_SH = TECH_DIR / "thermoctl-firstboot-emergency-key.sh"
FIRSTBOOT_UNIT = TECH_DIR / "thermoctl-firstboot-emergency-key.service"
BASH = shutil.which("bash") or "/bin/bash"
DIGEST = "sha256:" + "b" * 64

KEY_PATTERN = re.compile(r"[2-9a-hjkmnp-z]{4}(?:-[2-9a-hjkmnp-z]{4}){5}")
HASH_PATTERN = re.compile(r"\$6\$rounds=([0-9]+)\$([./0-9A-Za-z]{16})\$[./0-9A-Za-z]{86}")
PAM_LINE = "account required pam_access.so accessfile=/etc/security/thermoctl-console-access.conf"


def _verifies(key: str, crypted: str) -> bool:
    match = HASH_PATTERN.fullmatch(crypted)
    assert match, crypted
    return core.sha512_crypt(key, match.group(2), rounds=int(match.group(1))) == crypted


# ---------------------------------------------------------------------------
# Key and hash (tools/flash/core.py)
# ---------------------------------------------------------------------------


def test_sha512_crypt_matches_the_published_reference_vectors() -> None:
    # Test vectors from Ulrich Drepper's "Unix crypt using SHA-256 and SHA-512".
    assert core.sha512_crypt("Hello world!", "saltstring") == (
        "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4"
        "OTLiBFdcbYEdFCoEOfaS35inz1"
    )
    assert core.sha512_crypt("Hello world!", "saltstringsaltstring", rounds=10000) == (
        "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/Urj"
        "mM0Dp8vOuZeHBy/YTBmSK6H9qs/y3RnOaw5v."
    )


def test_sha512_crypt_agrees_with_openssl_for_a_generated_key() -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl not installed")
    key = core.generate_emergency_key()
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [openssl, "passwd", "-6", "-salt", "q7Z./x9KpL2mN4bV", key],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("this openssl has no SHA-512 crypt")
    assert core.sha512_crypt(key, "q7Z./x9KpL2mN4bV") == result.stdout.strip()


def test_generated_keys_are_readable_random_and_long_enough() -> None:
    keys = {core.generate_emergency_key() for _ in range(64)}
    assert len(keys) == 64
    for key in keys:
        # 24 symbols from a 31-letter alphabet without 0/o/1/l/i: about 119 bits.
        assert KEY_PATTERN.fullmatch(key), key


def test_write_emergency_key_puts_only_a_salted_hash_on_the_boot_partition(
    tmp_path: Path,
) -> None:
    key = core.generate_emergency_key()
    path = core.write_emergency_key(tmp_path, key)
    assert path == tmp_path / "thermoctl" / "emergency-key.sha512"
    content = path.read_text(encoding="utf-8")
    assert content.endswith("\n")
    crypted = content.strip()
    assert key not in content
    assert key.replace("-", "") not in content
    assert int(HASH_PATTERN.fullmatch(crypted).group(1)) >= 100_000  # type: ignore[union-attr]
    assert _verifies(key, crypted)
    assert not _verifies(core.generate_emergency_key(), crypted)
    # A second device with the same key would still get a different hash.
    other = core.write_emergency_key(tmp_path / "other", key).read_text(encoding="utf-8")
    assert other != content


def test_write_emergency_key_refuses_a_malformed_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="emergency key"):
        core.write_emergency_key(tmp_path, "password")
    assert not (tmp_path / "thermoctl").exists()


def _flash_setup(tmp_path: Path) -> tuple[MagicMock, Path, RemovableDisk]:
    image = tmp_path / "image.img.xz"
    image.write_bytes(lzma.compress(b"payload"))
    disk = RemovableDisk("/dev/sdb", "/dev/sdb", "USB card", 1000)
    backend = MagicMock()
    backend.__name__ = "tools.flash.linux"
    backend.list_removable_disks.return_value = [disk]
    backend.flash_image.return_value = hashlib.sha256(b"payload").hexdigest()
    backend.verify_disk.return_value = True
    backend.mount_boot_partition.return_value = tmp_path / "boot"
    (tmp_path / "boot").mkdir()
    return backend, image, disk


def test_execute_flash_writes_the_emergency_key_hash_after_verification(tmp_path: Path) -> None:
    backend, image, disk = _flash_setup(tmp_path)
    key = core.generate_emergency_key()
    execute_flash(
        backend,
        image,
        disk,
        fleet_address="https://fleet.example.invalid",
        certificate_fingerprint="sha256:" + "a" * 64,
        registration_code="PLACEHOLDER",
        backup_recipients=[],
        emergency_key=key,
    )
    written = tmp_path / "boot" / "thermoctl" / "emergency-key.sha512"
    assert _verifies(key, written.read_text(encoding="utf-8").strip())


def test_flash_cli_generates_prints_and_writes_a_key_per_device(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    backend, image, disk = _flash_setup(tmp_path)
    boot = tmp_path / "boot"
    with (
        patch("tools.flash_image._backend", return_value=backend),
        patch("tools.flash_image.list_removable_disks", return_value=[disk]),
    ):
        exit_code = flash_main(
            [
                "flash",
                "--image",
                str(image),
                "--disk",
                disk.device,
                "--fleet-address",
                "https://fleet.example.invalid",
                "--certificate-fingerprint",
                "sha256:" + "a" * 64,
                "--registration-code",
                "code123",
                "--boot-mount-point",
                str(boot),
                "--yes",
                "--i-know-this-erases-the-disk",
            ]
        )
    assert exit_code == 0
    out = capsys.readouterr().out
    keys = KEY_PATTERN.findall(out)
    assert len(set(keys)) == 1, out
    crypted = (boot / "thermoctl" / "emergency-key.sha512").read_text(encoding="utf-8").strip()
    assert _verifies(keys[0], crypted)


# ---------------------------------------------------------------------------
# First boot: hash -> password of `techniker`, file erased
# ---------------------------------------------------------------------------


def _stub_usermod(tmp_path: Path, *, fails: bool = False) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "usermod.log"
    stub = bin_dir / "usermod"
    stub.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" >>"{log}"\n' + ("exit 1\n" if fails else "exit 0\n")
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return env, log


def _run_firstboot(env: dict[str, str], key_file: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(FIRSTBOOT_SH)],
        env={**env, "THERMOCTL_EMERGENCY_KEY_FILE": str(key_file)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_firstboot_sets_the_hash_as_technician_password_and_erases_the_file(
    tmp_path: Path,
) -> None:
    env, log = _stub_usermod(tmp_path)
    key = core.generate_emergency_key()
    key_file = core.write_emergency_key(tmp_path / "boot", key)
    crypted = key_file.read_text(encoding="utf-8").strip()
    result = _run_firstboot(env, key_file)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["-p", crypted, "techniker"]
    assert not key_file.exists()
    assert crypted not in result.stdout + result.stderr


def test_firstboot_without_a_key_file_changes_nothing(tmp_path: Path) -> None:
    env, log = _stub_usermod(tmp_path)
    result = _run_firstboot(env, tmp_path / "missing.sha512")
    assert result.returncode == 0, result.stderr
    assert not log.exists()


@pytest.mark.parametrize(
    "content",
    [
        "klartext-statt-hash\n",
        "$1$saltsalt$abcdefghijklmnopqrstuv\n",
        "$6$rounds=100000$abcdefghijklmnop$" + "a" * 86 + "\n$6$second\n",
        "$6$rounds=100000$abcdefghijklmnop$" + "a" * 85 + ":\n",
        # Only the flash tool's own format: a huge round count would make
        # every console login hang (cross review PR #5).
        "$6$rounds=999999999$abcdefghijklmnop$" + "a" * 86 + "\n",
        "$6$abcdefghijklmnop$" + "a" * 86 + "\n",
    ],
)
def test_firstboot_rejects_anything_but_one_sha512_crypt_hash(tmp_path: Path, content: str) -> None:
    env, log = _stub_usermod(tmp_path)
    key_file = tmp_path / "emergency-key.sha512"
    key_file.write_text(content)
    result = _run_firstboot(env, key_file)
    assert result.returncode != 0
    assert not log.exists()
    assert not key_file.exists()


def test_firstboot_keeps_the_file_when_usermod_fails(tmp_path: Path) -> None:
    env, _ = _stub_usermod(tmp_path, fails=True)
    key_file = core.write_emergency_key(tmp_path / "boot", core.generate_emergency_key())
    result = _run_firstboot(env, key_file)
    assert result.returncode != 0
    assert key_file.exists()  # retried on the next boot


def test_firstboot_unit_runs_once_after_the_account_and_before_any_console() -> None:
    unit = FIRSTBOOT_UNIT.read_text(encoding="utf-8")
    lines = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    assert lines["ConditionPathExists"] == "/boot/firmware/thermoctl/emergency-key.sha512"
    assert lines["RequiresMountsFor"] == "/boot/firmware"
    assert "systemd-sysusers.service" in lines["After"].split()
    assert {"serial-getty@ttyGS0.service", "getty.target"} <= set(lines["Before"].split())
    assert lines["Type"] == "oneshot"
    assert lines["ExecStart"] == "/usr/local/bin/thermoctl-firstboot-emergency-key"


# ---------------------------------------------------------------------------
# Image: the key opens only the serial consoles
# ---------------------------------------------------------------------------

DEBIAN_LOGIN_PAM = """\
auth       optional   pam_faildelay.so  delay=3000000
# account  required   pam_access.so
@include common-auth
@include common-account
@include common-session
"""


def _install(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [
            BASH,
            str(INSTALL_SH),
            "--root",
            str(root),
            "--arch",
            "arm64",
            "--skip-apt",
            "--skip-watchdog-build",
            "--agent-digest",
            DIGEST,
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


DEBIAN_SU_PAM = """\
auth       sufficient pam_rootok.so
# account  required   pam_access.so
@include common-auth
@include common-account
@include common-session
"""


def _root_with_login_pam(tmp_path: Path) -> Path:
    pam = tmp_path / "etc" / "pam.d"
    pam.mkdir(parents=True)
    (pam / "login").write_text(DEBIAN_LOGIN_PAM)
    (pam / "su").write_text(DEBIAN_SU_PAM)
    return tmp_path


def test_image_installs_and_enables_the_firstboot_unit(tmp_path: Path) -> None:
    root = _root_with_login_pam(tmp_path)
    result = _install(root)
    assert result.returncode == 0, result.stderr
    script = root / "usr" / "local" / "bin" / "thermoctl-firstboot-emergency-key"
    assert script.read_bytes() == FIRSTBOOT_SH.read_bytes()
    assert script.stat().st_mode & stat.S_IXUSR
    unit = root / "etc" / "systemd" / "system" / "thermoctl-firstboot-emergency-key.service"
    assert unit.read_bytes() == FIRSTBOOT_UNIT.read_bytes()
    link = (
        root
        / "etc/systemd/system/multi-user.target.wants/thermoctl-firstboot-emergency-key.service"
    )
    assert link.is_symlink()
    assert os.readlink(link) == "/etc/systemd/system/thermoctl-firstboot-emergency-key.service"
    # No key and no hash is ever part of the image.
    assert not (root / "boot" / "firmware" / "thermoctl" / "emergency-key.sha512").exists()


def test_technician_password_login_is_limited_to_the_serial_consoles(tmp_path: Path) -> None:
    root = _root_with_login_pam(tmp_path)
    assert _install(root).returncode == 0
    assert _install(root).returncode == 0  # idempotent
    # login (the console prompt) and su (switching user from any session,
    # cross review PR #5) both check where the password is typed.
    for service in ("login", "su"):
        stack = (root / "etc" / "pam.d" / service).read_text().splitlines()
        assert stack.count(PAM_LINE) == 1, service
        assert stack.index(PAM_LINE) < stack.index("@include common-account"), service
    access = root / "etc" / "security" / "thermoctl-console-access.conf"
    rules = [
        line
        for line in access.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert rules == [
        "+:techniker:ttyGS0 ttyAMA0 ttyAMA10 ttyS0",
        "-:techniker:ALL",
    ]
    # SSH stays certificate-only: the sshd PAM stack is not touched.
    assert not (root / "etc" / "pam.d" / "sshd").exists()


def test_opt_out_installs_no_emergency_key_handling(tmp_path: Path) -> None:
    root = _root_with_login_pam(tmp_path)
    assert _install(root, "--no-access-lockdown").returncode == 0
    assert not (root / "usr/local/bin/thermoctl-firstboot-emergency-key").exists()
    assert not (root / "etc/security/thermoctl-console-access.conf").exists()
    assert (root / "etc" / "pam.d" / "login").read_text() == DEBIAN_LOGIN_PAM
    assert (root / "etc" / "pam.d" / "su").read_text() == DEBIAN_SU_PAM
