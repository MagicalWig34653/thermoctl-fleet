"""Records the maintenance MCP tools exactly as the Python server lists them.

    python rust/crates/server/tools/maintenance_tools.py --write    # or --check

The Rust test `the_tool_schemas_are_the_recorded_ones` compares against this file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from fleet import maintenance_mcp  # noqa: E402

TARGET = Path(__file__).resolve().parents[1] / "tests/fixtures/maintenance_tools.json"


def recorded() -> str:
    value = {
        "instructions": maintenance_mcp.INSTRUCTIONS,
        "tools": maintenance_mcp._tool_schemas(),
    }
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def main() -> int:
    if sys.argv[1:] == ["--write"]:
        TARGET.write_text(recorded(), encoding="utf-8")
        return 0
    if TARGET.read_text(encoding="utf-8") != recorded():
        print(f"{TARGET} is out of date; run with --write.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
