"""First boot with network: `python -m tools.cm5_e2e.online --image X.img.xz --work DIR`.

The real flash tool writes the image and the registration file; then the image
boots once on QEMU's raspi4b with the Pi's own kernel. Network is a USB
Ethernet adapter on the SoC's USB port (the CM5's port is wired). A throwaway
Fleet runs in docker on the Mac. Nothing is typed on the gateway: the only
action is the landlord's confirmation in Fleet, with the code the device shows.

Changes to the card for the harness only, stated in the report: the throwaway
CA is added to the agent's trust store (compose.yml), a software USB device
controller (dummy_hcd) stands in for the board's, and an observer unit prints
the state to the serial port.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

from tools.cm5_e2e import firmware, flash_vm, fleet_check, run
from tools.test_tls import generate_ca_and_leaf

HOST_PORT = 18443
# The Mac as seen from QEMU's user network.
ADDRESS = f"https://10.0.2.2:{HOST_PORT}"



def start_fleet(work: Path, *, totp_key: str) -> tuple[fleet_check.Fleet, bytes]:
    fleet_check.stop(None)
    tls = work / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    bundle = generate_ca_and_leaf(["10.0.2.2", "127.0.0.1", "localhost"])
    docker = fleet_check.docker
    docker("network", "create", fleet_check.NETWORK)
    docker("create", "--name", fleet_check.FLEET, "--network", fleet_check.NETWORK,
           "-p", f"127.0.0.1:{HOST_PORT}:8443", "--tmpfs", "/data:uid=10001",
           "-e", "FLEET_DATABASE_URL=sqlite:////data/fleet.db",
           "-e", f"FLEET_PUBLIC_URL={ADDRESS}", "-e", f"FLEET_TOTP_KEY={totp_key}",
           "-e", f"FLEET_CERT_FINGERPRINT={bundle.fingerprint}", fleet_check.FLEET_IMAGE,
           "uvicorn", "fleet.app:app", "--host", "0.0.0.0", "--port", "8443",  # noqa: S104
           "--ssl-certfile", "/tmp/leaf-cert.pem",  # noqa: S108 -- inside the container
           "--ssl-keyfile", "/tmp/leaf-key.pem")  # noqa: S108  # fmt: skip
    for name, content in (
        ("ca.pem", bundle.ca_pem),
        ("leaf-cert.pem", bundle.cert_pem),
        ("leaf-key.pem", bundle.key_pem),
    ):
        (tls / name).write_bytes(content)
        (tls / name).chmod(0o644)  # throwaway key, read by the container's own user
        docker("cp", str(tls / name), f"{fleet_check.FLEET}:/tmp/{name}")
    docker("start", fleet_check.FLEET)
    code = docker("exec", "-i", fleet_check.FLEET, "python", "-", stdin=fleet_check.SEED)
    fleet = fleet_check.Fleet(ADDRESS, bundle.fingerprint, code.strip().splitlines()[-1])
    return fleet, bundle.ca_pem


def fleet_python(script: str) -> str:
    return fleet_check.docker("exec", "-i", fleet_check.FLEET, "python", "-", stdin=script)


def trust_test_ca(compose: str) -> str:
    """The product's compose file plus the throwaway CA for the agent, nothing else."""
    env = "      THERMOCTL_URL: http://thermoctl:8000\n"
    mount = "      - /var/lib/thermoctl-agent:/var/lib/thermoctl-agent\n"
    if env not in compose or mount not in compose:
        raise ValueError("agent-compose.yml changed: the test CA has no place to go")
    compose = compose.replace(env, env + "      SSL_CERT_FILE: /etc/e2e-ca.pem\n", 1)
    return compose.replace(mount, mount + "      - /etc/e2e-ca.pem:/etc/e2e-ca.pem:ro\n", 1)


def flash_linux(*, packed: Path, card: Path, fleet: fleet_check.Fleet) -> list[dict[str, object]]:
    """On a Linux host (CI): the real flash tool writes a removable disk that the
    kernel's scsi_debug module provides, then the disk is copied into the card file."""
    run.sh("sudo", "modprobe", "scsi_debug", "dev_size_mb=7168", "removable=1")
    tool = ("sudo", sys.executable, "-m", "tools.flash_image")
    disk = ""
    for _ in range(30):
        listed = run.sh(*tool, "list-disks", cwd=run.REPO)
        disk = next((word for word in listed.split() if word.startswith("/dev/sd")), "")
        if disk:
            break
        time.sleep(2)
    output = run.sh(
        *tool, "flash", "--image", packed, "--disk", disk, "--fleet-address", fleet.address,
        "--certificate-fingerprint", fleet.fingerprint, "--registration-code", fleet.code,
        input=f"{disk}\n".encode(), cwd=run.REPO,
    )  # fmt: skip
    if "verification OK" not in output:
        raise RuntimeError("flash tool did not finish: " + output[-800:])
    run.sh("sudo", "sync")
    run.sh("sudo", "dd", f"if={disk}", f"of={card}", "bs=4M", "conv=notrunc,sparse")
    run.sh("sudo", "chown", f"{os.getuid()}:{os.getgid()}", card)
    os.truncate(card, run.CARD_BYTES)
    run.sh("sudo", "modprobe", "-r", "scsi_debug")
    return [{"check": "flash", "ok": True, "detail": f"flash tool wrote {disk}, verified"}]


def screenshot(target: Path) -> None:
    """The landlord's view of the gateway that has just come online."""
    import pyotp
    from playwright.sync_api import sync_playwright

    from tools.docs_screenshots import _parse_totp_secret

    password = secrets.token_urlsafe(24)
    created = fleet_check.docker(
        "exec", "-i", fleet_check.FLEET, "python", "-m", "fleet.admin", "create-user", "e2e",
        stdin=f"{password}\n{password}\n",
    )  # fmt: skip
    totp = pyotp.TOTP(_parse_totp_secret(created))
    base = f"https://127.0.0.1:{HOST_PORT}"
    with sync_playwright() as play:
        browser = play.chromium.launch()
        page = browser.new_page(ignore_https_errors=True, viewport={"width": 1280, "height": 900})
        page.goto(f"{base}/ui/login", wait_until="networkidle")
        page.fill("#username", "e2e")
        page.press("#username", "Enter")
        page.fill("#password", password)
        page.press("#password", "Enter")
        page.fill("#totp_code", "")
        page.keyboard.type(totp.now())
        page.wait_for_load_state("networkidle")
        time.sleep(3)
        for name, path in (("apartment", "/ui/apartments/cm5-e2e-apartment"), ("home", "/ui/")):
            page.goto(f"{base}{path}", wait_until="networkidle")
            page.screenshot(path=str(target.with_name(f"{target.stem}-{name}.png")))
        browser.close()


def inject(card: Path, work: Path, ca_pem: bytes, code: str) -> None:
    out = work / "harness"
    out.mkdir(exist_ok=True)
    (out / "ca.pem").write_bytes(ca_pem)
    (out / "config.json").write_text(json.dumps({"code": code}))
    compose = run.debugfs(card, "cat /etc/thermoctl-agent/compose.yml")
    (out / "compose.yml").write_text(trust_test_ca(compose))
    base = "/usr/local/lib/cm5-e2e"
    run.debugfs(card, f"mkdir {base}", write=True)
    run.debugfs(card, "rm /etc/thermoctl-agent/compose.yml", write=True)
    for source, target, mode in (
        (out / "compose.yml", "/etc/thermoctl-agent/compose.yml", "0100644"),
        (out / "ca.pem", "/etc/e2e-ca.pem", "0100644"),
        (out / "config.json", f"{base}/config.json", "0100600"),
        (run.HERE / "online_guest.py", f"{base}/online_guest.py", "0100755"),
        (work / "module" / "dummy_hcd.ko", f"{base}/dummy_hcd.ko", "0100644"),
    ):
        run.debugfs(card, f"write {source} {target}", write=True)
        run.debugfs(card, f"sif {target} mode {mode}", write=True)
    for unit in ("cm5-e2e-udc.service", "cm5-e2e-online.service"):
        target = f"/etc/systemd/system/{unit}"
        run.debugfs(card, f"write {run.HERE / 'units' / unit} {target}", write=True)
        run.debugfs(card, f"sif {target} mode 0100644", write=True)
        run.debugfs(
            card, f"symlink /etc/systemd/system/multi-user.target.wants/{unit} ../{unit}",
            write=True,
        )  # fmt: skip


def host_mode(dtb: Path) -> Path:
    """The SoC's USB controller as a host, so that the network adapter works."""
    changed = dtb.with_name("e2e.dtb")
    final = run.in_helper(
        "cat >a.dtb; node=$(fdtget a.dtb /__symbols__ usb); "
        "fdtput -t s a.dtb $node dr_mode host; cat a.dtb",
        dtb.read_bytes(),
    )
    changed.write_bytes(final)
    return changed


def confirm(verification_code: str) -> None:
    fleet_python(
        fleet_check.CONFIRM.replace(
            "verification_code_for(registration.public_key)", repr(verification_code)
        )
    )


def boot(card: Path, work: Path, *, minutes: int) -> list[dict[str, object]]:
    serial = work / "serial.log"
    deadline = time.monotonic() + minutes * 60
    started = time.monotonic()
    milestones: dict[str, float] = {}
    log = ""
    confirmed = False
    online = ""
    for number in range(1, 5):
        files = work / f"boot{number}"
        run.boot_files(
            card, files, ("cmdline.txt", "kernel8.img", "initramfs8", "bcm2711-rpi-4-b.dtb")
        )
        dtb = host_mode(files / "bcm2711-rpi-4-b.dtb")
        serial.unlink(missing_ok=True)
        process = subprocess.Popen(  # noqa: S603
            ["qemu-system-aarch64", "-M", "raspi4b", "-kernel", str(files / "kernel8.img"),  # noqa: S607
             "-initrd", str(files / "initramfs8"), "-dtb", str(dtb),
             "-drive", f"file={card},format=raw,if=sd",
             "-append", firmware.kernel_cmdline((files / "cmdline.txt").read_text()),
             "-netdev", "user,id=net0", "-device", "usb-net,netdev=net0",
             "-display", "none", "-serial", f"file:{serial}", "-no-reboot"],
            stderr=(work / "qemu.err").open("ab"),
        )  # fmt: skip
        print(f"qemu pid {process.pid}", flush=True)  # noqa: T201
        try:
            while process.poll() is None and time.monotonic() < deadline and not online:
                time.sleep(15)
                text = serial.read_text(errors="replace") if serial.exists() else ""
                if "Kernel panic" in text:
                    break
                rows = {row["check"]: row for row in firmware.results(text)}
                for name, row in rows.items():
                    if row["ok"] and name not in milestones:
                        milestones[name] = time.monotonic() - started
                        print(f"{milestones[name]:6.0f}s {name}: {row['detail'][:200]}", flush=True)  # noqa: T201
                shown = re.search(
                    r"verification_code=(\S+)", rows.get("verification", {}).get("detail", "")
                )
                if shown and not confirmed:
                    confirm(shown.group(1))
                    confirmed = True
                    print(f"confirmed in Fleet with the device's code {shown.group(1)}", flush=True)  # noqa: T201
                if confirmed:
                    seen = fleet_python(fleet_check.LAST_HEARTBEAT).strip()
                    healthy = all(
                        rows.get(n, {}).get("ok") for n in ("containers", "code_erased")
                    )  # fmt: skip
                    if seen != "None" and healthy:
                        online = seen
                        try:
                            screenshot(work / "fleet.png")
                        except Exception as error:  # noqa: BLE001 -- a picture, not a check
                            print(f"no screenshot: {error!r}", flush=True)  # noqa: T201
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=30)
        text = serial.read_text(errors="replace")
        (work / f"serial-boot{number}.log").write_text(text)
        log += text
        print(f"boot {number} ended after {time.monotonic() - started:.0f}s", flush=True)  # noqa: T201
        if online or "Kernel panic" in text or time.monotonic() >= deadline:
            break
    rows = {row["check"]: row for row in firmware.results(log)}
    rows.pop("verification", None)
    return [
        *rows.values(),
        {"check": "fleet_online", "ok": bool(online), "detail": f"heartbeat received {online}"
         if online else "no heartbeat"},
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="*lite.img.xz with SHA256SUMS beside it")
    parser.add_argument("--work", required=True, help="scratch directory, about 20 GB")
    parser.add_argument("--minutes", type=int, default=45)
    parser.add_argument("--tool-ref", default="HEAD", help="git ref of the flash tool")
    parser.add_argument("--keep-fleet", action="store_true", help="leave Fleet up for a look")
    args = parser.parse_args(argv)
    work = Path(args.work).resolve() / "online"
    work.mkdir(parents=True, exist_ok=True)
    packed = Path(args.image).resolve()
    run.sh("shasum", "-a", "256", "-c", "SHA256SUMS", "--ignore-missing", cwd=packed.parent)
    if not packed.with_suffix("").exists():
        run.sh("xz", "-dk", packed)

    run.helper_image()
    run.usb_emulation_module(packed, work)
    card = work / "card.img"
    card.unlink(missing_ok=True)
    with card.open("wb") as handle:
        handle.truncate(run.CARD_BYTES)
    fleet_env = os.environ.setdefault("E2E_TOTP_KEY", base64.b64encode(os.urandom(32)).decode())
    fleet, ca_pem = start_fleet(work, totp_key=fleet_env)
    try:
        if sys.platform == "linux":
            flashed_rows = flash_linux(packed=packed, card=card, fleet=fleet)
        else:
            flashed_rows = flash_vm.flash(
                release=args.tool_ref, repo=run.REPO, packed=packed, card=card, work=work,
                fleet=fleet,
            ).rows  # fmt: skip
        inject(card, work, ca_pem, fleet.code)
        rows = [*flashed_rows, *boot(card, work, minutes=args.minutes)]
    finally:
        if not args.keep_fleet:
            fleet_check.stop(None)
    required = ("flash", "preloaded", "containers", "gadget", "user_wizard", "code_erased",
                "code_not_logged", "fleet_online")  # fmt: skip
    lines, ok = firmware.report(rows, required=required)
    (work / "report.txt").write_text(f"image {packed.name}\n" + "\n".join(lines) + "\n")
    print((work / "report.txt").read_text())  # noqa: T201
    return 0 if ok else 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
