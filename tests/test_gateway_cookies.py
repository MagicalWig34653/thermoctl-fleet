"""On the gateway thermoctl serves plain HTTP with secure cookies off. That is only right
while it is published on the gateway's loopback alone, and the reader is told why."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_thermoctl_is_published_on_loopback_only_and_without_secure_cookies() -> None:
    compose = yaml.safe_load((ROOT / "image/common/agent-compose.yml").read_text("utf-8"))
    service = compose["services"]["thermoctl"]
    assert service["ports"] == ["127.0.0.1:8000:8000"]
    assert "network_mode" not in service
    assert "THERMOCTL_SECURE_COOKIES" not in service["environment"]


@pytest.mark.parametrize(
    "path", ["docs/konzepte/aufbau-prototyp/anleitung.typ", "docs/EINRICHTUNG.md"]
)
def test_the_setup_instructions_say_why_cookies_are_not_secure(path: str) -> None:
    text = (ROOT / path).read_text("utf-8")
    assert "THERMOCTL_SECURE_COOKIES" in text
    assert "SSH" in text
