"""Both real agents against the Rust maintenance code: grant, a harmless tool,
the shell against a scripted socket, revoke, expired, replayed, wrong gateway.

The server is the test driver (`examples/maintenance_driver.rs`: device API and
MCP in one process, as the shell output needs) behind a TLS front, the signer
the Rust one. No real shell is ever started. The Rust agent runs when
`FLEET_RUST_AGENT_HARNESS` names a built `rust_agent_harness.rs`.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from protocol.maintenance import MaintenanceRequest, SignedGrant
from sqlalchemy import text
from tests.tls_support import write_tls_files

import harness
from test_maintenance import (
    A,
    B,
    Processes,
    RustSide,
    Seed,
    key,
    processes,
    rpc,
    seed,
    start_signer,
)

__all__ = ["key", "processes", "seed"]


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class TlsFront:
    """`https://localhost` in front of a plain HTTP server, as the proxy is."""

    def __init__(self, directory: Path, backend_port: int) -> None:
        ca, cert, private = write_tls_files(directory, "front-", "localhost")
        self.ca = str(ca)
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(cert, private)
        self._backend = backend_port
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://localhost:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        try:
            secured = self._context.wrap_socket(connection, server_side=True)
            backend = socket.create_connection(("127.0.0.1", self._backend))
        except OSError:
            connection.close()
            return
        threading.Thread(target=_pipe, args=(backend, secured), daemon=True).start()
        _pipe(secured, backend)

    def close(self) -> None:
        self._listener.close()


class ScriptedShell:
    """Stands in for `thermoctl-shell-run`: records what arrives, runs nothing."""

    def __init__(self, path: Path) -> None:
        self.received: list[str] = []
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen()
        self.path = str(path)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            with connection:
                data = b""
                while chunk := connection.recv(4096):
                    data += chunk
                self.received.append(data.decode())
                connection.sendall(b"scripted answer \xc3\xbc\n\0thermoctl-shell-exit=3\n")

    def close(self) -> None:
        self._listener.close()


class Setup:
    def __init__(
        self, kind: str, tmp_path: Path, seed: Seed, key: Path, processes: Processes
    ) -> None:
        self.kind = kind
        self.seed = seed
        signer_url, _ = start_signer(processes, "rust", tmp_path / "signer", key)
        self.signer_url = signer_url
        self.url = harness.clone(seed.path, tmp_path / "server.db")
        self.server = RustSide(seed, self.url, signer_url, processes, tmp_path / "server", "20")
        self.front = TlsFront(tmp_path / "tls", int(self.server.base.rsplit(":", 1)[1]))
        # A short path: unix socket names are limited to about 100 bytes.
        self.socket_dir = Path(tempfile.mkdtemp(prefix="s"))
        self.shell = ScriptedShell(self.socket_dir / "sh")
        self.state = tmp_path / "agent-state"
        self.state.mkdir()
        public = httpx.get(f"{signer_url}/v1/public-key").json()["public_key"]
        self.public_key = tmp_path / "public-key.txt"
        self.public_key.write_text(public + "\n")

    def agent(self, count: int) -> subprocess.Popen[str]:
        if self.kind == "python":
            command = [sys.executable, str(Path(__file__).with_name("python_agent_harness.py"))]
        else:
            command = [os.environ["FLEET_RUST_AGENT_HARNESS"]]
        command += [
            self.front.url, self.front.ca, self.seed.tokens[A], A, str(self.public_key),
            str(self.state), self.shell.path, str(count),
        ]
        environment = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        return subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment
        )

    def run(self, count: int) -> list[dict[str, Any]]:
        return finish(self.agent(count))

    def sql(self, statement: str, **values: Any) -> list[Any]:
        handle = harness.engine(self.url)
        try:
            with handle.begin() as connection:
                result = connection.execute(text(statement), values)
                return list(result.fetchall()) if result.returns_rows else []
        finally:
            handle.dispose()

    def inject(
        self, grant: SignedGrant, tool: str, *, apartment: str = A, expired: bool = False,
        request_id: str | None = None, command: str | None = None,
    ) -> str:
        """What a taken-over server could do: put any request into the queue."""

        now = datetime.now(UTC)
        later = now + timedelta(minutes=2)
        request = MaintenanceRequest(
            request_id=request_id or uuid.uuid4().hex,
            expires_at=now - timedelta(seconds=1) if expired else later,
            tool=tool, grant=grant, command=command,
        )
        naive = now.replace(tzinfo=None)
        self.sql("DELETE FROM maintenance_requests WHERE request_id = :id", id=request.request_id)
        self.sql(
            "INSERT INTO maintenance_requests (request_id, apartment_id, body, created_at, "
            "expires_at) VALUES (:id, :apartment, :body, :created, :expires)",
            id=request.request_id, apartment=apartment, body=request.model_dump_json(),
            created=naive, expires=later.replace(tzinfo=None),
        )
        return request.request_id

    def grant(self, kind: str, apartment: str = A, hours: str = "1") -> tuple[str, SignedGrant]:
        answer = self.server.grant(
            "techniker", apartment_id=apartment, reason="Test", hours=hours, kind=kind
        )
        assert answer["status"] == 303, answer
        ((payload, signature),) = self.sql(
            "SELECT payload, signature FROM maintenance_grants WHERE grant_id = :id",
            id=answer["grant_id"],
        )
        return answer["grant_id"], SignedGrant(payload=payload, signature=signature)

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        response = self.server.http.post(
            "/mcp/maintenance",
            content=rpc("tools/call", {"name": tool, "arguments": {"gateway": A, **arguments}}),
            headers={"Authorization": f"Bearer {self.seed.mcp['techniker']}"},
        )
        return response.json()["result"]

    def audit(self) -> list[tuple[str, str, int | None]]:
        return [
            (tool, status, code)
            for tool, status, code in self.sql(
                "SELECT tool, status, exit_code FROM maintenance_audit ORDER BY id"
            )
        ]

    def close(self) -> None:
        self.front.close()
        self.shell.close()
        Path(self.shell.path).unlink(missing_ok=True)
        self.socket_dir.rmdir()
        self.server.close()


def finish(agent: subprocess.Popen[str]) -> list[dict[str, Any]]:
    try:
        out, errors = agent.communicate(timeout=40)
    except subprocess.TimeoutExpired:
        agent.kill()
        out, errors = agent.communicate()
        pytest.fail(f"the agent did not finish: {out}\n{errors}")
    assert agent.returncode == 0, errors
    return [json.loads(line) for line in out.splitlines()]


def rejections(results: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    return sorted((r["request_id"], r["rejection"]) for r in results)


@pytest.fixture(params=["python", "rust"])
def setup(
    request: pytest.FixtureRequest, tmp_path: Path, seed: Seed, key: Path,
    processes: Processes, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Setup]:
    if request.param == "rust" and not os.environ.get("FLEET_RUST_AGENT_HARNESS"):
        pytest.skip("FLEET_RUST_AGENT_HARNESS is not set")
    monkeypatch.setenv("TZ", "UTC")
    made = Setup(request.param, tmp_path, seed, key, processes)
    yield made
    made.close()


def test_grant_tools_shell_and_revocation(setup: Setup) -> None:
    grant_id, grant = setup.grant("maintenance")
    agent = setup.agent(1)
    status = setup.call("system_status")
    (answered,) = finish(agent)
    assert answered["ok"] and status["isError"] is False, status
    assert status["structuredContent"]["output"]["kind"] == "system_status"

    shell_id, shell_grant = setup.grant("shell")
    agent = setup.agent(1)
    ran = setup.call("shell", command="uptime")
    finish(agent)
    assert ran["structuredContent"]["output"]["output"] == "scripted answer ü\n", ran
    assert ran["structuredContent"]["output"]["exit_code"] == 3
    (received,) = setup.shell.received
    seconds, command = received.splitlines()
    assert command == "uptime" and 1 <= int(seconds) <= 15
    stored = setup.sql("SELECT body, result_json FROM maintenance_requests")
    assert "scripted answer" not in json.dumps([list(row) for row in stored])
    assert setup.audit()[-1] == ("shell", "ok", 3)

    # Revoked in fleet: nothing is sent any more, and the agent hears of it.
    for revoked in (grant_id, shell_id):
        assert setup.server.revoke("techniker", revoked) == 303
    assert setup.call("shell", command="id")["structuredContent"]["error"] == "no_grant"
    told = setup.run(2)
    assert [r["ok"] for r in told] == [True, True]
    # A server that keeps using a revoked grant is refused on the gateway. The queue
    # holds such a call back, so the taken-over server forgets the revocation too.
    setup.sql("UPDATE maintenance_grants SET revoked_at = NULL")
    again = setup.inject(shell_grant, "shell", command="id")
    old = setup.inject(grant, "system_status")
    assert rejections(setup.run(2)) == sorted([(again, "revoked"), (old, "revoked")])
    assert len(setup.shell.received) == 1


def test_expired_wrong_gateway_and_replayed(setup: Setup) -> None:
    _, short = setup.grant("maintenance", hours="0.0006")  # about two seconds
    _, other = setup.grant("maintenance", apartment=B)
    _, shell_grant = setup.grant("shell")
    time.sleep(3)
    expired = setup.inject(short, "system_status")
    late = setup.inject(shell_grant, "shell", command="late", expired=True)
    foreign = setup.inject(other, "system_status")
    forged_payload = SignedGrant(
        payload=other.payload.replace(B, A), signature=other.signature
    )
    forged = setup.inject(forged_payload, "system_status")
    unclassed = setup.inject(shell_grant, "system_status")
    results = setup.run(5)
    assert rejections(results) == sorted([
        (expired, "expired"), (late, "request_expired"), (foreign, "wrong_gateway"),
        (forged, "bad_signature"), (unclassed, "class_not_granted"),
    ])
    assert setup.shell.received == []

    first = setup.inject(shell_grant, "shell", command="once")
    (done,) = setup.run(1)
    assert done["ok"], done
    # The same request again, to a restarted agent: refused, not run.
    setup.inject(shell_grant, "shell", command="once", request_id=first)
    (replayed,) = setup.run(1)
    assert (replayed["ok"], replayed["rejection"]) == (False, "duplicate")
    assert len(setup.shell.received) == 1
