"""The technician net with real packets: a laptop plugs in and gets in.

Runs the shipped gadget script, DHCP unit, firewall and sshd drop-in in a
throwaway, privileged Debian 13 container (`tests/technician_net_probe.py`). A
real DHCP client behind `tcgadget0` gets an address without gateway and DNS and
logs in with a technician certificate; clients behind `eth0` and `wlan0` get
neither a lease nor port 22.

Runs with `THERMOCTL_FIREWALL_E2E=1` and a Docker daemon that allows
`--privileged` (CI job `firewall-e2e`, or locally Docker Desktop).
"""

from __future__ import annotations

import ipaddress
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
TECHNICIAN = REPO_ROOT / "image" / "common" / "technician"
PROBE = Path(__file__).resolve().parent / "technician_net_probe.py"
IMAGE = "debian:13-slim"
NET = ipaddress.ip_network("172.30.7.0/28")


@pytest.fixture(scope="module")
def result() -> dict[str, Any]:
    docker = shutil.which("docker")
    assert docker, "THERMOCTL_FIREWALL_E2E=1 but no docker on PATH"
    script = (
        "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null"
        " && apt-get install -y -qq --no-install-recommends dnsmasq-base nftables iproute2"
        " busybox openssh-server openssh-client python3 >/dev/null"
        " && python3 /probe/technician_net_probe.py"
    )
    run = subprocess.run(  # noqa: S603 -- fixed command
        [
            docker, "run", "--rm", "--privileged",
            "-v", f"{PROBE}:/probe/technician_net_probe.py:ro",
            "-v", f"{TECHNICIAN}:/technician:ro",
            IMAGE, "sh", "-c", script,
        ],
        capture_output=True, text=True, timeout=600,
    )
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-4000:]
    parsed: dict[str, Any] = json.loads(run.stdout.strip().splitlines()[-1])
    return parsed


def test_laptop_gets_an_address_without_gateway_and_dns(result: dict[str, Any]) -> None:
    # The server started while no cable was plugged in.
    assert "NO-CARRIER" in result["gadget_without_cable"]
    lease = result["laptop"]
    assert lease, "no DHCP lease on tcgadget0"
    assert ipaddress.ip_address(lease["ip"]) in NET
    assert lease["mask"] == "28"
    assert lease["serverid"] == "172.30.7.1"
    assert "router" not in lease and "dns" not in lease
    assert "default" not in result["laptop_routes"]


def test_laptop_logs_in_over_ssh_with_the_leased_address(result: dict[str, Any]) -> None:
    assert result["ssh_login"] == "techniker"


def test_dhcp_answers_on_no_other_interface_even_without_the_firewall(
    result: dict[str, Any],
) -> None:
    assert "%tcgadget0:67" in result["sockets"]  # bound to the device by the kernel
    assert result["open_firewall"]["laptop"]
    assert result["open_firewall"]["lan"] is None
    assert result["open_firewall"]["wifi"] is None
    # Control: without the restriction those clients would have been served.
    assert result["control"]["lan"] and result["control"]["wifi"]
    assert result["uplink_leases"] == {"lan": None, "wifi": None}


def test_ssh_stays_on_the_gadget(result: dict[str, Any]) -> None:
    assert result["ssh_port_without_firewall"] == {"lan": True, "wifi": True}  # control
    assert result["ssh_port_with_firewall"] == {"lan": False, "wifi": False}
