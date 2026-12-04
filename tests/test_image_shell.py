"""The restricted maintenance shell on the base station (owner decision
2026-12-03, question 9; card 068303EB; specification section 21.4).

Static checks of the shipped files plus a dry run of `install.sh`. They pin
what must not drift: an account without root and without the groups `docker`,
`adm` and `systemd-journal`; a sandbox in which tenant data, keys, Wi-Fi
profiles and the journal do not exist; no network; a local socket instead of a
port; sudo only for fixed helper commands. Whether the sandbox really holds is
proven on a real systemd in `tests/test_shell_e2e.py` (CI job `shell-e2e`).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SHELL_DIR = REPO_ROOT / "image" / "common" / "shell"
INSTALL_SH = REPO_ROOT / "image" / "common" / "install.sh"
COMPOSE = REPO_ROOT / "image" / "common" / "agent-compose.yml"
BASH = shutil.which("bash") or "/bin/bash"
ACCOUNT = "thermoctl-wartung"
SOCKET_DIR = "/run/thermoctl-shell"

# Everything with tenant data, keys or credentials on the gateway. The test
# below additionally derives every host directory the agent mounts, so a new
# data directory cannot be forgotten here silently.
SENSITIVE = (
    "/var/lib/thermoctl",  # thermoctl's database
    "/var/lib/zigbee2mqtt",  # Zigbee network key, device table
    "/var/lib/thermoctl-agent",  # device token, age identity, registration
    "/var/lib/docker",  # every container volume
    "/etc/NetworkManager/system-connections",  # Wi-Fi profiles with passwords
    "/var/lib/NetworkManager",
    "/var/log/journal",
    "/run/log/journal",
    "/boot/firmware",  # registration, recipients, emergency key hash
    "/etc/wireguard",
    "/etc/ssh",
    "/run/containerd",  # container configs with their environment
    "/run/docker",
    "/run/dbus/system_bus_socket",  # NetworkManager would answer with Wi-Fi names
    "/run/NetworkManager",
    "/run/wpa_supplicant",
)


def _directives(path: Path) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _, value = line.partition("=")
        result.setdefault(key.strip(), []).append(value.strip())
    return result


def _service() -> dict[str, list[str]]:
    return _directives(SHELL_DIR / "thermoctl-shell@.service")


def test_the_account_has_no_root_and_none_of_the_privileged_groups() -> None:
    lines = [
        line.split()
        for line in (SHELL_DIR / "sysusers-thermoctl-shell.conf").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    users = [fields for fields in lines if fields[0] == "u"]
    assert [fields[1] for fields in users] == [ACCOUNT]
    assert users[0][2] == "-"  # a fresh system uid, never 0
    assert users[0][-1] == "/usr/sbin/nologin"  # no login anywhere
    memberships = [fields for fields in lines if fields[0] == "m"]
    assert all(fields[1] != ACCOUNT for fields in memberships)

    service = _service()
    assert service["User"] == [ACCOUNT]
    assert service["Group"] == [ACCOUNT]
    assert "SupplementaryGroups" not in service
    assert "AmbientCapabilities" not in service
    assert "PermissionsStartOnly" not in service
    assert not any(value.startswith("+") or value.startswith("!") for value in service["ExecStart"])


def test_tenant_data_keys_wifi_and_journal_do_not_exist_for_the_shell() -> None:
    hidden = {
        value.lstrip("-") for entry in _service()["InaccessiblePaths"] for value in entry.split()
    }
    missing = [path for path in SENSITIVE if path not in hidden]
    assert missing == []

    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    mounted = {
        volume.split(":")[0]
        for service in compose["services"].values()
        for volume in service.get("volumes", [])
        if isinstance(volume, str) and volume.startswith(("/var/lib/", "/boot/"))
    }
    assert mounted, "agent-compose.yml mounts no host data directory any more?"
    uncovered = [
        path
        for path in mounted
        if not any(path == h or path.startswith(h.rstrip("/") + "/") for h in hidden)
    ]
    assert uncovered == []


def test_the_sandbox_has_no_network_no_home_and_ends_by_itself() -> None:
    service = _service()
    # Own network namespace: no connection, and no view of the host's neighbour
    # table, interfaces or Wi-Fi over netlink either (IPAddressDeny alone misses that).
    assert service["PrivateNetwork"] == ["yes"]
    assert "NetworkNamespacePath" not in service
    assert "JoinsNamespaceOf" not in service
    assert service["IPAddressDeny"] == ["any"]
    assert "IPAddressAllow" not in service
    assert service["ProtectHome"] == ["yes"]
    assert service["ProtectSystem"] == ["strict"]
    assert service["PrivateTmp"] == ["yes"]
    assert service["ProtectProc"] == ["invisible"]
    assert service["KillMode"] == ["control-group"]
    assert 0 < int(service["RuntimeMaxSec"][0]) <= 120
    assert service["StandardInput"] == ["socket"]
    assert service["StandardOutput"] == ["socket"]


def test_a_local_socket_for_the_agent_and_no_port() -> None:
    socket_unit = _directives(SHELL_DIR / "thermoctl-shell.socket")
    assert socket_unit["ListenStream"] == [f"{SOCKET_DIR}/shell.sock"]
    for key in ("ListenDatagram", "ListenSequentialPacket", "ListenNetlink", "ListenFIFO"):
        assert key not in socket_unit
    assert socket_unit["Accept"] == ["yes"]
    assert socket_unit["SocketUser"] == ["root"]
    assert socket_unit["SocketGroup"] == ["thermoctl-agent"]
    assert socket_unit["SocketMode"] == ["0660"]
    sysusers = (SHELL_DIR / "sysusers-thermoctl-shell.conf").read_text()
    # The agent container's own gid (docker/Dockerfile.agent), named on the host.
    assert re.search(r"^g\s+thermoctl-agent\s+10002\s*$", sysusers, re.MULTILINE)

    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    agent_volumes = compose["services"]["agent"]["volumes"]
    assert f"{SOCKET_DIR}:{SOCKET_DIR}" in agent_volumes


def test_sudo_allows_only_the_fixed_helper_commands() -> None:
    rules = [
        line.strip()
        for line in (SHELL_DIR / "thermoctl-shell.sudoers").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    grants = [rule for rule in rules if not rule.startswith("Defaults")]
    assert len(grants) == 1
    who, _, commands = grants[0].partition("NOPASSWD:")
    assert who.split() == [ACCOUNT, "ALL=(root)"]
    allowed = [command.strip() for command in commands.split(",")]
    assert allowed == ["/usr/local/bin/thermoctl-shell-hilfe dienste"]
    assert "*" not in grants[0]


def test_the_helper_knows_exactly_its_commands() -> None:
    helper = SHELL_DIR / "thermoctl-shell-hilfe"
    refused = subprocess.run(  # noqa: S603 -- the repository's own script
        [BASH, str(helper), "alles"], capture_output=True, text=True, check=False
    )
    assert refused.returncode == 64
    assert "dienste" in refused.stderr


def test_the_runner_refuses_a_bad_time_limit() -> None:
    for first_line in ("0", "61", "abc", ""):
        done = subprocess.run(  # noqa: S603 -- the repository's own script
            [BASH, str(SHELL_DIR / "thermoctl-shell-run")],
            input=f"{first_line}\nid\n",
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert done.returncode == 64, first_line
        assert "uid=" not in done.stdout


def test_install_sh_places_and_enables_the_shell(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603 -- fixed argument list
        [
            BASH,
            str(INSTALL_SH),
            "--root",
            str(tmp_path),
            "--arch",
            "arm64",
            "--skip-apt",
            "--skip-watchdog-build",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    expected = {
        "etc/systemd/system/thermoctl-shell.socket": 0o644,
        "etc/systemd/system/thermoctl-shell@.service": 0o644,
        "usr/local/bin/thermoctl-shell-run": 0o755,
        "usr/local/bin/thermoctl-shell-hilfe": 0o755,
        "etc/sudoers.d/thermoctl-shell": 0o440,
        "etc/sysusers.d/thermoctl-shell.conf": 0o644,
        "etc/tmpfiles.d/thermoctl-shell.conf": 0o644,
    }
    for relative, mode in expected.items():
        path = tmp_path / relative
        assert path.is_file(), relative
        assert path.stat().st_mode & 0o777 == mode, relative
    wants = tmp_path / "etc/systemd/system/sockets.target.wants/thermoctl-shell.socket"
    assert wants.is_symlink()
    assert str(wants.readlink()) == "/etc/systemd/system/thermoctl-shell.socket"
    tmpfiles = (tmp_path / "etc/tmpfiles.d/thermoctl-shell.conf").read_text()
    assert re.search(rf"^d\s+{SOCKET_DIR}\s", tmpfiles, re.MULTILINE)
