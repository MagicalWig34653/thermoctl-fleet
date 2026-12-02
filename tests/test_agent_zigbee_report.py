"""Tests for `agent/zigbee_report.py`: the agent reads a file that the (less trusted)
thermoctl process writes, and forwards it to Fleet through the gateway client.

Cross-review of the Zigbee map (2026-12-02): the file lives in a directory another user
can write to, so it must be read like every other agent state file
(`agent.safe_io`): no symlink, no FIFO, bounded size.
"""

from __future__ import annotations

import json
import os
import signal
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent.zigbee_report import REPORT_INTERVAL_S, read_snapshot, report_loop, send_snapshot
from protocol.zigbee_topology import MAX_REPORT_BYTES, ZigbeeTopology


def _body(at: datetime) -> dict[str, Any]:
    return {
        "taken_at": at.isoformat(),
        "nodes": [
            {"role": "coordinator", "depth": 0, "lqi": None},
            {"role": "router", "depth": 1, "lqi": 90},
        ],
        "links": [{"source": 0, "target": 1, "lqi": 90}],
    }


def _write(path: Path, at: datetime) -> None:
    path.write_text(json.dumps(_body(at)), encoding="utf-8")


class _AlarmGuard:
    """Hard timeout: a FIFO at the snapshot path must not hang the reporting thread."""

    fired = False

    def __enter__(self) -> _AlarmGuard:
        def _on_alarm(signum: int, frame: object) -> None:
            # `TimeoutError` is an `OSError`: the code under test would swallow it, so the
            # test has to look at this flag instead of relying on the exception.
            self.fired = True
            raise TimeoutError("blocked past the alarm guard -- likely a FIFO hang")

        self._previous = signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(5)
        return self

    def __exit__(self, *exc_info: object) -> None:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, self._previous)  # type: ignore[arg-type]


# --- read_snapshot ------------------------------------------------------------------


def test_read_snapshot_missing_file_is_none(tmp_path: Path) -> None:
    assert read_snapshot(tmp_path / "zigbee.json") is None


def test_read_snapshot_valid_file(tmp_path: Path) -> None:
    path = tmp_path / "zigbee.json"
    _write(path, datetime.now(UTC))
    snapshot = read_snapshot(path)
    assert snapshot is not None
    assert snapshot.worst_lqi == 90


@pytest.mark.parametrize("content", ["not json", '{"taken_at": "2026-12-02T10:00:00"}'])
def test_read_snapshot_rejects_broken_or_naive_content(
    tmp_path: Path, content: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "zigbee.json"
    path.write_text(content, encoding="utf-8")
    assert read_snapshot(path) is None
    assert "could not be read" in caplog.text


def test_read_snapshot_rejects_oversized_file(tmp_path: Path) -> None:
    path = tmp_path / "zigbee.json"
    path.write_bytes(b" " * (MAX_REPORT_BYTES + 1))
    assert read_snapshot(path) is None


def test_read_snapshot_does_not_follow_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    _write(target, datetime.now(UTC))
    link = tmp_path / "zigbee.json"
    link.symlink_to(target)
    assert read_snapshot(link) is None


def test_read_snapshot_does_not_block_on_a_fifo(tmp_path: Path) -> None:
    fifo = tmp_path / "zigbee.json"
    os.mkfifo(fifo)
    with _AlarmGuard() as guard:
        assert read_snapshot(fifo) is None
    assert not guard.fired, "read_snapshot blocked on the FIFO"


# --- send_snapshot / report_loop ----------------------------------------------------


def _client(status: int, seen: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status)

    return httpx.Client(
        base_url="https://fleet.test",
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer token-of-the-gateway"},
    )


def test_send_snapshot_posts_to_the_gateway_endpoint(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    snapshot = ZigbeeTopology.model_validate(_body(datetime.now(UTC)))
    send_snapshot(_client(204, seen), snapshot)
    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == "/v1/zigbee-topology"
    assert request.headers["Authorization"] == "Bearer token-of-the-gateway"
    assert ZigbeeTopology.model_validate_json(request.content) == snapshot


def _run_loop(client: httpx.Client, path: Path, rounds: int, between: Any = None) -> None:
    """Runs `report_loop` for `rounds` iterations; `between(i)` may change the world."""

    stop = threading.Event()
    calls = 0

    def wait(timeout: float | None = None) -> bool:
        nonlocal calls
        assert timeout == REPORT_INTERVAL_S
        calls += 1
        if between is not None:
            between(calls)
        if calls >= rounds:
            stop.set()
        return stop.is_set()

    stop.wait = wait  # type: ignore[method-assign]
    report_loop(client, path, stop)


def test_report_loop_sends_each_snapshot_once(tmp_path: Path) -> None:
    path = tmp_path / "zigbee.json"
    first = datetime.now(UTC) - timedelta(minutes=10)
    _write(path, first)
    seen: list[httpx.Request] = []

    def change(call: int) -> None:
        if call == 2:
            _write(path, first + timedelta(minutes=5))

    _run_loop(_client(204, seen), path, rounds=3, between=change)
    stamps = [ZigbeeTopology.model_validate_json(r.content).taken_at for r in seen]
    assert stamps == [first, first + timedelta(minutes=5)]


def test_report_loop_retries_a_refused_snapshot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "zigbee.json"
    _write(path, datetime.now(UTC))
    seen: list[httpx.Request] = []
    _run_loop(_client(503, seen), path, rounds=2)
    assert len(seen) == 2  # not marked as sent, tried again in the next round
    assert "will retry" in caplog.text


def test_report_loop_without_a_file_sends_nothing(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    _run_loop(_client(204, seen), tmp_path / "zigbee.json", rounds=2)
    assert seen == []
