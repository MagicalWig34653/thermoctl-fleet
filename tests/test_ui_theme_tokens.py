"""Static guard: Fleet stylesheets take every colour from the theme tokens.

The dark scheme (``prefers-color-scheme: dark``) only works as long as no rule
outside the token blocks pins a colour. This runs without a browser, so it is
part of the normal suite; the contrast check against the real, rendered tokens
lives in ``test_ui_theme_browser.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "fleet" / "static" / "ui"
# The three layout stylesheets must hold no colour literal at all; the tokens
# live in thermoctl-ui.css (shared) and fleet-theme.css (Fleet status pairs).
LAYOUT_SHEETS = ("fleet-ui.css", "auth.css", "legacy.css")
COLOUR_LITERAL = re.compile(
    r"#[\da-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla|hwb|lab|lch|oklab|oklch|light-dark)\(",
)


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


@pytest.mark.parametrize("name", LAYOUT_SHEETS)
def test_layout_stylesheets_hold_no_colour_literal(name: str) -> None:
    css = _strip_comments((STATIC / name).read_text(encoding="utf-8"))
    assert COLOUR_LITERAL.findall(css) == [], name


def test_guard_catches_a_pinned_colour() -> None:
    for pinned in (
        "a{color:#fff}",
        "a{color:#1A2b3C}",
        "a{background:rgb(0 0 0)}",
        "a{color:oklch(1 0 0)}",
        "a{color:light-dark(#000,#fff)}",
    ):
        assert COLOUR_LITERAL.search(pinned), pinned
    assert not COLOUR_LITERAL.search("a{color:var(--foreground);margin:0 .25rem}")


def test_dark_values_exist_for_the_fleet_status_pairs() -> None:
    theme = (STATIC / "fleet-theme.css").read_text(encoding="utf-8")
    for token in ("success", "warning", "danger"):
        for part in (f"--{token}:", f"--{token}-surface:"):
            line = next(ln for ln in theme.splitlines() if part in ln)
            assert "light-dark(" in line, part
    shared = (STATIC / "thermoctl-ui.css").read_text(encoding="utf-8")
    assert "prefers-color-scheme: dark" in shared
