"""`python -m agent run` with a second fleet address (card B307C101): the
real `_run_agent`, real TLS servers, the real failover client. Only
`loop.run` is replaced -- by a stand-in that makes the requests the loop
would make, through exactly the client(s) `_run_agent` hands it."""

from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path

import httpx
import pytest

import agent.__main__ as agent_main
from agent import loop
from agent.registration import _store_token
from tests.tls_support import run_recording_tls_server

MAINTENANCE_THREAD = "fleet-path-maintenance"


def _threads() -> list[str]:
    return [thread.name for thread in threading.enumerate()]


def _write_config(path: Path, primary_url: str, primary_pin: str, fallback: tuple[str, str] | None):
    values: dict[str, str] = {
        "fleet_address": primary_url,
        "certificate_fingerprint": primary_pin,
        "registration_code": secrets.token_urlsafe(32),
    }
    if fallback is not None:
        values["fallback_fleet_address"], values["fallback_certificate_fingerprint"] = fallback
    path.write_text(json.dumps(values), encoding="utf-8")


def test_run_uses_the_fallback_for_every_client_and_stops_its_maintenance_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = secrets.token_urlsafe(32)
    _store_token(tmp_path, token)
    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    with run_recording_tls_server(tmp_path / "p", status_code=200) as (
        primary_url,
        primary_ca,
        primary_pin,
        _p_seen,
    ):
        pass  # stopped again: the main address is down
    with run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
        fallback_url,
        fallback_ca,
        fallback_pin,
        f_seen,
    ):
        fallback_address = fallback_url.replace("127.0.0.1", "localhost")
        # The production code path builds its SSL context from the platform's
        # trust store -- hand it a bundle with both throwaway CAs.
        bundle = tmp_path / "bundle.pem"
        bundle.write_bytes(Path(primary_ca).read_bytes() + Path(fallback_ca).read_bytes())
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
        config = tmp_path / "registration.json"
        _write_config(config, primary_url, primary_pin, (fallback_address, fallback_pin))
        seen: dict[str, object] = {}

        def runner(client: httpx.Client, **kwargs: object) -> None:
            seen["thread_running"] = MAINTENANCE_THREAD in _threads()
            seen["main_status"] = client.get("/v1/commands").status_code
            factory = kwargs["client_factory"]
            assert callable(factory)
            with factory() as thread_client:  # one per background thread
                seen["thread_status"] = thread_client.get("/v1/commands").status_code

        monkeypatch.setattr(loop, "run", runner)
        code = agent_main.main(
            ["run", "--data-dir", str(tmp_path), "--registration-file", str(config)]
        )

    assert code == 0
    assert seen == {"thread_running": True, "main_status": 200, "thread_status": 200}
    commands = [entry for entry in f_seen if entry["path"] == "/v1/commands"]
    assert len(commands) == 2
    assert all(entry["Authorization"] == f"Bearer {token}" for entry in commands)
    assert MAINTENANCE_THREAD not in _threads()


def test_run_without_a_fallback_keeps_the_plain_pinned_client_and_starts_no_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = secrets.token_urlsafe(32)
    _store_token(tmp_path, token)
    config = tmp_path / "registration.json"
    _write_config(config, "https://fleet.invalid", "sha256:" + "a" * 64, None)
    seen: dict[str, object] = {}

    def client_factory(address: str, pin: str) -> httpx.Client:
        seen["built"] = (address, pin)
        return httpx.Client(base_url=address)

    def runner(client: httpx.Client, **kwargs: object) -> None:
        seen["thread_running"] = MAINTENANCE_THREAD in _threads()

    monkeypatch.setattr(agent_main, "build_client", client_factory)
    monkeypatch.setattr(loop, "run", runner)
    code = agent_main.main(["run", "--data-dir", str(tmp_path), "--registration-file", str(config)])
    assert code == 0
    assert seen == {
        "built": ("https://fleet.invalid", "sha256:" + "a" * 64),
        "thread_running": False,
    }
