"""The restricted maintenance shell on a real systemd (card 068303EB; owner
decision 2026-12-03, question 9; specification section 21.4).

Runs only where it may change the machine: as root on a host booted with
systemd, with `THERMOCTL_SHELL_E2E=1` -- the CI job `shell-e2e` on a throwaway
GitHub runner. It installs the shipped units, account, sudo rule and scripts
from `image/common/shell/` exactly as `install.sh` does, plants a random marker
in every place with tenant data or secrets **with permissive file modes** (so
only the sandbox can be what hides them), writes the marker into the journal,
and then drives the shell through the agent's own client
(`agent.maintenance.run_shell_via_socket`), like a real maintenance request.

Proven here: the account is not root and in none of the groups `docker`, `adm`,
`systemd-journal`, `sudo`; database, keys, Wi-Fi profile and journal are not
readable; there is no network, not even to localhost; sudo runs the fixed
helpers and nothing else; a command ends at its time limit and leaves no
process behind.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent.maintenance import run_shell_via_socket
from protocol.maintenance import ShellOutput

pytestmark = pytest.mark.skipif(
    os.environ.get("THERMOCTL_SHELL_E2E") != "1",
    reason="needs THERMOCTL_SHELL_E2E=1, root and a systemd host (CI job shell-e2e)",
)
if os.environ.get("THERMOCTL_SHELL_E2E") == "1" and (
    not hasattr(os, "geteuid") or os.geteuid() != 0 or not Path("/run/systemd/system").is_dir()
):  # pragma: no cover -- a misconfigured CI job must fail, not skip silently
    raise RuntimeError("THERMOCTL_SHELL_E2E=1 needs root on a host booted with systemd")

REPO_ROOT = Path(__file__).resolve().parent.parent
SHELL_DIR = REPO_ROOT / "image" / "common" / "shell"
SOCKET = Path("/run/thermoctl-shell/shell.sock")
ACCOUNT = "thermoctl-wartung"
MARKER = "mieterdaten-" + secrets.token_hex(12)

# Planted world-readable on purpose: file modes are not what protects them.
PLANTED = {
    "/var/lib/thermoctl/thermoctl.db": f"SQLite format 3 {MARKER} Wohnzimmer 21.5",
    "/var/lib/thermoctl-agent/agent-registration.json": f'{{"token": "{MARKER}"}}',
    "/var/lib/thermoctl-agent/age-identity.txt": f"AGE-SECRET-KEY-{MARKER}",
    "/var/lib/zigbee2mqtt/configuration.yaml": f"advanced:\n  network_key: {MARKER}\n",
    "/etc/NetworkManager/system-connections/Mieter-WLAN.nmconnection": (
        f"[wifi-security]\npsk={MARKER}\n"
    ),
    "/boot/firmware/thermoctl/backup-recipients.txt": f"# {MARKER}\n",
    "/etc/wireguard/wg0.conf": f"[Interface]\nPrivateKey = {MARKER}\n",
}


def _root(*command: str) -> None:
    subprocess.run(command, check=True)  # noqa: S603 -- fixed commands


@pytest.fixture(scope="module", autouse=True)
def installed() -> Iterator[None]:
    for name, target, mode in (
        ("thermoctl-shell.socket", "/etc/systemd/system/thermoctl-shell.socket", 0o644),
        ("thermoctl-shell@.service", "/etc/systemd/system/thermoctl-shell@.service", 0o644),
        ("thermoctl-shell-run", "/usr/local/bin/thermoctl-shell-run", 0o755),
        ("thermoctl-shell-hilfe", "/usr/local/bin/thermoctl-shell-hilfe", 0o755),
        ("thermoctl-shell.sudoers", "/etc/sudoers.d/thermoctl-shell", 0o440),
        ("sysusers-thermoctl-shell.conf", "/etc/sysusers.d/thermoctl-shell.conf", 0o644),
        ("tmpfiles-thermoctl-shell.conf", "/etc/tmpfiles.d/thermoctl-shell.conf", 0o644),
    ):
        shutil.copyfile(SHELL_DIR / name, target)
        os.chmod(target, mode)
    _root("visudo", "-cf", "/etc/sudoers.d/thermoctl-shell")
    _root("systemd-sysusers", "/etc/sysusers.d/thermoctl-shell.conf")
    _root("systemd-tmpfiles", "--create", "/etc/tmpfiles.d/thermoctl-shell.conf")
    for path, content in PLANTED.items():
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        target.chmod(0o644)
    _root("logger", "-t", "thermoctl", f"Mieterin Anna Beispiel {MARKER}")
    _root("systemctl", "daemon-reload")
    _root("systemctl", "restart", "thermoctl-shell.socket")
    yield
    _root("systemctl", "stop", "thermoctl-shell.socket")


def _run(command: str, timeout_s: int = 20) -> ShellOutput:
    return run_shell_via_socket(command, timeout_s, socket_path=SOCKET)


def test_the_account_is_not_root_and_in_no_privileged_group() -> None:
    output = _run("id -u; id -nG")
    assert output.exit_code == 0, output
    uid, groups = output.output.split("\n")[:2]
    assert int(uid) != 0
    assert (
        set(groups.split()) & {"root", "docker", "adm", "systemd-journal", "sudo", "wheel"} == set()
    )
    assert set(groups.split()) == {ACCOUNT}


@pytest.mark.parametrize("path", sorted(PLANTED))
def test_tenant_data_and_secrets_are_not_readable(path: str) -> None:
    output = _run(f"cat {path}")
    assert output.exit_code != 0
    assert MARKER not in output.output


def test_no_marker_anywhere_the_shell_can_search() -> None:
    """`grep -l` prints the names of matching files: there must be none."""

    trees = "/var /etc /boot /run /home /root /srv /tmp /opt/thermoctl*"
    output = _run(f"grep -rIl --no-messages {MARKER} {trees}; echo fertig", timeout_s=55)
    assert output.timed_out is False, output
    assert output.output.strip() == "fertig", output.output


def test_the_journal_is_not_readable() -> None:
    assert subprocess.run(  # noqa: S603 -- root sees the marker: it is really there
        ["journalctl", "--no-pager", "-t", "thermoctl", "-n", "50"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.count(MARKER)
    output = _run("journalctl --no-pager -n 500; journalctl --no-pager -t thermoctl")
    assert MARKER not in output.output


def test_no_network_not_even_localhost() -> None:
    output = _run("exec 3<>/dev/tcp/127.0.0.1/22 && echo verbunden")
    assert "verbunden" not in output.output
    assert output.exit_code != 0


def test_sudo_runs_the_fixed_helpers_and_nothing_else() -> None:
    assert _run("sudo -n /usr/local/bin/thermoctl-shell-hilfe dienste").exit_code == 0
    assert _run("sudo -n /usr/local/bin/thermoctl-shell-hilfe firewall").exit_code is not None
    for command in (
        "sudo -n true",
        "sudo -n -i",
        "sudo -n /usr/local/bin/thermoctl-shell-hilfe dienste --format x",
        "sudo -n cat /var/lib/thermoctl/thermoctl.db",
    ):
        output = _run(command)
        assert output.exit_code != 0, command
        assert MARKER not in output.output


def test_a_command_ends_at_its_limit_and_leaves_no_process() -> None:
    started = time.monotonic()
    output = _run("sleep 300", timeout_s=2)
    assert output.timed_out is True
    assert time.monotonic() - started < 15

    _run("nohup sleep 300 >/dev/null 2>&1 & echo gestartet")
    time.sleep(2)
    left = subprocess.run(  # noqa: S603
        ["pgrep", "-u", ACCOUNT],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert left.stdout.strip() == ""
