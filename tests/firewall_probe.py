"""Packet probe for the gateway firewall, run as root inside a throwaway,
privileged Linux container by `tests/test_firewall_e2e.py` (card 79C4B820).

Stdlib only, because it runs on a bare `debian:13-slim` with `python3-minimal`.

Builds a network namespace `gw` (the gateway) with one veth link per uplink
-- `wlan0` (tenant Wi-Fi), `eth0` (Ethernet), `wwan0` (LTE) -- and one peer
namespace per link (the tenant's phone, a laptop on the cable, the provider).
The gateway listens on every port a probe aims at; each peer sends one packet
(UDP) or one connection (TCP) per probe, each carrying its own token. The
result is the set of tokens that reached a socket on the gateway.

Every probe runs twice: once without any ruleset, which must deliver every
single token (otherwise the harness itself drops something and a "blocked"
below would prove nothing), and once with the shipped
`/etc/thermoctl/nftables.conf` loaded into `gw`. Prints one JSON object:
`{"probes": {...}, "open": [...], "firewall": [...]}`.
"""

from __future__ import annotations

import json
import select
import socket
import struct
import subprocess
import sys
import time
from typing import Any

RULESET = "/etc/thermoctl/nftables.conf"
SELF = "/probe/firewall_probe.py"
PORTS_UDP = (5353, 5540, 8000)
PORTS_TCP = (5540, 22)
MDNS4 = "224.0.0.251"
MDNS6 = "ff02::fb"

# Per gateway link: its own subnet, so every source is on-link somewhere.
# `public4`/`gua6` are documentation ranges standing in for "not local":
# what a port forward or an open IPv6 firewall of the tenant's router would
# deliver from the internet.
LINKS: dict[str, dict[str, str]] = {
    "wlan0": {"n": "1"},
    "eth0": {"n": "2"},
    "wwan0": {"n": "3"},
}


def _addresses(n: str) -> dict[str, str]:
    return {
        "gw4": f"192.168.{n}.1",
        "private4": f"192.168.{n}.20",
        "private4_10": f"10.{n}.0.20",
        "linklocal4": f"169.254.{n}.20",
        "public4": f"198.51.100.{n}",
        "gw_ll6": f"fe80::{n}:1",
        "ll6": f"fe80::{n}:20",
        "gw_ula6": f"fd00:{n}::1",
        "ula6": f"fd00:{n}::20",
        "gua6": f"2001:db8:{n}::20",
        "gw_gua6": f"2001:db8:{n}::1",
    }


def _run(*command: str) -> None:
    subprocess.run(command, check=True)  # noqa: S603 -- fixed commands, test container


def _ns(ns: str, *command: str) -> None:
    _run("ip", "netns", "exec", ns, *command)


def setup() -> None:
    _run("ip", "netns", "add", "gw")
    for name in ("all", "default"):
        _ns("gw", "sysctl", "-qw", f"net.ipv4.conf.{name}.rp_filter=0")
        _ns("gw", "sysctl", "-qw", f"net.ipv6.conf.{name}.accept_dad=0")
    _ns("gw", "ip", "link", "set", "lo", "up")
    for link, spec in LINKS.items():
        a = _addresses(spec["n"])
        peer = f"peer_{link}"
        _run("ip", "netns", "add", peer)
        for name in ("all", "default"):
            _ns(peer, "sysctl", "-qw", f"net.ipv6.conf.{name}.accept_dad=0")
        # Created under neutral names: the container's own eth0 would clash.
        _run("ip", "link", "add", f"g{spec['n']}", "type", "veth", "peer", "name", f"p{spec['n']}")
        _run("ip", "link", "set", f"g{spec['n']}", "netns", "gw")
        _run("ip", "link", "set", f"p{spec['n']}", "netns", peer)
        _ns("gw", "ip", "link", "set", f"g{spec['n']}", "name", link)
        _ns(peer, "ip", "link", "set", f"p{spec['n']}", "name", "p0")
        _ns("gw", "sysctl", "-qw", f"net.ipv4.conf.{link}.rp_filter=0")
        _ns("gw", "ip", "link", "set", link, "up")
        _ns(peer, "ip", "link", "set", "lo", "up")
        _ns(peer, "ip", "link", "set", "p0", "up")
        _ns("gw", "ip", "addr", "add", f"{a['gw4']}/24", "dev", link)
        for key in ("gw_ll6", "gw_ula6", "gw_gua6"):
            _ns("gw", "ip", "-6", "addr", "add", f"{a[key]}/64", "dev", link, "nodad")
        # private4 shares the gateway's /24, so 192.168.n.255 is a real
        # broadcast for the peer; the other sources are extra /32s.
        _ns(peer, "ip", "addr", "add", f"{a['private4']}/24", "dev", "p0")
        for key in ("private4_10", "linklocal4", "public4"):
            _ns(peer, "ip", "addr", "add", f"{a[key]}/32", "dev", "p0")
        for key in ("ll6", "ula6", "gua6"):
            _ns(peer, "ip", "-6", "addr", "add", f"{a[key]}/128", "dev", "p0", "nodad")
        # Both sides route each other's addresses over this link, so no
        # reverse-path or missing-route drop can stand in for the firewall.
        _ns(peer, "ip", "route", "add", "224.0.0.0/4", "dev", "p0")
        _ns(peer, "ip", "-6", "route", "add", f"{a['gw_ula6']}/128", "dev", "p0")
        _ns(peer, "ip", "-6", "route", "add", f"{a['gw_gua6']}/128", "dev", "p0")
        for net in (f"10.{spec['n']}.0.0/16", f"169.254.{spec['n']}.0/24",
                    f"198.51.100.{spec['n']}/32"):
            _ns("gw", "ip", "route", "add", net, "dev", link)
        for net in (f"fd00:{spec['n']}::/64", f"2001:db8:{spec['n']}::/64"):
            _ns("gw", "ip", "-6", "route", "replace", net, "dev", link)


def probes() -> dict[str, dict[str, Any]]:
    """Every probe: link, protocol, family, source, destination, port."""
    result: dict[str, dict[str, Any]] = {}
    for link, spec in LINKS.items():
        a = _addresses(spec["n"])
        v4 = [("private4", a["private4"]), ("private4_10", a["private4_10"]),
              ("linklocal4", a["linklocal4"]), ("public4", a["public4"])]
        v6 = [("ll6", a["ll6"]), ("ula6", a["ula6"]), ("gua6", a["gua6"])]
        for port in PORTS_UDP:
            for kind, src in v4:
                result[f"{link}/udp4/{kind}/unicast/{port}"] = {
                    "link": link, "proto": "udp", "family": 4, "src": src,
                    "dst": a["gw4"], "port": port}
                result[f"{link}/udp4/{kind}/broadcast/{port}"] = {
                    "link": link, "proto": "udp", "family": 4, "src": src,
                    "dst": f"192.168.{spec['n']}.255", "port": port}
                result[f"{link}/udp4/{kind}/mdns-group/{port}"] = {
                    "link": link, "proto": "udp", "family": 4, "src": src,
                    "dst": MDNS4, "port": port}
            for kind, src in v6:
                dst = a["gw_ll6"] if kind == "ll6" else (
                    a["gw_ula6"] if kind == "ula6" else a["gw_gua6"])
                result[f"{link}/udp6/{kind}/unicast/{port}"] = {
                    "link": link, "proto": "udp", "family": 6, "src": src,
                    "dst": dst, "port": port}
                result[f"{link}/udp6/{kind}/mdns-group/{port}"] = {
                    "link": link, "proto": "udp", "family": 6, "src": src,
                    "dst": MDNS6, "port": port}
        for port in PORTS_TCP:
            result[f"{link}/tcp4/private4/unicast/{port}"] = {
                "link": link, "proto": "tcp", "family": 4, "src": a["private4"],
                "dst": a["gw4"], "port": port}
            result[f"{link}/tcp6/ll6/unicast/{port}"] = {
                "link": link, "proto": "tcp", "family": 6, "src": a["ll6"],
                "dst": a["gw_ll6"], "port": port}
    return result


# --- gateway side -------------------------------------------------------


def listen() -> None:
    """Runs in `gw`: collect tokens from every port until stdin closes,
    then print them as JSON."""
    links = list(LINKS)
    sockets: list[socket.socket] = []
    for port in PORTS_UDP:
        s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s4.bind(("0.0.0.0", port))  # noqa: S104 -- test namespace only
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s6.bind(("::", port))
        for link in links:
            index = socket.if_nametoindex(link)
            s4.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                          struct.pack("4s4si", socket.inet_aton(MDNS4),
                                      bytes(4), index))  # INADDR_ANY
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                          socket.inet_pton(socket.AF_INET6, MDNS6)
                          + struct.pack("@I", index))
        sockets += [s4, s6]
    for port in PORTS_TCP:
        t4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        t4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t4.bind(("0.0.0.0", port))  # noqa: S104 -- test namespace only
        t4.listen(64)
        t6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        t6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        t6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t6.bind(("::", port))
        t6.listen(64)
        sockets += [t4, t6]
    for s in sockets:
        s.setblocking(False)
    print("ready", flush=True)
    seen: set[str] = set()
    stop = False
    while not stop:
        ready, _, _ = select.select([*sockets, sys.stdin], [], [], 0.1)
        if sys.stdin in ready:
            stop = not sys.stdin.readline()
        for s in sockets:
            if s not in ready:
                continue
            if s.type == socket.SOCK_STREAM:
                conn, _ = s.accept()
                conn.settimeout(2)
                seen.add(conn.recv(256).decode())
                conn.close()
            else:
                seen.add(s.recv(256).decode())
    print(json.dumps(sorted(seen)), flush=True)


# --- peer side -----------------------------------------------------------


def send(probe_json: str) -> None:
    """Runs in a peer namespace: send one token for one probe."""
    probe = json.loads(probe_json)
    token = probe["token"]
    family = socket.AF_INET if probe["family"] == 4 else socket.AF_INET6
    index = socket.if_nametoindex("p0")
    if probe["proto"] == "tcp":
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(1.5)
        s.bind((probe["src"], 0) if family == socket.AF_INET else (probe["src"], 0, 0, index))
        target = ((probe["dst"], probe["port"]) if family == socket.AF_INET
                  else (probe["dst"], probe["port"], 0, index))
        try:
            s.connect(target)
            s.sendall(token.encode())
        except OSError:
            pass
        s.close()
        return
    s = socket.socket(family, socket.SOCK_DGRAM)
    if family == socket.AF_INET:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(probe["src"]))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"p0")
        s.bind((probe["src"], 0))
        s.sendto(token.encode(), (probe["dst"], probe["port"]))
    else:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)
        s.bind((probe["src"], 0, 0, index))
        s.sendto(token.encode(), (probe["dst"], probe["port"], 0, index))
    s.close()


# --- orchestration -------------------------------------------------------


def _round(all_probes: dict[str, dict[str, Any]], tag: str) -> list[str]:
    listener = subprocess.Popen(  # noqa: S603 -- fixed command, test container
        ["ip", "netns", "exec", "gw", sys.executable, SELF, "listen"],  # noqa: S607
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert listener.stdin is not None
    assert listener.stdout is not None
    assert listener.stdout.readline().strip() == "ready"
    senders = []
    for name, probe in all_probes.items():
        payload = json.dumps({**probe, "token": f"{tag}:{name}"})
        senders.append(subprocess.Popen(  # noqa: S603 -- fixed command, test container
            ["ip", "netns", "exec", f"peer_{probe['link']}",  # noqa: S607
             sys.executable, SELF, "send", payload]))
    for sender in senders:
        sender.wait(timeout=20)
    time.sleep(0.5)  # the last datagrams still in flight
    listener.stdin.close()
    received: list[str] = json.loads(listener.stdout.readline())
    listener.wait(timeout=30)
    return [token.split(":", 1)[1] for token in received if token.startswith(f"{tag}:")]


def main() -> None:
    setup()
    all_probes = probes()
    open_round = _round(all_probes, "open")
    _ns("gw", "nft", "-f", RULESET)
    firewall_round = _round(all_probes, "firewall")
    print(json.dumps({"probes": all_probes, "open": open_round, "firewall": firewall_round}))


if __name__ == "__main__":
    if sys.argv[1:2] == ["listen"]:
        listen()
    elif sys.argv[1:2] == ["send"]:
        send(sys.argv[2])
    else:
        main()
