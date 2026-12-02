# ruff: noqa: F811 -- fixtures are imported from tests/test_ui_desired_state.py
"""Card 6ADE9278, step 1: register an external thermoctl instance (for example a
Home Assistant add-on) with the fleet.

End to end through the real app: the landlord creates an instance in the UI and
gets a one-time pairing code; the instance (a separate, cookie-less client) pairs
over the outgoing `/v1/external/*` API, reports version, health and room count,
the UI shows it; the landlord or the owner ends the connection and the token
stops working. The fleet never sends anything back (no command channel), which
is the "instance stays with its owner" part.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.permissions import Permission
from fleet.storage import ExternalInstanceRecord, Storage, UiUserRecord, get_storage
from tests.test_ui_desired_state import (  # noqa: F401 -- fixtures
    _extract_hidden_field,
    _login,
    password,
    storage,
    totp_secret,
    user_id,
)


@pytest.fixture
def client(storage: Storage, tmp_path: Path) -> Iterator[TestClient]:
    """Ending a connection also removes backups, so the app needs a blob root."""

    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_backup_storage] = lambda: BackupBlobStorage(tmp_path / "blobs")
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)
        app.dependency_overrides.pop(get_backup_storage, None)


_CODE_RE = re.compile(r'id="pairing-code" value="([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})"')


@pytest.fixture
def logged_in(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> TestClient:
    _login(client, password, totp_secret)
    return client


@pytest.fixture
def instance_client(client: TestClient) -> TestClient:
    """The external instance: same app, no UI session cookie."""

    return TestClient(client.app, base_url="https://testserver")


def _create(ui: TestClient, name: str = "HA Wohnzimmer") -> tuple[int, str]:
    csrf = _extract_hidden_field(ui.get("/ui/external").text, "csrf_token")
    response = ui.post("/ui/external", data={"name": name, "csrf_token": csrf})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    match = _CODE_RE.search(response.text)
    assert match, "the one-time pairing code must be shown on the page"
    href = re.search(r'data-instance="(\d+)"', response.text)
    assert href
    return int(href.group(1)), match.group(1)


def _pair(instance: TestClient, code: str, **extra: object) -> dict[str, object]:
    body = {
        "pairing_code": code,
        "thermoctl_version": "2.4.1",
        "platform": "home_assistant",
        **extra,
    }
    response = instance.post("/v1/external/pair", json=body)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _report(instance: TestClient, token: str, **override: object) -> int:
    body = {
        "thermoctl_version": "2.4.2",
        "platform": "home_assistant",
        "health": "ok",
        "room_count": 5,
        **override,
    }
    return instance.post(
        "/v1/external/status", json=body, headers={"Authorization": f"Bearer {token}"}
    ).status_code


def _list_text(ui: TestClient) -> str:
    response = ui.get("/ui/external")
    assert response.status_code == 200
    return response.text


def test_unauthenticated_list_redirects_to_login(client: TestClient) -> None:
    response = client.get("/ui/external", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/ui/login")


def test_empty_list_explains_how_to_start(logged_in: TestClient) -> None:
    text = _list_text(logged_in)
    assert "Noch keine externe Instanz" in text
    assert "Instanz registrieren" in text


def test_full_flow_create_pair_report_show_revoke(
    logged_in: TestClient, instance_client: TestClient, storage: Storage
) -> None:
    instance_id, code = _create(logged_in)

    waiting = _list_text(logged_in)
    assert "HA Wohnzimmer" in waiting
    assert "Wartet auf Kopplung" in waiting
    assert code not in waiting  # shown exactly once

    paired = _pair(instance_client, code)
    assert paired["instance_id"] == instance_id
    token = str(paired["token"])
    assert len(token) >= 32
    assert "Gekoppelt" in _list_text(logged_in)
    assert "2.4.1" in _list_text(logged_in)  # version from the pairing call

    assert _report(instance_client, token) == 204
    shown = _list_text(logged_in)
    assert "2.4.2" in shown
    assert "In Ordnung" in shown
    assert "5 Räume" in shown
    assert "Home Assistant" in shown
    assert token not in shown

    # Only hashes are stored.
    stored = storage.get_external_instance(instance_id)
    assert stored is not None
    assert stored.token_hash and token not in stored.token_hash
    assert stored.pairing_code_hash is None  # the code is spent

    # A fault report is shown as such.
    assert _report(instance_client, token, health="fault", room_count=1) == 204
    shown = _list_text(logged_in)
    assert "Störung" in shown
    assert "1 Raum" in shown

    csrf = _extract_hidden_field(shown, "csrf_token")
    revoke = logged_in.post(
        f"/ui/external/{instance_id}/revoke",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert revoke.status_code == 303
    assert "Getrennt" in _list_text(logged_in)
    assert _report(instance_client, token) == 403
    assert storage.get_external_instance(instance_id).token_hash is None  # type: ignore[union-attr]


def test_pairing_code_works_exactly_once(
    logged_in: TestClient, instance_client: TestClient
) -> None:
    _, code = _create(logged_in)
    _pair(instance_client, code)
    again = instance_client.post(
        "/v1/external/pair",
        json={"pairing_code": code, "thermoctl_version": "1", "platform": "standalone"},
    )
    assert again.status_code == 400
    assert again.json()["detail"] == "Pairing failed."


def test_unknown_and_expired_codes_fail_uniformly(
    logged_in: TestClient, instance_client: TestClient, storage: Storage
) -> None:
    instance_id, code = _create(logged_in)
    with storage.session() as session:
        session.execute(
            update(ExternalInstanceRecord)
            .where(ExternalInstanceRecord.id == instance_id)
            .values(
                pairing_expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
            )
        )
    expired = instance_client.post(
        "/v1/external/pair",
        json={"pairing_code": code, "thermoctl_version": "1", "platform": "standalone"},
    )
    unknown = instance_client.post(
        "/v1/external/pair",
        json={
            "pairing_code": "ZZZZ-ZZZZ-ZZZ2",
            "thermoctl_version": "1",
            "platform": "standalone",
        },
    )
    assert expired.status_code == unknown.status_code == 400
    assert expired.json() == unknown.json()


def test_pair_endpoint_is_throttled_per_ip(
    instance_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_REGISTRATION_THROTTLE_THRESHOLD", "3")
    statuses = [
        instance_client.post(
            "/v1/external/pair",
            json={
                "pairing_code": "ZZZZ-ZZZZ-ZZZ2",
                "thermoctl_version": "1",
                "platform": "standalone",
            },
        ).status_code
        for _ in range(5)
    ]
    assert statuses[:3] == [400, 400, 400]
    assert statuses[-1] == 429


def test_status_needs_a_valid_token(logged_in: TestClient, instance_client: TestClient) -> None:
    body = {
        "thermoctl_version": "1",
        "platform": "standalone",
        "health": "ok",
        "room_count": 1,
    }
    assert instance_client.post("/v1/external/status", json=body).status_code == 401
    wrong = instance_client.post(
        "/v1/external/status", json=body, headers={"Authorization": "Bearer nope"}
    )
    assert wrong.status_code == 403
    # An apartment token is not an external-instance token (separate namespaces).
    assert _report(instance_client, "agent_house7-a03_x") == 403


def test_status_rejects_room_names_and_temperatures(
    logged_in: TestClient, instance_client: TestClient
) -> None:
    _, code = _create(logged_in)
    token = str(_pair(instance_client, code)["token"])
    assert _report(instance_client, token, room_names=["Bad"]) == 422
    assert _report(instance_client, token, temperature_c=21.0) == 422
    assert _report(instance_client, token, room_count=-1) == 422


def test_owner_can_unpair_from_the_instance_side(
    logged_in: TestClient, instance_client: TestClient
) -> None:
    _, code = _create(logged_in)
    token = str(_pair(instance_client, code)["token"])
    headers = {"Authorization": f"Bearer {token}"}
    assert instance_client.post("/v1/external/unpair", headers=headers).status_code == 204
    assert _report(instance_client, token) == 403
    assert "Vom Besitzer getrennt" in _list_text(logged_in)


def test_silent_instance_is_shown_as_no_report(
    logged_in: TestClient,
    instance_client: TestClient,
    storage: Storage,
) -> None:
    instance_id, code = _create(logged_in)
    token = str(_pair(instance_client, code)["token"])
    assert _report(instance_client, token) == 204
    storage.record_external_status(
        instance_id,
        thermoctl_version="2.4.2",
        platform="home_assistant",
        health="ok",
        room_count=5,
        now=datetime.now(UTC) - timedelta(hours=3),
    )
    assert "Keine Meldung seit" in _list_text(logged_in)


def test_create_validates_name_and_csrf(logged_in: TestClient) -> None:
    csrf = _extract_hidden_field(_list_text(logged_in), "csrf_token")
    assert (
        logged_in.post("/ui/external", data={"name": "x", "csrf_token": "bad"}).status_code == 403
    )
    blank = logged_in.post("/ui/external", data={"name": "   ", "csrf_token": csrf})
    assert blank.status_code == 400
    assert "Bitte einen Namen" in blank.text
    long = logged_in.post("/ui/external", data={"name": "n" * 101, "csrf_token": csrf})
    assert long.status_code == 400


def test_revoke_validates_csrf_and_existence(logged_in: TestClient) -> None:
    csrf = _extract_hidden_field(_list_text(logged_in), "csrf_token")
    assert logged_in.post("/ui/external/1/revoke", data={"csrf_token": "bad"}).status_code == 403
    assert logged_in.post("/ui/external/999/revoke", data={"csrf_token": csrf}).status_code == 404


def test_viewer_role_sees_the_list_but_cannot_create_or_revoke(
    client: TestClient,
    storage: Storage,
    login_as: Callable[..., UiUserRecord],
) -> None:
    admin_role = storage.create_ui_role("Verwalter", {Permission.INVENTORY_MANAGE})
    viewer_role = storage.create_ui_role("Leser", set())
    instance = storage.create_external_instance(
        name="HA",
        pairing_code_hash="a" * 64,
        created_by=None,
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    del admin_role
    login_as(role_id=viewer_role.id)
    assert client.get("/ui/external").status_code == 200
    csrf = _extract_hidden_field(client.get("/ui/external").text, "csrf_token")
    assert client.post("/ui/external", data={"name": "x", "csrf_token": csrf}).status_code == 403
    assert (
        client.post(f"/ui/external/{instance.id}/revoke", data={"csrf_token": csrf}).status_code
        == 403
    )
