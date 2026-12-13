"""`deploy/swarm/firewall.sh` and the firewall step of `setup.sh` against stand-in `iptables`.

The rules themselves are sent real packets in `tests/test_swarm_firewall_e2e.py`.
"""

from __future__ import annotations

import os
import pty
import subprocess
from pathlib import Path

import pytest

from tests import test_swarm_scripts
from tests.test_swarm_scripts import ANSWERS, BASH, SWARM, _calls, _ok, _run, _setup

stub = test_swarm_scripts.stub  # the same stand-in host


def _script(env: dict[str, str]) -> Path:
    return Path(env["FLEET_FIREWALL_SBIN"]) / "thermoctl-fleet-firewall"


def _fw(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return _run("firewall.sh", env, *args)


def test_apply_lets_only_the_proxy_reach_the_published_port(stub: dict[str, str]) -> None:
    out = _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    calls = _calls(stub)
    assert "iptables -w -A FLEET-FIREWALL -s 10.1.2.3 -j RETURN" in calls
    assert "iptables -w -A FLEET-FIREWALL -j DROP" in calls
    assert ("iptables -w -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 28000 "
            "--ctdir ORIGINAL -j FLEET-FIREWALL") in calls
    assert "iptables -w -I INPUT -p tcp --dport 28000 -j FLEET-FIREWALL" in calls
    # the proxy is an IPv4 address: IPv6 has no exception for it, but the port is closed there too
    assert "ip6tables -w -A FLEET-FIREWALL -s 10.1.2.3 -j RETURN" not in calls
    assert "ip6tables -w -A FLEET-FIREWALL -j DROP" in calls
    # this machine and its containers stay allowed
    for interface in ("lo", "docker0", "docker_gwbridge", "br-+"):
        assert f"iptables -w -A FLEET-FIREWALL -i {interface} -j RETURN" in calls
    assert "28000" in out
    # kept across a reboot and a restart of Docker
    unit = Path(stub["FLEET_FIREWALL_UNITS"], "thermoctl-fleet-firewall.service").read_text()
    assert "PartOf=docker.service" in unit and f"ExecStart={_script(stub)}" in unit
    assert "systemctl enable thermoctl-fleet-firewall.service" in calls


def test_apply_takes_several_addresses_and_a_local_proxy(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3,2001:db8::5", "--port", "28000"))
    assert "ip6tables -w -A FLEET-FIREWALL -s 2001:db8::5 -j RETURN" in _calls(stub)
    _ok(_fw(stub, "apply", "--proxy", "lokal", "--port", "28000"))
    assert "-s " not in _script(stub).read_text()
    assert _fw(stub, "proxy").stdout.strip() == "lokal"


def test_a_second_apply_replaces_the_rule_instead_of_adding_one(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    _ok(_fw(stub, "apply", "--proxy", "10.9.9.9", "--port", "29000"))
    jumps = (Path(stub["STUB"]) / "jumps_iptables").read_text().splitlines()
    assert len(jumps) == 2 and all("29000" in line for line in jumps)
    assert _fw(stub, "proxy").stdout.strip() == "10.9.9.9"


def test_status_counts_what_was_turned_away_and_remove_opens_the_port(
    stub: dict[str, str],
) -> None:
    result = _fw(stub, "status")
    assert result.returncode == 1 and "keine Regel" in result.stdout
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    (Path(stub["STUB"]) / "dropped").write_text("3")
    out = _ok(_fw(stub, "status"))
    assert "10.1.2.3" in out and "abgewiesen: 6" in out  # IPv4 and IPv6 counter
    assert _fw(stub, "dropped").stdout.strip() == "6"
    _ok(_fw(stub, "remove"))
    assert not _script(stub).exists()
    assert not (Path(stub["STUB"]) / "jumps_iptables").read_text().strip()
    assert _fw(stub, "status").returncode == 1


@pytest.mark.parametrize("args", [
    ["apply"], ["apply", "--proxy", "proxy.example.org"], ["apply", "--proxy", "0.0.0.0/0"],
    ["apply", "--proxy", "10.1.2.3; rm -rf /"], ["apply", "--proxy", "10.1.2.3", "--port", "x"],
    ["wat"],
])
def test_bad_input_sets_no_rule(stub: dict[str, str], args: list[str]) -> None:
    result = _fw(stub, *args)
    assert result.returncode != 0
    assert not [c for c in _calls(stub) if "-j " in c] if (Path(stub["STUB"]) / "calls.log").exists(
    ) else True


def test_without_docker_chain_apply_says_so(stub: dict[str, str]) -> None:
    stub["STUB_NO_DOCKER_USER"] = "1"
    result = _fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000")
    assert result.returncode != 0 and "DOCKER-USER" in result.stderr


# --- the step in setup.sh -----------------------------------------------------


def test_setup_without_a_terminal_sets_the_rule_only_when_the_answers_name_the_proxy(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n")
    out = _ok(result)
    assert not [c for c in _calls(stub) if c.startswith("iptables")]
    assert "Port 28000 ist noch für alle offen" in out


def test_setup_without_a_terminal_sets_the_rule_the_answers_name(
    stub: dict[str, str], tmp_path: Path
) -> None:
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\nFIREWALL_PROXY=10.1.2.3\n")
    out = _ok(result)
    assert "[x] Port 28000: die Firewall lässt nur den Reverse Proxy (10.1.2.3) durch." in out
    assert "[ ] Von außen noch nicht geprüft" in out


def test_setup_takes_the_rule_back_when_the_proxy_is_shut_out(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_PUBLIC_DIES_WITH_RULE"] = "1"
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\nFIREWALL_PROXY=10.1.2.3\n")
    out = _ok(result)
    assert "Regel wieder entfernt" in out
    assert not _script(stub).exists()
    assert "Port 28000 ist noch für alle offen" in out


def _interactive(stub: dict[str, str], tmp_path: Path, typed: str, answers: str) -> str:
    stub["STUB_FRESH"] = "1"
    stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    answers_file = tmp_path / "answers"
    answers_file.write_text(answers)
    master, slave = pty.openpty()
    try:
        os.write(master, typed.encode())
        result = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, str(SWARM / "setup.sh"), "--env-file", str(tmp_path / "new.env"),
             "--answers-file", str(answers_file), "--stack", "t", "--tag", "sha-2222222",
             "--yes"],
            env=stub, stdin=slave, capture_output=True, text=True, check=False, timeout=120,
        )
    finally:
        os.close(master)
        os.close(slave)
    return _ok(result)


INTERACTIVE_ANSWERS = ANSWERS + "DB_PASSWORD=x\nFLEET_ALERT_SMTP_HOST=\nFIRST_ADMIN=\n"


def test_setup_asks_for_the_proxy_and_proves_the_block_from_outside(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # Typed: stack name, proxy address, yes, and Enter after the attempt from the other machine.
    stub["STUB_DROPPED_GROWS"] = "1"
    out = _interactive(stub, tmp_path, "\n10.1.2.3\nj\n\n", INTERACTIVE_ANSWERS)
    assert "curl -m 5 http://" in out
    assert "[x] Von außen geprüft" in out


def test_setup_does_not_claim_a_check_that_nobody_made(
    stub: dict[str, str], tmp_path: Path
) -> None:
    out = _interactive(stub, tmp_path, "\n10.1.2.3\nj\n\n", INTERACTIVE_ANSWERS)
    assert "Es kam kein Versuch an" in out
    assert "[ ] Von außen noch nicht geprüft" in out


def test_setup_leaves_the_port_open_when_the_operator_says_no(
    stub: dict[str, str], tmp_path: Path
) -> None:
    out = _interactive(stub, tmp_path, "\n10.1.2.3\nn\n", INTERACTIVE_ANSWERS)
    assert not _script(stub).exists()
    assert "Port 28000 ist noch für alle offen" in out
