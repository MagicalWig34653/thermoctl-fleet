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
from tests.test_swarm_scripts import (
    ANSWERS,
    BASH,
    SWARM,
    _calls,
    _ok,
    _rules,
    _run,
    _setup,
)

stub = test_swarm_scripts.stub  # the same stand-in host


def _script(env: dict[str, str]) -> Path:
    return Path(env["FLEET_FIREWALL_SBIN"]) / "thermoctl-fleet-firewall"


def _fw(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return _run("firewall.sh", env, *args)


def test_apply_lets_only_the_proxy_reach_the_published_port(stub: dict[str, str]) -> None:
    out = _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    calls = _calls(stub)
    rules = _rules(stub)
    assert "-A FLEET-FIREWALL -s 10.1.2.3 -j RETURN" in rules
    assert "-A FLEET-FIREWALL -j DROP" in rules
    assert ("-A DOCKER-USER -p tcp -m conntrack --ctorigdstport 28000 "
            "--ctdir ORIGINAL -j FLEET-FIREWALL") in rules
    assert "-A INPUT -p tcp --dport 28000 -j FLEET-FIREWALL" in rules
    # the proxy is an IPv4 address: IPv6 has no exception for it, but the port is closed there too
    assert "-A FLEET-FIREWALL -s 10.1.2.3 -j RETURN" not in _rules(stub, "ip6tables")
    assert "-A FLEET-FIREWALL -j DROP" in _rules(stub, "ip6tables")
    # this machine and its containers stay allowed
    for interface in ("lo", "docker0", "docker_gwbridge", "br-+"):
        assert f"-A FLEET-FIREWALL -i {interface} -j RETURN" in rules
    assert "28000" in out
    # kept across a reboot and a restart of Docker
    unit = Path(stub["FLEET_FIREWALL_UNITS"], "thermoctl-fleet-firewall.service").read_text()
    assert "PartOf=docker.service" in unit and f"ExecStart={_script(stub)}" in unit
    assert "systemctl enable thermoctl-fleet-firewall.service" in calls


def test_apply_takes_several_addresses_and_a_local_proxy(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3,2001:db8::5", "--port", "28000"))
    assert "-A FLEET-FIREWALL -s 2001:db8::5 -j RETURN" in _rules(stub, "ip6tables")
    _ok(_fw(stub, "apply", "--proxy", "lokal", "--port", "28000"))
    assert "-s " not in _script(stub).read_text()
    assert _fw(stub, "proxy").stdout.strip() == "lokal"


def test_a_second_apply_replaces_the_rule_instead_of_adding_one(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    _ok(_fw(stub, "apply", "--proxy", "10.9.9.9", "--port", "29000"))
    rules = _rules(stub)
    jumps = [line for line in rules if line.endswith("-j FLEET-FIREWALL")]
    assert len(jumps) == 2 and all("29000" in line for line in jumps)
    # one chain with the new address only, nothing left over from building it
    assert rules.count("-A FLEET-FIREWALL -j DROP") == 1
    assert not [line for line in rules if "10.1.2.3" in line or "-NEW" in line]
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
    ["apply", "--proxy", "1.2.3.4/00"], ["apply", "--proxy", "1.2.3.4/0.0.0.0,10.1.2.3"],
    ["apply", "--proxy", "10.1.2.3; rm -rf /"], ["apply", "--proxy", "10.1.2.3", "--port", "x"],
    ["wat"],
])
def test_bad_input_sets_no_rule(stub: dict[str, str], args: list[str]) -> None:
    result = _fw(stub, *args)
    assert result.returncode != 0
    assert not [c for c in _calls(stub) if "-j " in c] if (Path(stub["STUB"]) / "calls.log").exists(
    ) else True


@pytest.mark.parametrize("proxy", ["1.2.3.400", "10.9.9.9,1.2.3.400", "2001:db8::5,1.2.3.400"])
def test_a_failed_apply_leaves_the_old_rule_in_force(stub: dict[str, str], proxy: str) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    before = {tool: _rules(stub, tool) for tool in ("iptables", "ip6tables")}
    installed = _script(stub).read_text()
    result = _fw(stub, "apply", "--proxy", proxy, "--port", "29000")
    assert result.returncode != 0 and "bisherige Regel bleibt" in result.stderr
    for tool, rules in before.items():
        # everything that was there still is; a half-built chain has no jump into it
        after = _rules(stub, tool)
        assert [line for line in after if "-NEW" not in line] == rules
        assert not [line for line in after if line.endswith("-NEW")]
    # nor does the broken rule come back after a reboot
    assert _script(stub).read_text() == installed
    assert _fw(stub, "proxy").stdout.strip() == "10.1.2.3"
    _ok(_fw(stub, "apply", "--proxy", "10.9.9.9", "--port", "28000"))
    assert not [line for line in _rules(stub) if "-NEW" in line]


def test_a_hook_that_fails_twice_never_opens_the_port(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    stub["STUB_INPUT_INSERT_FAILS"] = "1"
    for _ in range(2):
        assert _fw(stub, "apply", "--proxy", "10.9.9.9", "--port", "28000").returncode != 0
        rules = _rules(stub)
        jumps = [line for line in rules if line.startswith("-A INPUT -p tcp --dport 28000 -j ")]
        assert any(f"-A {line.split()[-1]} -j DROP" in rules for line in jumps), rules
    stub.pop("STUB_INPUT_INSERT_FAILS")
    _ok(_fw(stub, "apply", "--proxy", "10.9.9.9", "--port", "29000"))
    jumps = [line for line in _rules(stub) if "-j FLEET-FIREWALL" in line]
    assert len(jumps) == 2 and all("29000" in line and "-NEW" not in line for line in jumps)


def test_apply_closes_two_ports_while_the_port_changes(stub: dict[str, str]) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000,29000"))
    for port in ("28000", "29000"):
        assert f"-A INPUT -p tcp --dport {port} -j FLEET-FIREWALL" in _rules(stub)
    assert _fw(stub, "port").stdout.strip() == "28000,29000"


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


def test_setup_goes_back_to_the_earlier_rule_when_the_new_proxy_is_shut_out(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    stub["STUB_PUBLIC_DIES_WITH_PROXY"] = "10.9.9.9"
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\nFIREWALL_PROXY=10.9.9.9\n")
    out = _ok(result)
    assert "bisherige Regel" in out
    assert _fw(stub, "proxy").stdout.strip() == "10.1.2.3"
    assert "-A FLEET-FIREWALL -j DROP" in _rules(stub)
    assert "[x] Port 28000: die Firewall lässt nur den Reverse Proxy (10.1.2.3) durch." in out


def test_setup_never_removes_a_rule_from_an_earlier_run(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    stub["STUB_PUBLIC_ANSWERS_ONCE"] = "1"
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\n")
    out = _ok(result)
    assert "bisherige Regel" in out and "Regel wieder entfernt" not in out
    assert _fw(stub, "proxy").stdout.strip() == "10.1.2.3"
    assert "-A FLEET-FIREWALL -j DROP" in _rules(stub)


def _assert_still_closed_and_said_so(stub: dict[str, str], out: str) -> None:
    assert "für alle offen" not in out and "Keine Regel gesetzt" not in out
    assert "bisherige Regel (10.1.2.3) bleibt in Kraft" in out
    assert "[x] Port 28000: die Firewall lässt nur den Reverse Proxy (10.1.2.3) durch." in out
    assert _fw(stub, "proxy").stdout.strip() == "10.1.2.3"


@pytest.mark.parametrize("answer", ["1.2.3.400", ""])
def test_setup_does_not_call_the_port_open_while_the_earlier_rule_holds(
    stub: dict[str, str], tmp_path: Path, answer: str
) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    result, _ = _setup(stub, tmp_path, ANSWERS + f"DB_PASSWORD=x\nFIREWALL_PROXY={answer}\n")
    _assert_still_closed_and_said_so(stub, _ok(result))


def test_setup_says_the_earlier_rule_holds_when_the_operator_declines_the_new_one(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    out = _interactive(stub, tmp_path, "\nn\n\n",
                       INTERACTIVE_ANSWERS + "FIREWALL_PROXY=10.9.9.9\n")
    _assert_still_closed_and_said_so(stub, out)


def test_setup_does_not_call_the_port_closed_when_the_earlier_rule_is_not_active(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _ok(_fw(stub, "apply", "--proxy", "10.1.2.3", "--port", "28000"))
    (Path(stub["STUB"]) / "jumps_iptables").write_text("")  # e.g. a reboot without systemd
    result, _ = _setup(stub, tmp_path, ANSWERS + "DB_PASSWORD=x\nFIREWALL_PROXY=\n")
    out = _ok(result)
    assert "[x] Port 28000" not in out and "bleibt in Kraft" not in out
    assert "nicht als aktiv bestätigen" in out and "firewall.sh status" in out


def test_setup_leaves_the_port_open_when_the_operator_says_no(
    stub: dict[str, str], tmp_path: Path
) -> None:
    out = _interactive(stub, tmp_path, "\n10.1.2.3\nn\n", INTERACTIVE_ANSWERS)
    assert not _script(stub).exists()
    assert "Port 28000 ist noch für alle offen" in out
