"""The systemd side of thermoctl on the gateway (card 8ACFE50A). What the units
start is proven end to end in `tests/test_gateway_thermoctl_e2e.py`; this checks
the wiring the E2E test cannot see: names, order, timer, and that the device's
thermoctl secret stays out of the restricted shell's reach."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COMMON = REPO / "image" / "common"
UNITS = COMMON / "thermoctl"
INSTALL = (COMMON / "install.sh").read_text(encoding="utf-8")


def _unit(name: str) -> str:
    return (UNITS / name).read_text(encoding="utf-8")


def test_thermoctl_service_runs_the_installed_start_script_after_docker() -> None:
    unit = _unit("thermoctl.service")
    assert "ExecStart=/usr/local/bin/thermoctl-start\n" in unit
    assert "Requires=docker.service" in unit and "After=docker.service" in unit
    assert "Type=oneshot" in unit and "RemainAfterExit=yes" in unit
    assert '"$BIN_DIR/thermoctl-start"' in INSTALL
    assert "enable thermoctl.service" in INSTALL


def test_token_unit_runs_after_thermoctl_on_a_timer() -> None:
    service = _unit("thermoctl-agent-token.service")
    assert "ExecStart=/usr/local/bin/thermoctl-agent-token\n" in service
    assert re.search(r"^After=.*\bthermoctl\.service\b", service, re.MULTILINE)
    assert "TimeoutStartSec=" in service  # a hanging docker exec must not block the timer
    timer = _unit("thermoctl-agent-token.timer")
    # Repeating, not once: before thermoctl's setup there is nothing to issue,
    # and a revoked token must be replaced.
    assert "OnUnitActiveSec=10min" in timer and "OnBootSec=" in timer
    assert '"$BIN_DIR/thermoctl-agent-token"' in INSTALL
    assert "enable thermoctl-agent-token.timer" in INSTALL


def test_start_script_keeps_an_image_the_agent_swapped() -> None:
    # Section 13: the agent swaps thermoctl to a digest over the Engine API. A
    # plain `up` at the next boot would recreate it from the preloaded image.
    script = (UNITS / "thermoctl-start.sh").read_text(encoding="utf-8")
    assert "--no-recreate" in script and "--pull never" in script


def test_thermoctl_secret_is_out_of_the_restricted_shells_reach() -> None:
    script = (UNITS / "thermoctl-start.sh").read_text(encoding="utf-8")
    assert 'ENV_FILE="$ETC/thermoctl.env"' in script
    assert "ETC=/etc/thermoctl-agent" in script
    shell = (COMMON / "shell" / "thermoctl-shell@.service").read_text(encoding="utf-8")
    assert "-/etc/thermoctl-agent" in shell


def test_token_script_never_puts_the_token_on_a_command_line() -> None:
    # The token goes over stdin/stdout only: a command line is readable for
    # every process on the host (/proc/<pid>/cmdline).
    script = (UNITS / "thermoctl-agent-token.sh").read_text(encoding="utf-8")
    assert "docker exec -i -u thermoctl thermoctl python -c" in script
    assert '[("health.read", None)]' in script  # nothing but health.read


def test_token_script_reads_the_old_token_with_the_agents_rights() -> None:
    # The agent owns its directory and could put a symlink to any root file
    # there; read as root, its first bytes would go into thermoctl's container.
    script = (UNITS / "thermoctl-agent-token.sh").read_text(encoding="utf-8")
    assert 'setpriv --reuid="$AGENT_UID" --regid="$AGENT_UID" --clear-groups' in script
    assert 'head -c 512 "$TOKEN_FILE"' not in script


def test_start_script_lets_the_watchdog_read_the_env_file() -> None:
    # The watchdog runs `docker compose ... up agent` as thermoctl-watchdog with
    # group docker; compose parses every service's env_file, so a 0600 root file
    # would stop the agent swap. Group docker is root-equivalent anyway.
    script = (UNITS / "thermoctl-start.sh").read_text(encoding="utf-8")
    assert 'chown root:docker "$ENV_FILE"' in script
    assert 'chmod 0640 "$ENV_FILE"' in script


def test_token_script_never_chowns_inside_the_agents_directory() -> None:
    # The agent owns /var/lib/thermoctl-agent: a temp file there could be
    # swapped for a symlink before chown/chmod, which follow it as root.
    script = (UNITS / "thermoctl-agent-token.sh").read_text(encoding="utf-8")
    assert 'tmp="$(mktemp /var/lib/.thermoctl-agent-token.XXXXXX)"' in script
    assert "mktemp \"$(dirname" not in script
