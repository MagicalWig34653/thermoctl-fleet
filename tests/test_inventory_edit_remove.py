"""Editing and removing properties and apartments, in the UI and over MCP
(card BC234E56): removal really deletes, but only an empty entry; the audit log
stays."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import AlarmKind
from fleet.app import app
from fleet.maintenance import MaintenanceStore
from fleet.permissions import Permission
from fleet.storage import (
    ApartmentIdUsed,
    Storage,
    create_storage,
    get_storage,
    upgrade,
)
from fleet.ui_overview import build_undelivered_alarms
from protocol.backups import BackupKind
from tests.conftest import (
    assign_device,
    ensure_admin_role,
    list_audit_log_for_entity,
    login_with_role,
)

MCP = "/mcp/maintenance"


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/edit-remove.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    app.dependency_overrides[get_storage] = lambda: storage
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def user_id(client: TestClient, storage: Storage) -> int:
    return login_with_role(client, storage, ensure_admin_role(storage)).id


def _property(storage: Storage, name: str = "Lindnerstraße 3") -> int:
    return storage.create_property(name, "Lindnerstr. 3, 30159 Hannover", None).id


def _apartment(storage: Storage, property_id: int, apartment_id: str = "house3-a01") -> str:
    storage.create_apartment(
        apartment_id,
        property_id=property_id,
        label="EG links",
        floor="EG",
        orientation=None,
        state="occupied",
        heating_circuits=2,
        pilot_mode=False,
    )
    return apartment_id


def _install_device(storage: Storage, apartment_id: str) -> None:
    storage.register_device(
        "dev-1",
        model="rpi5",
        acquisition_date=date(2026, 1, 1),
        image_version="1",
        watchdog_version="1",
    )
    assign_device(storage, "dev-1", apartment_id)


def _remove_device(storage: Storage, apartment_id: str) -> None:
    assignment = storage.get_current_assignment(apartment_id)
    assert assignment is not None
    storage.remove_device(
        apartment_id,
        expected_assignment_id=assignment.id,
        target_state="in_storage",
        reason="Testausbau",
        ui_username="landlord",
        now=datetime.now(UTC),
    )


def _csrf(client: TestClient, path: str = "/ui/inventory") -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match is not None
    return match.group(1)


def _post(client: TestClient, path: str, **data: str) -> Any:
    return client.post(
        path, data={"csrf_token": _csrf(client), **data}, follow_redirects=False
    )


# -- UI -------------------------------------------------------------------------


def test_addresses_of_removed_entries_show_a_plain_page(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage)
    apartment_id = _apartment(storage, property_id)
    assert _post(client, f"/ui/inventory/apartments/{apartment_id}/remove").status_code == 303
    assert _post(client, f"/ui/inventory/properties/{property_id}/remove").status_code == 303

    for path in (
        f"/ui/inventory/apartments/{apartment_id}/remove",
        f"/ui/inventory/apartments/{apartment_id}/edit",
        f"/ui/inventory/properties/{property_id}/remove",
        f"/ui/inventory/properties/{property_id}/edit",
    ):
        response = client.get(path, headers={"accept": "text/html"})
        assert response.status_code == 404
        assert "Diese Seite gibt es nicht." in response.text and "/ui/" in response.text


def test_remove_question_names_no_hidden_log_and_cancel_is_a_button(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    apartment_id = _apartment(storage, _property(storage))
    page = client.get(f"/ui/inventory/apartments/{apartment_id}/remove").text
    assert "Protokoll" not in page.split('id="remove-heading"')[1].split("</section>")[0]
    assert re.search(r'<a class="button" href="[^"]+">Abbrechen</a>', page)


def test_edit_property_corrects_the_typo_and_logs_it(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage, "Lindnerstrase 3")
    path = f"/ui/inventory/properties/{property_id}/edit"
    assert path in client.get("/ui/inventory").text
    assert "Lindnerstrase 3" in client.get(path).text

    response = _post(
        client, path, name="Lindnerstraße 3", address="Lindnerstr. 3, Hannover", notes=""
    )

    assert response.status_code == 303
    record = storage.get_property(property_id)
    assert record is not None and record.name == "Lindnerstraße 3" and record.notes is None
    assert "gespeichert" in client.get(response.headers["location"]).text
    [entry] = list_audit_log_for_entity(storage, "property", str(property_id))
    assert entry.action == "property_updated" and "Lindnerstrase 3" in (entry.before_json or "")


def test_edit_property_rejects_an_empty_name(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage)
    response = _post(
        client, f"/ui/inventory/properties/{property_id}/edit", name=" ", address="x", notes=""
    )
    assert response.status_code == 400
    assert "Name und Adresse dürfen nicht leer sein." in response.text
    record = storage.get_property(property_id)
    assert record is not None and record.name == "Lindnerstraße 3"


def test_remove_empty_apartment_asks_first_then_deletes_and_keeps_the_log(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    apartment_id = _apartment(storage, _property(storage))
    edit = client.get(f"/ui/inventory/apartments/{apartment_id}/edit").text
    path = f"/ui/inventory/apartments/{apartment_id}/remove"
    assert path in edit

    question = client.get(path)
    assert "endgültig entfernen" in question.text
    assert storage.get_apartment(apartment_id) is not None  # asking deletes nothing

    response = _post(client, path)

    assert response.status_code == 303
    assert storage.get_apartment(apartment_id) is None
    page = client.get(response.headers["location"]).text
    assert "Die Wohnung wurde entfernt." in page and "EG links" not in page
    assert "EG links" not in client.get("/ui/apartments").text
    [entry] = list_audit_log_for_entity(storage, "apartment", apartment_id)
    assert entry.action == "apartment_removed" and "EG links" in (entry.before_json or "")


def test_apartment_with_a_device_and_backup_stays_and_says_why(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    apartment_id = _apartment(storage, _property(storage))
    _install_device(storage, apartment_id)
    storage.create_backup_record(
        apartment_id,
        BackupKind.OPERATIONAL_DATA,
        size_bytes=1,
        content_hash="0" * 64,
        storage_path="x",
        now=datetime.now(UTC),
    )
    path = f"/ui/inventory/apartments/{apartment_id}/remove"

    page = client.get(path).text
    assert "Basisstation dev-1" in page and "1 Sicherung" in page
    assert "endgültig entfernen</button>" not in page

    response = _post(client, path)

    assert response.status_code == 409
    assert "Basisstation dev-1" in response.text
    assert storage.get_apartment(apartment_id) is not None


def test_property_with_apartments_stays_and_names_them(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage)
    _apartment(storage, property_id)
    path = f"/ui/inventory/properties/{property_id}/remove"
    assert path in client.get(f"/ui/inventory/properties/{property_id}/edit").text

    response = _post(client, path)

    assert response.status_code == 409
    assert "EG links" in response.text
    assert storage.get_property(property_id) is not None


def test_remove_empty_property(client: TestClient, storage: Storage, user_id: int) -> None:
    property_id = _property(storage, "Testeintrag")
    path = f"/ui/inventory/properties/{property_id}/remove"
    assert "endgültig entfernen" in client.get(path).text

    response = _post(client, path)

    assert response.status_code == 303
    assert storage.get_property(property_id) is None
    page = client.get(response.headers["location"]).text
    assert "Die Liegenschaft wurde entfernt." in page and "Testeintrag" not in page
    [entry] = list_audit_log_for_entity(storage, "property", str(property_id))
    assert entry.action == "property_removed"


def test_unknown_entries_are_404(client: TestClient, user_id: int) -> None:
    for path in (
        "/ui/inventory/properties/999/edit",
        "/ui/inventory/properties/999/remove",
        "/ui/inventory/apartments/nope/remove",
    ):
        assert client.get(path).status_code == 404, path
    assert _post(client, "/ui/inventory/properties/999/remove").status_code == 404
    assert _post(client, "/ui/inventory/apartments/nope/remove").status_code == 404
    assert (
        _post(client, "/ui/inventory/properties/999/edit", name="a", address="b").status_code
        == 404
    )


def test_removing_needs_the_inventory_permission(client: TestClient, storage: Storage) -> None:
    login_with_role(client, storage, storage.create_ui_role("Nur lesen", set()).id)
    property_id = _property(storage)
    assert client.get(f"/ui/inventory/properties/{property_id}/remove").status_code == 403


# -- what stays behind ----------------------------------------------------------


def test_id_of_a_removed_apartment_with_history_is_not_given_out_again(
    storage: Storage,
) -> None:
    property_id = _property(storage)
    apartment_id = _apartment(storage, property_id)
    _install_device(storage, apartment_id)
    _remove_device(storage, apartment_id)
    assert storage.remove_apartment(apartment_id, ui_username="landlord") == []

    with pytest.raises(ApartmentIdUsed):
        _apartment(storage, property_id, apartment_id)


def test_id_of_a_removed_test_entry_is_free_again(storage: Storage) -> None:
    property_id = _property(storage)
    apartment_id = _apartment(storage, property_id)
    assert storage.remove_apartment(apartment_id, ui_username="landlord") == []
    _apartment(storage, property_id, apartment_id)


def test_create_form_explains_a_used_id(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage)
    apartment_id = _apartment(storage, property_id)
    _install_device(storage, apartment_id)
    _remove_device(storage, apartment_id)
    storage.remove_apartment(apartment_id, ui_username="landlord")

    response = _post(
        client,
        "/ui/inventory/apartments",
        id=apartment_id,
        property_id=str(property_id),
        label="Neu",
        heating_circuits="1",
    )

    assert response.status_code == 400
    assert "war schon vergeben" in response.text


# -- MCP ------------------------------------------------------------------------


def _token(storage: Storage, user_id: int) -> str:
    token, _ = MaintenanceStore(storage).create_token(user_id, datetime.now(UTC))
    return token


def _rpc(client: TestClient, token: str, method: str, params: dict[str, Any]) -> Any:
    response = client.post(
        MCP,
        headers={"Authorization": f"Bearer {token}"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _tool(client: TestClient, token: str, tool: str, /, **arguments: Any) -> Any:
    return _rpc(client, token, "tools/call", {"name": tool, "arguments": arguments})


def test_mcp_lists_edits_and_removes(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    property_id = _property(storage, "Lindnerstrase 3")
    apartment_id = _apartment(storage, property_id)
    token = _token(storage, user_id)
    names = {tool["name"] for tool in _rpc(client, token, "tools/list", {})["tools"]}
    assert {
        "list_inventory",
        "update_property",
        "update_apartment",
        "remove_property",
        "remove_apartment",
    } <= names

    listed = _tool(client, token, "list_inventory")["structuredContent"]
    [entry] = listed["properties"]
    assert entry["apartments"][0]["apartment"] == apartment_id

    assert not _tool(
        client, token, "update_property", property=property_id, name="Lindnerstraße 3"
    )["isError"]
    record = storage.get_property(property_id)
    assert record is not None and record.name == "Lindnerstraße 3"
    assert record.address == "Lindnerstr. 3, 30159 Hannover"  # untouched

    assert not _tool(
        client,
        token,
        "update_apartment",
        apartment=apartment_id,
        label="EG rechts",
        reason="Tippfehler",
    )["isError"]
    apartment = storage.get_apartment(apartment_id)
    assert apartment is not None
    assert (apartment.label, apartment.floor, apartment.heating_circuits) == ("EG rechts", "EG", 2)

    refused = _tool(client, token, "remove_property", property=property_id)
    assert refused["isError"] and "EG rechts" in json.dumps(refused, ensure_ascii=False)

    assert not _tool(client, token, "remove_apartment", apartment=apartment_id)["isError"]
    assert not _tool(client, token, "remove_property", property=property_id)["isError"]
    assert storage.list_properties() == [] and storage.list_apartments() == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("update_property", {"property": "1", "name": "x"}),
        ("update_property", {"property": 999, "name": "x"}),
        ("update_property", {"property": 1, "name": " "}),
        ("update_property", {"property": 1, "name": 5}),
        ("update_apartment", {"apartment": "house3-a01", "label": "x"}),
        ("update_apartment", {"apartment": "house3-a01", "reason": "r", "label": "x" * 256}),
        ("update_apartment", {"apartment": "house3-a01", "reason": "r", "heating_circuits": -1}),
        ("update_apartment", {"apartment": "nope", "reason": "r"}),
        ("remove_apartment", {"apartment": "nope"}),
        ("remove_property", {"property": True}),
    ],
)
def test_mcp_rejects_bad_input_and_changes_nothing(
    client: TestClient,
    storage: Storage,
    user_id: int,
    name: str,
    arguments: dict[str, Any],
) -> None:
    _apartment(storage, _property(storage))
    assert _tool(client, _token(storage, user_id), name, **arguments)["isError"]
    assert storage.list_properties()[0].name == "Lindnerstraße 3"
    [apartment] = storage.list_apartments()
    assert (apartment.label, apartment.heating_circuits) == ("EG links", 2)


def test_mcp_without_inventory_permission_neither_lists_nor_removes(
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
    assert "remove_property" not in names and "list_inventory" not in names
    assert _tool(client, token, "remove_property", property=property_id)["isError"]
    assert storage.get_property(property_id) is not None


def test_removed_apartment_leaves_no_dead_link_in_undelivered_alarms(storage: Storage) -> None:
    apartment_id = _apartment(storage, _property(storage))
    _install_device(storage, apartment_id)
    now = datetime.now(UTC)
    alarm = storage.raise_alarm(apartment_id, AlarmKind.NOT_REPORTING.value, "high", now)
    assert alarm is not None
    storage.clear_alarm(alarm.id, now)
    _remove_device(storage, apartment_id)
    storage.remove_apartment(apartment_id, ui_username="landlord")

    assert build_undelivered_alarms(storage, now) == []


# -- card 0934D374: "Basisstation", singular and plural, a link ------------------


def _visible(page: str) -> str:
    main = re.search(r"<main.*?</main>", page, re.S)
    assert main is not None
    return re.sub(r"<[^>]+>", " ", re.sub(r"<!--.*?-->", "", main.group(0), flags=re.S))


@pytest.mark.parametrize(
    "count,sentence",
    [(1, "ist 1 Sicherung gespeichert"), (2, "sind 2 Sicherungen gespeichert")],
)
def test_removal_blockers_count_backups_and_link_the_base_station_swap(
    client: TestClient, storage: Storage, user_id: int, count: int, sentence: str
) -> None:
    apartment_id = _apartment(storage, _property(storage))
    _install_device(storage, apartment_id)
    for number in range(count):
        storage.create_backup_record(
            apartment_id,
            BackupKind.OPERATIONAL_DATA,
            size_bytes=1,
            content_hash=str(number) * 64,
            storage_path=f"x{number}",
            now=datetime.now(UTC),
        )

    page = client.get(f"/ui/inventory/apartments/{apartment_id}/remove").text

    assert f"Zu dieser Wohnung {sentence}." in page
    link = re.search(r'<a class="inline-link" href="([^"]+)">([^<]+)</a>', page)
    assert link is not None
    assert link.group(2) == "Basisstation ausbauen/austauschen"
    assert client.get(link.group(1)).status_code == 200
    assert "Gerät" not in _visible(page)


def test_swap_page_says_base_station_everywhere(
    client: TestClient, storage: Storage, user_id: int
) -> None:
    apartment_id = _apartment(storage, _property(storage))
    _install_device(storage, apartment_id)
    storage.register_device(
        "dev-2",
        model="rpi5",
        acquisition_date=date(2026, 1, 1),
        image_version="1",
        watchdog_version="1",
    )
    path = f"/ui/inventory/apartments/{apartment_id}/replace-device"

    page = client.get(path).text

    for text in (
        "<title>Basisstation ausbauen/austauschen",
        "Basisstation ausbauen/austauschen: Wohnung EG links",
        "Aktuelle Basisstation: dev-1",
        "Zielzustand der ausgebauten Basisstation",
        "Bestätigen: Basisstation ausbauen",
        "Ersatz-Basisstation aus dem Lager",
    ):
        assert text in page
    assert "Gerät" not in _visible(page) and "gerät" not in _visible(page)
    overview = client.get("/ui/inventory?bereich=objekte").text
    assert ">Basisstation ausbauen/austauschen</a>" in overview
    assert "Gerät ausbauen" not in overview

    response = _post(
        client,
        path,
        expected_assignment_id=str(storage.get_current_assignment(apartment_id).id),
        target_state="in_storage",
        reason="Austausch",
    )
    done = client.get(response.headers["location"]).text

    assert "Basisstation dev-1 ist aus der Wohnung EG links" in done
    assert "Sie steht jetzt auf „" in done
    gone = client.get(path)
    assert gone.status_code == 404
    assert "keine Basisstation zugewiesen" in gone.text
