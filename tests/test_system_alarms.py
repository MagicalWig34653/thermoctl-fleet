"""Section 8's remaining four rules (card B6895EC3): disk full (under 10 % free),
clock drift (more than 60 s), signal quality dropping (worst value under 30 over
several days) and version gap (more than two versions behind)."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults
from __future__ import annotations

import email
from datetime import UTC, datetime, timedelta
from email import policy

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import (
    AlarmKind,
    SmtpConfig,
    SmtpNotifier,
    SmtpTlsMode,
    Urgency,
    check_absence_alarms,
    version_distance,
)
from fleet.storage import Storage
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import set_apartment_token
from tests.test_alarms import smtp_server  # noqa: F401 -- fixture
from tests.test_control_stalled import _events, _Notifier
from tests.test_ui_faults import (  # noqa: F401 -- fixtures
    APARTMENT,
    _make_apartment,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

OTHER = "house-a-02"


def _body(
    at: datetime,
    *,
    apartment: str = APARTMENT,
    signal: int | None = 80,
    agent: str = "0.9.0",
    thermoctl: str | None = "0.9.0",
    disk: int | None = 50,
    data: int | None = None,
    drift: float | None = 0.0,
) -> dict[str, object]:
    body: dict[str, object] = {
        "apartment": apartment,
        "sent_at": at.isoformat(),
        "agent": agent,
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"reachable": True, "version": thermoctl},
        "devices": {
            "zigbee_bridge": "connected",
            "worst_signal_quality": signal,
            "silent_devices": 0,
        },
        "system": {"uptime_s": 86400, "disk_free_percent": disk, "clock_drift_s": drift},
    }
    if data is not None:
        body["storage"] = {"medium": "emmc", "data_free_percent": data}
    return body


def _save(storage: Storage, at: datetime, **state: object) -> None:
    body = _body(at, **state)  # type: ignore[arg-type]
    storage.save_heartbeat(str(body["apartment"]), Heartbeat.model_validate(body), at)


def _check(storage: Storage, at: datetime, notifier: _Notifier) -> None:
    check_absence_alarms(storage, at + timedelta(seconds=1), [notifier])


def _of(notifier: _Notifier, kind: AlarmKind) -> list[tuple[AlarmKind, Urgency, str]]:
    return [event for event in _events(notifier) if event[0] is kind]


def _cycle(
    storage: Storage, states: tuple[dict[str, object], ...]
) -> _Notifier:
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()
    for offset, state in enumerate(states):
        at = start + timedelta(minutes=offset)
        _save(storage, at, **state)  # type: ignore[arg-type]
        _check(storage, at, notifier)
    return notifier


@pytest.mark.parametrize(
    ("kind", "bad", "good"),
    [
        (AlarmKind.DISK_FULL, {"disk": 9}, {"disk": 10}),
        (AlarmKind.DISK_FULL, {"disk": 80, "data": 9}, {"disk": 80, "data": 10}),
        (AlarmKind.CLOCK_DRIFT, {"drift": 61.0}, {"drift": 60.0}),
        (AlarmKind.CLOCK_DRIFT, {"drift": -61.0}, {"drift": -60.0}),
    ],
    ids=["disk", "data-partition", "clock-ahead", "clock-behind"],
)
def test_medium_rule_raises_once_and_clears_once(
    storage: Storage, kind: AlarmKind, bad: dict[str, object], good: dict[str, object]
) -> None:
    _make_apartment(storage)

    notifier = _cycle(storage, (bad, bad, good, good))

    assert _of(notifier, kind) == [
        (kind, Urgency.MEDIUM, "raised"),
        (kind, Urgency.MEDIUM, "cleared"),
    ]


def test_the_data_partition_wins_over_a_full_system_partition(storage: Storage) -> None:
    """A read-only system partition is always full; the page hides it too."""

    _make_apartment(storage)

    notifier = _cycle(storage, ({"disk": 0, "data": 60},))

    assert notifier.seen == []


@pytest.mark.parametrize(
    ("kind", "bad", "unknown"),
    [
        (AlarmKind.DISK_FULL, {"disk": 9}, {"disk": None}),
        (AlarmKind.CLOCK_DRIFT, {"drift": 300.0}, {"drift": None}),
    ],
)
def test_open_alarm_stays_without_a_value(
    storage: Storage, kind: AlarmKind, bad: dict[str, object], unknown: dict[str, object]
) -> None:
    _make_apartment(storage)

    notifier = _cycle(storage, (bad, unknown))

    assert [event for _, _, event in _of(notifier, kind)] == ["raised"]


def _history(storage: Storage, now: datetime, readings: dict[float, int | None]) -> None:
    """One heartbeat per entry: hours before `now` -> worst signal quality."""

    for hours, signal in sorted(readings.items(), reverse=True):
        _save(storage, now - timedelta(hours=hours), signal=signal)


def test_signal_weak_over_three_days_raises_once_and_clears_once(storage: Storage) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    notifier = _Notifier()
    _history(storage, now, {72: 20, 50: 20, 40: 25, 10: 29, 0: 29})

    _check(storage, now, notifier)
    _check(storage, now, notifier)
    assert _of(notifier, AlarmKind.SIGNAL_WEAK) == [
        (AlarmKind.SIGNAL_WEAK, Urgency.LOW, "raised")
    ]

    later = now + timedelta(minutes=2)
    _save(storage, later, signal=30)
    _check(storage, later, notifier)
    assert _of(notifier, AlarmKind.SIGNAL_WEAK)[1:] == [
        (AlarmKind.SIGNAL_WEAK, Urgency.LOW, "cleared")
    ]


@pytest.mark.parametrize(
    "readings",
    [
        {10: 20, 0: 20},  # only one day of data
        {70: 20, 10: 20, 0: 20},  # a day without any reading
        {70: 20, 40: 30, 10: 20, 0: 20},  # one good value in between
        {70: None, 40: 20, 10: 20, 0: 20},
        {71: 20, 50: 20, 40: 20, 10: 20, 0: 20},  # not yet three full days
        {49: 20, 25: 20, 0: 20},  # just over two days
    ],
    ids=["one-day", "gap", "recovered-in-between", "no-value-on-the-first-day", "71h", "49h"],
)
def test_signal_is_not_alarmed_before_it_is_weak_for_days(
    storage: Storage, readings: dict[float, int | None]
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    notifier = _Notifier()
    _history(storage, now, readings)

    _check(storage, now, notifier)

    assert _of(notifier, AlarmKind.SIGNAL_WEAK) == []


@pytest.mark.parametrize(
    ("own", "newest", "distance"),
    [
        ("0.9.0", "0.9.2", 2),
        ("0.9.0", "0.9.3", 3),
        ("0.9.5", "0.12.0", 3),
        ("0.9.0", "0.9.0", 0),
        ("0.10.0", "0.9.9", 0),
        ("1.9.0", "4.0.0", 3),
        ("0.1.0-dev", "0.1.4", 4),
        ("unknown", "0.1.4", None),
    ],
)
def test_version_distance(own: str, newest: str, distance: int | None) -> None:
    assert version_distance(own, newest) == distance


@pytest.mark.parametrize("field", ["agent", "thermoctl"])
def test_version_gap_raises_once_and_clears_once(storage: Storage, field: str) -> None:
    _make_apartment(storage)
    _make_apartment(storage, OTHER)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()

    for offset, own in enumerate(("0.9.0", "0.9.0", "0.9.1")):
        at = start + timedelta(minutes=offset)
        _save(storage, at, apartment=OTHER, **{field: "0.9.3"})
        _save(storage, at, **{field: own})
        _check(storage, at, notifier)

    assert [(n.apartment_id, n.urgency, n.event) for n in notifier.seen] == [
        (APARTMENT, Urgency.LOW, "raised"),
        (APARTMENT, Urgency.LOW, "cleared"),
    ]
    assert {n.kind for n in notifier.seen} == {AlarmKind.VERSION_GAP}


def test_no_version_gap_without_a_thermoctl_version(storage: Storage) -> None:
    _make_apartment(storage)

    notifier = _cycle(storage, ({"thermoctl": None},))

    assert notifier.seen == []


def test_end_to_end_over_http_and_mail(
    storage: Storage,
    client: TestClient,
    smtp_server,  # type: ignore[no-untyped-def]
) -> None:
    """Heartbeats over the real endpoint, alarm check, German mails at a real
    SMTP server, then all four all-clears."""

    host, port, handler = smtp_server
    mail = SmtpNotifier(
        SmtpConfig(
            host=host,
            port=port,
            from_addr="fleet@example.invalid",
            to_addrs=("landlord@example.invalid",),
            tls_mode=SmtpTlsMode.PLAINTEXT,
        )
    )
    _make_apartment(storage)
    _make_apartment(storage, OTHER)
    set_apartment_token(storage, APARTMENT, "device-token")
    now = datetime.now(UTC)
    _history(storage, now, {73: 20, 50: 20, 40: 20, 10: 20})

    def report(**state: object) -> None:
        body = _body(datetime.now(UTC), **state)  # type: ignore[arg-type]
        response = client.post(
            "/v1/heartbeat", json=body, headers={"Authorization": "Bearer device-token"}
        )
        assert response.status_code == 204, response.text
        check_absence_alarms(storage, datetime.now(UTC), [mail])

    def subjects() -> list[str]:
        return [
            str(email.message_from_bytes(e.content, policy=policy.default)["Subject"])
            for e in handler.envelopes
        ]

    _save(storage, now, apartment=OTHER, agent="0.9.3")
    report(signal=20, disk=5, drift=120.0)

    titles = [
        "Speicher der Basisstation fast voll",
        "Uhr der Basisstation geht falsch",
        "Software veraltet",
        "Funkempfang seit Tagen schwach",
    ]
    assert [s.split(" – ")[0] for s in subjects()] == [f"Alarm: {t}" for t in titles]

    handler.envelopes.clear()
    report(agent="0.9.3")

    assert [s.split(" – ")[0] for s in subjects()] == [
        "Entwarnung: Wieder genug Speicher frei",
        "Entwarnung: Uhr der Basisstation geht wieder richtig",
        "Entwarnung: Software wieder aktuell genug",
        "Entwarnung: Funkempfang wieder in Ordnung",
    ]
