#!/usr/bin/env python3
"""Runs inside the virtual gateway: executes the commands the test sends over a virtio port.

Test harness only, never part of an image. Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess

PORT = "/dev/virtio-ports/cm5-e2e"


def main() -> None:
    port = os.open(PORT, os.O_RDWR)
    pending = b""
    while True:
        pending += os.read(port, 65536)
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            try:
                request = json.loads(line)
            except ValueError:
                continue
            try:
                done = subprocess.run(  # noqa: S602 -- commands of this test
                    request["command"], shell=True, capture_output=True, timeout=request["timeout"],
                    stdin=subprocess.DEVNULL,
                )  # fmt: skip
                code, output = done.returncode, done.stdout + done.stderr
            except subprocess.TimeoutExpired as error:
                code, output = 124, error.stdout or b""
            answer = {"id": request["id"], "code": code,
                      "output": output[-60000:].decode(errors="replace")}  # fmt: skip
            data = json.dumps(answer).encode() + b"\n"
            while data:
                data = data[os.write(port, data):]


if __name__ == "__main__":
    main()
