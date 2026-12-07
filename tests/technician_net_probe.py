"""Runs inside the throwaway container of `tests/test_technician_net_e2e.py`.

A network namespace `gw` plays the gateway with three links (`tcgadget0`,
`eth0`, `wlan0`), one namespace behind each. The shipped files do the work: the
gadget script sets the address (configfs and modprobe are stand-ins), the DHCP
unit's own `ExecStart` runs dnsmasq, `nftables.conf` is loaded with `nft`, and
sshd reads the shipped drop-in. Prints one JSON line.
"""

# ruff: noqa: S108, S603, S607 -- fixed commands and paths in a throwaway container

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

TECH = Path("/technician")
CONF = Path("/etc/thermoctl/dnsmasq-usb.conf")
LINKS = {"tcgadget0": "laptop", "eth0": "lan", "wlan0": "wifi"}
UDHCPC_SCRIPT = """#!/bin/sh
[ "$1" = bound ] || exit 0
env > "/tmp/lease-$interface-$(cat /tmp/peer)"
ip addr flush dev "$interface"
ip addr add "$ip/$mask" dev "$interface"
"""


def run(*argv: str, check: bool = True, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, check=check, capture_output=True, text=True, **kwargs)  # type: ignore[call-overload]


def ns(name: str, *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run("ip", "netns", "exec", name, *argv, check=check)


def lease(peer: str) -> dict[str, str] | None:
    """One real DHCP exchange from the client behind a link."""
    Path("/tmp/peer").write_text(peer)
    path = Path(f"/tmp/lease-usb0-{peer}")
    path.unlink(missing_ok=True)
    ns(peer, "ip", "addr", "flush", "dev", "usb0")
    ns(peer, "busybox", "udhcpc", "-i", "usb0", "-n", "-q", "-f", "-t", "3", "-T", "3",
       "-s", "/tmp/udhcpc.sh", check=False)
    if not path.exists():
        return None
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def dhcp_server(conf: Path | None = None) -> subprocess.Popen[bytes]:
    """The unit's ExecStart, optionally with another configuration (control)."""
    unit = (TECH / "thermoctl-usb-dhcp.service").read_text()
    exec_start = next(x for x in unit.splitlines() if x.startswith("ExecStart="))
    argv = shlex.split(exec_start.partition("=")[2])
    if conf is not None:
        argv = [f"--conf-file={conf}" if a.startswith("--conf-file=") else a for a in argv]
    server = subprocess.Popen(["ip", "netns", "exec", "gw", *argv])
    time.sleep(1)
    assert server.poll() is None, "dnsmasq did not start"
    return server


def stop(server: subprocess.Popen[bytes]) -> None:
    server.terminate()
    server.wait(10)


def tcp22(peer: str) -> bool:
    code = ("import socket;s=socket.socket();s.settimeout(2);"
            "s.connect(('172.30.7.1',22));print(s.recv(4))")
    return ns(peer, "python3", "-c", code, check=False).returncode == 0


def main() -> None:
    run("ip", "netns", "add", "gw")
    for gateway_link, peer in LINKS.items():
        run("ip", "netns", "add", peer)
        run("ip", "-n", "gw", "link", "add", gateway_link, "type", "veth",
            "peer", "name", "usb0", "netns", peer)
        ns("gw", "ip", "link", "set", gateway_link, "up")
        ns(peer, "ip", "link", "set", "usb0", "up")
    ns("gw", "ip", "link", "set", "lo", "up")

    # The shipped gadget script puts the address on tcgadget0.
    udc, configfs, stubs = Path("/tmp/udc"), Path("/tmp/configfs"), Path("/tmp/stubs")
    (udc / "fake.udc").mkdir(parents=True)
    configfs.mkdir()
    stubs.mkdir()
    (stubs / "modprobe").write_text("#!/bin/sh\n")
    (stubs / "modprobe").chmod(0o755)
    run("ip", "netns", "exec", "gw", "bash", str(TECH / "thermoctl-usb-gadget.sh"), env={
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "THERMOCTL_GADGET_CONFIGFS": str(configfs),
        "THERMOCTL_GADGET_UDC_DIR": str(udc),
    })

    Path("/tmp/udhcpc.sh").write_text(UDHCPC_SCRIPT)
    Path("/tmp/udhcpc.sh").chmod(0o755)
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text((TECH / "dnsmasq-usb.conf").read_text())
    Path("/run/thermoctl-usb-dhcp").mkdir(parents=True)

    out: dict[str, object] = {}

    # 1. No firewall, and the other links sit in the very same subnet, so only
    #    dnsmasq's own interface restriction keeps them without an answer.
    others = {"eth0": "172.30.7.13/28", "wlan0": "172.30.7.14/28"}
    for link, address in others.items():
        ns("gw", "ip", "addr", "add", address, "dev", link)
    server = dhcp_server()
    out["sockets"] = ns("gw", "ss", "-ulnpH").stdout
    out["open_firewall"] = {peer: lease(peer) for peer in LINKS.values()}
    stop(server)
    # Control: the same server without the restriction does answer there.
    unrestricted = Path("/tmp/unrestricted.conf")
    unrestricted.write_text("".join(
        line for line in CONF.read_text().splitlines(keepends=True)
        if not line.startswith(("interface=", "bind-interfaces"))
    ))
    server = dhcp_server(unrestricted)
    out["control"] = {peer: lease(peer) for peer in ("lan", "wifi")}
    stop(server)

    # 2. The device as shipped: own subnets on the uplinks, DHCP, sshd, firewall.
    for index, (link, address) in enumerate(others.items()):
        peer = LINKS[link]
        ns("gw", "ip", "addr", "del", address, "dev", link)
        ns("gw", "ip", "addr", "add", f"192.0.2.{index * 64 + 1}/26", "dev", link)
        ns(peer, "ip", "addr", "flush", "dev", "usb0")
        ns(peer, "ip", "addr", "add", f"192.0.2.{index * 64 + 2}/26", "dev", "usb0")
        ns(peer, "ip", "route", "add", "172.30.7.0/28", "via", f"192.0.2.{index * 64 + 1}")

    run("useradd", "-m", "-s", "/bin/sh", "-p", "*", "techniker")
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "/tmp/ca")
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", "/tmp/key")
    run("ssh-keygen", "-q", "-s", "/tmp/ca", "-I", "e2e", "-n", "techniker", "-V", "+1h",
        "/tmp/key.pub")
    Path("/etc/ssh/thermoctl-technician-ca.pub").write_text(Path("/tmp/ca.pub").read_text())
    Path("/etc/ssh/thermoctl-principals").mkdir()
    Path("/etc/ssh/thermoctl-principals/techniker").write_text("techniker\n")
    Path("/run/sshd").mkdir(exist_ok=True)
    Path("/tmp/sshd_config").write_text(
        (TECH / "sshd-technician.conf").read_text() + "\nHostKey /etc/ssh/ssh_host_ed25519_key\n"
    )
    run("ssh-keygen", "-A")
    # sshd daemonises; the container ends with the probe.
    ns("gw", "/usr/sbin/sshd", "-f", "/tmp/sshd_config", "-E", "/tmp/sshd.log")
    time.sleep(1)
    out["ssh_port_without_firewall"] = {peer: tcp22(peer) for peer in ("lan", "wifi")}

    ns("gw", "nft", "-f", str(TECH / "nftables.conf"))
    # As on a device booting without a cable: no carrier when dnsmasq starts.
    ns("laptop", "ip", "link", "set", "usb0", "down")
    out["gadget_without_cable"] = ns("gw", "ip", "-br", "link", "show", "tcgadget0").stdout
    server = dhcp_server()
    ns("laptop", "ip", "link", "set", "usb0", "up")
    out["laptop"] = lease("laptop")
    out["laptop_routes"] = ns("laptop", "ip", "route").stdout
    login = ns("laptop", "ssh", "-i", "/tmp/key", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null", "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=5", "techniker@172.30.7.1", "id -un", check=False)
    out["ssh_login"] = login.stdout.strip() or login.stderr
    out["ssh_port_with_firewall"] = {peer: tcp22(peer) for peer in ("lan", "wifi")}
    out["uplink_leases"] = {peer: lease(peer) for peer in ("lan", "wifi")}
    stop(server)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
