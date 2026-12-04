"""Unknown values of a heartbeat (card 0DC50CB8, protocol 15): shown as
"unbekannt", never as "None", 0 or a finding; a fault without a zone (the
Zigbee bridge) is shown and can be acknowledged."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from fleet.storage import Storage
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.test_ui_faults import (  # noqa: F401 -- fixtures
    APARTMENT,
    _extract_hidden_field,
    _login,
    _make_apartment,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)


def _unknown_heartbeat(*, faults: list[dict[str, str]] | None = None) -> Heartbeat:
    sent = datetime.now(UTC) - timedelta(seconds=30)
    return Heartbeat.model_validate(
        {
            "apartment": APARTMENT,
            "sent_at": sent.isoformat(),
            "agent": "0.1.0",
            "protocol_version": PROTOCOL_VERSION,
            "thermoctl": {"reachable": False},
            "system": {},
            "open_faults": faults or [],
        }
    )


def _store(storage: Storage, heartbeat: Heartbeat) -> None:
    _make_apartment(storage)
    storage.save_heartbeat(APARTMENT, heartbeat, datetime.now(UTC))


def _visible(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_apartment_page_says_unbekannt_instead_of_none(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _store(storage, _unknown_heartbeat())
    _login(client, password, totp_secret)

    text = " ".join(
        _visible(client.get(f"/ui/apartments/{APARTMENT}?ansicht={tab}").text)
        for tab in ("ueberblick", "technik")
    )

    assert "None" not in text
    for label in (
        "Schwächste Batterie",
        "Stille Geräte",
        "Zigbee-Bridge",
        "Modus",
        "Laufzeit",
        "Arbeitsspeicher frei",
        "Plattenplatz frei",
        "Uhrabweichung",
        "Letzte Regelentscheidung",
        "Zonen ohne Messwert",
    ):
        assert f"{label} unbekannt" in text, label
    assert "thermoctl erreichbar Nein" in text


def test_every_overview_page_copes_with_unknown_values(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _store(storage, _unknown_heartbeat())
    _login(client, password, totp_secret)

    for path in ("/ui/", "/ui/apartments", "/ui/tasks", "/ui/funk"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "None" not in _visible(response.text), path


def test_bridge_fault_without_zone_can_be_acknowledged(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    since = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    _store(
        storage,
        _unknown_heartbeat(
            faults=[{"kind": "bridge_fault", "since": since.isoformat(), "zone": ""}]
        ),
    )
    _login(client, password, totp_secret)
    page = client.get(f"/ui/apartments/{APARTMENT}").text
    assert "Zone ·" not in _visible(page)

    response = client.post(
        f"/ui/apartments/{APARTMENT}/faults/acknowledge",
        data={
            "fault_kind": "bridge_fault",
            "zone": "",
            "since": _extract_hidden_field(page, "since"),
            "note": "",
            "csrf_token": _extract_hidden_field(page, "csrf_token"),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303, response.text
