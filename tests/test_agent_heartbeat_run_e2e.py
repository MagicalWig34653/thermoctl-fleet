"""E2E (card 0DC50CB8): `agent.loop.run` reads a real thermoctl, sends the
heartbeat with `storage` and `fleet_path` over real TLS to the real fleet app,
and `report_now` sends one immediately.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

import agent.loop as loop_module
from agent.heartbeat_reporter import HeartbeatReporter
from agent.loop import run
from agent.transport import build_client
from fleet.app import app
from fleet.storage import CommandRecord, Storage
from protocol.commands import CommandType
from protocol.heartbeat import FleetPath, FleetPathReport, PathState
from tests.test_agent_collect_heartbeat import _emmc_base_station
from tests.test_agent_loop_run import (  # noqa: F401 -- fixtures
    APARTMENT,
    _issue_token,
    _override_storage,
    app_storage,
    db_url,
    shipped_watchdog,
)
from tests.thermoctl_instance import running_thermoctl
from tests.tls_support import run_tls_fleet_app

PATH = FleetPathReport(active=FleetPath.PRIMARY, primary=PathState.OK)


class _Stop(Exception):
    pass


def _reporter(
    tmp_path: Path, client: httpx.Client, thermoctl_url: str, token_file: Path
) -> HeartbeatReporter:
    sys_root = tmp_path / "sys"
    if not sys_root.exists():
        _emmc_base_station(sys_root, sectors_written=2_000)
    return HeartbeatReporter(
        client=client,
        apartment=APARTMENT,
        agent_version="0.2.0",
        thermoctl_url=thermoctl_url,
        thermoctl_token_file=token_file,
        buffer_path=tmp_path / "heartbeat-buffer.json",
        sys_root=sys_root,
        data_path=tmp_path,
        fleet_path=lambda: PATH,
    )


def test_run_sends_heartbeats_and_report_now_sends_one_immediately(
    tmp_path: Path, app_storage: Storage, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    token = _issue_token(app_storage)
    arrived = threading.Event()
    reported = threading.Event()
    real_report_result = loop_module.report_result

    def _report_result(client: httpx.Client, result, *, outbox_path: Path) -> None:
        real_report_result(client, result, outbox_path=outbox_path)
        reported.set()
        raise _Stop

    monkeypatch.setattr(loop_module, "report_result", _report_result)

    with running_thermoctl(tmp_path) as (thermoctl_url, thermoctl_token):
        token_file = tmp_path / "thermoctl-token"
        token_file.write_text(thermoctl_token)
        with run_tls_fleet_app(app, tmp_path / "tls") as (base_url, ca_file, fingerprint):

            def _client() -> httpx.Client:
                client = build_client(base_url, fingerprint, ca_file=ca_file, timeout=20.0)
                client.headers["Authorization"] = f"Bearer {token}"
                return client

            with _client() as client, _client() as heartbeat_client:
                reporter = _reporter(tmp_path, heartbeat_client, thermoctl_url, token_file)
                sent: list[datetime] = []
                real_report = reporter.report

                def _report() -> bool:
                    delivered = real_report()
                    sent.append(datetime.now(UTC))
                    arrived.set()
                    return delivered

                reporter.report = _report  # type: ignore[method-assign]
                command_id: list[str] = []

                def _command_after_first_heartbeat() -> None:
                    assert arrived.wait(60)
                    command_id.append(
                        app_storage.create_command(
                            APARTMENT, CommandType.REPORT_NOW, lines=None,
                            ui_username="landlord", now=datetime.now(UTC),
                        ).id
                    )

                helper = threading.Thread(target=_command_after_first_heartbeat, daemon=True)
                helper.start()
                with pytest.raises(_Stop):
                    run(
                        client,
                        last_event_id_path=tmp_path / "last-event-id",
                        outbox_path=tmp_path / "outbox.json",
                        executed_ids_path=tmp_path / "executed-ids",
                        local_log_path=tmp_path / "agent.log",
                        watchdog_state_path=tmp_path / "watchdog-state.env",
                        led_status_path=tmp_path / "led-status.env",
                        heartbeat=reporter,
                        exit_fn=lambda code: None,
                    )

    # The periodic thread sent one, `report_now` a second one well before 120 s.
    assert len(sent) == 2
    assert (sent[1] - sent[0]).total_seconds() < 60
    with app_storage.session() as session:
        row = session.scalar(
            select(CommandRecord).where(CommandRecord.command_id == command_id[0])
        )
        assert row is not None and row.successful is True
    latest = app_storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    heartbeat = latest.heartbeat
    assert heartbeat.thermoctl.reachable is True
    assert heartbeat.control is not None and heartbeat.control.zones_with_heat_demand == 1
    assert heartbeat.storage is not None and heartbeat.storage.life_time_b == 2
    assert heartbeat.fleet_path == PATH


def test_unreachable_thermoctl_still_arrives_in_fleet(
    tmp_path: Path, app_storage: Storage  # noqa: F811
) -> None:
    token = _issue_token(app_storage)
    token_file = tmp_path / "thermoctl-token"
    token_file.write_text("unused")
    with run_tls_fleet_app(app, tmp_path / "tls") as (base_url, ca_file, fingerprint):
        with build_client(base_url, fingerprint, ca_file=ca_file, timeout=20.0) as client:
            client.headers["Authorization"] = f"Bearer {token}"
            assert _reporter(tmp_path, client, "http://127.0.0.1:9", token_file).report() is True

    latest = app_storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    assert latest.heartbeat.thermoctl.reachable is False
    assert latest.heartbeat.control is None and latest.heartbeat.devices is None
    assert latest.heartbeat.system.clock_drift_s is not None
    assert latest.heartbeat.storage is not None


def test_fleet_down_buffers_and_reports_failure(tmp_path: Path) -> None:
    token_file = tmp_path / "thermoctl-token"
    token_file.write_text("unused")
    with httpx.Client(base_url="https://127.0.0.1:9", timeout=2) as client:
        reporter = _reporter(tmp_path, client, "http://127.0.0.1:9", token_file)
        assert reporter.report() is False
    assert (tmp_path / "heartbeat-buffer.json").read_text().startswith("[{")


def test_periodic_loop_waits_120_seconds_and_survives_an_error(tmp_path: Path) -> None:
    waits: list[float] = []
    calls: list[int] = []

    class _Event:
        def is_set(self) -> bool:
            return len(waits) >= 3

        def wait(self, timeout: float) -> None:
            waits.append(timeout)

    class _Failing:
        def report(self) -> bool:
            calls.append(1)
            raise RuntimeError("boom")

    loop_module.run_heartbeat_loop(_Failing(), _Event())  # type: ignore[arg-type]

    assert waits == [120.0, 120.0, 120.0]
    assert len(calls) == 3
