"""Section 8 "fault open" (longer than 2 h, medium) and "battery low" (weakest
cell under 20 %, low): one alarm, one all-clear, visible in the UI and told to
people in plain German (card B6895EC3)."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults and test_alarms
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
)
from fleet.storage import Storage
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import ensure_assigned, set_apartment_token
from tests.test_alarms import smtp_server  # noqa: F401 -- fixture
from tests.test_control_stalled import _events, _Notifier
from tests.test_ui_faults import (  # noqa: F401 -- fixtures
    APARTMENT,
    _login,
    _make_apartment,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

_OLD = timedelta(hours=3)
_YOUNG = timedelta(minutes=30)


def _payload(
    at: datetime,
    *,
    fault_age: timedelta | None = None,
    battery: int | None = 80,
    reachable: bool = True,
) -> dict[str, object]:
    faults = []
    if fault_age is not None:
        faults = [{"kind": "sensor_fault", "since": (at - fault_age).isoformat(), "zone": "Bad"}]
    devices = {
        "zigbee_bridge": "connected",
        "weakest_battery_percent": battery,
        "silent_devices": 0,
    }
    return {
        "apartment": APARTMENT,
        "sent_at": at.isoformat(),
        "agent": "0.1.0",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"reachable": reachable},
        "devices": devices if reachable else None,
        "system": {"uptime_s": 86400},
        "open_faults": faults,
    }


def _run(storage: Storage, at: datetime, notifier: _Notifier, **kwargs: object) -> None:
    heartbeat = Heartbeat.model_validate(_payload(at, **kwargs))  # type: ignore[arg-type]
    storage.save_heartbeat(APARTMENT, heartbeat, at)
    check_absence_alarms(storage, at + timedelta(seconds=1), [notifier])


_RULES = [
    (AlarmKind.FAULT_OPEN, Urgency.MEDIUM, {"fault_age": _OLD}, {}),
    (AlarmKind.BATTERY_LOW, Urgency.LOW, {"battery": 19}, {"battery": 20}),
]


@pytest.mark.parametrize(("kind", "urgency", "bad", "good"), _RULES)
def test_rule_raises_once_and_clears_once(
    storage: Storage,
    kind: AlarmKind,
    urgency: Urgency,
    bad: dict[str, object],
    good: dict[str, object],
) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()

    for offset, state in enumerate((bad, bad, good, good)):
        _run(storage, start + timedelta(minutes=offset), notifier, **state)

    assert _events(notifier) == [(kind, urgency, "raised"), (kind, urgency, "cleared")]


@pytest.mark.parametrize(
    "state",
    [{"fault_age": timedelta(hours=2)}, {"battery": 20}, {"battery": None}],
    ids=["exactly-two-hours", "battery-at-limit", "no-battery-device"],
)
def test_no_alarm_at_or_above_the_limit(storage: Storage, state: dict[str, object]) -> None:
    _make_apartment(storage)
    notifier = _Notifier()

    _run(storage, datetime.now(UTC), notifier, **state)

    assert notifier.seen == []


@pytest.mark.parametrize(("kind", "urgency", "bad", "good"), _RULES)
def test_open_alarm_stays_while_the_apartment_cannot_tell(
    storage: Storage,
    kind: AlarmKind,
    urgency: Urgency,
    bad: dict[str, object],
    good: dict[str, object],
) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()
    _run(storage, start, notifier, **bad)

    _run(storage, start + timedelta(minutes=2), notifier, reachable=False)

    assert [n for n in notifier.seen if n.kind is kind and n.event == "cleared"] == []


def test_end_to_end_over_http_and_mail(
    storage: Storage,
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    smtp_server,  # type: ignore[no-untyped-def]
) -> None:
    """Heartbeat over the real endpoint, alarm check, mail at a real SMTP
    server, the UI places that name the state, then both all-clears."""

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
    property_ = storage.create_property("Gartenweg 8", "Gartenweg 8")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label="Wohnung 01",
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )
    ensure_assigned(storage, APARTMENT)
    place = "Gartenweg 8 · Wohnung 01"
    set_apartment_token(storage, APARTMENT, "device-token")
    headers = {"Authorization": "Bearer device-token"}

    def report(**state: object) -> None:
        body = _payload(datetime.now(UTC), **state)  # type: ignore[arg-type]
        response = client.post("/v1/heartbeat", json=body, headers=headers)
        assert response.status_code == 204, response.text
        check_absence_alarms(storage, datetime.now(UTC), [mail])

    def mails() -> dict[str, str]:
        parsed = [
            email.message_from_bytes(envelope.content, policy=policy.default)
            for envelope in handler.envelopes
        ]
        return {str(m["Subject"]): m.get_content() for m in parsed}

    report(fault_age=_OLD, battery=12)

    raised = mails()
    assert set(raised) == {
        f"Alarm: Störung seit über 2 Stunden offen – {place}",
        f"Alarm: Batterie fast leer – {place}",
    }
    fault = raised[f"Alarm: Störung seit über 2 Stunden offen – {place}"]
    assert "Dringlichkeit: mittel" in fault
    assert "Gemeldet:" in fault and "auf der Seite der Wohnung" in fault
    battery = raised[f"Alarm: Batterie fast leer – {place}"]
    assert "Dringlichkeit: niedrig" in battery
    assert "Batterie tauschen" in battery
    for body in raised.values():
        assert "fault_open" not in body and "battery_low" not in body and "Bad" not in body

    _login(client, password, totp_secret)
    for url in ("/ui/", f"/ui/apartments/{APARTMENT}"):
        page = client.get(url)
        assert page.status_code == 200, url
        assert "Störung seit über 2 Stunden offen" in page.text, url
        assert "Batterie fast leer" in page.text, url
        assert "fault_open" not in page.text and "battery_low" not in page.text, url

    report(fault_age=_YOUNG, battery=100)

    cleared = set(mails()) - set(raised)
    assert cleared == {
        f"Entwarnung: Keine Störung mehr seit über 2 Stunden offen – {place}",
        f"Entwarnung: Batterie wieder in Ordnung – {place}",
    }
    assert len(handler.envelopes) == 4
    overview = client.get("/ui/").text
    assert "Batterie wieder in Ordnung" in overview
    assert "Keine Störung mehr seit über 2 Stunden offen" in overview
    detail = client.get(f"/ui/apartments/{APARTMENT}").text
    assert "behoben" in detail or "beendet" in detail
