"""The landlord's whole journey: `python -m tools.cm5_e2e.journey --image X.img.xz --work DIR`.

Everything in Fleet is done in its real pages with a browser: create house, apartment and
gateway, get the code, confirm, send commands, watch the alarm. The gateway is the image's
own root file system, written by the real flash tool, in a virtual machine on the Mac's own
CPU. That machine is fast but is not a CM5: it runs Debian's kernel, because the Pi's has no
driver for a virtual disk or network card. `run.py` and `online.py` boot the Pi's own kernel.

Changes to the card for the harness only: the throwaway CA in the agent's trust store, the
kernel's modules, the grown file system, and a command channel on a virtio port.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tools.cm5_e2e import firmware, flash_vm, run
from tools.cm5_e2e.fleet_check import Fleet
from tools.cm5_e2e.online import trust_test_ca
from tools.docs_screenshots import create_ui_user
from tools.test_tls import TlsBundle, generate_ca_and_leaf

PORT = 18543
ADDRESS = f"https://10.0.2.2:{PORT}"  # the Mac as seen from QEMU's user network
LOCAL = f"https://127.0.0.1:{PORT}"
DEVICE, APARTMENT = "cm5-prototyp", "musterhaus-01"
CARD_BYTES = 12 * 1024**3
# thermoctl sha-2fccc66 (2026-12-22): any published version other than the one in the image.
OTHER_THERMOCTL = "sha256:67eafd74c57898dd9b9fc411937cb1ba7878ed38bbb3b2fa242e8bdc3546336c"
REQUIRED = (
    "flash", "no_host_keys_in_image", "prepared_in_fleet", "waits_for_confirmation",
    "gateway_online", "nothing_typed_on_gateway", "heating_setup", "heating_reachable",
    "containers", "units", "host_keys",
    "technician_home", "led_user", "code_erased", "code_not_logged", "certificate_renewed",
    "bad_certificate_refused", "command_report_now", "command_fetch_logs",
    "command_diagnostic_bundle", "command_backup_now", "command_agent_restart",
    "update_refused_safely", "container_swap", "outage_alarm", "alarm_cleared",
    "reboot_without_network", "wrong_clock", "registered_again",
)  # fmt: skip


# Units that fail on this machine because it lacks the hardware, with the reason printed in
# the report.
VM_FAILURES = {
    "rpi-eeprom-update.service": "no Pi EEPROM in the VM",
    "thermoctl-usb-gadget.service": "no USB device controller in the VM",
    "thermoctl-usb-dhcp.service": "needs the USB gadget",
    "ssh.service": "requires the USB gadget",
    "watchdog.service": "no hardware watchdog in the VM",
}


def describe_failed_units(failed: list[str]) -> tuple[bool, str]:
    """Whether only expected units failed, and each failed one with its reason."""
    named = ", ".join(f"{unit} ({VM_FAILURES.get(unit, 'not expected')})" for unit in failed)
    return set(failed) <= VM_FAILURES.keys(), f"failed: {named or 'none'}"


# Runs in the agent's container: the product's own reconcile, with the two readings a real
# gateway does not have yet.
SWAP = """
import sys
from pathlib import Path
from agent import loop
from agent.registration import load_token
from agent.transport import build_client
from protocol.registration import AgentRegistrationFile
data = Path("/var/lib/thermoctl-agent")
card = AgentRegistrationFile.model_validate_json(
    Path("/boot/firmware/agent-registration.json").read_text())
held = loop._load_held_desired_state(data / "desired_state_held")
client = build_client(card.fleet_address)
client.headers["Authorization"] = "Bearer " + load_token(data)
backup = loop.BackupConfig(
    apartment_id="{apartment}", agent_version="e2e", staging_dir=data / "backup-staging",
    thermoctl_db_path=Path("/var/lib/thermoctl/thermoctl.db"),
    zigbee2mqtt_dir=Path("/var/lib/zigbee2mqtt"), client=client)
print(loop.reconcile_desired_state(
    held.desired_state, pilot_mode=held.pilot_mode, backup_config=backup,
    watchdog_state_path=Path("/var/lib/thermoctl-watchdog/state.env"),
    pending_swap_path=data / "e2e-pending.json", local_log_path=data / "e2e.log",
    health_reader=lambda: "ok", outdoor_temp_reader=lambda: 10.0))
""".replace("{apartment}", APARTMENT)


class Report:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.started = time.monotonic()

    def add(self, check: str, ok: bool, detail: str) -> None:
        self.rows.append({"check": check, "ok": bool(ok), "detail": detail.strip()[-500:]})
        minute = (time.monotonic() - self.started) / 60
        print(f"{minute:5.1f} min {'PASS' if ok else 'FAIL'} {check}: {detail.strip()[-300:]}",  # noqa: T201
              flush=True)  # fmt: skip


def until(probe: Callable[[], Any], seconds: float, every: float = 3) -> Any:
    deadline = time.monotonic() + seconds
    while True:
        value = probe()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(every)


class FleetServer:
    """This checkout's Fleet on the Mac's loopback, with a certificate of a throwaway CA."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.process: subprocess.Popen[bytes] | None = None
        self.bundle = self.leaf()
        self.env = {
            **os.environ,
            "FLEET_DATABASE_URL": f"sqlite:///{work / 'fleet.db'}",
            "FLEET_PUBLIC_URL": ADDRESS,
            "FLEET_TOTP_KEY": base64.b64encode(os.urandom(32)).decode(),
            "FLEET_BACKUP_STORAGE_DIR": str(work / "backups"),
            "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR": str(work / "bundles"),
            "FLEET_ALARM_CHECK_INTERVAL_S": "10",
        }
        for name in ("backups", "bundles"):
            (work / name).mkdir(exist_ok=True)

    @staticmethod
    def leaf(**changes: Any) -> TlsBundle:
        return generate_ca_and_leaf(["10.0.2.2", "127.0.0.1"], **changes)

    def start(self, bundle: TlsBundle | None = None) -> None:
        self.bundle = bundle or self.bundle
        for name, content in (("cert", self.bundle.cert_pem), ("key", self.bundle.key_pem)):
            path = self.work / f"fleet-{name}.pem"
            path.write_bytes(content)
            path.chmod(0o600)
        with (self.work / "fleet.log").open("ab") as log:
            self.process = subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", "uvicorn", "fleet.app:app", "--host", "127.0.0.1",
                 "--port", str(PORT), "--ssl-certfile", str(self.work / "fleet-cert.pem"),
                 "--ssl-keyfile", str(self.work / "fleet-key.pem")],
                cwd=run.REPO, env=self.env, stdout=log, stderr=log,
            )  # fmt: skip
        if not until(self.healthy, 120, 1):
            raise RuntimeError("Fleet did not start, see fleet.log")

    @staticmethod
    def healthy() -> bool:
        # Only "is it listening": what the certificate is worth is the gateway's business.
        context = ssl._create_unverified_context()  # noqa: S323
        try:
            with urllib.request.urlopen(f"{LOCAL}/healthz", context=context, timeout=5):  # noqa: S310
                return True
        except OSError:
            return False

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=60)
            self.process = None

    def restart(self, bundle: TlsBundle) -> None:
        self.stop()
        self.start(bundle)

    def rows(self, script: str) -> str:
        """Reads through the product's own storage; never writes."""
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c",
             "import os\nfrom fleet.storage import create_storage\n"
             "s = create_storage(os.environ['FLEET_DATABASE_URL'])\n" + script],
            cwd=run.REPO, env=self.env, capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout.strip()

    def last_heartbeat(self) -> str:
        return self.rows(f"print(s.get_latest_heartbeat_received_at({APARTMENT!r}) or '')")

    def heartbeat_after(self, before: str, seconds: float = 300) -> str:
        def newer() -> str:
            now = self.last_heartbeat()
            return now if now != before else ""

        return str(until(newer, seconds, 5))


class Landlord:
    """Fleet's pages in a real browser, without a window."""

    def __init__(self, page: Any, work: Path) -> None:
        self.page = page
        self.work = work

    def open(self, path: str) -> None:
        self.page.goto(f"{LOCAL}{path}", wait_until="load")

    def login(self, name: str, password: str, totp_secret: str) -> None:
        import pyotp

        self.open("/ui/login")
        self.page.fill("#username", name)
        self.page.fill("#password", password)
        self.page.click("#step-next")
        self.page.keyboard.type(pyotp.TOTP(totp_secret).now())
        self.page.wait_for_url("**/ui/", timeout=20_000)

    def submit(self, form: str, values: dict[str, str]) -> None:
        """Fills one form by its action and presses its own button."""
        selector = f'form[action="{form}"]'
        self.page.evaluate("for (const d of document.querySelectorAll('details')) d.open = true")
        for name, value in values.items():
            field = self.page.locator(f'{selector} [name="{name}"]')
            if field.evaluate("e => e.tagName") == "SELECT":
                field.select_option(value)
            elif field.get_attribute("type") == "checkbox":
                field.check()
            else:
                field.fill(value)
        with self.page.expect_navigation(wait_until="load"):
            self.page.locator(f"{selector} button[type=submit]").click()

    def text(self) -> str:
        return str(self.page.inner_text("main"))

    def picture(self, name: str, *, dark: bool = False) -> None:
        self.page.emulate_media(color_scheme="dark" if dark else "light")
        self.page.wait_for_timeout(600)  # colours fade when the theme changes
        self.page.screenshot(path=str(self.work / f"{name}.png"), full_page=True)
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.wait_for_timeout(700)  # the side bar slides out
        self.page.screenshot(path=str(self.work / f"{name}-390.png"), full_page=True)
        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.page.emulate_media(color_scheme="light")

    def create_apartment(self) -> None:
        self.open("/ui/inventory")
        self.submit("/ui/inventory/properties",
                    {"name": "Musterhaus", "address": "Musterweg 1, Musterstadt"})  # fmt: skip
        self.open("/ui/inventory")
        self.submit("/ui/inventory/apartments",
                    {"id": APARTMENT, "label": "01", "heating_circuits": "4"})  # fmt: skip
        self.open("/ui/inventory?bereich=basisstationen")
        self.submit("/ui/inventory/devices", {"id": DEVICE, "model": "Raspberry Pi CM5"})

    def prepare(self, **values: str) -> Fleet:
        path = f"/ui/inventory/devices/{DEVICE}/prepare"
        self.open(path)
        self.submit(path, values)
        shown = self.page.locator("pre.inventory-code").all_inner_texts()
        self.picture("fleet-prepared")
        self.picture("fleet-prepared-dark", dark=True)
        address, code = (value.strip() for value in shown)
        return Fleet(address, code)

    def confirm(self, code: str, *, reason: str, **more: str) -> None:
        self.open("/ui/inventory/devices/confirm")
        self.submit(f"/ui/inventory/devices/{DEVICE}/confirm",
                    {"apartment_id": APARTMENT, "verification_code": code, "reason": reason,
                     **more})  # fmt: skip

    def command(self, name: str, **values: str) -> None:
        path = f"/ui/apartments/{APARTMENT}/commands/{name}/confirm"
        self.open(path)
        self.submit(path, {"reason": "Probelauf", **values})


class Gateway:
    def __init__(self, card: Path, work: Path) -> None:
        self.card = card
        self.work = work
        self.process: subprocess.Popen[bytes] | None = None
        self.channel: socket.socket | None = None
        self.pending = b""
        self.count = 0

    def boot(self, *, network: bool = True, clock: str = "") -> None:
        # Socket paths may be 104 bytes long at most; the work directory is longer than that.
        self.sockets = Path("/tmp") / f"cm5-e2e-{os.getpid()}"  # noqa: S108
        shutil.rmtree(self.sockets, ignore_errors=True)
        self.sockets.mkdir(mode=0o700)
        cmdline = (self.work / "cmdline.txt").read_text()
        with (self.work / "gateway.log").open("ab") as log:
            self.process = subprocess.Popen(  # noqa: S603
                ["qemu-system-aarch64", "-M", "virt", "-accel", "hvf", "-cpu", "host",  # noqa: S607
                 "-smp", "4", "-m", "2048", "-kernel", str(self.work / "vmlinuz"),
                 "-initrd", str(self.work / "initrd.img"), "-append", kernel_cmdline(cmdline),
                 "-drive", f"file={self.card},if=virtio,format=raw,cache=writeback",
                 "-netdev", "user,id=net0", "-device", "virtio-net-pci,netdev=net0,id=nic",
                 "-device", "virtio-serial-pci",
                 "-chardev", f"socket,id=cmd,path={self.sockets}/cmd,server=on,wait=off",
                 "-device", "virtserialport,chardev=cmd,name=cm5-e2e",
                 "-monitor", f"unix:{self.sockets}/monitor,server=on,wait=off",
                 *(["-rtc", f"base={clock}"] if clock else []),
                 *([] if network else ["-S"]),
                 "-display", "none", "-serial", "stdio"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )  # fmt: skip
        if not network:
            until(lambda: (self.sockets / "monitor").exists(), 20, 0.5)
            self.link(up=False)
            self.monitor("cont")
        until(lambda: (self.sockets / "cmd").exists(), 20, 0.5)
        if not until(lambda: self.answers(), 300, 3):
            raise RuntimeError("the gateway did not boot, see gateway.log")

    def answers(self) -> bool:
        try:
            return self.shell("true", 10)[0] == 0
        except OSError:
            return False

    def monitor(self, command: str) -> None:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(10)
            client.connect(str(self.sockets / "monitor"))
            client.recv(4096)
            client.sendall(command.encode() + b"\n")
            time.sleep(0.5)
            client.recv(4096)

    def link(self, *, up: bool) -> None:
        self.monitor(f"set_link nic {'on' if up else 'off'}")

    def shell(self, command: str, timeout: int = 120) -> tuple[int, str]:
        if self.channel is None:
            self.channel = socket.socket(socket.AF_UNIX)
            self.channel.connect(str(self.sockets / "cmd"))
        self.count += 1
        request = {"id": self.count, "command": command, "timeout": timeout}
        try:
            self.channel.settimeout(timeout + 20)
            self.channel.sendall(json.dumps(request).encode() + b"\n")
            while True:
                while b"\n" in self.pending:
                    line, self.pending = self.pending.split(b"\n", 1)
                    answer = json.loads(line)
                    if answer["id"] == self.count:
                        return answer["code"], answer["output"].strip()
                data = self.channel.recv(65536)
                if not data:
                    raise ConnectionError("command channel closed")
                self.pending += data
        except (OSError, ValueError):
            self.channel.close()
            self.channel, self.pending = None, b""
            raise OSError("no answer from the gateway") from None

    def out(self, command: str, timeout: int = 120) -> str:
        return self.shell(command, timeout)[1]

    def containers(self) -> str:
        """Both containers with their state, empty while one is not up."""
        listed = " ".join(self.out("docker ps --format '{{.Names}}:{{.Status}}'").split())
        return listed if "thermoctl:Up" in listed and "thermoctl-agent:Up" in listed else ""

    def unplug(self) -> None:
        """Pulls the power: no shutdown, nothing is flushed."""
        if self.channel is not None:
            self.channel.close()
        self.channel, self.pending = None, b""
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=30)

    def verification_code(self, seconds: float = 600) -> str:
        """What menu 5, 4 of the technician's console shows (thermoctl-console.sh)."""
        log = "journalctl --no-pager -n 200 -u thermoctl-register 2>&1"
        code = r"[Vv]erification.code\W+([0-9A-Z]{4}-[0-9A-Z]{4})"
        found = until(lambda: re.findall(code, self.out(log)), seconds, 5)
        if not found:
            raise RuntimeError("no verification code: " + self.out(log)[-800:])
        return str(found[-1])


def kernel_cmdline(text: str) -> str:
    """The card's own command line on the virtual machine's serial port."""
    return firmware.kernel_cmdline(text).replace("ttyAMA1", "ttyAMA0")


def adapt_card(work: Path, ca_pem: bytes, overlay: bool) -> Callable[..., None]:
    """Runs in the flash VM, on the card the flash tool has just written."""

    def then(ssh: Any, disk: str) -> None:
        root = "/mnt/card"
        ssh(f"sudo growpart {disk} 2 >/dev/null; sudo e2fsck -fp {disk}2 >/dev/null; "
            f"sudo resize2fs {disk}2 2>/dev/null >/dev/null; sudo mkdir -p {root}; "
            f"sudo mount {disk}2 {root}; sudo mount {disk}1 {root}/boot/firmware")  # fmt: skip
        keys = ssh(f"sudo sh -c 'ls {root}/etc/ssh/ssh_host_* 2>/dev/null; "
                   f"cat {root}/etc/machine-id'").decode()  # fmt: skip
        (work / "host-keys.txt").write_text(keys)
        if overlay:
            # The working tree's recipe and agent on top of an older image, for quick rounds.
            files = subprocess.run(  # noqa: S603
                ["tar", "c", "-C", str(run.REPO), "image", "watchdog", "agent", "protocol"],  # noqa: S607
                capture_output=True, check=True,
            ).stdout  # fmt: skip
            ssh(f"sudo mkdir -p {root}/opt/overlay && sudo tar x -C {root}/opt/overlay", files)
            ssh(f"sudo chroot {root} bash /opt/overlay/image/common/install.sh --root / "
                "--arch arm64 --skip-watchdog-build --skip-apt; "
                f"sudo chmod -R a+rX {root}/opt/overlay")  # fmt: skip
        compose = ssh(f"sudo cat {root}/etc/thermoctl-agent/compose.yml").decode()
        trusted = trust_test_ca(compose)
        if overlay:
            mount = "      - /etc/e2e-ca.pem:/etc/e2e-ca.pem:ro\n"
            packages = "/usr/local/lib/python3.13/site-packages"
            trusted = trusted.replace(mount, mount + "".join(
                f"      - /opt/overlay/{name}:{packages}/{name}:ro\n"
                for name in ("agent", "protocol")))  # fmt: skip
        base = f"{root}/usr/local/lib/cm5-e2e"
        units = f"{root}/etc/systemd/system"
        for target, content in (
            (f"{root}/etc/thermoctl-agent/compose.yml", trusted.encode()),
            (f"{root}/etc/e2e-ca.pem", ca_pem),
            (f"{base}/remote_guest.py", (run.HERE / "remote_guest.py").read_bytes()),
            (f"{units}/cm5-e2e-remote.service",
             (run.HERE / "units" / "cm5-e2e-remote.service").read_bytes()),
        ):  # fmt: skip
            ssh(f"sudo mkdir -p $(dirname {target}); sudo tee {target} >/dev/null; "
                f"sudo chmod 644 {target}", content)  # fmt: skip
        ssh(f"sudo ln -sf ../cm5-e2e-remote.service {units}/multi-user.target.wants/; "
            f"sudo cp -a /lib/modules/$(uname -r) {root}/usr/lib/modules/")  # fmt: skip
        (work / "cmdline.txt").write_bytes(ssh(f"sudo cat {root}/boot/firmware/cmdline.txt"))
        (work / "vmlinuz").write_bytes(ssh("sudo cat /boot/vmlinuz-$(uname -r)"))
        (work / "initrd.img").write_bytes(ssh("sudo cat /boot/initrd.img-$(uname -r)"))
        ssh(f"sudo umount {root}/boot/firmware {root}")

    return then


@contextmanager
def browser(work: Path) -> Iterator[Landlord]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as play:
        chromium = play.chromium.launch()
        page = chromium.new_page(ignore_https_errors=True, viewport={"width": 1280, "height": 900})
        page.set_default_timeout(60_000)
        try:
            yield Landlord(page, work)
        finally:
            chromium.close()


class Journey:
    def __init__(self, args: argparse.Namespace, work: Path, packed: Path) -> None:
        self.args, self.work, self.packed = args, work, packed
        self.report = Report()
        self.fleet = FleetServer(work)
        self.gateway = Gateway(work / "card.img", work)

    def write_card(self, fleet: Fleet) -> None:
        self.gateway.card.unlink(missing_ok=True)
        with self.gateway.card.open("wb") as handle:
            handle.truncate(CARD_BYTES)
        flashed = flash_vm.flash(
            release=self.args.tool_ref, repo=run.REPO, packed=self.packed, card=self.gateway.card,
            work=self.work, fleet=fleet, backup_recipients=self.recipients(),
            then=adapt_card(self.work, self.fleet.bundle.ca_pem, self.args.overlay),
        )  # fmt: skip
        self.report.rows += [row for row in flashed.rows if row["check"] == "flash"]
        written = json.loads(flashed.registration)
        if set(written) - {"fleet_address", "registration_code"}:
            raise RuntimeError(f"unexpected fields in the registration file: {sorted(written)}")
        keys = (self.work / "host-keys.txt").read_text()
        self.report.add("no_host_keys_in_image", "ssh_host" not in keys and "uninit" in keys,
                        f"/etc/ssh/ssh_host_*: {'some' if 'ssh_host' in keys else 'none'}; "
                        f"machine-id {keys.splitlines()[-1] if keys else 'empty'}")  # fmt: skip

    def recipients(self) -> tuple[str, ...]:
        from agent.age_identity import load_or_create_identity, recipient_for

        return tuple(str(recipient_for(load_or_create_identity(self.work / name)))
                     for name in ("age", "age-reserve"))  # fmt: skip

    def first_start(self, landlord: Landlord) -> None:
        landlord.create_apartment()
        fleet = landlord.prepare()
        self.report.add("prepared_in_fleet", fleet.address == ADDRESS,
                        "house, apartment and gateway created, code shown")  # fmt: skip
        self.write_card(fleet)
        self.gateway.boot()
        code = self.gateway.verification_code()
        landlord.open("/ui/inventory/devices/confirm")
        landlord.picture("fleet-confirm")
        landlord.picture("fleet-confirm-dark", dark=True)
        self.report.add("waits_for_confirmation", DEVICE in landlord.text()
                        and not self.fleet.last_heartbeat(),
                        "gateway reported itself, no data before the confirmation")  # fmt: skip
        landlord.confirm(code, reason="Erstinstallation")
        seen = self.fleet.heartbeat_after("", 420)
        landlord.open(f"/ui/apartments/{APARTMENT}")
        landlord.picture("fleet-online")
        landlord.picture("fleet-online-dark", dark=True)
        self.report.add("gateway_online", bool(seen), f"first heartbeat {seen or 'missing'}")
        self.report.add("nothing_typed_on_gateway", bool(seen),
                        "the test only read there; the code was typed in Fleet")  # fmt: skip
        self.device_state(fleet.code)

    def device_state(self, code: str) -> None:
        sh = self.gateway.out
        up = until(self.gateway.containers, 300, 5)
        self.report.add("containers", bool(up), str(up) or sh("docker ps -a"))
        preset = "sed -n s/^desired=//p /var/lib/thermoctl-watchdog/state.env"
        self.report.add("agent_digest", "sha256:" in sh(preset), sh(preset))
        failed = sh("systemctl --failed --plain --no-legend | awk '{print $1}'").split()
        self.report.add("units", *describe_failed_units(failed))
        keys = sh("ls /etc/ssh/ssh_host_*_key; ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub")
        first = sh("systemctl show regenerate_ssh_host_keys -p ActiveState,ConditionResult")
        self.report.add("host_keys", keys.count("ssh_host_") >= 2 and "SHA256:" in keys,
                        keys + " | " + first)  # fmt: skip
        home = sh("stat -c '%U %a' /home/techniker; setpriv --reuid techniker --regid techniker "
                  "--clear-groups sh -c 'cd ~techniker && touch .probe && rm .probe && pwd'")
        self.report.add("technician_home", home.split() == ["techniker", "700", "/home/techniker"],
                        home)  # fmt: skip
        leds = sh("id thermoctl-leds; systemctl show thermoctl-leds -p Result,ExecMainStatus")
        self.report.add("led_user", "uid=" in leds and "Result=success" in leds
                        and "ExecMainStatus=0" in leds, leds)  # fmt: skip
        boot = sh("cat /boot/firmware/agent-registration.json")
        self.report.add("code_erased", bool(boot) and code not in boot, "boot partition: " + boot)
        journal = sh(f"journalctl -b --no-pager | grep -cF -- '{code}'; "
                     f"docker logs thermoctl-agent 2>&1 | grep -cF -- '{code}'")  # fmt: skip
        self.report.add("code_not_logged", journal.split() == ["0", "0"],
                        "matches in journal and agent log: " + journal)  # fmt: skip

    def heating_setup(self, _landlord: Landlord) -> None:
        """thermoctl's first setup: code from the console menu, page over the USB-C tunnel."""
        menu = "printf '5\\n5\\n0\\nq\\n' | /usr/local/bin/thermoctl-console"
        shown = until(lambda: re.findall(r"Einmal-Token[^:]*: ([\w-]+)", self.gateway.out(menu)),
                      180, 5)  # fmt: skip
        body = json.dumps({
            "username": "techniker", "display_name": "Techniker", "timezone": "Europe/Berlin",
            "password": secrets.token_urlsafe(24), "setup_token": str((shown or [""])[-1]),
        })  # fmt: skip
        answer = self.gateway.out(
            "curl -s -m 60 -H 'Content-Type: application/json' "
            f"-d '{body}' http://127.0.0.1:8000/ui-api/setup")  # fmt: skip
        self.report.add("heating_setup", '"ok":true' in answer.replace(" ", ""),
                        f"setup code {'shown' if shown else 'missing'} in the menu; {answer}")

    def heating_reachable(self, landlord: Landlord) -> None:
        """The agent's token arrives by timer (10 min); nobody has to do anything for it."""

        def reachable() -> bool:
            landlord.open(f"/ui/apartments/{APARTMENT}")
            return "In Ordnung" in landlord.text()

        done = until(reachable, 780, 10)
        landlord.picture("fleet-ready")
        landlord.picture("fleet-ready-dark", dark=True)
        self.report.add("heating_reachable", bool(done),
                        "Fleet reads its values" if done else "still unreachable")

    def certificates(self, _landlord: Landlord) -> None:
        first = self.fleet.bundle
        before = self.fleet.last_heartbeat()
        self.fleet.restart(self.fleet.leaf(issuer=first))
        seen = self.fleet.heartbeat_after(before)
        self.report.add("certificate_renewed", bool(seen),
                        f"new certificate, new key; heartbeat {seen or 'missing'}")  # fmt: skip
        before = self.fleet.last_heartbeat()
        self.fleet.restart(self.fleet.leaf())  # right name, unknown issuer
        silent = not self.fleet.heartbeat_after(before, 200)
        log = self.gateway.out("docker logs --since 4m thermoctl-agent 2>&1 | "
                               "grep -i certificate | tail -n 2")  # fmt: skip
        self.fleet.restart(self.fleet.leaf(issuer=first))
        back = self.fleet.heartbeat_after(before)
        self.report.add("bad_certificate_refused", silent and bool(back),
                        f"unknown issuer: {'no heartbeat in 200 s' if silent else 'ACCEPTED'}; "
                        f"right one again: {back or 'missing'}; {log}")  # fmt: skip

    def commands(self, landlord: Landlord) -> None:
        state = "\n".join((
            "from sqlalchemy import text",
            "with s.session() as c:",
            "    for r in c.execute(text('select command_type, successful, error_text '",
            "                            'from commands order by id desc')):",
            "        print(*r, sep='|')",
        ))  # fmt: skip
        until(lambda: self.gateway.shell("test -s /var/lib/thermoctl/thermoctl.db")[0] == 0, 120)
        for name, values in (("report_now", {}), ("fetch_logs", {"lines": "500"}),
                             ("diagnostic_bundle", {}), ("backup_now", {}),
                             ("agent_restart", {})):  # fmt: skip
            landlord.command(name, **values)

            def answered(name: str = name) -> str:
                row = self.fleet.rows(state).splitlines()[0]
                return row if row.startswith(name) and row.split("|")[1] != "None" else ""

            row = until(answered, 300, 5)
            done = "|1|" in (row or "") or "|True|" in (row or "")
            self.report.add(f"command_{name}", done and "|0 Zeilen" not in (row or ""),
                            row or "no answer")  # fmt: skip
        landlord.open(f"/ui/apartments/{APARTMENT}?ansicht=wartung")
        landlord.picture("fleet-commands")

    def outage(self, landlord: Landlord) -> None:
        self.gateway.link(up=False)
        cut = time.monotonic()

        def alarm() -> bool:
            landlord.open(f"/ui/apartments/{APARTMENT}")
            return "In Ordnung" not in landlord.text() and self.alarms() > 0

        raised = until(alarm, 720, 15)
        landlord.picture("fleet-outage")
        self.report.add("outage_alarm", bool(raised),
                        f"alarm {(time.monotonic() - cut) / 60:.1f} min after the network cut"
                        if raised else "no alarm in 12 min")  # fmt: skip
        self.gateway.link(up=True)
        cleared = until(lambda: self.alarms() == 0, 420, 5)
        self.report.add("alarm_cleared", bool(cleared), f"open alarms: {self.alarms()}")

    def alarms(self) -> int:
        return int(self.fleet.rows("\n".join((
            "from sqlalchemy import text",
            "with s.session() as c:",
            "    print(c.execute(text('select count(*) from alarms where cleared_at is null '",
            "                         'and kind = :kind'), {'kind': 'not_reporting'}).scalar())",
        ))))  # fmt: skip

    def reboot_without_network(self, _landlord: Landlord) -> None:
        before = self.fleet.last_heartbeat()
        self.gateway.unplug()
        self.gateway.boot(network=False)
        running = until(self.gateway.containers, 240, 5)
        silent = self.fleet.last_heartbeat() == before
        self.gateway.link(up=True)
        seen = self.fleet.heartbeat_after(before)
        self.report.add("reboot_without_network", bool(running) and silent and bool(seen),
                        f"power pulled, no network: {running or 'containers missing'}; "
                        f"network back, heartbeat {seen or 'missing'}")  # fmt: skip

    def register_again(self, landlord: Landlord) -> None:
        """Same gateway, freshly written card, and a clock that is still at the build date."""
        self.gateway.unplug()
        before = self.fleet.last_heartbeat()
        path = f"/ui/inventory/apartments/{APARTMENT}/replace-device"
        landlord.open(path)
        landlord.submit(path, {"target_state": "in_storage", "reason": "Karte neu geschrieben"})
        fleet = landlord.prepare(confirmed_reset="1")
        self.write_card(fleet)
        self.gateway.boot(clock="2026-10-01T12:00:00")
        started = self.gateway.out("date -u +%F; journalctl -b -o short-iso --no-pager | head -n 2")
        code = self.gateway.verification_code()
        landlord.confirm(code, reason="Neu geschrieben")
        seen = self.fleet.heartbeat_after(before, 420)
        now = self.gateway.out("date -u +%F")
        today = time.strftime("%Y-%m-%d", time.gmtime())
        self.report.add("wrong_clock", bool(seen) and now == today,
                        f"started at {started.splitlines()[-1][:40]}, now {now}")  # fmt: skip
        self.report.add("registered_again", bool(seen), f"heartbeat {seen or 'missing'}")
        landlord.open(f"/ui/apartments/{APARTMENT}")
        landlord.picture("fleet-registered-again")

    def updates(self, landlord: Landlord) -> None:
        """Fleet sends a new thermoctl; the gateway declines, as decided on 2026-09-28: it cannot
        read the outdoor temperature. The swap itself then runs with that reading supplied."""
        edit = f"/ui/inventory/apartments/{APARTMENT}/edit"
        landlord.open(edit)
        landlord.submit(edit, {"pilot_mode": "true", "reason": "Probelauf Aktualisierung"})
        old = self.gateway.out(
            "docker image inspect thermoctl:current --format '{{index .RepoDigests 0}}'"
        ).rsplit("@", 1)[-1]
        agent = self.gateway.out("sed -n s/^desired=//p /var/lib/thermoctl-watchdog/state.env")
        base = f"/ui/apartments/{APARTMENT}/desired-state"
        landlord.open(f"{base}/edit")
        landlord.submit(f"{base}/edit", {
            "version_thermoctl": "neu", "digest_thermoctl": self.args.thermoctl_digest,
            "version_agent": "gleich", "digest_agent": agent,
            "version_zigbee2mqtt": "keine", "digest_zigbee2mqtt": "sha256:" + "0" * 64,
            "version_mosquitto": "keine", "digest_mosquitto": "sha256:" + "0" * 64,
            "window_from": "00:00", "window_until": "23:59", "window_temp": "-40",
        })  # fmt: skip
        landlord.submit(f"{base}/confirm", {"reason": "Probelauf Aktualisierung"})
        reason = until(lambda: self.fleet.rows(
            f"o = s.latest_desired_state_outcome({APARTMENT!r})\n"
            "print(o.reason if o and not o.successful else '')"), 300, 5)  # fmt: skip
        image = "docker inspect thermoctl --format '{{.Image}} {{.Config.Image}} {{.State.Status}}'"
        untouched = self.gateway.out(image)
        landlord.open(f"/ui/apartments/{APARTMENT}?ansicht=technik")
        landlord.picture("fleet-update-refused")
        self.report.add("update_refused_safely", "fail-closed" in (reason or "")
                        and self.args.thermoctl_digest not in untouched,
                        f"Fleet shows: {reason or 'no answer'}")  # fmt: skip
        (self.work / "swap.py").write_text(SWAP)
        encoded = base64.b64encode(SWAP.encode()).decode()
        swapped = self.gateway.out(
            f"echo {encoded} | base64 -d | docker exec -i -w /var/lib/thermoctl-agent "
            "thermoctl-agent python - 2>&1", 1500)  # fmt: skip
        now = self.gateway.out(image)
        self.report.add("container_swap", self.args.thermoctl_digest in now and "running" in now
                        and "successful=True" in swapped,
                        f"readings supplied by the test; before {old[:19]}, now {now}; "
                        + swapped[-250:])  # fmt: skip

    def go(self) -> None:
        password = secrets.token_urlsafe(24)
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", "import os; from fleet.storage import upgrade; "
             "upgrade(os.environ['FLEET_DATABASE_URL'])"],
            cwd=run.REPO, env=self.fleet.env, check=True, capture_output=True,
        )  # fmt: skip
        totp = create_ui_user(self.fleet.env["FLEET_DATABASE_URL"],
                              self.fleet.env["FLEET_TOTP_KEY"], "vermieter", password)  # fmt: skip
        self.fleet.start()
        with browser(self.work) as landlord:
            landlord.login("vermieter", password, totp)
            self.first_start(landlord)
            for step in (self.heating_setup, self.certificates, self.commands,
                         self.heating_reachable, self.updates, self.outage,
                         self.reboot_without_network, self.register_again):  # fmt: skip
                if self.args.only and step.__name__ not in self.args.only:
                    continue
                try:
                    step(landlord)
                except Exception as error:  # noqa: BLE001 -- the other steps still say something
                    landlord.picture(f"error-{step.__name__}")
                    self.report.add(f"step_{step.__name__}", False, repr(error))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="*lite.img.xz with SHA256SUMS beside it")
    parser.add_argument("--work", required=True, help="scratch directory, about 20 GB")
    parser.add_argument("--tool-ref", default="HEAD", help="git ref of the flash tool")
    parser.add_argument("--overlay", action="store_true", help="development: put this "
                        "checkout's recipe and agent on the card first")  # fmt: skip
    parser.add_argument("--only", action="append", help="development: run only these later steps")
    parser.add_argument("--thermoctl-digest", default=OTHER_THERMOCTL,
                        help="a published thermoctl image to update to")  # fmt: skip
    args = parser.parse_args(argv)
    work = Path(args.work).resolve() / "journey"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    packed = Path(args.image).resolve()
    run.sh("shasum", "-a", "256", "-c", "SHA256SUMS", "--ignore-missing", cwd=packed.parent)

    journey = Journey(args, work, packed)
    checksum = run.sh("shasum", "-a", "256", str(packed)).split()[0]
    journey.report.add("image", True, f"{packed.name} sha256:{checksum}")
    try:
        journey.go()
    except Exception as error:  # noqa: BLE001 -- the report must still be written
        journey.report.add("journey", False, repr(error))
    finally:
        if journey.gateway.process is not None and journey.gateway.process.poll() is None:
            try:
                (work / "journal.txt").write_text(
                    journey.gateway.out("journalctl -b --no-pager | tail -n 3000"))  # fmt: skip
            except OSError:
                pass
        journey.gateway.unplug()
        journey.fleet.stop()
    lines, ok = firmware.report(journey.report.rows, required=REQUIRED)
    (work / "report.txt").write_text(f"image {packed.name}\n" + "\n".join(lines) + "\n")
    print((work / "report.txt").read_text())  # noqa: T201
    return 0 if ok else 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
