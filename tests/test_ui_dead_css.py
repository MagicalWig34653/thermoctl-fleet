"""Guard: CSS classes without a user (Pflege-Bericht 2026-12-12, Befund 2) stay deleted."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "fleet" / "static" / "ui"
DEAD = (
    "button--secondary",
    "field-hint",
    "task-group",
    "task-list__stale",
    "apt-icon-gap",
    "inventory-form-grid",
    "mb-8",
    "site-map",
    "property-group",
    "inline-form",
)


@pytest.mark.parametrize("name", DEAD)
def test_dead_class_is_gone_from_the_stylesheets(name: str) -> None:
    # `rollout-property-group` is a different, live class; matching from the class start
    # (not the whole name) also catches BEM children such as `task-list__stale-hint`.
    pattern = re.compile(rf"(?<![\w-])\.{re.escape(name)}")
    for sheet in sorted(STATIC.glob("*.css")):
        css = re.sub(r"/\*.*?\*/", "", sheet.read_text(encoding="utf-8"), flags=re.DOTALL)
        assert not pattern.search(css), f"{sheet.name} still styles .{name}"
