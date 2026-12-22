"""Editing and removing properties and apartments over MCP (card BC234E56): the
same checks, storage methods and permission as the "Einrichtung" page. Served by
`POST /mcp/maintenance` (same personal token); no gateway grant is involved,
nothing here reaches a device."""

from __future__ import annotations

import json
from typing import Any

from fleet.permissions import Permission
from fleet.storage import Storage, UiUserRecord
from fleet.ui_inventory import apartment_error, property_error, removal_blocker_texts

_STRING = {"type": "string"}
_PROPERTY = {"type": "integer", "description": "Liegenschaft aus list_inventory."}
_APARTMENT = {"type": "string", "description": "Wohnungs-ID aus list_inventory."}


def _schema(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


_TOOLS = [
    _schema("list_inventory", "Liegenschaften und Wohnungen mit Kennungen.", {}, []),
    _schema(
        "update_property",
        "Liegenschaft korrigieren. Nur die angegebenen Felder ändern sich.",
        {"property": _PROPERTY, "name": _STRING, "address": _STRING, "notes": _STRING},
        ["property"],
    ),
    _schema(
        "update_apartment",
        "Wohnung korrigieren. Nur die angegebenen Felder ändern sich.",
        {
            "apartment": _APARTMENT,
            "label": _STRING,
            "floor": _STRING,
            "orientation": _STRING,
            "heating_circuits": {"type": "integer", "minimum": 0},
            "reason": {"type": "string", "description": "Grund, steht im Protokoll."},
        },
        ["apartment", "reason"],
    ),
    _schema(
        "remove_property",
        "Leere Liegenschaft endgültig löschen. Frage vorher die Person, die dich nutzt.",
        {"property": _PROPERTY},
        ["property"],
    ),
    _schema(
        "remove_apartment",
        "Leere Wohnung endgültig löschen. Frage vorher die Person, die dich nutzt.",
        {"apartment": _APARTMENT},
        ["apartment"],
    ),
]
TOOL_NAMES = frozenset(tool["name"] for tool in _TOOLS)


def _allowed(storage: Storage, user: UiUserRecord) -> bool:
    return Permission.INVENTORY_MANAGE in storage.get_ui_role_permissions(user.role_id)


def tool_schemas(storage: Storage, user: UiUserRecord) -> list[dict[str, Any]]:
    return _TOOLS if _allowed(storage, user) else []


def _result(structured: dict[str, Any], *, error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}],
        "structuredContent": structured,
        "isError": error,
    }


def _refuse(message: str) -> dict[str, Any]:
    return _result({"error": message}, error=True)


def call_tool(
    storage: Storage, user: UiUserRecord, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    if not _allowed(storage, user):
        return _refuse("Dafür fehlt das Recht, die Einrichtung zu ändern.")
    if name == "list_inventory":
        return _result(_listing(storage))

    on_property = name.endswith("_property")
    key: Any = arguments.get("property" if on_property else "apartment")
    # `bool` is an `int` in Python; huge numbers overflow the database.
    if on_property and (type(key) is not int or not 0 < key < 2**31):
        return _refuse("property: Nummer aus list_inventory.")
    if not on_property and (not isinstance(key, str) or not 0 < len(key) <= 128):
        return _refuse("apartment: Wohnungs-ID aus list_inventory.")

    if name.startswith("remove_"):
        blockers = (
            storage.remove_property(key, ui_username=user.username)
            if on_property
            else storage.remove_apartment(key, ui_username=user.username)
        )
        if blockers is None:
            return _refuse("Diesen Eintrag gibt es nicht.")
        if blockers:
            texts = removal_blocker_texts(blockers)
            return _result({"removed": False, "blockers": texts}, error=True)
        return _result({"removed": True})

    record: Any = storage.get_property(key) if on_property else storage.get_apartment(key)
    if record is None:
        return _refuse("Diesen Eintrag gibt es nicht.")
    fields = ("name", "address", "notes") if on_property else ("label", "floor", "orientation")
    values: dict[str, str] = {}
    for field in fields:
        value = arguments.get(field, getattr(record, field) or "")
        if not isinstance(value, str):
            return _refuse(f"{field}: Text erwartet.")
        values[field] = value.strip()

    if on_property:
        error = property_error(values["name"], values["address"])
        if error is not None:
            return _refuse(error)
        storage.update_property(
            key,
            name=values["name"],
            address=values["address"],
            notes=values["notes"] or None,
            ui_username=user.username,
        )
        return _result({"updated": True})

    circuits = arguments.get("heating_circuits", record.heating_circuits)
    reason = arguments.get("reason")
    if type(circuits) is not int or not isinstance(reason, str):
        return _refuse("heating_circuits: ganze Zahl; reason: Text.")
    error = apartment_error(
        values["label"], values["floor"], values["orientation"], str(circuits), reason.strip()
    )
    if error is not None:
        return _refuse(error)
    # State and pilot mode stay as they are: this tool corrects typos.
    storage.update_apartment(
        key,
        label=values["label"],
        floor=values["floor"] or None,
        orientation=values["orientation"] or None,
        heating_circuits=circuits,
        state=record.state,
        pilot_mode=record.pilot_mode,
        ui_username=user.username,
        reason=reason.strip(),
    )
    return _result({"updated": True})


def _listing(storage: Storage) -> dict[str, Any]:
    by_property: dict[int | None, list[dict[str, Any]]] = {}
    for apartment in storage.list_apartments():
        by_property.setdefault(apartment.property_id, []).append(
            {
                "apartment": apartment.id,
                "label": apartment.label,
                "floor": apartment.floor,
                "orientation": apartment.orientation,
                "heating_circuits": apartment.heating_circuits,
            }
        )
    return {
        "properties": [
            {
                "property": record.id,
                "name": record.name,
                "address": record.address,
                "notes": record.notes,
                "apartments": by_property.get(record.id, []),
            }
            for record in storage.list_properties()
        ],
        "apartments_without_property": by_property.get(None, []),
    }
