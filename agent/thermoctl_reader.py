"""Reads what a heartbeat needs from the local base station (card 0DC50CB8,
docs/specification.md sections 4, 5, 10): thermoctl's `GET /api/v1/health`
(a token with `health.read` and nothing else) and the system values.

**Never invents a value.** thermoctl unreachable, refusing the token, older
than the endpoint or answering something else: `reachable=False`, everything
else unknown. A system value that cannot be read is `None`.

The thermoctl address and token file are local configuration only -- the cloud
can set neither (security principle 5). The token is sent to that one address:
no redirects, no proxy from the environment, never logged.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
from pydantic import ValidationError

from agent.loop import ThermoctlSnapshot, _read_disk_usage, _read_memory_usage
from protocol.heartbeat import (
    ControlState,
    DeviceState,
    OpenFault,
    SystemState,
    ThermoctlState,
)

logger = logging.getLogger(__name__)

DEFAULT_THERMOCTL_URL = "http://127.0.0.1:8000"
THERMOCTL_TOKEN_FILENAME = "thermoctl-token"  # noqa: S105 -- a filename, not a secret
_TIMEOUT_S = 5.0


def _unreachable(reason: str) -> ThermoctlSnapshot:
    logger.warning("thermoctl not readable: %s", reason)
    return ThermoctlSnapshot(thermoctl=ThermoctlState(reachable=False))


def _faults(raw: object) -> list[OpenFault]:
    """One fault the agent does not understand (a newer thermoctl) is left out,
    it does not make the whole thermoctl look unreachable."""

    faults: list[OpenFault] = []
    for entry in raw if isinstance(raw, list) else []:
        try:
            faults.append(OpenFault.model_validate(entry))
        except ValidationError:
            logger.warning("thermoctl reported a fault this agent does not understand.")
    return faults


def thermoctl_client(
    base_url: str,
    token_file: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """The one way to thermoctl: reads the token file and builds the client that
    sends the token. Raises `OSError`/`UnicodeError` for an unreadable file and
    `ValueError` for a file that does not hold exactly one token."""

    token = token_file.read_text(encoding="ascii").strip()
    if not token or any(character.isspace() for character in token):
        raise ValueError("token file does not hold one token")
    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=_TIMEOUT_S,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    )


def read_thermoctl(
    base_url: str,
    token_file: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> ThermoctlSnapshot:
    try:
        client = thermoctl_client(base_url, token_file, transport=transport)
    except (OSError, UnicodeError) as error:  # UnicodeError is a ValueError: keep first
        return _unreachable(f"token file {token_file} unreadable ({type(error).__name__})")
    except ValueError:
        return _unreachable(f"token file {token_file} does not hold one token")
    except httpx.InvalidURL as error:
        return _unreachable(type(error).__name__)
    try:
        with client:
            response = client.get("/api/v1/health")
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        return _unreachable(type(error).__name__)
    if response.status_code != 200:
        # 401/403: token wrong or without health.read; 404: thermoctl too old.
        return _unreachable(f"GET /api/v1/health answered {response.status_code}")
    try:
        body = response.json()
        return ThermoctlSnapshot(
            thermoctl=ThermoctlState(
                version=body["version"], reachable=True, mode=body["mode"]
            ),
            control=ControlState.model_validate(body["control"]),
            devices=DeviceState.model_validate(body["devices"]),
            open_faults=_faults(body["open_faults"]),
        )
    except (ValueError, KeyError, TypeError) as error:  # ValidationError is a ValueError
        return _unreachable(f"unexpected answer ({type(error).__name__})")


def read_system_state(
    *,
    proc_root: Path = Path("/proc"),
    data_path: Path,
    clock_drift_s: float | None,
) -> SystemState:
    try:
        uptime: int | None = int(float((proc_root / "uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        uptime = None
    memory = _read_memory_usage(proc_root / "meminfo") or {}
    memory_free = None
    if memory.get("MemTotal") and "MemAvailable" in memory:
        memory_free = round(100 * memory["MemAvailable"] / memory["MemTotal"])
    # `system.disk_free_percent` (specification section 5): free share of the
    # file system that holds thermoctl's data (`data_path`), not of the
    # container's own root.
    disk = _read_disk_usage(data_path) or {}
    disk_free = None
    if disk.get("total_bytes"):
        disk_free = round(100 * disk["free_bytes"] / disk["total_bytes"])
    return SystemState(
        uptime_s=uptime,
        memory_free_percent=memory_free,
        disk_free_percent=disk_free,
        clock_drift_s=clock_drift_s,
    )
