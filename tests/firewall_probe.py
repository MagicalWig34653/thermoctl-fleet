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
# 8883 and 8443 are the panel MQTT listener and the kiosk port (specification
# 19.3): the only doors on the dongle link of `eth0`.
PORTS_UDP = (5353, 5540, 8000, 8883, 8443)
PORTS_TCP = (5540, 22, 8883, 8443)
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

# The dongle link on `eth0` (specification 19.3): the gateway is 172.16.0.1/16,
# the dongle 172.16.0.2. `panel` is a wall panel the dongle routes (M4), from
# the planned panel network 172.20.0.0/28; `neighbor` is anything else on the
# cable, e.g. a laptop that someone plugs into the Ethernet socket.
DONGLE_LINK = {
    "gw": "172.16.0.1",
    "dongle": "172.16.0.2",
    "panel": "172.20.0.5",
    "neighbor": "172.16.0.77",
    # Edges of the panel network 172.20.0.0/28: .15 is the last address in it,
    # .16 the first outside, 172.20.1.5 a "widened /24" source.
    "panel_edge": "172.20.0.15",
    "panel_out": "172.20.0.16",
    "panel_wide": "172.20.1.5",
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


def _mac(n: str) -> str:
    return f"02:00:00:00:0{n}:01"


def _run(*command: str) -> None:
    subprocess.run(command, check=True)  # noqa: S603 -- fixed commands, test container


def _ns(ns: str, *command: str) -> None:
    _run("ip", "netns", "exec", ns, *command)


def setup() -> None:
    _run("ip", "netns", "add", "gw")
    for name in ("all", "default"):
        _ns("gw", "sysctl", "-qw", f"net.ipv4.conf.{name}.rp_filter=0")
        _ns("gw", "sysctl", "-qw", f"net.ipv6.conf.{name}.accept_dad=0")
        # Only the report at join time, no repeats: a membership report the
        # peer sees must then be the answer to its own query.
        for key in ("ipv4.conf.{}.igmpv2_unsolicited_report_interval",
                    "ipv4.conf.{}.igmpv3_unsolicited_report_interval",
                    "ipv6.conf.{}.mldv1_unsolicited_report_interval",
                    "ipv6.conf.{}.mldv2_unsolicited_report_interval"):
            _ns("gw", "sysctl", "-qw", f"net.{key.format(name)}=3600000")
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
        _ns("gw", "ip", "link", "set", link, "address", _mac(spec["n"]))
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
        if link == "eth0":
            _ns("gw", "ip", "addr", "add", f"{DONGLE_LINK['gw']}/16", "dev", link)
            _ns(peer, "ip", "addr", "add", f"{DONGLE_LINK['dongle']}/16", "dev", "p0")
            for key in ("panel", "neighbor", "panel_edge", "panel_out", "panel_wide"):
                _ns(peer, "ip", "addr", "add", f"{DONGLE_LINK[key]}/32", "dev", "p0")
            _ns("gw", "ip", "route", "add", "172.20.0.0/28", "dev", link)
            # So a reply to the out-of-range sources has a way back too: no
            # missing route may stand in for the firewall.
            for net in ("172.20.0.16/32", "172.20.1.0/24"):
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
        # A frame to the gateway's own MAC carrying a group or broadcast IP:
        # the link layer says "for this host", the IP destination does not.
        for port in (5353, 5540):
            for family, kind, target, dst in (
                (4, "private4", "l2uni-broadcast", f"192.168.{spec['n']}.255"),
                (4, "private4", "l2uni-limited", "255.255.255.255"),
                (4, "private4", "l2uni-allhosts", "224.0.0.1"),
                (6, "ll6", "l2uni-allnodes", "ff02::1"),
            ):
                result[f"{link}/udp{family}/{kind}/{target}/{port}"] = {
                    "link": link, "proto": "l2udp", "family": family, "src": a[kind],
                    "dst": dst, "port": port, "mac": _mac(spec["n"])}
        # The router's membership queries: the gateway must answer them for
        # the mDNS group, or a snooping access point stops sending it mDNS.
        result[f"{link}/igmp/private4/query/0"] = {
            "link": link, "proto": "igmp", "family": 4, "src": a["private4"],
            "dst": "224.0.0.1", "port": 0, "gw": a["gw4"]}
        result[f"{link}/mld/ll6/query/0"] = {
            "link": link, "proto": "mld", "family": 6, "src": a["ll6"],
            "dst": "ff02::1", "port": 0}
    # The dongle link: who may reach which port at 172.16.0.1, and what the
    # same sources get at the gateway's other address on the cable.
    a = _addresses(LINKS["eth0"]["n"])
    for kind in ("dongle", "panel", "neighbor", "panel_edge", "panel_out", "panel_wide"):
        for port in PORTS_TCP:
            result[f"eth0/tcp4/{kind}/unicast/{port}"] = {
                "link": "eth0", "proto": "tcp", "family": 4, "src": DONGLE_LINK[kind],
                "dst": DONGLE_LINK["gw"], "port": port}
        for port in PORTS_UDP:
            result[f"eth0/udp4/{kind}/unicast/{port}"] = {
                "link": "eth0", "proto": "udp", "family": 4, "src": DONGLE_LINK[kind],
                "dst": DONGLE_LINK["gw"], "port": port}
    for port in PORTS_TCP:
        result[f"eth0/tcp4/dongle/other-dst/{port}"] = {
            "link": "eth0", "proto": "tcp", "family": 4, "src": DONGLE_LINK["dongle"],
            "dst": a["gw4"], "port": port}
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


def _query(probe: dict[str, Any]) -> bool:
    """Send an IGMPv2 / MLDv1 general query like a router and wait for the
    gateway's v2/v1 report for the mDNS group (only an answer to a v2/v1
    query has that type; the gateway's own join reports are v3/v2)."""
    index = socket.if_nametoindex("p0")
    # A raw socket bound to an address only sees packets *to* that address;
    # the report goes to the group, so it is read on a second, unbound one.
    if probe["proto"] == "igmp":
        listen = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_IGMP)
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"p0")
        # The report goes to 224.0.0.251; the peer only receives it as a member.
        listen.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                          struct.pack("4s4si", socket.inet_aton(MDNS4), bytes(4), index))
        raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_IGMP)
        raw.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(probe["src"]))
        raw.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        # Without this the peer's own kernel hears the query and answers it
        # itself -- a report that never came from the gateway.
        raw.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        raw.bind((probe["src"], 0))
        body = struct.pack("!BBH4s", 0x11, 10, 0, bytes(4))  # max response 1 s
        raw.sendto(struct.pack("!BBH4s", 0x11, 10, _checksum(body), bytes(4)), (probe["dst"], 0))
        want = (0x16, socket.inet_aton(MDNS4))
        deadline = time.monotonic() + 4
        listen.settimeout(0.2)
        while time.monotonic() < deadline:
            try:
                packet = listen.recv(256)
            except TimeoutError:
                continue
            header = (packet[0] & 0x0F) * 4
            igmp = packet[header:header + 8]
            from_gateway = packet[12:16] == socket.inet_aton(probe["gw"])
            if from_gateway and len(igmp) == 8 and (igmp[0], igmp[4:8]) == want:
                return True
        return False
    listen6 = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
    listen6.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"p0")
    # The report goes to ff02::fb; the peer only receives it as a member.
    listen6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                       socket.inet_pton(socket.AF_INET6, MDNS6) + struct.pack("@I", index))
    raw6 = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
    raw6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)
    raw6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
    raw6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_LOOP, 0)  # as above
    # Linux ignores an MLD query without Router Alert (RFC 3810, 6.2):
    # hop-by-hop header with Router Alert (type 5, value 0) and PadN.
    raw6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_HOPOPTS, bytes([0, 0, 5, 2, 0, 0, 1, 0]))
    raw6.bind((probe["src"], 0, 0, index))
    # MLDv1 general query, max response delay 1000 ms; the kernel fills in
    # the ICMPv6 checksum.
    raw6.sendto(struct.pack("!BBHHH16s", 130, 0, 0, 1000, 0, bytes(16)),
                (probe["dst"], 0, 0, index))
    want6 = (131, socket.inet_pton(socket.AF_INET6, MDNS6))
    own = set(subprocess.run(  # noqa: S603 -- fixed command, test container
        ["ip", "-6", "-o", "addr", "show", "dev", "p0"],  # noqa: S607
        capture_output=True, text=True, check=True,
    ).stdout.split()) | {probe["src"]}
    own = {word.split("/")[0] for word in own}
    deadline = time.monotonic() + 4
    listen6.settimeout(0.2)
    while time.monotonic() < deadline:
        try:
            packet, sender = listen6.recvfrom(256)
        except TimeoutError:
            continue
        if sender[0].split("%")[0] in own:
            continue  # the peer's own report, not the gateway's
        if len(packet) >= 24 and (packet[0], packet[8:24]) == want6:
            return True
    return False


def _checksum(data: bytes) -> int:
    total: int = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def _send_to_mac(probe: dict[str, Any], token: str) -> None:
    """One UDP datagram with a hand-built IP header, so the link-layer
    destination can differ from what the IP destination would resolve to."""
    payload = token.encode()
    udp = struct.pack("!HHHH", 40000, probe["port"], 8 + len(payload), 0) + payload
    if probe["family"] == 4:
        addresses = socket.inet_aton(probe["src"]) + socket.inet_aton(probe["dst"])
        head = struct.pack("!BBHHHBBH", 0x45, 0, 20 + len(udp), 1, 0, 1, 17, 0)
        check = _checksum(head + addresses)
        packet = head[:10] + struct.pack("!H", check) + addresses + udp  # UDP sum 0: none
        ethertype = 0x0800
    else:
        addresses = (socket.inet_pton(socket.AF_INET6, probe["src"])
                     + socket.inet_pton(socket.AF_INET6, probe["dst"]))
        pseudo = addresses + struct.pack("!I3xB", len(udp), 17)
        check = _checksum(pseudo + udp + bytes(len(udp) % 2)) or 0xFFFF
        udp = udp[:6] + struct.pack("!H", check) + udp[8:]
        packet = struct.pack("!IHBB", 6 << 28, len(udp), 17, 1) + addresses + udp
        ethertype = 0x86DD
    s = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM)
    s.sendto(packet, ("p0", ethertype, 0, 0, bytes.fromhex(probe["mac"].replace(":", ""))))
    s.close()


def send(probe_json: str) -> None:
    """Runs in a peer namespace: send one token for one probe. A membership
    query has no socket on the gateway to land in; its token is printed
    here when the gateway answered."""
    probe = json.loads(probe_json)
    token = probe["token"]
    if probe["proto"] in {"igmp", "mld"}:
        if _query(probe):
            print(token, flush=True)
        return
    if probe["proto"] == "l2udp":
        _send_to_mac(probe, token)
        return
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
    time.sleep(1)  # the gateway's own join reports are out before any query
    senders = []
    for name, probe in all_probes.items():
        payload = json.dumps({**probe, "token": f"{tag}:{name}"})
        senders.append(subprocess.Popen(  # noqa: S603 -- fixed command, test container
            ["ip", "netns", "exec", f"peer_{probe['link']}",  # noqa: S607
             sys.executable, SELF, "send", payload], stdout=subprocess.PIPE, text=True))
    answered = [sender.communicate(timeout=20)[0].strip() for sender in senders]
    time.sleep(0.5)  # the last datagrams still in flight
    listener.stdin.close()
    received: list[str] = json.loads(listener.stdout.readline())
    received += [token for token in answered if token]
    listener.wait(timeout=30)
    return [token.split(":", 1)[1] for token in received if token.startswith(f"{tag}:")]


def teardown() -> None:
    for ns in ("gw", *(f"peer_{link}" for link in LINKS)):
        _run("ip", "netns", "del", ns)


def main() -> None:
    all_probes = probes()
    # Fresh namespaces per round: a v2/v1 query in the first round leaves the
    # gateway's kernel in IGMPv2/MLDv1 compatibility mode, and its join
    # reports in the second round would look like answers.
    setup()
    open_round = _round(all_probes, "open")
    teardown()
    setup()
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
