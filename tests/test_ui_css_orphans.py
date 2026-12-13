"""Guard: no declarations without a selector in the stylesheets (card BDA89D2F).

A browser reads such a leftover as the start of the *next* rule's selector and drops
that rule together with it, silently.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "fleet" / "static" / "ui"
_COMMENT_OR_STRING = re.compile(r"""/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.S)


def orphans(css: str) -> list[int]:
    """Line numbers of stray text: a `;` or `}` outside any declaration block."""
    # Blank out comments and strings but keep the line breaks.
    css = _COMMENT_OR_STRING.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), css)
    found: list[int] = []
    blocks: list[bool] = []  # per open brace: does it hold rules (@media) or declarations?
    start = 0
    for match in re.finditer(r"[{};]", css):
        token, prelude = match[0], css[start : match.start()].strip()
        holds_rules = not blocks or blocks[-1]
        if token == "{":
            blocks.append(bool(re.match(r"@(media|supports|layer|container|keyframes)\b", prelude)))
        elif holds_rules and not (token == ";" and prelude.startswith("@")):
            if token == ";" or prelude or not blocks:
                found.append(css.count("\n", 0, match.start()) + 1)
        if token == "}" and blocks:
            blocks.pop()
        start = match.end()
    return found


def test_the_finder_reports_leftovers_and_accepts_nested_rules() -> None:
    assert orphans(".a{x:1}\n    y: 2;\n}\n.b{}") == [2, 3]
    assert orphans("@media (x){.a{y:1}\n}\n@import 'a';\n.b::after{content:'};'}") == []
    assert orphans("@media (x){\n  y: 2;\n}") == [2]


def test_no_stylesheet_has_declarations_without_a_selector() -> None:
    sheets = sorted(STATIC.glob("*.css"))
    assert sheets
    assert {s.name: lines for s in sheets if (lines := orphans(s.read_text("utf-8")))} == {}
