"""Guide steps 5 and 6a: the real flash tool writes a real (virtual) USB disk.

A Debian VM with the future eMMC attached as a removable USB stick stands in for the
Mac after `rpiboot`. That covers the tool's Linux backend, not `diskutil`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.cm5_e2e.fleet_check import Fleet

CLOUD_IMAGE = "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-arm64.qcow2"
UEFI = "/opt/homebrew/share/qemu/edk2-aarch64-code.fd"
PORT = "22622"


Ssh = Callable[..., bytes]


@dataclass
class Flashed:
    emergency_key: str
    registration: str
    rows: list[dict[str, Any]]


def run_bytes(*command: str, stdin: bytes | None = None) -> bytes:
    done = subprocess.run(command, input=stdin, capture_output=True, check=False)  # noqa: S603
    if done.returncode:
        raise RuntimeError(f"{command[0]} failed: {done.stderr[-1500:].decode(errors='replace')}")
    return done.stdout


def run(*command: str, stdin: bytes | None = None) -> str:
    return run_bytes(*command, stdin=stdin).decode(errors="replace")


def flash(  # noqa: PLR0913
    *,
    release: str,
    repo: Path,
    packed: Path,
    card: Path,
    work: Path,
    fleet: Fleet,
    backup_recipients: tuple[str, ...] = (),
    then: Callable[[Ssh, str], None] | None = None,
) -> Flashed:
    """`then` gets the VM and the disk's name once the tool is done, before power-off."""
    vm = work / "flash-vm"
    shutil.rmtree(vm, ignore_errors=True)
    (vm / "seed").mkdir(parents=True)
    base = work.parent / "debian.qcow2"
    if not base.exists():
        run("curl", "-fsSL", "-o", str(base), CLOUD_IMAGE)
    run("cp", "-c", str(base), str(vm / "disk.qcow2"))
    run("qemu-img", "resize", str(vm / "disk.qcow2"), "12G")
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(vm / "key"))
    public = (vm / "key.pub").read_text().strip()
    (vm / "seed" / "meta-data").write_text("instance-id: cm5-e2e\nlocal-hostname: flasher\n")
    (vm / "seed" / "user-data").write_text(
        f"#cloud-config\nusers:\n  - name: e2e\n    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        f"    shell: /bin/bash\n    ssh_authorized_keys: ['{public}']\n"
    )
    run("hdiutil", "makehybrid", "-quiet", "-iso", "-joliet", "-default-volume-name", "cidata",
        "-o", str(vm / "seed.iso"), str(vm / "seed"))  # fmt: skip
    ssh_options = ["-i", str(vm / "key"), "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR"]  # fmt: skip

    def ssh_bytes(command: str, stdin: bytes | None = None) -> bytes:
        return run_bytes("ssh", *ssh_options, "-p", PORT, "e2e@127.0.0.1", command, stdin=stdin)

    def ssh(command: str, stdin: bytes | None = None) -> str:
        return ssh_bytes(command, stdin).decode(errors="replace")

    process = subprocess.Popen(  # noqa: S603
        ["qemu-system-aarch64", "-M", "virt", "-accel", "hvf", "-cpu", "host", "-smp", "4",  # noqa: S607
         "-m", "4096", "-bios", UEFI, "-display", "none", "-serial", f"file:{vm / 'serial.log'}",
         "-drive", f"file={vm / 'disk.qcow2'},if=virtio",
         "-drive", f"file={vm / 'seed.iso'},if=virtio,format=raw",
         "-device", "qemu-xhci", "-drive", f"file={card},if=none,id=emmc,format=raw",
         "-device", "usb-storage,drive=emmc,removable=on",
         "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{PORT}-:22",
         "-device", "virtio-net-pci,netdev=net0"],
        stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        for attempt in range(60):
            try:
                ssh("true")
                break
            except RuntimeError:
                if attempt == 59:
                    raise
                time.sleep(5)
        ssh("cloud-init status --wait >/dev/null; sudo apt-get update -qq && sudo apt-get install "
            "-y -qq python3-pydantic udisks2 >/dev/null")  # fmt: skip
        # The guide checks the flash tool out at the release tag.
        ssh("mkdir -p tool abbild && tar x -C tool",
            stdin=subprocess.run(  # noqa: S603
                ["git", "-C", str(repo), "archive", release, "tools", "protocol"],  # noqa: S607
                capture_output=True, check=True).stdout)  # fmt: skip
        run("scp", *ssh_options, "-P", PORT, str(packed), str(packed.parent / "SHA256SUMS"),
            "e2e@127.0.0.1:abbild/")  # fmt: skip
        listed = ssh("cd tool && sudo python3 -m tools.flash_image list-disks")
        disk = next(word for word in listed.split() if word.startswith("/dev/sd"))
        output = ssh(
            f"cd tool && sudo python3 -m tools.flash_image flash --image ~/abbild/{packed.name} "
            f"--disk {disk} --fleet-address {fleet.address} "
            f"--registration-code {fleet.code} "
            + "".join(f"--backup-recipient {key} " for key in backup_recipients)
            + "2>&1",
            stdin=f"{disk}\n".encode(),
        )
        key = re.search(r"\b(?:[A-Z0-9]{4}-){5}[A-Z0-9]{4}\b", output, re.IGNORECASE)
        if key is None or "verification OK" not in output:
            raise RuntimeError("flash tool did not finish: " + output[-800:])
        # Guide step 6a, then read back what the tool put on the boot partition.
        mounted = ssh(
            f"sudo mkdir -p /mnt/boot; sudo umount {disk}1 2>/dev/null; "
            f"sudo mount {disk}1 /mnt/boot && printf 'dtparam=ant2\\n' | "
            "sudo tee -a /mnt/boot/config.txt >/dev/null && tail -n 4 /mnt/boot/config.txt"
        )
        registration = ssh("sudo cat /mnt/boot/agent-registration.json")
        ssh("sudo umount /mnt/boot")
        if then is not None:
            then(ssh_bytes, disk)
        ssh("sync; sudo poweroff || true")
    finally:
        try:
            process.wait(timeout=90)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=30)
    section = mounted.strip().splitlines()
    rows = [
        {"check": "flash", "ok": True, "detail": f"flash tool of {release} wrote {disk}, verified"},
        {
            "check": "antenna_line",
            "ok": section[-1] == "dtparam=ant2",
            "detail": "last lines of config.txt: " + " | ".join(section),
        },
    ]
    return Flashed(key.group(0), registration, rows)
