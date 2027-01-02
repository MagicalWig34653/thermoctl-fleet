"""Creating, editing and removing properties and apartments over MCP (cards
BC234E56, 310AB986): the same checks, storage methods and permission as the
"Einrichtung" page. Served by `POST /mcp/maintenance` (same personal token); no
gateway grant is involved, nothing here reaches a device."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fleet.permissions import Permission
from fleet.restore_status import describe_restore
from fleet.storage import Storage, UiUserRecord
from fleet.ui_inventory import (
    apartment_error,
    create_apartment,
    property_error,
    removal_blocker_texts,
)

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
        "create_property",
        "Neue Liegenschaft anlegen. Die Antwort nennt ihre Nummer. In notes keine Angaben "
        "zu Mietern.",
        {"name": _STRING, "address": _STRING, "notes": _STRING},
        ["name", "address"],
    ),
    _schema(
        "create_apartment",
        "Neue Wohnung in einer Liegenschaft anlegen. Die Wohnungs-ID bleibt für immer und "
        "enthält keine Mieternamen.",
        {
            "apartment": {
                "type": "string",
                "description": "Neue Wohnungs-ID: Kleinbuchstaben, Ziffern und '-', z. B. "
                "haus7-a03.",
            },
            "property": _PROPERTY,
            "label": _STRING,
            "floor": _STRING,
            "orientation": _STRING,
            "heating_circuits": {"type": "integer", "minimum": 0},
        },
        ["apartment", "property", "label", "heating_circuits"],
    ),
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
# Read only, with the right the "Wiederherstellen" box on the apartment page needs.
_RESTORE_TOOL = _schema(
    "restore_status",
    "Stand der letzten Wiederherstellung einer Wohnung, wie auf der Wohnungsseite. "
    "restore ist leer, wenn es keine gibt.",
    {"apartment": _APARTMENT},
    ["apartment"],
)
TOOL_NAMES = frozenset(tool["name"] for tool in [*_TOOLS, _RESTORE_TOOL])


def _allowed(storage: Storage, user: UiUserRecord) -> bool:
    return Permission.INVENTORY_MANAGE in storage.get_ui_role_permissions(user.role_id)


def tool_schemas(storage: Storage, user: UiUserRecord) -> list[dict[str, Any]]:
    tools = list(_TOOLS) if _allowed(storage, user) else []
    if _may_restore(storage, user):
        tools.append(_RESTORE_TOOL)
    return tools


def _may_restore(storage: Storage, user: UiUserRecord) -> bool:
    return Permission.BACKUPS_MANAGE in storage.get_ui_role_permissions(user.role_id)


def _restore_status(
    storage: Storage, user: UiUserRecord, arguments: dict[str, Any]
) -> dict[str, Any]:
    if not _may_restore(storage, user):
        return _refuse("Dafür fehlt das Recht, Sicherungen zu verwalten.")
    key = arguments.get("apartment")
    if not isinstance(key, str) or not 0 < len(key) <= 128 or storage.get_apartment(key) is None:
        return _refuse("apartment: Wohnungs-ID aus list_inventory.")
    status = storage.get_restore_status(key)
    if status is None:
        return _result({"apartment": key, "restore": None})
    view = describe_restore(status, datetime.now(UTC))
    return _result(
        {
            "apartment": key,
            "restore": {
                "state": view.state,
                "label": view.label,
                "message": view.message,
                "hint": view.hint,
                "backup": view.backup_text,
                "requested_at": status.requested_at.isoformat(),
            },
        }
    )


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
    if name == "restore_status":
        return _restore_status(storage, user, arguments)
    if not _allowed(storage, user):
        return _refuse("Dafür fehlt das Recht, die Einrichtung zu ändern.")
    if name == "list_inventory":
        return _result(_listing(storage))
    if name.startswith("create_"):
        return _create(storage, name, arguments)

    on_property = name.endswith("_property")
    key: Any = arguments.get("property" if on_property else "apartment")
    # `bool` is an `int` in Python; huge numbers overflow the database.
    if on_property and (type(key) is not int or not 0 < key < 2**31):
        return _refuse("property: Nummer aus list_inventory.")
    if not on_property and (not _is_text(key) or not 0 < len(key) <= 128):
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
    values, refusal = _read_texts(
        arguments, {field: getattr(record, field) or "" for field in fields}
    )
    if refusal is not None:
        return refusal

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
    if type(circuits) is not int or not isinstance(arguments.get("reason"), str):
        return _refuse("heating_circuits: ganze Zahl; reason: Text.")
    sent, refusal = _read_texts(arguments, {"reason": ""})
    if refusal is not None:
        return refusal
    reason = sent["reason"]
    error = apartment_error(
        values["label"], values["floor"], values["orientation"], str(circuits), reason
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
        reason=reason,
    )
    return _result({"updated": True})


def _is_text(value: object) -> bool:
    """Lone surrogates and NUL are valid JSON but not storable text."""
    return isinstance(value, str) and not any(
        char == "\0" or "\ud800" <= char <= "\udfff" for char in value
    )


def _read_texts(
    arguments: dict[str, Any], defaults: dict[str, str]
) -> tuple[dict[str, str], dict[str, Any] | None]:
    """The text fields named in `defaults`, stripped, or the refusal to answer with.
    Only what the caller sent is checked; a field left out keeps its default."""
    values: dict[str, str] = {}
    for field, default in defaults.items():
        value = default
        if field in arguments:
            value = arguments[field]
            if not _is_text(value):
                return {}, _refuse(f"{field}: Text erwartet.")
        # The id is taken as typed, like on the form.
        values[field] = value if field == "apartment" else value.strip()
    return values, None


def _create(storage: Storage, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    on_property = name == "create_property"
    fields = (
        ("name", "address", "notes")
        if on_property
        else ("apartment", "label", "floor", "orientation")
    )
    values, refusal = _read_texts(arguments, dict.fromkeys(fields, ""))
    if refusal is not None:
        return refusal

    if on_property:
        error = property_error(values["name"], values["address"])
        if error is not None:
            return _refuse(error)
        record = storage.create_property(
            values["name"], values["address"], values["notes"] or None
        )
        return _result({"created": True, "property": record.id})

    property_id = arguments.get("property")
    circuits = arguments.get("heating_circuits")
    if type(property_id) is not int:
        return _refuse("property: Nummer aus list_inventory.")
    if type(circuits) is not int:
        return _refuse("heating_circuits: ganze Zahl.")
    error = create_apartment(
        storage,
        values["apartment"],
        str(property_id),
        values["label"],
        values["floor"],
        values["orientation"],
        str(circuits),
    )
    if error is not None:
        return _refuse(error)
    return _result({"created": True, "apartment": values["apartment"]})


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
