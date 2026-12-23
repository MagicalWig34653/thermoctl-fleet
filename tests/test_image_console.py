"""The gateway's guided console menu, run for real on a pseudo-terminal.

Board card 14C1F65B: a technician who logs in on the serial console (or over
SSH with a certificate) lands in a numbered menu, OPNsense style, with a shell
as the emergency exit. The menu must work without network, without Docker and
without the thermoctl agent running.

Nothing here mocks the menu: `image/common/console/thermoctl-console.sh` runs
under a real `bash` on a real pty, keystrokes go in as typed, and the screen
text comes back out. Only the system tools it calls (nmcli, systemctl, docker,
journalctl, ip, df, ...) are stubs that record their argv and print canned
output -- this suite never touches the host's Docker, network or services.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_image_technician_access import _install, _pi_boot_files

REPO_ROOT = Path(__file__).resolve().parent.parent
CONSOLE_DIR = REPO_ROOT / "image" / "common" / "console"
MENU = CONSOLE_DIR / "thermoctl-console.sh"
HOOK = CONSOLE_DIR / "thermoctl-console-profile.sh"
SUDOERS = CONSOLE_DIR / "thermoctl-console.sudoers"
PACKAGES_TXT = REPO_ROOT / "image" / "common" / "packages.txt"
BASH = shutil.which("bash") or "/bin/bash"

WIFI_PROFILE = "thermoctl-console-wifi"
FIRSTBOOT_WIFI_PROFILE = "thermoctl-firstboot-wifi"
PASSPHRASE = "correct-horse-battery"  # noqa: S105 -- test value, never a real credential

# Every tool the menu may call on a device. Each stub appends its argv to
# $STUB_LOG, prints the canned output stored under $STUB_OUT_DIR/<key> (key =
# "<name> <args>" with every character outside [A-Za-z0-9.-] replaced by "_")
# and returns the canned exit code from <key>.rc, or 1 if its name is listed in
# $STUB_FAIL, or 0.
STUB = """#!/bin/sh
name=$(basename "$0")
printf '%s' "$name" >> "$STUB_LOG"
for a in "$@"; do printf ' %s' "$a" >> "$STUB_LOG"; done
printf '\\n' >> "$STUB_LOG"
case " $STUB_FAIL " in
  *" $name "*) echo "$name: stub failure" >&2; exit 1 ;;
esac
key=$(printf '%s' "$name $*" | tr -c 'A-Za-z0-9.-' '_')
[ -f "$STUB_OUT_DIR/$key" ] && cat "$STUB_OUT_DIR/$key"
if [ -f "$STUB_OUT_DIR/$key.rc" ]; then exit "$(cat "$STUB_OUT_DIR/$key.rc")"; fi
exit 0
"""
STUB_NAMES = ("nmcli", "systemctl", "docker", "journalctl", "ip", "df")
# Only installed on request: they change how the script sees its own identity.
OPTIONAL_STUBS = ("id", "runuser", "sudo")


def _key(*words: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]", "_", " ".join(words))


class Console:
    """One run of a script on a pty, driven by typed keystrokes."""

    def __init__(self, tmp_path: Path, argv: list[str], *, stubs: tuple[str, ...] = ()) -> None:
        self.root = tmp_path / "root"
        self.root.mkdir(exist_ok=True)
        self.bin = tmp_path / "bin"
        self.bin.mkdir(exist_ok=True)
        self.out = tmp_path / "canned"
        self.out.mkdir(exist_ok=True)
        self.log = tmp_path / "stub.log"
        self.log.touch()
        for name in (*STUB_NAMES, *stubs):
            stub = self.bin / name
            stub.write_text(STUB, encoding="utf-8")
            stub.chmod(0o755)
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TERM": "dumb",
            "HOME": str(tmp_path),
            "LC_ALL": "C",
            "STUB_LOG": str(self.log),
            "STUB_OUT_DIR": str(self.out),
            "STUB_FAIL": "",
            "THERMOCTL_CONSOLE_ROOT": str(self.root),
        }
        self.argv = argv
        self.buf = ""
        self.pos = 0
        self.fd = -1
        self.pid = -1
        self.status: int | None = None

    # -- fixtures ----------------------------------------------------------

    def can(self, *words: str, out: str = "", rc: int | None = None) -> None:
        key = _key(*words)
        if out:
            (self.out / key).write_text(out, encoding="utf-8")
        if rc is not None:
            (self.out / f"{key}.rc").write_text(str(rc), encoding="utf-8")

    def put(self, relpath: str, text: str = "x\n") -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    # -- terminal ----------------------------------------------------------

    def start(self) -> Console:
        import pty

        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover -- child process, replaced by exec
            os.execvpe(self.argv[0], self.argv, self.env)  # noqa: S606 -- fixed argv
        self.pid, self.fd = pid, fd
        return self

    def _pump(self, timeout: float) -> bool:
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return False
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            return False  # Linux: EIO once the child closed the pty
        if not data:
            return False
        self.buf += data.decode("utf-8", "replace")
        return True

    def expect(self, needle: str, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
        while True:
            at = self.buf.find(needle, self.pos)
            if at >= 0:
                seen = self.buf[self.pos : at + len(needle)]
                self.pos = at + len(needle)
                return seen
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"timed out waiting for {needle!r}; screen so far:\n{self.buf}"
                )
            self._pump(0.2)

    def send(self, text: str) -> None:
        os.write(self.fd, text.encode())

    def type(self, *lines: str) -> None:
        for line in lines:
            self.send(line + "\n")

    def type_secret(self, text: str, timeout: float = 5) -> None:
        """Type into a no-echo prompt, but only once the program has really turned echo off."""
        import termios

        deadline = time.monotonic() + timeout
        while termios.tcgetattr(self.fd)[3] & termios.ECHO:
            if time.monotonic() > deadline:
                raise AssertionError("the prompt never turned terminal echo off")
            time.sleep(0.02)
        self.type(text)

    def finish(self, timeout: float = 10) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._pump(0.2)
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                while self._pump(0.1):
                    pass
                self.status = os.waitstatus_to_exitcode(status)
                return self.status
        raise AssertionError(f"process did not exit; screen:\n{self.buf}")

    def close(self) -> None:
        if self.status is None and self.pid > 0:
            try:
                os.kill(self.pid, signal.SIGKILL)  # our own child, by PID
                os.waitpid(self.pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    @property
    def screen(self) -> str:
        return self.buf


@pytest.fixture
def menu(tmp_path: Path):  # type: ignore[no-untyped-def]
    opened: list[Console] = []

    def make(*, stubs: tuple[str, ...] = ()) -> Console:
        console = Console(tmp_path, [BASH, str(MENU)], stubs=stubs)
        opened.append(console)
        return console

    yield make
    for console in opened:
        console.close()


def _agent_files(console: Console) -> dict[str, Path]:
    data = "var/lib/thermoctl-agent"
    return {
        "key": console.put(f"{data}/device_private_key.pem"),
        "token": console.put(f"{data}/agent_token"),
        "status": console.put(f"{data}/registration_status", "registered\n"),
        "pending": console.put(f"{data}/registration_pending", "{}\n"),
        "other": console.put(f"{data}/keep.txt"),
    }


# ---------------------------------------------------------------------------
# The menu itself
# ---------------------------------------------------------------------------


def test_menu_lists_every_entry_and_q_logs_out(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("thermoctl gateway console")
    for entry in (
        "1) Status",
        "2) Network",
        "3) Reset fleet pairing",
        "4) Restart services",
        "5) View logs",
        "6) Factory reset",
        "7) Reboot",
        "8) Power off",
        "0) Shell (emergency exit)",
        "q) Log out",
    ):
        console.expect(entry)
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0


def test_unknown_choice_is_refused_and_the_menu_comes_back(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type("42")
    console.expect("Unknown choice")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0
    assert console.calls() == []


def test_end_of_input_on_a_dropped_serial_line_ends_cleanly(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.send("\x04")  # EOF at an empty line: the terminal went away
    assert console.finish() == 0


def test_ctrl_c_does_not_end_the_console(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.send("\x03")
    console.expect("^C")
    time.sleep(0.3)  # the script must still be there to take the next key
    console.type("1")
    console.expect("--- Status ---")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0


# ---------------------------------------------------------------------------
# 1) Status
# ---------------------------------------------------------------------------


def test_status_reports_every_part(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.put("etc/os-release", 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n')
    console.put(
        "var/lib/thermoctl-watchdog/state.env", "desired=sha256:aaaa1111\nproven=sha256:bbbb2222\n"
    )
    console.put("var/lib/thermoctl-agent/device_private_key.pem")
    console.put("var/lib/thermoctl-agent/agent_token")
    console.put("var/lib/thermoctl-agent/registration_status", "registered\n")
    console.put("sys/class/thermal/thermal_zone0/temp", "47500\n")
    console.put("sys/class/udc/fe980000.usb/state")  # a board with a USB device port
    console.can("ip", "-brief", "address", out="eth0 UP 192.168.1.50/24\nwlan0 DOWN\n")
    console.can(
        "nmcli",
        "-t",
        "-f",
        "DEVICE,TYPE,STATE",
        "device",
        "status",
        out="eth0:ethernet:connected\nwlan0:wifi:disconnected\ncdc-wdm0:gsm:unavailable\n",
    )
    console.can("systemctl", "is-active", "thermoctl-watchdog", out="active\n")
    console.can("systemctl", "is-active", "chrony", out="active\n")
    console.can("systemctl", "is-active", "thermoctl-usb-dhcp", out="active\n")
    console.can(
        "docker",
        "ps",
        "--filter",
        "name=^thermoctl-agent$",
        "--format",
        "{{.Status}}",
        out="Up 3 hours (healthy)\n",
    )
    console.can(
        "df",
        "-h",
        "/",
        out="Filesystem Size Used Avail Use% Mounted on\n/dev/root 29G 4.1G 24G 15% /\n",
    )
    console.start()
    console.expect("Choice: ")
    console.type("1")
    screen = console.expect("Choice: ")
    assert "Debian GNU/Linux 13 (trixie)" in screen
    assert "sha256:aaaa1111" in screen  # desired agent image
    assert "192.168.1.50/24" in screen
    assert "eth0" in screen and "connected" in screen
    assert "Up 3 hours (healthy)" in screen
    assert "registered" in screen  # fleet pairing, from the status file
    assert "47.5" in screen
    assert "24G" in screen
    # The address the technician's `ssh` goes to, and whether DHCP is serving.
    assert "ssh techniker@172.30.7.1 (DHCP: active)" in screen
    console.type("q")
    assert console.finish() == 0


def test_status_still_works_with_no_network_no_docker_and_no_agent(menu) -> None:  # type: ignore[no-untyped-def]
    """Emergency use: every tool fails, no state files exist."""
    console = menu()
    console.env["STUB_FAIL"] = "ip nmcli systemctl docker df"
    console.start()
    console.expect("Choice: ")
    console.type("1")
    screen = console.expect("Choice: ")
    assert screen.count("not available") >= 5
    assert "Traceback" not in screen
    console.type("q")
    assert console.finish() == 0


def test_status_says_when_the_device_is_not_paired(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type("1")
    screen = console.expect("Choice: ")
    assert "not paired" in screen
    assert "USB-C access" not in screen  # x86: no USB device port, no gadget, no SSH
    console.type("q")
    assert console.finish() == 0


# ---------------------------------------------------------------------------
# 2) Network
# ---------------------------------------------------------------------------


def _open_network(console: Console) -> None:
    console.expect("Choice: ")
    console.type("2")
    console.expect("Network")
    console.expect("Choice: ")


def test_network_overview_shows_the_connections(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "nmcli",
        "-t",
        "-f",
        "NAME,TYPE,DEVICE",
        "connection",
        "show",
        out="Wired connection 1:802-3-ethernet:eth0\n",
    )
    console.start()
    _open_network(console)
    console.type("1")
    assert "Wired connection 1" in console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0


def test_wifi_is_stored_as_a_new_profile_and_the_passphrase_is_not_echoed(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can("nmcli", "connection", "show", WIFI_PROFILE, rc=1)  # not there yet
    console.start()
    _open_network(console)
    console.type("2")
    console.expect("SSID: ")
    console.type("Haus Netz")
    console.expect("Passphrase: ")
    console.type_secret(PASSPHRASE)
    console.expect("Wi-Fi saved")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0
    assert PASSPHRASE not in console.screen
    adds = [c for c in console.calls() if c.startswith("nmcli connection add")]
    assert adds == [
        f"nmcli connection add type wifi ifname * con-name {WIFI_PROFILE} ssid Haus Netz "
        f"wifi-sec.key-mgmt wpa-psk wifi-sec.psk {PASSPHRASE} connection.autoconnect yes"
    ]


def test_wifi_profile_that_exists_is_modified_not_duplicated(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can("nmcli", "connection", "show", WIFI_PROFILE, rc=0)
    console.start()
    _open_network(console)
    console.type("2")
    console.expect("SSID: ")
    console.type("Haus")
    console.expect("Passphrase: ")
    console.type(PASSPHRASE)
    console.expect("Wi-Fi saved")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    calls = console.calls()
    assert not any(c.startswith("nmcli connection add") for c in calls)
    assert (
        f"nmcli connection modify {WIFI_PROFILE} 802-11-wireless.ssid Haus "
        f"wifi-sec.key-mgmt wpa-psk wifi-sec.psk {PASSPHRASE} connection.autoconnect yes" in calls
    )


@pytest.mark.parametrize(
    ("ssid", "passphrase", "complaint"),
    [
        ("", PASSPHRASE, "SSID must be 1 to 32"),
        ("x" * 33, PASSPHRASE, "SSID must be 1 to 32"),
        ("Haus", "short", "8 to 63"),
        ("Haus", "y" * 64 + "z", "8 to 63"),
    ],
)
def test_wifi_input_that_wpa_cannot_carry_is_refused(menu, ssid, passphrase, complaint) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    _open_network(console)
    console.type("2")
    console.expect("SSID: ")
    console.type(ssid)
    if ssid and len(ssid) <= 32:
        console.expect("Passphrase: ")
        console.type(passphrase)
    console.expect(complaint)
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert not any("wifi-sec.psk" in c for c in console.calls())


def test_lan_gets_a_static_address(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "nmcli",
        "-t",
        "-f",
        "NAME,TYPE",
        "connection",
        "show",
        out=f"{WIFI_PROFILE}:802-11-wireless\nWired connection 1:802-3-ethernet\n",
    )
    console.start()
    _open_network(console)
    console.type("3")
    console.expect("Address/prefix")
    console.type("192.168.1.50/24")
    console.expect("Gateway")
    console.type("192.168.1.1")
    console.expect("DNS server")
    console.type("192.168.1.1")
    console.expect("Static address applied")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    calls = console.calls()
    assert (
        "nmcli connection modify Wired connection 1 ipv4.method manual "
        "ipv4.addresses 192.168.1.50/24 ipv4.gateway 192.168.1.1 ipv4.dns 192.168.1.1"
    ) in calls
    assert "nmcli connection up Wired connection 1" in calls


@pytest.mark.parametrize(
    "bad", ["abc", "10.0.0.1", "999.1.1.1/24", "10.0.0.1/33", "10.0.0.1/24; reboot"]
)
def test_static_address_that_is_not_an_address_is_refused(menu, bad) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "nmcli",
        "-t",
        "-f",
        "NAME,TYPE",
        "connection",
        "show",
        out="Wired connection 1:802-3-ethernet\n",
    )
    console.start()
    _open_network(console)
    console.type("3")
    console.expect("Address/prefix")
    console.type(bad)
    console.expect("not a valid IPv4 address")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert not any("ipv4." in c for c in console.calls())


def test_lan_goes_back_to_dhcp_and_drops_the_static_values(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "nmcli",
        "-t",
        "-f",
        "NAME,TYPE",
        "connection",
        "show",
        out="Wired connection 1:802-3-ethernet\n",
    )
    console.start()
    _open_network(console)
    console.type("4")
    console.expect("DHCP applied")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert (
        "nmcli connection modify Wired connection 1 ipv4.method auto "
        "ipv4.addresses  ipv4.gateway  ipv4.dns "
    ) in console.calls()


def test_lan_change_without_an_ethernet_profile_says_so(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "nmcli", "-t", "-f", "NAME,TYPE", "connection", "show", out="other:802-11-wireless\n"
    )
    console.start()
    _open_network(console)
    console.type("4")
    console.expect("No Ethernet connection profile")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert not any("ipv4." in c for c in console.calls())


# ---------------------------------------------------------------------------
# 3) Reset fleet pairing
# ---------------------------------------------------------------------------


def test_reset_pairing_needs_the_typed_word_and_changes_nothing_otherwise(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("3")
    console.expect("Type RESET")
    console.type("reset")
    console.expect("Cancelled")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert all(path.exists() for path in files.values())
    assert console.calls() == []


def test_reset_pairing_stops_the_agent_and_removes_only_the_pairing_files(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("3")
    console.expect("Type RESET")
    console.type("RESET")
    console.expect("pairing removed")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert not files["key"].exists()
    assert not files["token"].exists()
    assert not files["status"].exists()
    assert files["other"].exists()
    assert console.calls() == ["docker stop thermoctl-agent"]


def test_reset_pairing_deletes_nothing_when_the_agent_cannot_be_stopped(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.env["STUB_FAIL"] = "docker"
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("3")
    console.expect("Type RESET")
    console.type("RESET")
    console.expect("could not stop the agent")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert all(path.exists() for path in files.values())


def test_reset_pairing_goes_ahead_when_the_agent_container_does_not_exist(menu) -> None:  # type: ignore[no-untyped-def]
    """`docker stop` fails for a missing container -- exactly when a reset is wanted."""
    console = menu()
    console.can("docker", "stop", "thermoctl-agent", rc=1)  # empty `docker ps -a`: no container
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("3")
    console.expect("Type RESET")
    console.type("RESET")
    console.expect("pairing removed")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert not files["key"].exists()
    assert console.calls()[0] == "docker stop thermoctl-agent"
    assert console.calls()[1].startswith("docker ps -a --filter name=^thermoctl-agent$")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_pairing_that_cannot_be_removed_is_reported_not_claimed(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    files["key"].parent.chmod(0o500)  # rm cannot unlink here
    console.start()
    console.expect("Choice: ")
    console.type("3")
    console.expect("Type RESET")
    console.type("RESET")
    console.expect("could not remove the pairing files")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    files["key"].parent.chmod(0o700)
    assert "pairing removed" not in console.screen


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_factory_reset_does_not_reboot_after_a_failed_wipe(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    files["key"].parent.chmod(0o500)
    console.start()
    console.expect("Choice: ")
    console.type("6")
    console.expect("Type FACTORY-RESET")
    console.type("FACTORY-RESET")
    console.expect("could not empty the agent's data directory")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    files["key"].parent.chmod(0o700)
    assert "systemctl reboot" not in console.calls()


# ---------------------------------------------------------------------------
# 4) Restart services
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("1", "docker restart thermoctl-agent"),
        ("2", "systemctl restart thermoctl-watchdog"),
        ("3", "systemctl restart NetworkManager"),
        ("4", "systemctl restart chrony"),
        ("5", "docker restart thermoctl"),
    ],
)
def test_each_service_restarts_with_its_own_command(menu, choice, expected) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type("4")
    console.expect("Restart services")
    console.expect("Choice: ")
    console.type(choice)
    console.expect("restarted")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0
    assert console.calls() == [expected]


def test_a_failing_restart_is_reported_not_hidden(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.env["STUB_FAIL"] = "docker"
    console.start()
    console.expect("Choice: ")
    console.type("4")
    console.expect("Choice: ")
    console.type("1")
    console.expect("restart failed")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0


# ---------------------------------------------------------------------------
# 5) View logs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("1", "docker logs --tail 200 thermoctl-agent"),
        ("2", "journalctl --no-pager -n 200 -u thermoctl-watchdog"),
        ("3", "journalctl --no-pager -n 200"),
        ("4", "journalctl --no-pager -n 200 -u thermoctl-register"),
    ],
)
def test_logs_are_printed_without_a_pager(menu, choice, expected) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(*expected.split(), out="LOGLINE-ONE\n")
    console.start()
    console.expect("Choice: ")
    console.type("5")
    console.expect("View logs")
    console.expect("Choice: ")
    console.type(choice)
    console.expect("LOGLINE-ONE")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0
    assert console.calls() == [expected]


@pytest.mark.parametrize(
    ("log", "shown"),
    [
        ("noise\nEinmal-Token (60 Minuten): OLD-ONE\nEinmal-Token (60 Minuten): NEW-ONE\nnoise\n",
         "NEW-ONE"),
        ("noise\n", "Restart services"),
    ],
)  # fmt: skip
def test_the_heating_controllers_setup_code_is_shown(menu, log, shown) -> None:  # type: ignore[no-untyped-def]
    """thermoctl writes its one-time setup code only to its own log; without this
    entry nobody on site could finish its first setup."""
    console = menu()
    console.can("docker", "logs", "thermoctl", out=log)
    console.start()
    console.expect("Choice: ")
    console.type("5")
    console.expect("Choice: ")
    console.type("5")
    console.expect(shown)
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0
    assert "OLD-ONE" not in console.screen


def test_log_text_cannot_smuggle_terminal_escape_sequences(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.can(
        "docker", "logs", "--tail", "200", "thermoctl-agent", out="\x1b[31mRED\x1b]0;pwned\x07 ok\n"
    )
    console.start()
    console.expect("Choice: ")
    console.type("5")
    console.expect("Choice: ")
    console.type("1")
    console.expect("Choice: ")
    console.type("0")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert "RED" in console.screen
    assert "\x1b" not in console.screen.replace(
        "\x1b[", ""
    )  # no ESC the script did not print itself
    assert "\x07" not in console.screen
    assert "\x1b[31m" not in console.screen


# ---------------------------------------------------------------------------
# 6) Factory reset
# ---------------------------------------------------------------------------


def test_factory_reset_asks_for_the_word_and_otherwise_changes_nothing(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("6")
    console.expect("Type FACTORY-RESET")
    console.type("yes")
    console.expect("Cancelled")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert all(path.exists() for path in files.values())
    assert console.calls() == []


def test_factory_reset_wipes_the_agent_data_forgets_wifi_and_reboots(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    watchdog_state = console.put("var/lib/thermoctl-watchdog/state.env", "desired=sha256:aa\n")
    console.start()
    console.expect("Choice: ")
    console.type("6")
    console.expect("Type FACTORY-RESET")
    console.type("FACTORY-RESET")
    console.expect("Rebooting")
    console.finish()
    assert not any(path.exists() for path in files.values())
    assert (console.root / "var/lib/thermoctl-agent").is_dir()
    # The shipped fallback revision stays: without it the watchdog has nothing to run.
    assert watchdog_state.exists()
    assert console.calls() == [
        "docker stop thermoctl-agent",
        f"nmcli connection delete {WIFI_PROFILE}",
        f"nmcli connection delete {FIRSTBOOT_WIFI_PROFILE}",
        "systemctl reboot",
    ]


def test_factory_reset_refuses_to_wipe_while_the_agent_cannot_be_stopped(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    console.env["STUB_FAIL"] = "docker"
    files = _agent_files(console)
    console.start()
    console.expect("Choice: ")
    console.type("6")
    console.expect("Type FACTORY-RESET")
    console.type("FACTORY-RESET")
    console.expect("could not stop the agent")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert all(path.exists() for path in files.values())
    assert "systemctl reboot" not in console.calls()


# ---------------------------------------------------------------------------
# 7) Reboot, 8) Power off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("choice", ["7", "8"])
def test_reboot_and_power_off_wait_for_a_yes(menu, choice) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type(choice)
    console.expect("(yes/no)")
    console.type("no")
    console.expect("Cancelled")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    assert console.calls() == []


@pytest.mark.parametrize(
    ("choice", "command"), [("7", "systemctl reboot"), ("8", "systemctl poweroff")]
)
def test_reboot_and_power_off_run_after_yes_and_end_the_console(menu, choice, command) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type(choice)
    console.expect("(yes/no)")
    console.type("yes")
    assert console.finish() == 0
    assert console.calls() == [command]


# ---------------------------------------------------------------------------
# 0) Shell, the emergency exit
# ---------------------------------------------------------------------------


def test_shell_warns_and_a_no_goes_back_to_the_menu(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type("0")
    console.expect("WARNING")
    console.expect("(yes/no)")
    console.type("no")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0


def test_shell_opens_a_login_shell_that_does_not_start_the_menu_again(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu().start()
    console.expect("Choice: ")
    console.type("0")
    console.expect("(yes/no)")
    console.type("yes")
    console.send("echo ACTIVE=$THERMOCTL_CONSOLE_ACTIVE\n")
    console.expect("ACTIVE=1")
    console.send("exit\n")
    console.expect("Choice: ")  # back in the menu after the shell ends
    console.type("q")
    assert console.finish() == 0


def test_shell_without_sudo_user_as_root_still_is_not_a_root_shell(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu(stubs=("id", "runuser"))
    console.can("id", "-u", out="0\n")
    console.start()
    console.expect("Choice: ")
    console.type("0")
    console.expect("(yes/no)")
    console.type("yes")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    (call,) = [c for c in console.calls() if c.startswith("runuser")]
    assert call.startswith("runuser -u techniker -- env HOME=")
    assert "THERMOCTL_CONSOLE_ACTIVE=1 bash -l" in call


def test_shell_started_through_sudo_drops_back_to_the_technician(menu) -> None:  # type: ignore[no-untyped-def]
    """The menu runs as root (its actions need it); the shell must not."""
    console = menu(stubs=("id", "runuser"))
    console.can("id", "-u", out="0\n")
    console.env["SUDO_USER"] = "techniker"
    console.start()
    console.expect("Choice: ")
    console.type("0")
    console.expect("(yes/no)")
    console.type("yes")
    console.expect("Choice: ")
    console.type("q")
    console.finish()
    (call,) = [c for c in console.calls() if c.startswith("runuser")]
    # Own HOME/USER, not root's, and the menu's marker so /etc/profile.d stays quiet.
    assert call.startswith("runuser -u techniker -- env HOME=")
    assert "USER=techniker" in call and "THERMOCTL_CONSOLE_ACTIVE=1 bash -l" in call


# ---------------------------------------------------------------------------
# The login hook: who gets the menu, and when the shell must stay in charge
# ---------------------------------------------------------------------------


def _login_shell(
    menu,
    *,
    user: str = "techniker",
    sudo_fails: bool = False,  # type: ignore[no-untyped-def]
    bin_path: Path | None = MENU,
    active: bool = False,
) -> Console:
    console = menu(stubs=("id", "sudo"))
    console.can("id", "-un", out=f"{user}\n")
    # The stub sudo only has to behave like `sudo -n <command>`: run it.
    sudo = console.bin / "sudo"
    sudo.write_text(
        "#!/bin/sh\n" + ("exit 1\n" if sudo_fails else '[ "$1" = -n ] && shift\nexec "$@"\n'),
        encoding="utf-8",
    )
    if bin_path is not None:
        wrapper = console.bin / "thermoctl-console"
        wrapper.write_text(f'#!{BASH}\nexec {BASH} {bin_path} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        console.env["THERMOCTL_CONSOLE_BIN"] = str(wrapper)
    else:
        console.env["THERMOCTL_CONSOLE_BIN"] = str(console.root / "missing")
    if active:
        console.env["THERMOCTL_CONSOLE_ACTIVE"] = "1"
    console.argv = [BASH, "--noprofile", "--norc", "-i"]
    console.env["PS1"] = "SHELL> "
    return console.start()


def test_hook_hands_the_technician_login_to_the_menu_and_q_logs_out(menu) -> None:  # type: ignore[no-untyped-def]
    console = _login_shell(menu)
    console.expect("SHELL> ")
    console.type(f". {HOOK}")
    console.expect("Choice: ")
    console.type("q")
    assert console.finish() == 0  # the login shell ended with the menu


def test_hook_leaves_other_users_alone(menu) -> None:  # type: ignore[no-untyped-def]
    console = _login_shell(menu, user="someone")
    console.expect("SHELL> ")
    console.type(f". {HOOK}")
    console.type("echo HOOKDONE")
    console.expect("HOOKDONE")
    assert "Choice:" not in console.screen
    console.type("exit")
    console.finish()


def test_hook_does_not_start_a_menu_inside_the_menus_own_shell(menu) -> None:  # type: ignore[no-untyped-def]
    console = _login_shell(menu, active=True)
    console.expect("SHELL> ")
    console.type(f". {HOOK}")
    console.type("echo HOOKDONE")
    console.expect("HOOKDONE")
    assert "Choice:" not in console.screen
    console.type("exit")
    console.finish()


def test_hook_keeps_the_plain_shell_when_the_menu_is_missing(menu) -> None:  # type: ignore[no-untyped-def]
    console = _login_shell(menu, bin_path=None)
    console.expect("SHELL> ")
    console.type(f". {HOOK}")
    console.type("echo HOOKDONE")
    console.expect("HOOKDONE")
    assert "Choice:" not in console.screen
    console.type("exit")
    console.finish()


def test_hook_keeps_the_plain_shell_when_sudo_refuses(menu) -> None:  # type: ignore[no-untyped-def]
    """A broken sudoers must not lock the technician out of the emergency shell."""
    console = _login_shell(menu, sudo_fails=True)
    console.expect("SHELL> ")
    console.type(f". {HOOK}")
    console.expect("console menu unavailable")
    console.type("echo HOOKDONE")
    console.expect("HOOKDONE")
    console.type("exit")
    console.finish()


# ---------------------------------------------------------------------------
# The image installs it
# ---------------------------------------------------------------------------


def test_scripts_are_valid_bash_and_posix_sh() -> None:
    for script in (MENU, HOOK):
        subprocess.run([BASH, "-n", str(script)], check=True)  # noqa: S603
    sh = shutil.which("dash") or shutil.which("sh")
    assert sh
    subprocess.run([sh, "-n", str(HOOK)], check=True)  # noqa: S603 -- profile.d is read by any sh


def test_sudo_is_a_package_of_the_image() -> None:
    names = {
        line.strip()
        for line in PACKAGES_TXT.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "sudo" in names


def test_image_installs_menu_hook_and_a_sudoers_entry_for_that_one_command(tmp_path: Path) -> None:
    _pi_boot_files(tmp_path)
    result = _install(tmp_path)
    assert result.returncode == 0, result.stderr
    menu_bin = tmp_path / "usr/local/bin/thermoctl-console"
    hook = tmp_path / "etc/profile.d/thermoctl-console.sh"
    sudoers = tmp_path / "etc/sudoers.d/thermoctl-console"
    assert menu_bin.read_bytes() == MENU.read_bytes()
    assert stat.S_IMODE(menu_bin.stat().st_mode) == 0o755
    assert hook.read_bytes() == HOOK.read_bytes()
    assert stat.S_IMODE(hook.stat().st_mode) == 0o644
    # sudo ignores a sudoers file that is not 0440.
    assert stat.S_IMODE(sudoers.stat().st_mode) == 0o440
    rules = [
        line
        for line in sudoers.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    # Exactly one rule: the technician may run the menu, with no arguments,
    # and nothing else, as root.
    assert rules == ['techniker ALL=(root) NOPASSWD: /usr/local/bin/thermoctl-console ""']


@pytest.mark.skipif(shutil.which("visudo") is None, reason="visudo not installed here")
def test_the_shipped_sudoers_file_parses() -> None:
    subprocess.run(["visudo", "-cf", str(SUDOERS)], check=True)  # noqa: S603, S607


def test_development_vms_without_access_lockdown_get_no_console_menu(tmp_path: Path) -> None:
    _pi_boot_files(tmp_path)
    result = _install(tmp_path, "--no-access-lockdown")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "usr/local/bin/thermoctl-console").exists()
    assert not (tmp_path / "etc/profile.d/thermoctl-console.sh").exists()
    assert not (tmp_path / "etc/sudoers.d/thermoctl-console").exists()


def test_status_pairing_line_shows_the_status_and_no_file_headers(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    files = _agent_files(console)
    files["status"].write_text("status=registered\n")
    console.start().expect("Choice:")
    console.type("1")
    console.expect("Addresses:")
    assert "Fleet pairing:   paired (status=registered)" in console.screen
    assert "==>" not in console.screen


def test_reset_pairing_says_that_a_new_registration_file_is_needed(menu) -> None:  # type: ignore[no-untyped-def]
    console = menu()
    _agent_files(console)
    console.start().expect("Choice:")
    console.type("3")
    console.expect("RESET")
    assert "new registration file from Fleet" in " ".join(console.screen.split())
