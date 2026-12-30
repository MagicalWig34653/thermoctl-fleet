"""Card 71A88215: creating a property, an apartment or a device, and changing a
device's state, confirms itself on the following page like editing does."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring tests
from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from tests.test_inventory_edit_remove import (  # noqa: F401
    _post,
    _property,
    client,
    storage,
    user_id,
)

DEVICE = {
    "id": "sn-1",
    "model": "Pi 5",
    "acquisition_date": "2026-01-01",
    "image_version": "2026.1",
    "watchdog_version": "0.1.0",
}


def _success_title(client: TestClient, response: Any) -> str:
    assert response.status_code == 303, response.text
    page = client.get(response.headers["location"]).text
    match = re.search(r'class="notice success" role="status">.*?<strong>(.*?)</strong>', page, re.S)
    assert match, "no success line on the following page"
    return match.group(1)


def test_creating_a_property_is_confirmed(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    response = _post(
        client, "/ui/inventory/properties", name="Lindenhof", address="Lindenstr. 12", notes=""
    )

    assert _success_title(client, response) == "Liegenschaft „Lindenhof“ angelegt."


@pytest.mark.parametrize(
    "label,title",
    [
        ("EG links", "Wohnung EG links (Lindenhof) angelegt."),
        ("Wohnung 06", "Wohnung 06 (Lindenhof) angelegt."),
    ],
)
def test_creating_an_apartment_is_confirmed_at_the_top_of_the_page(
    client: TestClient, storage: Storage, user_id: int, label: str, title: str
) -> None:
    property_id = _property(storage, "Lindenhof")

    response = _post(
        client,
        "/ui/inventory/apartments",
        id="linden-a01",
        property_id=str(property_id),
        label=label,
        floor="",
        orientation="",
        heating_circuits="3",
    )

    assert _success_title(client, response) == title
    # The form posts to "...#apartment-create"; without an own fragment the
    # browser keeps that one and scrolls past the line.
    assert response.headers["location"].endswith("#top")


def test_registering_a_device_is_confirmed(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    response = _post(client, "/ui/inventory/devices", **DEVICE)

    assert _success_title(client, response) == "Basisstation sn-1 registriert."


def test_changing_a_device_state_is_confirmed(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    _post(client, "/ui/inventory/devices", **DEVICE)

    response = _post(
        client, "/ui/inventory/devices/sn-1/state", target_state="faulty", reason="Kein Strom"
    )

    assert _success_title(client, response) == "Basisstation sn-1 steht jetzt auf „Defekt“."


@pytest.mark.parametrize(
    "query",
    [
        "created_property=999",
        "created_property=x",
        "created_property=99999999999",
        "created=unknown",
        "registered=unknown",
        "state_changed=unknown",
    ],
)
def test_an_unknown_id_in_the_address_shows_no_line(
    client: TestClient, storage: Storage, user_id: int, query: str
) -> None:
    page = client.get(f"/ui/inventory?{query}")

    assert page.status_code == 200
    assert 'class="notice success"' not in page.text
