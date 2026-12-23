"""Emulated first setup of the CM5 gateway: `python -m tools.cm5_e2e.run`, see README.md.

macOS on Apple silicon with qemu, docker, gh and Homebrew e2fsprogs. Everything is
written below --work; nothing on the Mac outside it, no real disk, no live system.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from tools.cm5_e2e import firmware, flash_vm, fleet_check

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
# Homebrew keeps e2fsprogs off the PATH; Linux has it on it.
DEBUGFS = shutil.which("debugfs") or "/opt/homebrew/opt/e2fsprogs/sbin/debugfs"
HELPER_IMAGE = "cm5-e2e-helper"
CARD_BYTES = 8 * 1024**3  # QEMU's SD card must be a power of two
REQUIRED = (
    "boot_completes",
    "units", "clock", "root_grown", "wifi_off", "gadget", "gadget_units", "sshd_listens",
    "emergency_key_set", "laptop_dhcp", "ping", "ssh_menu", "status_usb_access",
    "ssh_no_first_user_banner", "status_agent_digest", "status_addresses", "status_time_sync",
    "console_menu",
    "containers_preloaded", "thermoctl_service", "menu_power_off",
)  # fmt: skip
# Open findings the guide already announces: they stay visible as GAP.
KNOWN_GAPS = ("containers_preloaded", "thermoctl_service")


def sh(*command: str | Path, input: bytes | None = None, cwd: Path | None = None) -> str:
    done = subprocess.run(  # noqa: S603 -- commands built here
        [str(part) for part in command], input=input, cwd=cwd, capture_output=True, check=False
    )
    if done.returncode:
        sys.stderr.write((done.stderr or b"")[-3000:].decode(errors="replace"))
        raise RuntimeError(f"{command[0]} failed with {done.returncode}")
    return done.stdout.decode(errors="replace")


def fetch(release: str, work: Path) -> Path:
    directory = work / "image"
    directory.mkdir(parents=True, exist_ok=True)
    if not list(directory.glob("*lite.img.xz")):
        sh("gh", "release", "download", release, "--repo", "MagicalWig34653/thermoctl-fleet",
           "--pattern", "*lite.img.xz", "--pattern", "SHA256SUMS", "--dir", directory)  # fmt: skip
    packed = next(directory.glob("*lite.img.xz"))
    sh("shasum", "-a", "256", "-c", "SHA256SUMS", "--ignore-missing", cwd=directory)
    if not packed.with_suffix("").exists():
        sh("xz", "-dk", packed)
    return packed


def debugfs(image: Path, request: str, *, write: bool = False) -> str:
    offset = firmware.partition_offsets(image.open("rb").read(512))[1]
    flags = ["-w"] if write else []
    return sh(DEBUGFS, *flags, "-R", request, f"{image}?offset={offset}")


def helper_image() -> None:
    dockerfile = (
        "FROM debian:trixie-slim\n"
        "RUN apt-get update && apt-get install -y ca-certificates\n"
        'RUN echo "deb [trusted=yes] https://archive.raspberrypi.com/debian trixie main"'
        " > /etc/apt/sources.list.d/rpi.list\n"
        "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y"
        " mtools raspi-utils-dt device-tree-compiler make gcc busybox-static\n"
    )
    sh("docker", "build", "--platform", "linux/arm64", "-t", HELPER_IMAGE, "-",
       input=dockerfile.encode())  # fmt: skip


def in_helper(script: str, stdin: bytes) -> bytes:
    done = subprocess.run(  # noqa: S603 -- fixed image and script
        ["docker", "run", "-i", "--rm", "--platform", "linux/arm64", HELPER_IMAGE,  # noqa: S607
         "sh", "-ec", script],
        input=stdin, capture_output=True, check=False,
    )  # fmt: skip
    if done.returncode:
        sys.stderr.write(done.stderr[-3000:].decode(errors="replace"))
        raise RuntimeError("helper container failed")
    return done.stdout


def tar_of(directory: Path, *names: str) -> bytes:
    return subprocess.run(  # noqa: S603
        ["tar", "c", "-C", str(directory), *names],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout


def boot_files(card: Path, out: Path, names: tuple[str, ...]) -> None:
    """Copy files from the FAT boot partition, as the firmware would read them."""
    out.mkdir(parents=True, exist_ok=True)
    offsets = firmware.partition_offsets(card.open("rb").read(512))
    with card.open("rb") as source:
        source.seek(offsets[0])
        partition = source.read(offsets[1] - offsets[0])
    wanted = " ".join(f"::/{name}" for name in names)
    archive = in_helper(
        f"cat >/b.img; mkdir /o; MTOOLS_SKIP_CHECK=1 mcopy -i /b.img {wanted} /o/; tar c -C /o .",
        partition,
    )
    sh("tar", "x", "-C", out, input=archive)


def usb_emulation_module(packed_image: Path, work: Path) -> None:
    """dummy_hcd (a software USB cable) is not in the Pi kernel; build it for this kernel."""
    listing = debugfs(packed_image.with_suffix(""), "ls /usr/lib/modules")
    version = next(word for word in listing.split() if word.endswith("-rpi-v8"))
    out = work / "module"
    if (out / "dummy_hcd.ko").exists():
        return
    out.mkdir(parents=True, exist_ok=True)
    series = ".".join(version.split(".")[:2])
    source = out / "dummy_hcd.c"
    sh("curl", "-fsS", "-o", source,
       f"https://raw.githubusercontent.com/raspberrypi/linux/rpi-{series}.y/"
       "drivers/usb/gadget/udc/dummy_hcd.c")  # fmt: skip
    (out / "Makefile").write_text("obj-m += dummy_hcd.o\n")
    archive = in_helper(
        f"apt-get update -qq >&2; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        f"linux-headers-{version} >&2; mkdir /b; cd /b; tar x; "
        f"make -C /lib/modules/{version}/build M=/b modules >&2; cp /usr/bin/busybox .; "
        "tar c dummy_hcd.ko busybox",
        tar_of(out, "dummy_hcd.c", "Makefile"),
    )
    sh("tar", "x", "-C", out, input=archive)


def dr_mode_check(card: Path, work: Path) -> dict[str, object]:
    """Merge the dwc2 overlays of config.txt for a CM5 with the firmware's own dtmerge."""
    out = work / "cm5-dt"
    boot_files(card, out, ("config.txt", "overlays/dwc2.dtbo", "bcm2712-rpi-cm5-cm5io.dtb"))
    modes = []
    section = "all"
    for line in (out / "config.txt").read_text().splitlines():
        if line.startswith("["):
            section = line.strip("[]")
        elif section in ("all", "cm5") and line.startswith("dtoverlay=dwc2,dr_mode="):
            modes.append(line.rsplit("=", 1)[1])
    merges = "".join(
        f"dtmerge cur.dtb next.dtb dwc2.dtbo dr_mode={mode} >&2; mv next.dtb cur.dtb; "
        for mode in modes
    )
    archive = tar_of(out, "dwc2.dtbo", "bcm2712-rpi-cm5-cm5io.dtb")
    final = in_helper(
        "mkdir /o; cd /o; tar x; cp bcm2712-rpi-cm5-cm5io.dtb cur.dtb; "
        + merges
        + "node=$(fdtget cur.dtb /__symbols__ usb); echo $node; "
        "fdtget cur.dtb $node dr_mode; fdtget cur.dtb $node status",
        archive,
    ).decode()
    words = final.split()
    return {
        "check": "cm5_usb_peripheral",
        "ok": words[1:3] == ["peripheral", "okay"],
        "detail": f"config.txt dr_mode {' then '.join(modes)}; merged CM5 tree: {words}",
    }


def technician_keys(work: Path) -> Path:
    """Guide step 3c, without passphrases."""
    keys = work / "keys"
    shutil.rmtree(keys, ignore_errors=True)
    keys.mkdir(parents=True)
    for name in ("thermoctl-technician-ca", "thermoctl-techniker"):
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", keys / name, "-C", name)
    sh("ssh-keygen", "-q", "-s", keys / "thermoctl-technician-ca", "-I", "lino", "-n", "techniker",
       "-V", "+8h", keys / "thermoctl-techniker.pub")  # fmt: skip
    return keys


def inject(card: Path, work: Path, keys: Path, emergency_key: str, digest: str) -> None:
    """Guide step 6b, then the test harness (not part of the product)."""
    ca = keys / "thermoctl-technician-ca.pub"
    debugfs(card, f"write {ca} /etc/ssh/thermoctl-technician-ca.pub", write=True)
    now = datetime.now(UTC)
    config = work / "config.json"
    config.write_text(
        json.dumps(
            {
                "emergency_key": emergency_key,
                "agent_digest_prefix": digest,
                "host_date": now.strftime("%Y-%m-%d"),
                "host_time": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            }
        )
    )
    base = "/usr/local/lib/cm5-e2e"
    debugfs(card, f"mkdir {base}", write=True)
    for source, name, mode in (
        (HERE / "guest.py", "guest.py", "0100755"),
        (config, "config.json", "0100600"),
        (work / "module" / "dummy_hcd.ko", "dummy_hcd.ko", "0100644"),
        (work / "module" / "busybox", "busybox", "0100755"),
        (keys / "thermoctl-techniker", "id", "0100600"),
        (keys / "thermoctl-techniker-cert.pub", "id-cert.pub", "0100644"),
    ):
        debugfs(card, f"write {source} {base}/{name}", write=True)
        debugfs(card, f"sif {base}/{name} mode {mode}", write=True)
    # systemd looks units up by name, so they have to sit in its own directory.
    for unit in ("cm5-e2e-udc.service", "cm5-e2e.service"):
        target = f"/etc/systemd/system/{unit}"
        debugfs(card, f"write {HERE / 'units' / unit} {target}", write=True)
        debugfs(card, f"sif {target} mode 0100644", write=True)
        debugfs(
            card,
            f"symlink /etc/systemd/system/multi-user.target.wants/{unit} ../{unit}",
            write=True,
        )


def boot(card: Path, work: Path, *, minutes: int) -> str:
    """Boot until the guest powers off; a reboot reads cmdline.txt again, like the firmware."""
    serial = work / "serial.log"
    log = ""
    deadline = time.monotonic() + minutes * 60
    for number in range(1, 5):
        files = work / f"boot{number}"
        boot_files(card, files, ("cmdline.txt", "kernel8.img", "initramfs8", "bcm2711-rpi-4-b.dtb"))
        serial.unlink(missing_ok=True)
        process = subprocess.Popen(  # noqa: S603
            ["qemu-system-aarch64", "-M", "raspi4b", "-kernel", str(files / "kernel8.img"),  # noqa: S607
             "-initrd", str(files / "initramfs8"), "-dtb", str(files / "bcm2711-rpi-4-b.dtb"),
             "-drive", f"file={card},format=raw,if=sd",
             "-append", firmware.kernel_cmdline((files / "cmdline.txt").read_text()),
             "-display", "none", "-serial", f"file:{serial}", "-no-reboot"],
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        finished = False
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(10)
            text = serial.read_text(errors="replace") if serial.exists() else ""
            if "Kernel panic" in text:
                break
            done = [row for row in firmware.results(text) if row["check"] == "guest_done"]
            if done and "reboot: Power down" in text:
                finished = True
                break
            if done and not finished:
                # raspi4b does not power QEMU off; give the guest time to flush, then stop it.
                time.sleep(150)
                finished = True
                text = serial.read_text(errors="replace")
                break
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=30)
        text = serial.read_text(errors="replace")
        (work / f"serial-boot{number}.log").write_text(text)
        log += text
        print(f"boot {number} ended, {len(text.splitlines())} console lines", flush=True)  # noqa: T201
        if finished or "Kernel panic" in text or time.monotonic() >= deadline:
            break
    return log


STAGES = ("prepare", "flash", "boot", "fleet")


def agent_digest(packed: Path) -> str:
    state = debugfs(packed.with_suffix(""), "cat /var/lib/thermoctl-watchdog/state.env")
    return next(
        line.split("=", 1)[1].strip()
        for line in state.splitlines()
        if line.startswith("desired=sha256:")
    )


def stage(name: str, release: str, work: Path, minutes: int) -> list[dict[str, object]]:
    """One resumable step; what the next one needs stays in --work."""
    packed = fetch(release, work)
    card = work / "card.img"
    state = work / "state.json"
    if name == "prepare":
        helper_image()
        usb_emulation_module(packed, work)
        return []
    if name == "flash":
        fleet = fleet_check.start(work)
        card.unlink(missing_ok=True)
        with card.open("wb") as handle:
            handle.truncate(CARD_BYTES)
        flashed = flash_vm.flash(
            release=release, repo=REPO, packed=packed, card=card, work=work, fleet=fleet
        )
        state.write_text(json.dumps({**vars(flashed), "fleet": vars(fleet)}))
        return [*flashed.rows, dr_mode_check(card, work)]
    saved = json.loads(state.read_text())
    digest = agent_digest(packed)
    if name == "boot":
        keys = technician_keys(work)
        inject(card, work, keys, saved["emergency_key"], digest[: len("sha256:") + 8])
        return firmware.results(boot(card, work, minutes=minutes))
    fleet = fleet_check.Fleet(**saved["fleet"])
    try:
        return fleet_check.register_and_report(fleet, work, saved["registration"], digest)
    finally:
        fleet_check.stop(fleet)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", default="v0.5.0", help="release the guide downloads")
    parser.add_argument("--work", required=True, help="scratch directory, about 20 GB")
    parser.add_argument("--minutes", type=int, default=40, help="limit for the gateway boots")
    parser.add_argument("--stage", choices=STAGES, help="run one step only (default: all)")
    args = parser.parse_args(argv)
    work = Path(args.work).resolve() / args.release
    work.mkdir(parents=True, exist_ok=True)

    for name in (args.stage,) if args.stage else STAGES:
        rows = stage(name, args.release, work, args.minutes)
        (work / f"rows-{name}.json").write_text(json.dumps(rows))
        print(f"stage {name}: {len(rows)} results", flush=True)  # noqa: T201

    rows = []
    for name in STAGES:
        path = work / f"rows-{name}.json"
        rows += json.loads(path.read_text()) if path.exists() else []
    lines, ok = firmware.report(
        [row for row in rows if row["check"] != "guest_done"],
        required=("flash", "cm5_usb_peripheral", *REQUIRED, "fleet_device_online"),
        known_gaps=KNOWN_GAPS,
    )
    (work / "report.txt").write_text(f"release {args.release}\n" + "\n".join(lines) + "\n")
    print((work / "report.txt").read_text())  # noqa: T201
    return 0 if ok else 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
