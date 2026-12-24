"""Prints, as JSON, the file-changing system calls a program makes inside one
directory (x86_64 Linux). A process of its own: the tracer waits for any child.

    python trace.py <directory> <program> [argument ...]
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "parity"))

import systrace  # noqa: E402

operations, code = systrace.run(sys.argv[2:], sys.argv[1])
print(json.dumps({"operations": [re.sub(r"\.tmp-\d+", ".tmp", o) for o in operations],
                  "code": code}))
