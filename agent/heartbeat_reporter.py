"""Collects and sends one heartbeat (card 0DC50CB8): the one object both the
periodic loop in `agent.loop.run` and the `report_now` command use.

It owns its own fleet client and a lock, so the two callers never write the
catch-up buffer at the same time.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from agent.loop import DEFAULT_STORAGE_DATA_PATH, collect_heartbeat, send_heartbeat
from agent.thermoctl_reader import read_system_state, read_thermoctl
from protocol.heartbeat import FleetPathReport

HEARTBEAT_BUFFER_FILENAME = "heartbeat-buffer.json"


def measure_clock_drift(client: httpx.Client) -> float | None:
    """Local clock minus the fleet's, from the `Date` header of `/healthz`.
    The header has whole seconds, hence the half second; the alarm threshold is
    60 s (section 8). `None` while the fleet is unreachable."""

    before = datetime.now(UTC)
    try:
        header = client.get("/healthz").headers.get("Date")
        server = parsedate_to_datetime(header) if header else None
    except (httpx.HTTPError, ValueError):
        return None
    if server is None or server.tzinfo is None:
        return None
    middle = before + (datetime.now(UTC) - before) / 2
    return round((middle - server).total_seconds() - 0.5, 1)


class HeartbeatReporter:
    def __init__(
        self,
        *,
        client: httpx.Client,
        apartment: str,
        agent_version: str,
        thermoctl_url: str,
        thermoctl_token_file: Path,
        buffer_path: Path,
        sys_root: Path = Path("/sys"),
        proc_root: Path = Path("/proc"),
        data_path: Path = DEFAULT_STORAGE_DATA_PATH,
        fleet_path: Callable[[], FleetPathReport | None] = lambda: None,
    ) -> None:
        self._client = client
        self._apartment = apartment
        self._agent_version = agent_version
        self._thermoctl_url = thermoctl_url
        self._token_file = thermoctl_token_file
        self._buffer_path = buffer_path
        self._sys_root = sys_root
        self._proc_root = proc_root
        self._data_path = data_path
        self._fleet_path = fleet_path
        self._lock = threading.Lock()

    def report(self) -> bool:
        """`True` if the fleet accepted the heartbeat; `False` if it was
        buffered. Raises `HeartbeatAuthError` on a refused token."""

        with self._lock:
            heartbeat = collect_heartbeat(
                apartment=self._apartment,
                agent_version=self._agent_version,
                thermoctl=read_thermoctl(self._thermoctl_url, self._token_file),
                system=read_system_state(
                    proc_root=self._proc_root,
                    data_path=self._data_path,
                    clock_drift_s=measure_clock_drift(self._client),
                ),
                now=datetime.now(UTC),
                sys_root=self._sys_root,
                data_path=self._data_path,
                fleet_path=self._fleet_path(),
            )
            return send_heartbeat(
                self._client,
                heartbeat,
                apartment=self._apartment,
                buffer_path=self._buffer_path,
            )
