"""A real thermoctl test instance for the agent's E2E tests (card 0DC50CB8).

Needs a thermoctl source checkout (`THERMOCTL_E2E_SOURCE`) and a Python with
thermoctl installed (`THERMOCTL_E2E_PYTHON`, its own environment). Migrates a
fresh SQLite database, runs thermoctl's own setup, creates one zone with a
control decision, issues a token with exactly `health.read` and starts uvicorn.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from tests.tls_support import _free_port

_SEED = """
from datetime import UTC, datetime
from decimal import Decimal
from sqlalchemy import select
from thermoctl.domain.credentials.tokens import issue_token
from thermoctl.config import Settings
from thermoctl.db.engine import create_engine_from_settings, session_factory, session_scope
from thermoctl.db.models.lookup import OperatingMode
from thermoctl.db.models.state import ShadowDecision
from thermoctl.db.models.zone import Zone
from thermoctl.setup import create_setup_token, run_setup

factory = session_factory(create_engine_from_settings(Settings()))
with session_scope(factory) as session:
    user = run_setup(
        session, username="admin", display_name="Admin", password="e2e-" + "x" * 20,
        timezone_name="Europe/Berlin", token=create_setup_token(session),
    )
    mode = session.scalars(select(OperatingMode)).first()
    zone = Zone(name="bad", display_name="Bad", operating_mode_id=mode.id)
    session.add(zone)
    session.flush()
    session.add(ShadowDecision(
        decided_at=datetime.now(UTC).replace(tzinfo=None), zone_id=zone.id,
        temperature_c=Decimal("19.37"), setpoint_reason="e2e", would_heat=True,
        outcome_code="an", reason="e2e",
    ))
    _row, plaintext = issue_token(session, user, "fleet-agent", [("health.read", None)], None)
    print("TOKEN=" + plaintext)
"""


def migrated_thermoctl(tmp_path: Path) -> tuple[str, str, dict[str, str], Callable[..., str]]:
    """A fresh, migrated thermoctl database as `(python, source, env, run)`. Skips
    without a thermoctl checkout -- CI sets both variables, and
    `THERMOCTL_E2E_REQUIRED` turns the skip into a failure."""

    source = os.environ.get("THERMOCTL_E2E_SOURCE")
    python = os.environ.get("THERMOCTL_E2E_PYTHON")
    if not source or not python:
        if os.environ.get("THERMOCTL_E2E_REQUIRED"):
            pytest.fail("THERMOCTL_E2E_SOURCE/THERMOCTL_E2E_PYTHON are not set")
        pytest.skip("no thermoctl checkout (THERMOCTL_E2E_SOURCE/THERMOCTL_E2E_PYTHON)")
    env = {k: v for k, v in os.environ.items() if not k.startswith("THERMOCTL_")}
    env["THERMOCTL_DATABASE_URL"] = f"sqlite:///{tmp_path}/thermoctl.db"
    env["PYTHONPATH"] = source
    env["THERMOCTL_SECRET_KEY"] = secrets.token_hex(32)

    def run(*args: str, stdin: str = "") -> str:
        done = subprocess.run(  # noqa: S603
            [python, *args], cwd=source, env=env, input=stdin,
            capture_output=True, text=True, check=False,
        )
        assert done.returncode == 0, done.stderr[-4000:]
        return done.stdout

    run("-m", "alembic", "upgrade", "head")
    return python, source, env, run


def seed(run: Callable[..., str]) -> str:
    """thermoctl's own setup plus one zone; returns a `health.read` token."""

    return run("-c", _SEED).split("TOKEN=", 1)[1].split()[0]


@contextmanager
def running_thermoctl(tmp_path: Path) -> Iterator[tuple[str, str]]:
    """Yields `(base_url, token)`."""

    python, source, env, run = migrated_thermoctl(tmp_path)
    token = seed(run)
    port = _free_port()
    log = (tmp_path / "thermoctl.log").open("w")
    process = subprocess.Popen(  # noqa: S603
        [python, "-m", "uvicorn", "thermoctl.app:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=source, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                if httpx.get(f"{base_url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            assert process.poll() is None and time.monotonic() < deadline, (
                tmp_path / "thermoctl.log"
            ).read_text()[-4000:]
            time.sleep(0.2)
        yield base_url, token
    finally:
        process.terminate()
        process.wait(timeout=30)
        log.close()
