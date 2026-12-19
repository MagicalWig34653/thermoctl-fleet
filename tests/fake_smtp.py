"""A minimal plaintext SMTP server for tests (stdlib only)."""

from __future__ import annotations

import socketserver
import threading
from types import TracebackType


class FakeSmtp:
    """Records received messages; `refuse` is a recipient address to reject."""

    def __init__(self, *, refuse: str = "") -> None:
        self.messages: list[str] = []
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.wfile.write(b"220 test ESMTP\r\n")
                for raw in self.rfile:
                    line = raw.decode("ascii", "replace").strip()
                    verb = line.split(" ", 1)[0].upper()
                    if verb == "DATA":
                        self.wfile.write(b"354 go\r\n")
                        body: list[bytes] = []
                        for data in self.rfile:
                            if data == b".\r\n":
                                break
                            body.append(data)
                        fake.messages.append(b"".join(body).decode("utf-8", "replace"))
                        self.wfile.write(b"250 ok\r\n")
                    elif verb == "RCPT" and refuse and refuse in line:
                        self.wfile.write(b"550 no such user\r\n")
                    elif verb == "QUIT":
                        self.wfile.write(b"221 bye\r\n")
                        return
                    else:
                        self.wfile.write(b"250 ok\r\n")

        socketserver.ThreadingTCPServer.daemon_threads = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()
