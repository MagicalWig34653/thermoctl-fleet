"""Gateway authentication and privacy boundary for an anonymous Zigbee snapshot."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from fleet.app import app
from fleet.storage import Storage, create_storage, downgrade, get_storage, upgrade
from protocol.zigbee_topology import MAX_REPORT_BYTES
from tests.conftest import set_apartment_token


@pytest.fixture
def gateway(tmp_path: Path) -> Iterator[tuple[TestClient, Storage, str]]:
    url = f"sqlite:///{tmp_path}/fleet.db"
    upgrade(url)
    storage = create_storage(url)
    token = token_urlsafe(32)
    set_apartment_token(storage, "wohnung-a", token)
    set_apartment_token(storage, "wohnung-b", token_urlsafe(32))
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver"), storage, token
    finally:
        app.dependency_overrides.pop(get_storage, None)
        storage.engine.dispose()


def snapshot(at: datetime) -> dict[str, Any]:
    return {
        "taken_at": at.isoformat(),
        "nodes": [
            {"role": "coordinator", "depth": 0, "lqi": None},
            {"role": "router", "depth": 1, "lqi": 180},
            {"role": "end_device", "depth": 2, "lqi": 40},
        ],
        "links": [{"source": 0, "target": 1, "lqi": 180}, {"source": 1, "target": 2, "lqi": 40}],
    }


def test_topology_requires_gateway_credentials(gateway: tuple[TestClient, Storage, str]) -> None:
    client, _, _ = gateway
    response = client.post("/v1/zigbee-topology", json=snapshot(datetime.now(UTC)))
    assert response.status_code == 401


def test_topology_is_anonymous_scoped_and_latest(
    gateway: tuple[TestClient, Storage, str],
) -> None:
    client, storage, token = gateway
    headers = {"Authorization": f"Bearer {token}"}
    now = datetime.now(UTC)
    payload = snapshot(now)
    for field in ("name", "room", "ieeeAddr"):
        extra = snapshot(now)
        extra["nodes"][1][field] = "private"
        assert client.post("/v1/zigbee-topology", headers=headers, json=extra).status_code == 422
    wrong_link = snapshot(now)
    wrong_link["links"][1]["target"] = len(wrong_link["nodes"])
    assert client.post("/v1/zigbee-topology", headers=headers, json=wrong_link).status_code == 422
    future = snapshot(now + timedelta(minutes=6))
    assert client.post("/v1/zigbee-topology", headers=headers, json=future).status_code == 422
    assert storage.get_zigbee_topology("wohnung-a") is None
    assert client.post("/v1/zigbee-topology", headers=headers, json=payload).status_code == 204
    old = snapshot(now - timedelta(minutes=1))
    old["nodes"] = old["links"] = []
    assert client.post("/v1/zigbee-topology", headers=headers, json=old).status_code == 204
    newest = storage.get_zigbee_topology("wohnung-a")
    assert newest is not None
    assert newest.model_dump(mode="json") == {
        **payload,
        "taken_at": now.isoformat().replace("+00:00", "Z"),
    }
    assert newest.worst_lqi == 40
    assert storage.get_zigbee_topology("wohnung-b") is None
    assert storage.get_latest_heartbeat("wohnung-a") is None


def test_topology_maximum_body_size(gateway: tuple[TestClient, Storage, str]) -> None:
    client, _, token = gateway
    response = client.post(
        "/v1/zigbee-topology",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        content=b" " * (MAX_REPORT_BYTES + 1),
    )
    assert response.status_code == 413


def test_only_reports_after_tenant_change_are_kept(
    gateway: tuple[TestClient, Storage, str],
) -> None:
    client, storage, token = gateway
    now = datetime.now(UTC)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        client.post("/v1/zigbee-topology", headers=headers, json=snapshot(now)).status_code == 204
    )

    storage.rotate_apartment_token_for_tenant_change(
        "wohnung-a",
        "Mieterwechsel im Test",
        "admin",
        now + timedelta(seconds=1),
    )
    assert storage.get_zigbee_topology("wohnung-a") is None
    assert (
        client.post("/v1/zigbee-topology", headers=headers, json=snapshot(now)).status_code == 401
    )
    new_token = token_urlsafe(32)
    set_apartment_token(storage, "wohnung-a", new_token)
    headers = {"Authorization": f"Bearer {new_token}"}
    assert (
        client.post("/v1/zigbee-topology", headers=headers, json=snapshot(now)).status_code == 204
    )
    assert storage.get_zigbee_topology("wohnung-a") is None
    fresh = snapshot(now + timedelta(seconds=2))
    assert client.post("/v1/zigbee-topology", headers=headers, json=fresh).status_code == 204
    assert storage.get_zigbee_topology("wohnung-a") is not None


def test_topology_migration_round_trip(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path}/migration.db"
    fields = {"zigbee_topology_at", "zigbee_topology_json"}

    def columns() -> set[str]:
        storage = create_storage(url)
        try:
            return {column["name"] for column in inspect(storage.engine).get_columns("apartments")}
        finally:
            storage.engine.dispose()

    upgrade(url)
    assert fields <= columns()
    downgrade(url, "0022")
    assert fields.isdisjoint(columns())
    upgrade(url)
    assert fields <= columns()
