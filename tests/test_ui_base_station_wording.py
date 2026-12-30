"""Card 0934D374: the base station is never called "Gerät" in the set-up and swap
flow. "Gerät" stays for Zigbee devices and browser sessions, which live elsewhere."""

from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parent.parent / "fleet"
DEVICE_WORD = re.compile(r"Gerät|Geräte")


@pytest.mark.parametrize(
    "template",
    sorted(p.name for p in (FLEET / "templates" / "ui").glob("inventory*.html")),
)
def test_inventory_templates_say_base_station(template: str) -> None:
    source = (FLEET / "templates" / "ui" / template).read_text(encoding="utf-8")
    visible = re.sub(r"\{#.*?#\}", "", source, flags=re.S)
    assert [line.strip() for line in visible.splitlines() if DEVICE_WORD.search(line)] == []


@pytest.mark.parametrize(
    "module",
    ["storage.py", "device_lifecycle.py", "ui_inventory.py", "ui_house.py", "ui_routes.py"],
)
def test_inventory_messages_say_base_station(module: str) -> None:
    source = (FLEET / module).read_text(encoding="utf-8")
    literals = (
        token.string
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type in (tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1))
        and not token.string.startswith(('"""', 'r"""'))
    )
    # "allen Geräten" is the password change: there it means the browsers signed in.
    assert [t for t in literals if DEVICE_WORD.search(t) and "allen Geräten" not in t] == []
