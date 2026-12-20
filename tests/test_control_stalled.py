"""Section 8 "control stalled": the last control decision is older than three
control cycles -- one high-urgency alarm, one all-clear, visible in the UI and
told to people in plain German (card B6895EC3)."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults and test_alarms
from __future__ import annotations

import email
import re
from datetime import UTC, datetime, timedelta
from email import policy

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import (
    AlarmKind,
    AlarmNotification,
    SmtpConfig,
    SmtpNotifier,
    SmtpTlsMode,
    Urgency,
    check_absence_alarms,
)
from fleet.storage import Storage
from fleet.ui_house import build_house_overview
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import ensure_assigned, set_apartment_token
from tests.test_alarms import smtp_server  # noqa: F401 -- fixture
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

_STALE = timedelta(minutes=10)
_FRESH = timedelta(seconds=40)


class _Notifier:
    def __init__(self) -> None:
        self.seen: list[AlarmNotification] = []

    def notify(self, notification: AlarmNotification) -> None:
        self.seen.append(notification)

    def notify_raw(self, subject: str, payload: object) -> None:
        raise AssertionError("not used")


def _payload(
    at: datetime,
    age: timedelta | None,
    *,
    reachable: bool = True,
    uptime_s: int | None = 86400,
) -> dict[str, object]:
    control = None
    if reachable:
        control = {
            "last_decision": None if age is None else (at - age).isoformat(),
            "zones": 3,
            "zones_with_heat_demand": 1,
            "zones_without_reading": 0,
        }
    return {
        "apartment": APARTMENT,
        "sent_at": at.isoformat(),
        "agent": "0.1.0",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"reachable": reachable},
        "control": control,
        "system": {"uptime_s": uptime_s},
        "open_faults": [],
    }


def _save(storage: Storage, at: datetime, age: timedelta | None, **kwargs: object) -> None:
    heartbeat = Heartbeat.model_validate(_payload(at, age, **kwargs))  # type: ignore[arg-type]
    storage.save_heartbeat(APARTMENT, heartbeat, at)


def _events(notifier: _Notifier) -> list[tuple[AlarmKind, Urgency, str]]:
    return [(n.kind, n.urgency, n.event) for n in notifier.seen]


def test_stalled_control_raises_one_high_alarm_and_clears_again(storage: Storage) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()
    _save(storage, start, _STALE)

    check_absence_alarms(storage, start + timedelta(seconds=10), [notifier])
    check_absence_alarms(storage, start + timedelta(seconds=40), [notifier])

    assert _events(notifier) == [(AlarmKind.CONTROL_STALLED, Urgency.HIGH, "raised")]

    _save(storage, start + timedelta(minutes=2), _FRESH)
    check_absence_alarms(storage, start + timedelta(minutes=2, seconds=10), [notifier])
    check_absence_alarms(storage, start + timedelta(minutes=2, seconds=40), [notifier])

    assert _events(notifier)[1:] == [(AlarmKind.CONTROL_STALLED, Urgency.HIGH, "cleared")]


@pytest.mark.parametrize(
    ("age", "uptime_s"),
    [
        (timedelta(minutes=3), 86400),  # exactly three cycles is not "older than"
        (None, 86400),  # no decision yet
        (_STALE, 100),  # just booted: the first cycle has not run yet
    ],
)
def test_no_alarm_without_a_stalled_control(
    storage: Storage, age: timedelta | None, uptime_s: int
) -> None:
    _make_apartment(storage)
    at = datetime.now(UTC)
    notifier = _Notifier()
    _save(storage, at, age, uptime_s=uptime_s)

    check_absence_alarms(storage, at, [notifier])

    assert notifier.seen == []
    assert build_house_overview(storage, at)[0].status == "ok"


def test_unknown_uptime_does_not_hide_a_stalled_control(storage: Storage) -> None:
    _make_apartment(storage)
    at = datetime.now(UTC)
    notifier = _Notifier()
    _save(storage, at, _STALE, uptime_s=None)

    check_absence_alarms(storage, at, [notifier])

    assert _events(notifier) == [(AlarmKind.CONTROL_STALLED, Urgency.HIGH, "raised")]


@pytest.mark.parametrize(
    "unknown", [{"age": None}, {"age": None, "reachable": False}]
)
def test_an_open_alarm_stays_while_the_control_state_is_unknown(
    storage: Storage, unknown: dict[str, object]
) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()
    _save(storage, start, _STALE)
    check_absence_alarms(storage, start, [notifier])

    later = start + timedelta(minutes=2)
    _save(storage, later, **unknown)  # type: ignore[arg-type]
    check_absence_alarms(storage, later, [notifier])

    assert [n for n in notifier.seen if n.event == "cleared"] == []


def test_stalled_control_end_to_end_over_http_and_mail(
    storage: Storage,
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    smtp_server,  # type: ignore[no-untyped-def]
) -> None:
    """Heartbeat over the real endpoint, alarm check, mail at a real SMTP
    server, every UI place that names the state, then the all-clear."""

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

    def report(age: timedelta) -> datetime:
        now = datetime.now(UTC)
        response = client.post("/v1/heartbeat", json=_payload(now, age), headers=headers)
        assert response.status_code == 204, response.text
        check_absence_alarms(storage, datetime.now(UTC), [mail])
        return now

    def messages() -> list[tuple[str, str]]:
        parsed = [
            email.message_from_bytes(envelope.content, policy=policy.default)
            for envelope in handler.envelopes
        ]
        return [(str(m["Subject"]), m.get_content()) for m in parsed]

    report(_STALE)

    ((subject, body),) = messages()
    assert subject == f"Alarm: Regelung steht – {place}"
    assert f"Wohnung: {place}" in body
    assert APARTMENT not in subject + body
    assert "thermoctl" not in subject + body
    assert "Dringlichkeit: hoch" in body
    assert "Bitte prüfen" in body
    assert "control_stalled" not in body

    _login(client, password, totp_secret)
    for url in ("/ui/", f"/ui/apartments/{APARTMENT}", "/ui/apartments", "/ui/tasks"):
        page = client.get(url)
        assert page.status_code == 200, url
        assert "Regelung steht" in page.text, url
        assert "control_stalled" not in page.text, url
    tasks_page = client.get("/ui/tasks").text
    # How long nothing has been controlled, not when the station last reported.
    for url in ("/ui/", "/ui/tasks"):
        assert "seit 10 Min." in client.get(url).text, url
    assert re.search(r"Verbindung &amp; Störungen.{0,120}1 offen", tasks_page, re.DOTALL)

    report(_FRESH)

    subject, body = messages()[-1]
    assert len(messages()) == 2
    assert subject == f"Entwarnung: Regelung läuft wieder – {place}"
    assert "Beendet:" in body
    assert "Dringlichkeit" not in body
    assert "Regelung läuft wieder" in client.get("/ui/").text
    assert build_house_overview(storage, datetime.now(UTC))[0].status == "ok"


def test_unreachable_heating_control_mail_uses_no_system_name(
    smtp_server,  # type: ignore[no-untyped-def]
) -> None:
    host, port, handler = smtp_server
    SmtpNotifier(
        SmtpConfig(
            host=host,
            port=port,
            from_addr="fleet@example.invalid",
            to_addrs=("landlord@example.invalid",),
            tls_mode=SmtpTlsMode.PLAINTEXT,
        )
    ).notify(
        AlarmNotification(
            apartment_id=APARTMENT,
            kind=AlarmKind.THERMOCTL_UNREACHABLE,
            urgency=Urgency.HIGH,
            event="raised",
            raised_at=datetime.now(UTC),
        )
    )

    (envelope,) = handler.envelopes
    message = email.message_from_bytes(envelope.content, policy=policy.default)
    assert str(message["Subject"]).startswith("Alarm: Heizungssteuerung nicht erreichbar – ")
    assert "thermoctl" not in str(message["Subject"]) + message.get_content()
