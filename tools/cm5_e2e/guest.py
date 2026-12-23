#!/usr/bin/env python3
"""Runs inside the emulated gateway and plays the technician (guide steps 7 to 9).

The host side of the dummy USB bus is the technician's laptop: its NCM interface goes
into the network namespace "laptop", its ACM device is the serial console.
Every result is one `CM5E2E {json}` line on the serial port. Standard library only.
"""

from __future__ import annotations

import glob
import json
import os
import re
import select
import subprocess
import termios
import time
import tty
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = json.loads((HERE / "config.json").read_text())
CONSOLE = "/dev/console"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# May fail here without failing the check; they stay listed in its detail. No EEPROM and
# start timeouts under emulation; the last two are the missing containers (known gap).
EXPECTED_FAILURES = {
    "rpi-eeprom-update.service",
    "polkit.service",
    "udisks2.service",
    "systemd-hostnamed.service",
}


def emit(line: str) -> None:
    port = os.open(CONSOLE, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        os.write(port, (line + "\n").encode(errors="replace"))
    finally:
        os.close(port)


def result(check: str, ok: bool, detail: str) -> None:
    emit("CM5E2E " + json.dumps({"check": check, "ok": bool(ok), "detail": detail[-600:]}))


def note(title: str, text: str) -> None:
    emit(f"---- {title}")
    for line in ANSI.sub("", text).splitlines():
        emit("| " + line[:200])


def run(command: str, *, stdin: str = "", timeout: int = 120) -> tuple[int, str]:
    try:
        done = subprocess.run(  # noqa: S602 -- fixed commands of this test
            command,
            shell=True,
            input=stdin,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        out = error.stdout or b""
        return 124, out.decode(errors="replace") if isinstance(out, bytes) else out
    return done.returncode, done.stdout + done.stderr


def wait_for(command: str, seconds: int) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if run(command)[0] == 0:
            return True
        time.sleep(5)
    return False


def system_checks() -> None:
    wait_for("systemctl is-active -q multi-user.target", 180)
    note("gadget unit", run("journalctl -b -u thermoctl-usb-gadget --no-pager | tail -n 8")[1])
    _, state = run("systemctl is-system-running")
    _, failed = run("systemctl --failed --plain --no-legend")
    names = [line.split()[0] for line in failed.splitlines() if line.strip()]
    result(
        "units",
        set(names) <= EXPECTED_FAILURES,
        f"state {state.strip()}; failed: {', '.join(names) or 'none'}",
    )
    for name in names:
        note(name, run(f"journalctl -b -u {name} --no-pager | tail -n 15")[1])
    _, clock = run("date -u +%FT%TZ")
    result(
        "clock",
        clock[:10] >= CONFIG["host_date"],
        f"device {clock.strip()}, host {CONFIG['host_date']}",
    )
    _, size = run("df --output=size -B1G / | tail -1")
    result("root_grown", int(size.strip() or 0) >= 13, f"/ is {size.strip()} GiB, 16 GiB card")
    _, radio = run("nmcli radio wifi; iw dev; rfkill list")
    note("wifi", radio)
    result(
        "wifi_off",
        radio.startswith("disabled") or radio.startswith("missing"),
        radio.split("\n")[0],
    )


def gadget_checks() -> None:
    wait_for("ip -4 addr show tcgadget0 | grep -q 172.30.7.1", 120)
    _, address = run("ip -4 -o addr show tcgadget0")
    _, units = run(
        "systemctl is-active thermoctl-usb-gadget thermoctl-usb-dhcp ssh serial-getty@ttyGS0"
    )
    result("gadget", "172.30.7.1/28" in address, address.strip() or "no tcgadget0")
    result("gadget_units", units.split() == ["active"] * 4, " ".join(units.split()))
    _, listen = run("ss -ltnH | awk '{print $4}'")
    result("sshd_listens", "172.30.7.1:22" in listen.split(), " ".join(listen.split()))
    _, shadow = run("getent shadow techniker | cut -d: -f2 | cut -c1-3")
    left = os.path.exists("/boot/firmware/thermoctl/emergency-key.sha512")
    result(
        "emergency_key_set",
        shadow.startswith("$6$") and not left,
        f"password {'set' if shadow.startswith('$6$') else 'not set'}, "
        f"key file {'still there' if left else 'erased'}",
    )


def host_interface() -> str:
    for path in glob.glob("/sys/class/net/*/device/driver"):
        if os.path.basename(os.path.realpath(path)) == "cdc_ncm":
            return path.split("/")[4]
    return ""


def laptop_checks() -> bool:
    wait_for("ls /sys/class/net/*/device/driver -l | grep -q cdc_ncm", 120)
    name = host_interface()
    if not name:
        result("laptop_dhcp", False, "the host side never saw the NCM interface")
        return False
    lease = HERE / "lease"
    script = HERE / "udhcpc.sh"
    script.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = bound ] || exit 0\necho "$ip $mask router=$router dns=$dns" >{lease}\n'
        'ip addr replace "$ip/$mask" dev "$interface"\n'
    )
    script.chmod(0o755)
    run(
        f"ip netns add laptop && ip link set {name} netns laptop && "
        f"ip netns exec laptop ip link set {name} up"
    )
    _, out = run(f"ip netns exec laptop {HERE}/busybox udhcpc -i {name} -n -q -t 10 -s {script}")
    got = lease.read_text().strip() if lease.exists() else ""
    ok = got.startswith("172.30.7.") and "router= dns=" in got
    result("laptop_dhcp", ok, got or out)
    _, ping = run("ip netns exec laptop ping -c 3 -W 3 172.30.7.1")
    result("ping", " 0% packet loss" in ping, ping.strip().splitlines()[-2] if ping.strip() else "")
    return bool(got)


def ssh(keys: str, *, seconds: int = 180) -> tuple[int, str]:
    command = (
        f"ip netns exec laptop ssh -tt -i {HERE}/id -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null -o ConnectTimeout=60 techniker@172.30.7.1"
    )
    return run(command, stdin=keys, timeout=seconds)


def ssh_checks() -> bool:
    run(f"chmod 600 {HERE}/id")
    code, out = ssh("q\n")
    menu = "Power off" in out
    result("ssh_menu", menu, out if not menu else "certificate accepted, menu shown")
    if not menu:
        note("sshd", run("journalctl -b -u ssh --no-pager | tail -n 8")[1])
        run(f"date -s '{CONFIG['host_time']}'")
        code, out = ssh("q\n")
        result("ssh_menu_with_right_clock", "Power off" in out, out[-200:])
        if "Power off" not in out:
            return False
    _, status = ssh("1\n\nq\n")
    stray = "until a valid user has been set up" in status
    result("ssh_no_first_user_banner", not stray, "Raspberry Pi banner shown" if stray else "none")
    note("menu 1 (Status)", status)
    wanted = {
        "status_usb_access": r"USB-C access:\s+ssh techniker@172\.30\.7\.1 \(DHCP: active\)",
        "status_agent_digest": re.escape(CONFIG["agent_digest_prefix"]),
        "status_addresses": r"tcgadget0\s+.*172\.30\.7\.1",
        "status_time_sync": r"Time sync.*\bactive\b",
    }
    for check, pattern in wanted.items():
        found = re.search(pattern, ANSI.sub("", status))
        result(check, bool(found), found.group(0) if found else f"no match for {pattern}")
    return True


def read_until(port: int, pattern: str, seconds: int = 60) -> str:
    seen = ""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if select.select([port], [], [], 2)[0]:
            seen += os.read(port, 4096).decode(errors="replace")
            if re.search(pattern, seen):
                break
    return seen


def console_check() -> None:
    if not wait_for("test -e /dev/ttyACM0", 60):
        result("console_menu", False, "no /dev/ttyACM0 on the host side")
        return
    port = os.open("/dev/ttyACM0", os.O_RDWR | os.O_NOCTTY)
    try:
        tty.setraw(port)
        attributes = termios.tcgetattr(port)
        attributes[4] = attributes[5] = termios.B115200
        termios.tcsetattr(port, termios.TCSANOW, attributes)
        # login gives up after 60 s, which this emulation can exceed on a cold start.
        for _ in range(3):
            os.write(port, b"\r")
            seen = read_until(port, r"login:", 90)
            os.write(port, b"techniker\r")
            seen += read_until(port, r"[Pp]assword:", 180)
            time.sleep(3)  # login flushes the input when it switches the echo off
            os.write(port, CONFIG["emergency_key"].encode() + b"\r")
            answer = read_until(port, r"Power off|incorrect|timed out", 180)
            if "Power off" in answer:
                break
        ok = "Power off" in answer
        result("console_menu", ok, "emergency key accepted, menu shown" if ok else seen + answer)
        if ok:
            note("console menu", answer)
            os.write(port, b"q\r")
    finally:
        os.close(port)


def container_checks() -> None:
    # Unpacking the shipped containers takes long under emulation.
    booted = wait_for("systemctl is-active -q multi-user.target thermoctl.service", 1500)
    _, jobs = run("systemctl list-jobs --no-legend --plain")
    waiting = [line.split()[1] for line in jobs.splitlines() if " running" in line]
    waiting = [unit for unit in waiting if not unit.startswith("cm5-e2e")]
    detail = "multi-user.target reached" if booted else f"boot hangs on: {', '.join(waiting)}"
    result("boot_completes", booted, detail)
    _, images = run("docker image ls --format '{{.Repository}}:{{.Tag}}'")
    result(
        "containers_preloaded",
        "thermoctl-agent:current" in images and "thermoctl:current" in images,
        "images on the device: " + (" ".join(images.split()) or "none"),
    )
    _, service = run("systemctl is-active thermoctl.service")
    note("thermoctl.service", run("journalctl -b -u thermoctl --no-pager | tail -n 8")[1])
    result("thermoctl_service", service.strip() == "active", service.strip())


def tunnel_check() -> None:
    """thermoctl's setup page, opened from the laptop through the USB-C SSH tunnel."""
    _, page = run(
        "ip netns exec laptop sh -c 'ip link set lo up; "
        f"ssh -N -L 8000:127.0.0.1:8000 -i {HERE}/id -o StrictHostKeyChecking=no "
        "-o UserKnownHostsFile=/dev/null techniker@172.30.7.1 & tunnel=$!; "
        "for i in $(seq 60); do "
        "curl -s -m 20 http://127.0.0.1:8000/ui-api/setup | grep open && break; sleep 5; "
        "done; kill $tunnel'",
        timeout=900,
    )
    result("setup_page_over_usb", '"open":true' in page.replace(" ", ""), page.strip()[-200:])


def main() -> None:
    emit("---- technician script started")
    try:
        system_checks()
        gadget_checks()
        if laptop_checks() and ssh_checks():
            pass
        console_check()
        container_checks()
        tunnel_check()
        note("config.txt", Path("/boot/firmware/config.txt").read_text())
        _, out = ssh("8\nyes\n", seconds=90)
        result("menu_power_off", "yes" in out, out[-200:])
    except Exception as error:  # noqa: BLE001 -- the host must learn why the run ended
        result("guest_script", False, repr(error))
    result("guest_done", True, "end of the technician script")
    time.sleep(60)
    run("systemctl poweroff")


if __name__ == "__main__":
    main()
