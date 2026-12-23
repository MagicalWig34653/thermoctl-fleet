"""The first-boot VM test may only add its throwaway CA to the product's compose file."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tools.cm5_e2e import online

COMPOSE = Path(__file__).resolve().parent.parent / "image" / "common" / "agent-compose.yml"


def test_only_the_test_ca_is_added_to_the_agent_service() -> None:
    original = yaml.safe_load(COMPOSE.read_text())
    changed = yaml.safe_load(online.trust_test_ca(COMPOSE.read_text()))
    agent = changed["services"]["agent"]
    assert agent["environment"].pop("SSL_CERT_FILE") == "/etc/e2e-ca.pem"
    agent["volumes"].remove("/etc/e2e-ca.pem:/etc/e2e-ca.pem:ro")
    assert changed == original


def test_a_changed_compose_file_is_an_error_not_a_silent_skip() -> None:
    with pytest.raises(ValueError, match="test CA"):
        online.trust_test_ca("services: {}\n")
