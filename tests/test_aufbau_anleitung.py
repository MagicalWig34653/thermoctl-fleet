"""The prototype build guide must stay in step with the code it tells the
reader to run: its commands are taken from the guide itself and executed."""

from __future__ import annotations

import lzma
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import flash_image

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
    monkeypatch.setattr(flash_image, "list_removable_disks", lambda: [disk])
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
    current = re.search(r'^ADDRESS="([\d.]+)/\d+"', gadget, re.MULTILINE)
    assert ca_path and current
    assert ca_path[1] in text
    # The guide flashes the image built from v0.3.0, which still has the old
    # address; newer images use the one in the repository, and the note says so.
    assert "gh run download 47882910985" in text
    assert "ping -c 3 192.168.7.1" in text
    assert "techniker@192.168.7.1" in text
    assert f"`{current[1]}`" in text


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
    (command,) = [c for c in _commands() if '-R "write ' in c]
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
