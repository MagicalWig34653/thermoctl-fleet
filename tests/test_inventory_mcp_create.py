"""Card 310AB986: create a property and an apartment over MCP, with the same checks,
storage methods and permission as the "Einrichtung" page."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring tests
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.permissions import Permission
from fleet.storage import Storage
from tests.conftest import list_audit_log_for_entity
from tests.test_inventory_edit_remove import (  # noqa: F401
    _apartment,
    _install_device,
    _post,
    _property,
    _remove_device,
    _rpc,
    _token,
    _tool,
    client,
    storage,
    user_id,
)

APARTMENT: dict[str, Any] = {
    "apartment": "linden12-a01",
    "label": "EG links",
    "floor": "EG",
    "orientation": "Süd",
    "heating_circuits": 3,
}


def test_mcp_creates_property_and_apartment_and_the_ui_shows_both(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    token = _token(storage, user_id)
    names = {tool["name"] for tool in _rpc(client, token, "tools/list", {})["tools"]}
    assert {"create_property", "create_apartment"} <= names

    created = _tool(
        client,
        token,
        "create_property",
        name=" Lindenhof 12 ",
        address="Lindenstr. 12, 30159 Hannover",
    )
    assert not created["isError"], created
    property_id = created["structuredContent"]["property"]

    result = _tool(client, token, "create_apartment", property=property_id, **APARTMENT)
    assert not result["isError"], result
    assert result["structuredContent"] == {"created": True, "apartment": "linden12-a01"}

    record = storage.get_apartment("linden12-a01")
    assert record is not None
    assert (record.property_id, record.label, record.heating_circuits) == (
        property_id,
        "EG links",
        3,
    )
    # The same defaults as the form; pilot mode cannot be set here.
    assert (record.state, record.pilot_mode, record.token_hash) == ("occupied", False, None)

    page = client.get("/ui/inventory?bereich=objekte").text
    assert "Lindenhof 12" in page and "EG links" in page


def test_mcp_apartment_ignores_state_and_pilot_mode(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    result = _tool(
        client,
        _token(storage, user_id),
        "create_apartment",
        property=_property(storage),
        pilot_mode=True,
        state="decommissioned",
        **APARTMENT,
    )
    assert not result["isError"], result
    record = storage.get_apartment("linden12-a01")
    assert record is not None and (record.state, record.pilot_mode) == ("occupied", False)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"name": "  ", "address": "Weg 1"}, "Name und Adresse"),
        ({"name": "Haus", "address": ""}, "Name und Adresse"),
        ({"name": "x" * 256, "address": "Weg 1"}, "Name darf höchstens 255"),
        ({"name": "Haus"}, "Name und Adresse"),
        ({"name": 5, "address": "Weg 1"}, "name: Text erwartet."),
        ({"name": "Haus", "address": "Weg 1", "notes": 5}, "notes: Text erwartet."),
    ],
)
def test_mcp_refuses_a_bad_property(
    client: TestClient,
    storage: Storage,
    user_id: int,
    arguments: dict[str, Any],
    message: str,
) -> None:
    result = _tool(client, _token(storage, user_id), "create_property", **arguments)
    assert result["isError"] and message in result["structuredContent"]["error"]
    assert storage.list_properties() == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"apartment": "Haus_1"}, "Die Wohnungs-ID darf nur"),
        ({"apartment": "house7-a03\n"}, "Die Wohnungs-ID darf nur"),
        ({"apartment": "x" * 129}, "Die Wohnungs-ID darf höchstens 128"),
        ({"apartment": 7}, "apartment: Text erwartet."),
        ({"label": " "}, "Bezeichnung darf nicht leer"),
        ({"label": "x" * 256}, "Bezeichnung darf höchstens 255"),
        ({"floor": "x" * 65}, "Etage darf höchstens 64"),
        ({"orientation": 4}, "orientation: Text erwartet."),
        ({"heating_circuits": -1}, "Anzahl Heizkreise"),
        ({"heating_circuits": 10**30}, "Anzahl Heizkreise"),
        ({"heating_circuits": True}, "heating_circuits: ganze Zahl."),
        ({"heating_circuits": "3"}, "heating_circuits: ganze Zahl."),
        ({"property": 999}, "Ungültige Liegenschaft."),
        ({"property": 10**30}, "Ungültige Liegenschaft."),
        ({"property": "1"}, "property: Nummer"),
    ],
)
def test_mcp_refuses_a_bad_apartment(
    client: TestClient,
    storage: Storage,
    user_id: int,
    change: dict[str, Any],
    message: str,
) -> None:
    arguments = {**APARTMENT, "property": _property(storage), **change}
    result = _tool(client, _token(storage, user_id), "create_apartment", **arguments)
    assert result["isError"] and message in result["structuredContent"]["error"], result
    assert storage.list_apartments() == []


def test_mcp_and_form_name_a_taken_apartment_id_alike(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    token = _token(storage, user_id)
    property_id = _property(storage)
    taken = _apartment(storage, property_id, "linden12-a01")
    used = _apartment(storage, property_id, "linden12-a02")
    _install_device(storage, used)
    _remove_device(storage, used)
    assert _post(client, f"/ui/inventory/apartments/{used}/remove").status_code == 303

    for apartment_id in (taken, used):
        arguments = {**APARTMENT, "apartment": apartment_id}
        result = _tool(client, token, "create_apartment", property=property_id, **arguments)
        assert result["isError"]
        message = result["structuredContent"]["error"]
        form = _post(
            client,
            "/ui/inventory/apartments",
            id=apartment_id,
            property_id=str(property_id),
            label="EG links",
            heating_circuits="3",
        )
        assert form.status_code == 400 and message in form.text
    assert [record.id for record in storage.list_apartments()] == [taken]


def test_form_refuses_numbers_the_database_cannot_hold(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = str(_property(storage))
    for bad in ({"heating_circuits": "9" * 30}, {"property_id": "9" * 30}):
        data = {
            "id": "linden12-a01",
            "property_id": property_id,
            "label": "EG links",
            "heating_circuits": "3",
            **bad,
        }
        assert _post(client, "/ui/inventory/apartments", **data).status_code == 400
    assert storage.list_apartments() == []


def test_mcp_without_inventory_permission_cannot_create(
    client: TestClient, storage: Storage
) -> None:
    role = storage.create_ui_role("Wartung", {Permission.MAINTENANCE_MCP})
    user = storage.create_ui_user(
        username="technician",
        password_hash="unused",
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=role.id,
    )
    property_id = _property(storage)
    token = _token(storage, user.id)

    names = {tool["name"] for tool in _rpc(client, token, "tools/list", {})["tools"]}
    assert not names & {"create_property", "create_apartment"}
    for tool, arguments in (
        ("create_property", {"name": "Haus", "address": "Weg 1"}),
        ("create_apartment", {"property": property_id, **APARTMENT}),
    ):
        result = _tool(client, token, tool, **arguments)
        assert result["isError"] and "fehlt das Recht" in result["structuredContent"]["error"]
    assert len(storage.list_properties()) == 1 and storage.list_apartments() == []


def test_mcp_stores_optional_fields_and_leaves_empty_ones_unset(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    token = _token(storage, user_id)
    created = _tool(
        client, token, "create_property", name="Haus", address="Weg 1", notes=" Keller "
    )
    property_id = created["structuredContent"]["property"]
    record = storage.get_property(property_id)
    assert record is not None and record.notes == "Keller"

    for apartment_id, extra in (
        ("haus-a01", {"floor": " 2. OG ", "orientation": "West", "heating_circuits": 9999}),
        ("haus-a02", {"heating_circuits": 0}),
    ):
        arguments = {"apartment": apartment_id, "label": "links", **extra}
        result = _tool(client, token, "create_apartment", property=property_id, **arguments)
        assert not result["isError"], result
    full, bare = storage.get_apartment("haus-a01"), storage.get_apartment("haus-a02")
    assert full is not None and bare is not None
    assert (full.floor, full.orientation, full.heating_circuits) == ("2. OG", "West", 9999)
    assert (bare.floor, bare.orientation, bare.heating_circuits) == (None, None, 0)


@pytest.mark.parametrize("text", ["\ud800", "a\x00b"], ids=["surrogate", "nul"])
def test_mcp_refuses_text_the_database_cannot_hold(
    client: TestClient, storage: Storage, user_id: int, text: str
) -> None:
    token = _token(storage, user_id)
    property_id = _property(storage)
    for tool, arguments, field in (
        ("create_property", {"name": "Haus", "address": "Weg 1", "notes": text}, "notes"),
        ("create_apartment", {**APARTMENT, "property": property_id, "label": text}, "label"),
    ):
        response = client.post(
            "/mcp/maintenance",
            headers={"Authorization": f"Bearer {token}"},
            # `json=` cannot encode a lone surrogate; send the escaped form, as a client would.
            content=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            ),
        )
        result = response.json()["result"]
        assert result["isError"]
        assert result["structuredContent"]["error"] == f"{field}: Text erwartet."
    assert len(storage.list_properties()) == 1 and storage.list_apartments() == []


def _raw_tool(client: TestClient, token: str, tool: str, arguments: dict[str, Any]) -> Any:
    response = client.post(
        "/mcp/maintenance",
        headers={"Authorization": f"Bearer {token}"},
        # `json=` cannot encode a lone surrogate; send the escaped form, as a client would.
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ),
    )
    return response.json()["result"]


@pytest.mark.parametrize("text", ["\ud800", "a\x00b"], ids=["surrogate", "nul"])
def test_mcp_update_refuses_text_the_database_cannot_hold(
    client: TestClient, storage: Storage, user_id: int, text: str
) -> None:
    token = _token(storage, user_id)
    property_id = _property(storage)
    apartment_id = _apartment(storage, property_id)
    before = _tool(client, token, "list_inventory")["structuredContent"]
    def audit() -> list[int]:
        return [
            len(list_audit_log_for_entity(storage, kind, str(key)))
            for kind, key in (("property", property_id), ("apartment", apartment_id))
        ]

    audit_before = audit()

    cases = [
        ("update_property", {"property": property_id, "name": "Neu"}, field)
        for field in ("name", "address", "notes")
    ] + [
        ("update_apartment", {"apartment": apartment_id, "reason": "Tippfehler"}, field)
        for field in ("label", "floor", "orientation", "reason")
    ]
    for tool, arguments, field in cases:
        result = _raw_tool(client, token, tool, {**arguments, field: text})
        assert result["isError"], (tool, field)
        assert result["structuredContent"]["error"] == f"{field}: Text erwartet.", (tool, field)

    assert _tool(client, token, "list_inventory")["structuredContent"] == before
    assert audit() == audit_before


@pytest.mark.parametrize("text", ["\ud800", "a\x00b"], ids=["surrogate", "nul"])
def test_mcp_refuses_an_apartment_id_the_database_cannot_hold(
    client: TestClient, storage: Storage, user_id: int, text: str
) -> None:
    token = _token(storage, user_id)
    for tool, arguments in (
        ("update_apartment", {"apartment": text, "reason": "Tippfehler"}),
        ("remove_apartment", {"apartment": text}),
    ):
        result = _raw_tool(client, token, tool, arguments)
        assert result["isError"], tool
        assert result["structuredContent"]["error"] == "apartment: Wohnungs-ID aus list_inventory."
