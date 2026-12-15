"""`deploy/swarm/firewall.sh` with real packets on a throwaway Swarm.

A privileged `docker:dind` container is the server; it publishes a service on port 28000
through the routing mesh, like Fleet. Two other containers on the same network are the
reverse proxy and any other computer. Every check runs from outside the server.

Runs with `THERMOCTL_FIREWALL_E2E=1` and a Docker daemon that allows `--privileged`
(CI job `firewall-e2e`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("THERMOCTL_FIREWALL_E2E") != "1",
    reason="needs THERMOCTL_FIREWALL_E2E=1 and Docker with --privileged (CI job firewall-e2e)",
)

ROOT = Path(__file__).resolve().parent.parent
PORT = "28000"
NAME = f"fleet-fw-e2e-{os.getpid()}"
NET, SERVER, PROXY, OTHER = NAME, f"{NAME}-server", f"{NAME}-proxy", f"{NAME}-other"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    binary = shutil.which("docker") or "docker"
    result = subprocess.run(  # noqa: S603 -- fixed argument lists
        [binary, *args], capture_output=True, text=True, check=False, timeout=600)
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {result.stdout}{result.stderr}")
    return result


def on_server(command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return docker("exec", SERVER, "sh", "-c", command, check=check)


def reaches(client: str, port: str = PORT) -> bool:
    return docker("exec", client, "wget", "-q", "-T", "4", "-O", "-",
                  f"http://{SERVER}:{port}/healthz", check=False).returncode == 0


def address(container: str) -> str:
    return docker("inspect", "--format",
                  "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container
                  ).stdout.strip()


@pytest.fixture(scope="module")
def swarm() -> Iterator[None]:
    try:
        docker("network", "create", NET)
        docker("run", "-d", "--privileged", "--name", SERVER, "--network", NET,
               "-e", "DOCKER_TLS_CERTDIR=", "docker:29-dind")
        for client in (PROXY, OTHER):
            docker("run", "-d", "--name", client, "--network", NET, "alpine:3", "sleep", "900")
        for _ in range(60):
            if on_server("docker info >/dev/null 2>&1", check=False).returncode == 0:
                break
            time.sleep(1)
        on_server("apk add --no-cache bash >/dev/null")
        on_server("docker swarm init --advertise-addr eth0 >/dev/null")
        on_server("mkdir -p /srv && echo ok > /srv/healthz")
        on_server("docker service create --name web --publish 28000:80 "
                  "--mount type=bind,source=/srv,target=/www busybox:stable httpd -f -p 80 -h /www")
        for script in ("firewall.sh", "lib.sh", "secrets.sh"):
            docker("cp", str(ROOT / "deploy/swarm" / script), f"{SERVER}:/{script}")
        for _ in range(60):
            if reaches(OTHER):
                break
            time.sleep(1)
        yield
    finally:
        docker("rm", "-f", "-v", SERVER, PROXY, OTHER, check=False)
        docker("network", "rm", NET, check=False)


def firewall(args: str) -> str:
    return on_server(f"bash /firewall.sh {args}").stdout


def test_only_the_proxy_reaches_the_port_until_the_rule_is_removed(swarm: None) -> None:
    # control: without the rule both get through, so a later failure is the rule
    assert reaches(PROXY) and reaches(OTHER)

    firewall(f"apply --proxy {address(PROXY)} --port {PORT}")
    assert firewall("dropped").strip() == "0"
    assert reaches(PROXY)
    assert not reaches(OTHER)
    assert int(firewall("dropped")) > 0
    assert "abgewiesen" in firewall("status")
    # the server itself (health check of setup.sh) still gets through
    on_server(f"wget -q -T 4 -O - http://127.0.0.1:{PORT}/healthz")

    # running the installed script again (reboot, restart of Docker) keeps one rule
    on_server("/usr/local/sbin/thermoctl-fleet-firewall")
    jumps = on_server("iptables -S DOCKER-USER").stdout.count("FLEET-FIREWALL")
    assert jumps == 1
    assert reaches(PROXY) and not reaches(OTHER)

    # a proxy on this machine: nobody else at all
    firewall(f"apply --proxy lokal --port {PORT}")
    assert not reaches(PROXY) and not reaches(OTHER)

    firewall("remove")
    assert reaches(PROXY) and reaches(OTHER)


def follow(function: str, port: str) -> None:
    """What the rollout calls (`scripts/swarm-deploy.sh`, `update.sh`) when the port changed."""
    on_server(f"bash -euc 'die() {{ echo \"$*\" >&2; exit 1; }}; SCRIPT_DIR=/; . /lib.sh; "
              f"PUBLISHED_PORT={port}; {function}'")


def test_a_failed_apply_keeps_the_block(swarm: None) -> None:
    firewall(f"apply --proxy {address(PROXY)} --port {PORT}")
    broken = on_server(f"bash /firewall.sh apply --proxy 1.2.3.400 --port {PORT}", check=False)
    assert broken.returncode != 0
    assert reaches(PROXY)
    assert not reaches(OTHER)
    # and after a restart of Docker or a reboot
    on_server("/usr/local/sbin/thermoctl-fleet-firewall")
    assert reaches(PROXY) and not reaches(OTHER)
    firewall("remove")


def test_the_rule_follows_a_changed_port(swarm: None) -> None:
    firewall(f"apply --proxy {address(PROXY)} --port {PORT}")
    try:
        follow("firewall_widen", "29000")
        on_server("docker service update --publish-rm 28000 --publish-add 29000:80 web >/dev/null")
        for _ in range(60):
            if reaches(PROXY, "29000"):
                break
            time.sleep(1)
        assert reaches(PROXY, "29000")
        assert not reaches(OTHER, "29000")
        follow("firewall_narrow", "29000")
        assert reaches(PROXY, "29000") and not reaches(OTHER, "29000")
        assert firewall("port").strip() == "29000"
    finally:
        firewall("remove")
        on_server("docker service update --publish-rm 29000 --publish-add 28000:80 web >/dev/null")


def test_a_run_interrupted_between_the_hooks_is_finished_without_opening(swarm: None) -> None:
    firewall(f"apply --proxy {address(PROXY)} --port {PORT}")
    # the state a killed run leaves: the new chain is complete but hooked into DOCKER-USER only
    new = "FLEET-FIREWALL-NEW"
    on_server(f"iptables -N {new} && iptables -A {new} -s {address(PROXY)} -j RETURN && "
              f"iptables -A {new} -j DROP && iptables -I DOCKER-USER -p tcp -m conntrack "
              f"--ctorigdstport {PORT} --ctdir ORIGINAL -j {new}")
    on_server("/usr/local/sbin/thermoctl-fleet-firewall")
    rules = on_server("iptables -S").stdout
    assert new not in rules and rules.count("-j FLEET-FIREWALL\n") == 2
    assert reaches(PROXY) and not reaches(OTHER)
    firewall("remove")
