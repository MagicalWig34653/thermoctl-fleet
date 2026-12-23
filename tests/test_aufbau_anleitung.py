"""The prototype build guide must stay in step with the code it tells the
reader to run: its commands are taken from the guide itself and executed."""

from __future__ import annotations

import ipaddress
import lzma
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tools import flash_image
from tools.flash import macos

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "konzepte" / "aufbau-prototyp" / "anleitung.typ"
TECH = ROOT / "image" / "common" / "technician"


def _commands() -> list[str]:
    """Every command line of every ```sh block, continuations joined."""
    blocks = re.findall(r"```sh\n(.*?)```", GUIDE.read_text("utf-8"), re.DOTALL)
    return [
        line.strip()
        for block in blocks
        for line in re.sub(r"\\\n\s*", "", block).splitlines()
        if line.strip()
    ]


def test_no_command_line_wraps_in_the_pdf() -> None:
    """A wrapped line has no continuation mark and reads as two commands. The
    code block holds about 95 Menlo characters; 80 leaves a safe margin."""
    blocks = re.findall(r"```sh\n(.*?)```", GUIDE.read_text("utf-8"), re.DOTALL)
    assert [line for block in blocks for line in block.splitlines() if len(line) > 80] == []


def _variables() -> dict[str, str]:
    pairs = (re.fullmatch(r"([A-Z]+)=(\S+)(?:\s+#.*)?", line) for line in _commands())
    return {m[1]: m[2] for m in pairs if m}


def _expand(line: str, values: dict[str, str]) -> list[str]:
    return [re.sub(r"\$([A-Z]+)", lambda m: values[m[1]], word) for word in shlex.split(line)]


def test_documented_flash_command_runs_against_the_real_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    image = tmp_path / "image.img.xz"
    image.write_bytes(lzma.compress(b"\0" * 4096))
    values = _variables() | {"IMG": str(image), "DISK": "/dev/disk4"}
    disk = flash_image.RemovableDisk(
        device="/dev/disk4", raw_device="/dev/rdisk4", name="eMMC", size_bytes=64_000_000_000
    )
    monkeypatch.setattr(flash_image, "_backend", lambda: macos)
    monkeypatch.setattr(macos, "list_removable_disks", lambda: [disk])
    blocked = MagicMock(side_effect=AssertionError("dry run reached a disk"))
    monkeypatch.setattr("subprocess.run", blocked)
    monkeypatch.setattr("subprocess.Popen", blocked)
    (command,) = [c for c in _commands() if "tools.flash_image flash" in c]
    argv = _expand(command, values)
    argv = argv[argv.index("flash") :]

    assert flash_image.main([*argv, "--dry-run"]) == 0
    assert "[dry-run]" in capsys.readouterr().out


def test_guide_names_the_paths_and_address_the_image_really_uses() -> None:
    text = GUIDE.read_text("utf-8")
    sshd = (TECH / "sshd-technician.conf").read_text("utf-8")
    ca_path = re.search(r"^TrustedUserCAKeys (\S+)", sshd, re.MULTILINE)
    gadget = (TECH / "thermoctl-usb-gadget.sh").read_text("utf-8")
    configured = re.search(r'^ADDRESS="([\d./]+)"', gadget, re.MULTILINE)
    assert ca_path and configured
    assert ca_path[1] in text
    gateway = ipaddress.ip_interface(configured[1])
    address = str(gateway.ip)
    assert f"`{gateway.network}`" in text
    assert f"ping -c 3 {address}" in text
    assert f"techniker@{address}" in text
    assert f"ssh-keygen -R {address}" in text
    # No address outside the technician net: nothing left of the old 192.168 one.
    found = re.findall(r"\b(?:\d{1,3}\.){3}(?:\d{1,3}\b|x\b)", text)
    inside = [a for a in found if a != "255.255.255.240"]
    assert [a for a in inside if not a.startswith("172.30.7.")] == []


def test_guide_downloads_and_verifies_the_current_image() -> None:
    """The image of release v0.5.0, not a run artifact: those are kept three days (card 33FBA42E).

    A new image means a new tag; guide, tag, checksum and agent digest change together here."""
    text = GUIDE.read_text("utf-8")
    commands = _commands()
    assert [c for c in commands if c.startswith("gh run download")] == []
    (download,) = [c for c in commands if c.startswith("gh release download")]
    assert download.split()[3] == "v0.5.0"
    assert "--pattern '*lite.img.xz'" in download
    assert "--pattern SHA256SUMS" in download
    assert "git -C thermoctl-fleet checkout v0.5.0" in commands
    # The release's SHA256SUMS lists both images; only the Pi image is downloaded.
    assert "grep lite SHA256SUMS | shasum -a 256 -c" in " ".join(commands)
    assert "40c358db4d600abb235fe2faf0883602f76ba76cf84dee05414da63b912084e8" in text
    assert "`sha256:3d24d907`" in text  # agent digest preset in that image
    for outdated in (
        "47948935590",
        "47882910985",
        "54f4292",
        "56fb81242fcfb7df981382609ff09a420ee8cd9c537ed50096ff34fa5178e676",
        "105b1587",
        "09b9c0b0",
        "a590f1f",
        "--branch v0.3.0",
        "90 Tage",
    ):
        assert outdated not in text


def _e2fs(name: str) -> str | None:
    search = "/opt/homebrew/opt/e2fsprogs/sbin:/usr/sbin:/sbin:/usr/bin"
    return shutil.which(name, path=search)


@pytest.mark.skipif(not (_e2fs("debugfs") and _e2fs("mke2fs")), reason="e2fsprogs missing")
def test_documented_debugfs_command_deposits_the_ca_key(tmp_path: Path) -> None:
    debugfs, mke2fs = _e2fs("debugfs"), _e2fs("mke2fs")
    assert debugfs and mke2fs
    (tmp_path / "root" / "etc" / "ssh").mkdir(parents=True)
    filesystem = tmp_path / "rootfs.img"
    subprocess.run(  # noqa: S603
        [mke2fs, "-q", "-t", "ext4", "-d", str(tmp_path / "root"), str(filesystem), "8M"],
        check=True,
    )
    key = tmp_path / "ca.pub"
    key.write_text("ssh-ed25519 AAAAexample thermoctl-technician-ca\n")
    key.chmod(0o644)
    assert _variables()["CA"] == "$HOME/.ssh/thermoctl-technician-ca.pub"
    (command,) = [c for c in _commands() if '-R "write $CA' in c]
    request = command.split('-R "', 1)[1].split('"', 1)[0]
    request = request.replace("$CA", str(key))
    subprocess.run([debugfs, "-w", "-R", request, str(filesystem)], check=True)  # noqa: S603

    target = request.split()[-1]

    def query(what: str) -> str:
        return subprocess.run(  # noqa: S603
            [debugfs, "-R", f"{what} {target}", str(filesystem)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    assert query("cat") == key.read_text()
    stat = query("stat")
    # sshd ignores a CA file that is not root's or that others may write.
    assert re.search(r"Mode:\s+0644", stat)
    assert re.search(r"User:\s+0\s+Group:\s+0", stat)


@pytest.mark.skipif(not (_e2fs("debugfs") and _e2fs("mke2fs")), reason="e2fsprogs missing")
def test_documented_repair_makes_the_released_image_usable(tmp_path: Path) -> None:
    """Step 6c: the v0.5.0 image neither brings up the USB gadget nor finishes its first boot."""
    debugfs, mke2fs = _e2fs("debugfs"), _e2fs("mke2fs")
    assert debugfs and mke2fs
    root = tmp_path / "root"
    script = root / "usr" / "local" / "bin" / "thermoctl-usb-gadget"
    wants = root / "etc" / "systemd" / "system" / "multi-user.target.wants"
    script.parent.mkdir(parents=True)
    wants.mkdir(parents=True)
    fixed = (TECH / "thermoctl-usb-gadget.sh").read_text("utf-8")
    released = fixed.replace('echo "${IFACE%0}%d" >', 'echo "$IFACE" >')
    assert released != fixed
    script.write_text(released)
    (wants / "userconfig.service").symlink_to("/usr/lib/systemd/system/userconfig.service")
    filesystem = tmp_path / "rootfs.img"
    subprocess.run(  # noqa: S603
        [mke2fs, "-q", "-t", "ext4", "-d", str(root), str(filesystem), "8M"], check=True
    )
    values = {
        "DEBUGFS": debugfs,
        "DISK": "unused",
        "GADGET": str(tmp_path / "gadget.sh"),
    }
    repair = [
        c
        for c in _commands()
        if "$GADGET" in c or "userconfig.service" in c or "thermoctl-usb-gadget" in c
    ]
    assert repair, "step 6c is missing"
    for line in repair:
        argv = [word for word in _expand(line.split(" | ")[0], values) if word != "sudo"]
        argv = [str(filesystem) if word == "unuseds2" else word for word in argv]
        subprocess.run(argv, check=True)  # noqa: S603

    def query(request: str) -> str:
        return subprocess.run(  # noqa: S603
            [debugfs, "-R", request, str(filesystem)], check=True, capture_output=True, text=True
        ).stdout

    repaired = query("cat /usr/local/bin/thermoctl-usb-gadget")
    assert 'echo "tcgadget%d" >"$GADGET/functions/ncm.$IFACE/ifname"' in repaired
    assert re.search(r"Mode:\s+0755", query("stat /usr/local/bin/thermoctl-usb-gadget"))
    mask = query("stat /etc/systemd/system/userconfig.service")
    assert 'Fast link dest: "/dev/null"' in mask
    listing = query("ls /etc/systemd/system/multi-user.target.wants")
    assert "userconfig.service" not in listing
