"""The gateway firewall with real packets (card 79C4B820; owner decision
2026-12-04, question 7DECB3D1).

Loads the shipped `image/common/technician/nftables.conf` with the real `nft`
into a network namespace of a throwaway, privileged Debian 13 container and
sends real packets at it from three links: `wlan0` (tenant Wi-Fi), `eth0`
(Ethernet) and `wwan0` (LTE). See `tests/firewall_probe.py` for the setup.

Proven here: the only new door is mDNS (UDP 5353, multicast group and the
gateway's own address) and Matter (UDP 5540, the gateway's own address), only
on `wl*`, only from the local network -- IPv4 private and link-local, IPv6
link-local and ULA. A public IPv4 source (a port forward of the tenant's
router) and a global IPv6 source (an open IPv6 firewall) are dropped even on
Wi-Fi; LTE drops everything; Ethernet drops everything except the dongle link
(TCP 8883 and 8443 at 172.16.0.1 from the dongle 172.16.0.2 or the panel
network 172.20.0.0/28, card 5EEFBAB1); TCP 5540, SSH and any other port
stay closed; a broadcast to the Matter port is dropped. Each probe is first
sent without the ruleset and must arrive there, so a drop with the ruleset is
the firewall and not the harness.

Runs with `THERMOCTL_FIREWALL_E2E=1` and a Docker daemon that allows
`--privileged` (CI job `firewall-e2e`, or locally Docker Desktop).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("THERMOCTL_FIREWALL_E2E") != "1",
    reason="needs THERMOCTL_FIREWALL_E2E=1 and Docker with --privileged (CI job firewall-e2e)",
)

REPO_ROOT = Path(__file__).resolve().parent.parent
RULESET = REPO_ROOT / "image" / "common" / "technician" / "nftables.conf"
PROBE = Path(__file__).resolve().parent / "firewall_probe.py"
IMAGE = "debian:13-slim"

LOCAL_SOURCES = {"private4", "private4_10", "linklocal4", "ll6", "ula6"}


DONGLE_LINK_SOURCES = {"dongle", "panel", "panel_edge"}
DONGLE_LINK_PORTS = {8883, 8443}


def _expected_with_firewall(name: str, probe: dict[str, Any]) -> bool:
    """The rule as decided, written independently of the ruleset."""
    _, _, kind, target, _ = name.split("/")
    if probe["link"] == "eth0":
        # Owner choice 2026-12-05 (specification 19.3): the Ethernet socket
        # is the dongle link. The dongle (or, if it routes, a panel behind
        # it) reaches the panel MQTT listener and the kiosk port at
        # 172.16.0.1 over TCP; nothing else.
        return bool(
            probe["proto"] == "tcp" and kind in DONGLE_LINK_SOURCES
            and target == "unicast" and probe["port"] in DONGLE_LINK_PORTS
        )
    if probe["proto"] in {"igmp", "mld"}:
        # The router's membership queries, so mDNS keeps flowing.
        return bool(probe["link"] == "wlan0")
    if probe["link"] != "wlan0" or probe["proto"] != "udp" or kind not in LOCAL_SOURCES:
        return False
    if probe["port"] == 5353:
        return target in {"unicast", "mdns-group"}
    if probe["port"] == 5540:
        return target == "unicast"
    return False


@pytest.fixture(scope="module")
def result() -> dict[str, Any]:
    docker = shutil.which("docker")
    assert docker, "THERMOCTL_FIREWALL_E2E=1 but no docker on PATH"
    script = (
        "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null"
        " && apt-get install -y -qq --no-install-recommends nftables iproute2 procps python3"
        " >/dev/null && python3 /probe/firewall_probe.py"
    )
    run = subprocess.run(  # noqa: S603 -- fixed command
        [
            docker, "run", "--rm", "--privileged",
            "-v", f"{PROBE}:/probe/firewall_probe.py:ro",
            "-v", f"{RULESET}:/etc/thermoctl/nftables.conf:ro",
            IMAGE, "sh", "-c", script,
        ],
        capture_output=True, text=True, timeout=600,
    )
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-4000:]
    parsed: dict[str, Any] = json.loads(run.stdout.strip().splitlines()[-1])
    return parsed


def test_without_ruleset_every_probe_arrives(result: dict[str, Any]) -> None:
    # The control: if the harness itself lost a packet, a "dropped" below
    # would prove nothing.
    assert set(result["open"]) == set(result["probes"])
    assert len(result["probes"]) > 100


def test_ruleset_opens_only_mdns_and_matter_on_wifi_from_the_local_network(
    result: dict[str, Any],
) -> None:
    expected = {
        name for name, probe in result["probes"].items()
        if _expected_with_firewall(name, probe)
    }
    got = set(result["firewall"])
    assert got - expected == set(), "opened beyond the decision"
    assert expected - got == set(), "mDNS/Matter still blocked on Wi-Fi"


def test_lte_accepts_nothing(result: dict[str, Any]) -> None:
    assert [name for name in result["firewall"] if name.startswith("wwan0/")] == []


def test_ethernet_socket_opens_only_the_two_panel_ports_for_the_dongle_link(
    result: dict[str, Any],
) -> None:
    got = {name for name in result["firewall"] if name.startswith("eth0/")}
    assert got == {
        f"eth0/tcp4/{kind}/unicast/{port}"
        for kind in sorted(DONGLE_LINK_SOURCES) for port in sorted(DONGLE_LINK_PORTS)
    }


def test_ethernet_drops_a_stranger_on_the_cable_and_the_dongle_at_other_ports(
    result: dict[str, Any],
) -> None:
    # A laptop in the Ethernet socket (any address in the link range, any
    # LAN address) gets nothing, not even the two panel ports; the dongle
    # gets nothing at the gateway's other address or on other ports, and no UDP.
    arrived_without = set(result["open"])
    for name in (
        "eth0/tcp4/neighbor/unicast/8883", "eth0/tcp4/neighbor/unicast/8443",
        "eth0/tcp4/panel_out/unicast/8883", "eth0/tcp4/panel_wide/unicast/8443",
        "eth0/tcp4/private4/unicast/8883", "eth0/tcp4/dongle/other-dst/8883",
        "eth0/tcp4/dongle/unicast/22", "eth0/tcp4/dongle/unicast/5540",
        "eth0/udp4/dongle/unicast/8883", "eth0/udp4/dongle/unicast/5540",
    ):
        assert name in arrived_without, f"harness lost {name}"
        assert name not in result["firewall"], name


@pytest.mark.parametrize("kind", ["public4", "gua6"])
def test_wifi_drops_sources_from_outside_the_local_network(
    result: dict[str, Any], kind: str,
) -> None:
    hits = [name for name in result["firewall"] if f"/{kind}/" in name]
    assert hits == []
    # The same sources did reach the gateway without the ruleset.
    assert any(name.startswith("wlan0/") and f"/{kind}/" in name for name in result["open"])


def test_wifi_keeps_tcp_ssh_and_other_ports_closed(result: dict[str, Any]) -> None:
    for name in result["firewall"]:
        if not name.startswith("wlan0/"):
            continue  # Ethernet: the dongle link, own test above
        assert "/tcp" not in name, name
        assert not name.endswith("/8000"), name
