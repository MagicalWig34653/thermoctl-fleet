"""Tests for `agent/endpoints.py` (card B307C101): two independent fleet
addresses, automatic switching with fixed rules and a hysteresis for the way
back. Written before the implementation.

Two layers:

* the switching rules, against a fake clock and a fake probe (no network);
* the real thing: two real TLS servers (`tests.tls_support`), real pins, the
  real failover transport -- including the security guarantee that a fallback
  presenting the wrong certificate never receives a single request byte.
"""

from __future__ import annotations

import threading
from pathlib import Path

import httpx
import pytest

from agent.endpoints import (
    FailoverPolicy,
    FleetConnection,
    PathConfig,
    PathRole,
)
from agent.transport import InvalidCertificateFingerprint, InvalidFleetAddress
from protocol.heartbeat import FleetPath, FleetPathReport, PathState
from protocol.registration import AgentRegistrationFile
from tests.tls_support import run_recording_tls_server

PIN_A = "sha256:" + "ab" * 32
PIN_B = "sha256:" + "cd" * 32

PRIMARY = PathConfig("https://main.example.org", PIN_A)
FALLBACK = PathConfig("https://spare.example.net", PIN_B)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeProbe:
    """Answers `probe(path)` from a mutable table and records every call."""

    def __init__(self) -> None:
        self.healthy: dict[str, bool] = {PRIMARY.address: True, FALLBACK.address: True}
        self.calls: list[str] = []

    def __call__(self, path: PathConfig) -> bool:
        self.calls.append(path.address)
        return self.healthy[path.address]


def _connection(
    *,
    fallback: PathConfig | None = FALLBACK,
    clock: FakeClock | None = None,
    probe: FakeProbe | None = None,
) -> tuple[FleetConnection, FakeClock, FakeProbe]:
    clock = clock or FakeClock()
    probe = probe or FakeProbe()
    connection = FleetConnection(PRIMARY, fallback, clock=clock, probe=probe)
    return connection, clock, probe


def _fail(connection: FleetConnection, role: PathRole, times: int) -> None:
    for _ in range(times):
        connection.record_failure(role)


# -- configuration is validated as strictly as the transport itself ---------


def test_a_fallback_over_plain_http_is_refused_at_construction() -> None:
    with pytest.raises(InvalidFleetAddress):
        FleetConnection(PRIMARY, PathConfig("http://spare.example.net", PIN_B))


def test_a_malformed_fallback_pin_is_refused_at_construction() -> None:
    with pytest.raises(InvalidCertificateFingerprint):
        FleetConnection(PRIMARY, PathConfig("https://spare.example.net", "sha256:00"))


def test_a_fallback_on_the_primary_host_is_refused_at_construction() -> None:
    with pytest.raises(InvalidFleetAddress):
        FleetConnection(PRIMARY, PathConfig("https://MAIN.example.org:8443", PIN_B))


def test_from_registration_file_reads_both_paths() -> None:
    config = AgentRegistrationFile(
        fleet_address=PRIMARY.address,
        certificate_fingerprint=PIN_A,
        registration_code="code",
        fallback_fleet_address=FALLBACK.address,
        fallback_certificate_fingerprint=PIN_B,
    )
    connection = FleetConnection.from_registration(config)
    assert connection.report().fallback is PathState.UNKNOWN


def test_from_registration_file_without_fallback_has_a_single_path() -> None:
    config = AgentRegistrationFile(
        fleet_address=PRIMARY.address,
        certificate_fingerprint=PIN_A,
        registration_code="code",
    )
    assert FleetConnection.from_registration(config).report().fallback is None


# -- switching rules ---------------------------------------------------------


def test_initial_report_is_primary_with_everything_unknown() -> None:
    connection, _clock, _probe = _connection()
    assert connection.report() == FleetPathReport(
        active=FleetPath.PRIMARY, primary=PathState.UNKNOWN, fallback=PathState.UNKNOWN
    )


def test_without_a_fallback_failures_never_switch_and_nothing_is_probed() -> None:
    connection, clock, probe = _connection(fallback=None)
    _fail(connection, PathRole.PRIMARY, 10)
    clock.advance(10_000)
    connection.maintenance()
    assert connection.active is PathRole.PRIMARY
    assert connection.report() == FleetPathReport(
        active=FleetPath.PRIMARY, primary=PathState.FAILING, fallback=None
    )
    assert probe.calls == []


def test_two_failures_and_a_success_do_not_switch() -> None:
    connection, _clock, probe = _connection()
    _fail(connection, PathRole.PRIMARY, 2)
    connection.record_success(PathRole.PRIMARY)
    _fail(connection, PathRole.PRIMARY, 2)
    assert connection.active is PathRole.PRIMARY
    assert probe.calls == []


def test_three_consecutive_failures_switch_after_a_good_probe_of_the_fallback() -> None:
    connection, _clock, probe = _connection()
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.FALLBACK
    assert probe.calls == [FALLBACK.address]
    assert connection.report() == FleetPathReport(
        active=FleetPath.FALLBACK, primary=PathState.FAILING, fallback=PathState.OK
    )


def test_no_switch_to_a_fallback_that_fails_its_probe() -> None:
    connection, _clock, probe = _connection()
    probe.healthy[FALLBACK.address] = False
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.PRIMARY
    assert connection.report().fallback is PathState.FAILING


def test_a_failed_switch_probe_is_not_repeated_on_every_further_failure() -> None:
    """After a dead fallback was found, the next probe happens after another
    full threshold of failures -- not on every single failed request."""

    connection, _clock, probe = _connection()
    probe.healthy[FALLBACK.address] = False
    _fail(connection, PathRole.PRIMARY, 3)
    _fail(connection, PathRole.PRIMARY, 2)
    assert probe.calls == [FALLBACK.address]
    _fail(connection, PathRole.PRIMARY, 1)
    assert probe.calls == [FALLBACK.address, FALLBACK.address]


def test_a_stale_failure_of_the_inactive_path_is_ignored() -> None:
    """A request routed to the primary before the switch may still fail
    afterwards -- that must not count against the fallback or switch back."""

    connection, _clock, probe = _connection()
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.FALLBACK
    probe.calls.clear()
    _fail(connection, PathRole.PRIMARY, 5)
    connection.record_success(PathRole.PRIMARY)
    assert connection.active is PathRole.FALLBACK
    assert probe.calls == []
    assert connection.report().primary is PathState.FAILING


def test_the_fallback_failing_while_active_returns_to_a_healthy_primary_at_once() -> None:
    """The dwell time only protects against flapping between two working
    paths; a failing fallback is left as soon as the primary proves healthy."""

    connection, _clock, probe = _connection()
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.FALLBACK
    probe.calls.clear()
    _fail(connection, PathRole.FALLBACK, 3)
    assert probe.calls == [PRIMARY.address]
    assert connection.active is PathRole.PRIMARY


def test_both_paths_dead_keeps_the_current_one() -> None:
    connection, _clock, probe = _connection()
    probe.healthy[FALLBACK.address] = False
    probe.healthy[PRIMARY.address] = False
    _fail(connection, PathRole.PRIMARY, 9)
    assert connection.active is PathRole.PRIMARY
    assert connection.report() == FleetPathReport(
        active=FleetPath.PRIMARY, primary=PathState.FAILING, fallback=PathState.FAILING
    )


# -- way back with hysteresis ------------------------------------------------


def _on_fallback() -> tuple[FleetConnection, FakeClock, FakeProbe]:
    connection, clock, probe = _connection()
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.FALLBACK
    probe.calls.clear()
    return connection, clock, probe


def test_no_return_probe_before_the_interval() -> None:
    connection, clock, probe = _on_fallback()
    connection.maintenance()  # first tick on the fallback: the interval starts now
    probe.calls.clear()
    clock.advance(59)
    connection.maintenance()
    assert probe.calls == []


def test_return_needs_three_good_probes_and_the_dwell_time() -> None:
    connection, clock, probe = _on_fallback()
    policy = FailoverPolicy()
    # Probes at +60, +120, +180 are three successes, but the dwell time
    # (300 s) is not over: still on the fallback.
    connection.maintenance()
    for _ in range(3):
        clock.advance(policy.return_probe_interval_s)
        connection.maintenance()
    assert connection.active is PathRole.FALLBACK
    # +240: still short of 300. +300: dwell over and enough successes.
    clock.advance(policy.return_probe_interval_s)
    connection.maintenance()
    assert connection.active is PathRole.FALLBACK
    clock.advance(policy.return_probe_interval_s)
    connection.maintenance()
    assert connection.active is PathRole.PRIMARY
    assert connection.report().primary is PathState.OK


def test_a_failed_return_probe_restarts_the_success_count() -> None:
    connection, clock, probe = _on_fallback()
    connection.maintenance()
    for _ in range(2):
        clock.advance(60)
        connection.maintenance()
    probe.healthy[PRIMARY.address] = False
    clock.advance(60)
    connection.maintenance()
    probe.healthy[PRIMARY.address] = True
    # Dwell is over soon, but the count starts from zero: three more probes.
    for _ in range(2):
        clock.advance(60)
        connection.maintenance()
        assert connection.active is PathRole.FALLBACK
    clock.advance(60)
    connection.maintenance()
    assert connection.active is PathRole.PRIMARY


def test_after_returning_the_failure_count_starts_fresh() -> None:
    connection, clock, _probe = _on_fallback()
    connection.maintenance()
    for _ in range(5):
        clock.advance(60)
        connection.maintenance()
    assert connection.active is PathRole.PRIMARY
    _fail(connection, PathRole.PRIMARY, 2)
    assert connection.active is PathRole.PRIMARY


# -- the standby path is checked even when nothing is wrong ------------------


def test_the_standby_fallback_is_probed_on_the_first_tick_and_then_every_15_minutes() -> None:
    connection, clock, probe = _connection()
    connection.maintenance()
    assert probe.calls == [FALLBACK.address]
    assert connection.report().fallback is PathState.OK
    clock.advance(899)
    connection.maintenance()
    assert probe.calls == [FALLBACK.address]
    clock.advance(1)
    connection.maintenance()
    assert probe.calls == [FALLBACK.address, FALLBACK.address]


def test_a_rotting_standby_fallback_becomes_visible() -> None:
    connection, clock, probe = _connection()
    connection.maintenance()
    probe.healthy[FALLBACK.address] = False
    clock.advance(900)
    connection.maintenance()
    assert connection.report().fallback is PathState.FAILING
    assert connection.active is PathRole.PRIMARY


def test_run_maintenance_ticks_until_stopped() -> None:
    connection, _clock, probe = _connection()
    stop = threading.Event()
    original = probe.__call__

    def stopping_probe(path: PathConfig) -> bool:
        result = original(path)
        stop.set()
        return result

    connection = FleetConnection(PRIMARY, FALLBACK, clock=FakeClock(), probe=stopping_probe)
    connection.run_maintenance(stop, tick_s=0.01)
    assert stop.is_set()
    assert connection.report().fallback is PathState.OK


# -- the real thing: two real TLS servers ------------------------------------


def _localhost(url: str) -> str:
    return url.replace("127.0.0.1", "localhost")


def _real_connection(
    primary: tuple[str, str, str],
    fallback: tuple[str, str, str],
    clock: FakeClock,
    *,
    fallback_pin: str | None = None,
) -> FleetConnection:
    primary_url, primary_ca, primary_pin = primary
    fallback_url, fallback_ca, real_fallback_pin = fallback
    return FleetConnection(
        PathConfig(primary_url, primary_pin, ca_file=primary_ca),
        PathConfig(
            _localhost(fallback_url),
            fallback_pin or real_fallback_pin,
            ca_file=fallback_ca,
        ),
        clock=clock,
    )


def test_requests_use_the_primary_while_it_works(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    with (
        run_recording_tls_server(tmp_path / "p", status_code=200) as (*primary, p_seen),
        run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
            *fallback,
            f_seen,
        ),
    ):
        connection = _real_connection(tuple(primary), tuple(fallback), FakeClock())  # type: ignore[arg-type]
        with connection.client() as client:
            for _ in range(4):
                assert client.get("/v1/commands").status_code == 200
        assert len(p_seen) == 4
        assert f_seen == []
        assert connection.active is PathRole.PRIMARY


def test_unreachable_primary_switches_to_the_fallback_with_pin_token_and_path(
    tmp_path: Path,
) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    # Primary is a pinned address nobody listens on (a closed port).
    with run_recording_tls_server(tmp_path / "p", status_code=200) as (*primary, _p_seen):
        primary_url, primary_ca, primary_pin = primary
    with run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
        *fallback,
        f_seen,
    ):
        connection = _real_connection(
            (primary_url, primary_ca, primary_pin),
            tuple(fallback),  # type: ignore[arg-type]
            FakeClock(),
        )
        with connection.client() as client:
            client.headers["Authorization"] = "Bearer secret-token"
            for _ in range(3):
                with pytest.raises(httpx.TransportError):
                    client.post("/v1/heartbeat", json={"x": 1})
            assert connection.active is PathRole.FALLBACK
            response = client.post("/v1/heartbeat", json={"x": 2})
        assert response.status_code == 200
        probes = [seen for seen in f_seen if seen["path"] == "/healthz"]
        delivered = [seen for seen in f_seen if seen["path"] == "/v1/heartbeat"]
        assert len(probes) == 1
        assert "Authorization" not in probes[0]  # the probe is unauthenticated
        assert len(delivered) == 1
        assert delivered[0]["Authorization"] == "Bearer secret-token"
        assert delivered[0]["Host"].startswith("localhost:")  # not the primary's host


def test_a_wrong_pin_on_the_fallback_means_it_is_never_used_and_never_sees_a_byte(
    tmp_path: Path,
) -> None:
    """Equally strict on both paths (card B307C101): the fallback gets no
    shortcut. A fallback presenting a certificate other than its pin is not
    switched to, and no request -- probe or bearer token -- is delivered."""

    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    with run_recording_tls_server(tmp_path / "p", status_code=200) as (*primary, _p_seen):
        primary_url, primary_ca, primary_pin = primary
    with run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
        *fallback,
        f_seen,
    ):
        connection = _real_connection(
            (primary_url, primary_ca, primary_pin),
            tuple(fallback),  # type: ignore[arg-type]
            FakeClock(),
            fallback_pin="sha256:" + "0" * 64,
        )
        with connection.client() as client:
            client.headers["Authorization"] = "Bearer secret-token"
            for _ in range(6):
                with pytest.raises(httpx.TransportError):
                    client.post("/v1/heartbeat", json={"x": 1})
        assert connection.active is PathRole.PRIMARY
        assert connection.report().fallback is PathState.FAILING
        assert f_seen == []


def test_a_503_from_the_primary_counts_as_a_path_failure_and_a_401_does_not(
    tmp_path: Path,
) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    primary_status = {"code": 401}
    with (
        run_recording_tls_server(
            tmp_path / "p", status_code=lambda: primary_status["code"]
        ) as (*primary, _p_seen),
        run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
            *fallback,
            f_seen,
        ),
    ):
        connection = _real_connection(tuple(primary), tuple(fallback), FakeClock())  # type: ignore[arg-type]
        with connection.client() as client:
            for _ in range(5):
                assert client.get("/v1/commands").status_code == 401
            assert connection.active is PathRole.PRIMARY  # a bad token is not a bad path
            primary_status["code"] = 500
            for _ in range(5):
                assert client.get("/v1/commands").status_code == 500
            assert connection.active is PathRole.PRIMARY  # only 502/503/504 count
            primary_status["code"] = 503
            for _ in range(3):
                assert client.get("/v1/commands").status_code == 503
            assert connection.active is PathRole.FALLBACK
            assert client.get("/v1/commands").status_code == 200
        assert [seen["path"] for seen in f_seen] == ["/healthz", "/v1/commands"]


def test_return_to_the_primary_once_it_is_healthy_again_end_to_end(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    primary_status = {"code": 503}
    clock = FakeClock()
    with (
        run_recording_tls_server(
            tmp_path / "p", status_code=lambda: primary_status["code"]
        ) as (*primary, p_seen),
        run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
            *fallback,
            f_seen,
        ),
    ):
        connection = _real_connection(tuple(primary), tuple(fallback), clock)  # type: ignore[arg-type]
        with connection.client() as client:
            for _ in range(3):
                client.get("/v1/commands")
            assert connection.active is PathRole.FALLBACK
            connection.maintenance()
            primary_status["code"] = 200  # the main path recovers
            for _ in range(6):
                clock.advance(60)
                connection.maintenance()
            assert connection.active is PathRole.PRIMARY
            before = len(p_seen)
            assert client.get("/v1/commands").status_code == 200
            assert len(p_seen) == before + 1
            assert [seen["path"] for seen in f_seen].count("/v1/commands") == 0


def test_a_streamed_response_passes_through_the_failover_transport(tmp_path: Path) -> None:
    """The SSE command channel uses `client.stream(...)` -- it must work
    through the failover transport exactly as through a plain pinned one."""

    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    with (
        run_recording_tls_server(tmp_path / "p", status_code=200) as (*primary, p_seen),
        run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
            *fallback,
            _f_seen,
        ),
    ):
        connection = _real_connection(tuple(primary), tuple(fallback), FakeClock())  # type: ignore[arg-type]
        with connection.client() as client, client.stream("GET", "/v1/commands") as response:
            assert response.status_code == 200
            assert response.read() == b""
        assert [seen["path"] for seen in p_seen] == ["/v1/commands"]


def test_every_client_shares_the_one_switching_state(tmp_path: Path) -> None:
    """The agent builds one client per background thread -- they must agree
    on the active path."""

    (tmp_path / "p").mkdir()
    (tmp_path / "f").mkdir()
    with run_recording_tls_server(tmp_path / "p", status_code=200) as (*primary, _p_seen):
        primary_url, primary_ca, primary_pin = primary
    with run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
        *fallback,
        f_seen,
    ):
        connection = _real_connection(
            (primary_url, primary_ca, primary_pin),
            tuple(fallback),  # type: ignore[arg-type]
            FakeClock(),
        )
        with connection.client() as first, connection.client() as second:
            for _ in range(3):
                with pytest.raises(httpx.TransportError):
                    first.get("/v1/commands")
            assert second.get("/v1/commands").status_code == 200
        assert [seen["path"] for seen in f_seen] == ["/healthz", "/v1/commands"]


def test_the_default_probe_never_relaxes_verification(tmp_path: Path) -> None:
    """The probe goes through `build_client` -- an untrusted CA is refused
    even with a matching pin, like for every other request."""

    (tmp_path / "f").mkdir()
    with run_recording_tls_server(tmp_path / "f", common_name="localhost", status_code=200) as (
        *fallback,
        f_seen,
    ):
        url, _ca, pin = fallback
        connection = FleetConnection(
            PRIMARY,
            PathConfig(_localhost(url), pin),  # no ca_file: system trust store
            clock=FakeClock(),
        )
        connection.maintenance()
        assert connection.report().fallback is PathState.FAILING
        assert f_seen == []


# -- corners: configuration, races, a failing probe --------------------------


def test_a_fallback_with_another_path_prefix_is_refused_at_construction() -> None:
    with pytest.raises(InvalidFleetAddress):
        FleetConnection(
            PathConfig("https://main.example.org/api", PIN_A),
            PathConfig("https://spare.example.net/other", PIN_B),
        )


def test_a_switch_decided_by_another_thread_during_the_probe_wins() -> None:
    """While one thread probes, another may already have switched: the first
    must not switch a second time or overwrite the state."""

    clock = FakeClock()
    holder: list[FleetConnection] = []

    def racing_probe(_path: PathConfig) -> bool:
        connection = holder[0]
        with connection._lock:
            connection._switch_to(PathRole.FALLBACK)
        return True

    connection = FleetConnection(PRIMARY, FALLBACK, clock=clock, probe=racing_probe)
    holder.append(connection)
    _fail(connection, PathRole.PRIMARY, 3)
    assert connection.active is PathRole.FALLBACK
    assert connection.report().fallback is PathState.UNKNOWN  # the loser wrote nothing


def test_maintenance_ignores_its_probe_when_the_path_changed_meanwhile() -> None:
    clock = FakeClock()
    holder: list[FleetConnection] = []

    def racing_probe(_path: PathConfig) -> bool:
        connection = holder[0]
        with connection._lock:
            connection._switch_to(PathRole.FALLBACK)
        return True

    connection = FleetConnection(PRIMARY, FALLBACK, clock=clock, probe=racing_probe)
    holder.append(connection)
    connection.maintenance()
    assert connection.active is PathRole.FALLBACK
    assert connection.report().fallback is PathState.UNKNOWN


def test_a_crashing_probe_does_not_end_the_maintenance_thread() -> None:
    stop = threading.Event()
    calls: list[int] = []

    def broken_probe(_path: PathConfig) -> bool:
        calls.append(1)
        if len(calls) >= 2:
            stop.set()
        raise RuntimeError("probe bug")

    clock = FakeClock()
    connection = FleetConnection(PRIMARY, FALLBACK, clock=clock, probe=broken_probe)

    original_wait = stop.wait

    def wait(timeout: float | None = None) -> bool:
        clock.advance(10_000)  # every tick finds the standby probe due again
        return original_wait(timeout)

    stop.wait = wait  # type: ignore[method-assign]
    connection.run_maintenance(stop, tick_s=0.01)
    assert len(calls) >= 2


# -- choosing the path at start-up -------------------------------------------


def test_start_keeps_a_healthy_primary_and_does_not_touch_the_fallback() -> None:
    connection, _clock, probe = _connection()
    connection.select_initial_path()
    assert probe.calls == [PRIMARY.address]
    assert connection.active is PathRole.PRIMARY
    assert connection.report().primary is PathState.OK
    assert connection.report().fallback is PathState.UNKNOWN


def test_start_with_a_dead_primary_begins_on_the_fallback() -> None:
    """A restart during an outage must not need three failed requests first
    -- a one-shot request such as the registration would never get there."""

    connection, _clock, probe = _connection()
    probe.healthy[PRIMARY.address] = False
    connection.select_initial_path()
    assert connection.active is PathRole.FALLBACK
    assert connection.report() == FleetPathReport(
        active=FleetPath.FALLBACK, primary=PathState.FAILING, fallback=PathState.OK
    )


def test_start_with_both_paths_dead_stays_on_the_primary() -> None:
    connection, _clock, probe = _connection()
    probe.healthy[PRIMARY.address] = False
    probe.healthy[FALLBACK.address] = False
    connection.select_initial_path()
    assert connection.active is PathRole.PRIMARY
    assert connection.report() == FleetPathReport(
        active=FleetPath.PRIMARY, primary=PathState.FAILING, fallback=PathState.FAILING
    )


def test_start_without_a_fallback_probes_nothing() -> None:
    connection, _clock, probe = _connection(fallback=None)
    connection.select_initial_path()
    assert probe.calls == []
