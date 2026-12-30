""""Inventar" -- section 9's fourth, quiet view (P4.1, section 20.4).

Properties, apartments, devices, with a filter for "in_storage"/"faulty" --
"the place for the questions that are not urgent: how many replacement
devices are still on the shelf? Which apartment is running which model?"
(20.4). Sits on top of P4.1's own `Storage` inventory methods
(`fleet/storage.py`, section "-- inventory (P4.1, section 20) --"), mirroring
the `fleet/ui_house.py`/`fleet/ui_tasks.py` split: this module derives and
German-renders a view model, `fleet/ui_routes.py` only wires the
authenticated request to it, and `fleet/templates/ui/inventory*.html` only
iterate and print.

**Decided by the project owner, 2026-09-26 (see docs/implementation_plan.md
P4.1, not re-opened here):** landlord inventory actions are server-rendered
`/ui` forms behind the P3.0 login, not `/v1` endpoints -- see
`fleet/app.py`'s own comment where the six old stubs used to sit.

**The apartment id is permanent and validated here, not in `fleet/storage.py`**
(section 20.1: "a permanent id, never changes"): `APARTMENT_ID_PATTERN`
restricts it to lowercase letters, digits, and internal `-` (matching the
specification's own example, `house7-a03`) -- a UI-level decision about
what a *human* may type into the "create apartment" form, kept separate
from `Storage.create_apartment`'s own uniqueness guarantee (the primary
key). A leading or trailing `-` is rejected too (`house7-a03-` or
`-house7-a03` would be a strange, easy-to-mistype id no legitimate value
needs) -- not merely "no dashes at all", the pattern still allows any
number of internal ones. There is deliberately no "edit id" path anywhere
in this module.

**Every form field is bounded to its column's length, checked here before
`Storage` ever sees it** (cross-review, 2026-09-26): on SQLite an
over-length `VARCHAR` is silently truncated, but "on PostgreSQL an
over-length VARCHAR raises instead of truncating" (MariaDB too: Fleet
runs it in strict mode, `fleet/db_dialect.py`) -- a deployment that
switches database engines must not discover this difference as a 500 in
production. `_MAX_LENGTHS` below mirrors `fleet/migrations/versions/
0006_inventory.py`'s own column definitions exactly (one source value per
column, restated here since a migration module is not something this
module imports from) -- `fleet/ui_routes.py` checks every free-text field
against it and re-renders with the same graceful 400 message every other
validation error gets, never a raised `DataError`/`IntegrityError` from
the database layer.

**Section 6/20.1 stays out.** No tenant name, no contact detail is read,
shown, or collected anywhere in this module -- `protocol.inventory.Property
.notes`/`Apartment` themselves already exclude the category (see that
module's own docstring); the "create property" form additionally shows a
static German hint next to the free-text `notes` field, since a free-text
column cannot structurally enforce what a landlord chooses to type into it
the way a typed field can.

**Merged with P4.3 (2026-09-26, cross-review integration).** This module
now also renders P4.3's "Gerät ausbauen/tauschen" (device swap) and
"change state" forms (`replace_device_href`/`device_state_href`,
`ReplaceDeviceView`/`ShelfDeviceRow`, `build_replace_device_view`,
`DeviceRow.allowed_target_states`/`state_action_href`) alongside P4.2's own
"Vorbereiten"/"Bestätigen" forms -- both packages extend the same
`ApartmentRow`/`DeviceRow` shapes rather than each keeping a competing one.
`build_replace_device_view`'s own "if P4.2 has not merged yet, following
that link 404s" note no longer applies -- P4.2 is merged, so the shelf link
it produces (`device_prepare_href`) resolves to a real page now.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import quote

from fleet.device_lifecycle import (
    REMOVE_DEVICE_TARGET_STATES,
    allowed_manual_target_states,
)
from fleet.storage import (
    ApartmentIdUsed,
    ApartmentRecord,
    DeviceRecord,
    PropertyRecord,
    Storage,
)
from fleet.ui_format import format_local_date, format_local_datetime
from protocol.inventory import ApartmentState, DeviceLifecycle

# Section 20.1: "a permanent id (`house7-a03`, never changes)" -- restricted
# to the charset that example itself uses. Non-empty and lowercase only (a
# landlord typing `House7-A03` gets a validation message, not two ids that
# differ only by case and confuse each other later); `-` is allowed only
# between two alphanumeric characters, never leading or trailing (see the
# module docstring).
APARTMENT_ID_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")

# Mirrors `fleet/migrations/versions/0006_inventory.py`'s column lengths --
# one number per column, restated here (see the module docstring for why).
# Checked in `fleet/ui_routes.py` before any value reaches `Storage`, so an
# over-length value never reaches the database layer at all -- on
# PostgreSQL and MariaDB (strict mode), unlike SQLite, an over-length `VARCHAR` raises instead of
# silently truncating.
MAX_APARTMENT_ID_LENGTH = 128
MAX_LABEL_LENGTH = 255
MAX_FLOOR_LENGTH = 64
MAX_ORIENTATION_LENGTH = 64
MAX_PROPERTY_NAME_LENGTH = 255
MAX_PROPERTY_ADDRESS_LENGTH = 255
MAX_DEVICE_ID_LENGTH = 128
MAX_DEVICE_MODEL_LENGTH = 128
MAX_VERSION_LENGTH = 64
MAX_REASON_LENGTH = 500

# Section 20.1's own default for a *newly created* apartment -- an existing
# tenancy is the common case a landlord is entering into this system for
# the first time, matching the same reasoning `0006_inventory.py`'s legacy-
# row backfill already uses for the same default.
DEFAULT_APARTMENT_STATE = ApartmentState.OCCUPIED.value

FILTER_IN_STORAGE = DeviceLifecycle.IN_STORAGE.value
FILTER_FAULTY = DeviceLifecycle.FAULTY.value
VALID_DEVICE_FILTERS = {
    FILTER_IN_STORAGE,
    FILTER_FAULTY,
    DeviceLifecycle.DECOMMISSIONED.value,
}


def apartment_href(apartment_id: str) -> str:
    """`/ui/apartments/{id}` -- same encoding as `fleet.ui_house`'s
    `urlpath` filter / `fleet.ui_tasks._apartment_href`
    (`urllib.parse.quote(id, safe="")`), so all three produce
    byte-identical links for the same id."""

    return f"/ui/apartments/{quote(apartment_id, safe='')}"


def inventory_edit_href(apartment_id: str) -> str:
    return f"/ui/inventory/apartments/{quote(apartment_id, safe='')}/edit"


def replace_device_href(apartment_id: str) -> str:
    """"Gerät ausbauen/tauschen" (P4.3, section 20.2 device-swap steps
    1-2)."""

    return f"/ui/inventory/apartments/{quote(apartment_id, safe='')}/replace-device"


def device_state_href(device_id: str) -> str:
    """The per-device "change state" form's action (P4.3, section 20.1)."""

    return f"/ui/inventory/devices/{quote(device_id, safe='')}/state"


def device_prepare_href(device_id: str) -> str:
    """"Vorbereiten" (P4.2, section 20.2 step 2) -- one action per eligible
    device (`registered` or `in_storage`, see `_device_row` below), same
    encoding convention as every other href in this module. Also linked
    to from P4.3's "Gerät ausbauen/tauschen" shelf listing
    (`build_replace_device_view`) for each replacement candidate."""

    return f"/ui/inventory/devices/{quote(device_id, safe='')}/prepare"


def device_confirm_href(device_id: str) -> str:
    """"Bestätigen" (P4.2, section 20.2 step 4, 15.3 step 3) -- the POST
    target for one `reported` device's confirmation form."""

    return f"/ui/inventory/devices/{quote(device_id, safe='')}/confirm"


# Section 20.2 step 1/2: a device can be prepared straight from `registered`
# (first-ever preparation) or from `in_storage` (the replacement-device
# path) -- mirrors `Storage.prepare_device`'s own `_PREPARABLE_DEVICE_STATES`
# exactly (restated here, not imported, the same "a migration/storage
# module is not something this UI module imports its own constants back
# from" separation `MAX_*_LENGTH` above already follows for `0006
# _inventory.py`'s column lengths).
_PREPARABLE_DEVICE_STATES = {
    DeviceLifecycle.REGISTERED.value,
    DeviceLifecycle.PREPARED.value,
    DeviceLifecycle.IN_STORAGE.value,
}

# Text-hygiene pass (UI-redesign stage 2 polish): `ApartmentState`/
# `DeviceLifecycle` are, by their own docstrings, "Values in English
# (section 20.1/22.4)" -- a deliberate, closed, specification-defined
# vocabulary for the *stored* value (form option `value=`, the database
# column, `fleet.rollout`'s own state checks) -- but nothing says the
# *landlord-facing label* has to be the same English word. One German
# label per member, same "covers every member or a lookup fails loudly"
# rule `fleet.ui_house.FAULT_KIND_LABELS` already follows -- see
# `tests/test_ui_inventory.py::test_apartment_state_labels_cover_every_
# apartment_state`/`..._device_lifecycle`. `.get(..., state)` in the two
# builders below is defense in depth only, for a legacy/malformed value
# already in a database from before this closed vocabulary was enforced
# -- never hit for a value this application itself ever writes.
APARTMENT_STATE_LABELS: dict[str, str] = {
    ApartmentState.OCCUPIED.value: "Bewohnt",
    ApartmentState.VACANT.value: "Leerstand",
    ApartmentState.RENOVATING.value: "Renovierung",
    ApartmentState.RETIRED.value: "Außer Betrieb",
}

DEVICE_LIFECYCLE_LABELS: dict[str, str] = {
    DeviceLifecycle.REGISTERED.value: "Registriert",
    DeviceLifecycle.PREPARED.value: "Vorbereitet",
    DeviceLifecycle.REPORTED.value: "Gemeldet",
    DeviceLifecycle.IN_SERVICE.value: "Im Einsatz",
    DeviceLifecycle.IN_STORAGE.value: "Im Lager",
    DeviceLifecycle.FAULTY.value: "Defekt",
    DeviceLifecycle.DECOMMISSIONED.value: "Außer Dienst",
}


@dataclass(frozen=True)
class ApartmentRow:
    """One apartment's worth of already-rendered inventory data -- the
    template only iterates and prints, no derivation of its own."""

    id: str
    label: str
    floor: str | None
    orientation: str | None
    state: str
    state_label: str
    heating_circuits: int
    pilot_mode: bool
    current_device_id: str | None
    current_device_model: str | None
    href: str
    edit_href: str
    # P4.3: only set when a device is actually assigned -- there is nothing
    # to remove/replace otherwise, so the template renders no link at all
    # for `None` rather than a link to a form that would just 404/error.
    replace_device_href: str | None


@dataclass(frozen=True)
class PropertyGroup:
    id: int
    name: str
    address: str
    notes: str | None
    apartments: list[ApartmentRow]


@dataclass(frozen=True)
class DeviceRow:
    id: str
    model: str
    state: str
    state_label: str
    acquisition_date: str
    image_version: str
    watchdog_version: str
    # `None` for a device not eligible to be prepared right now (P4.2,
    # section 20.2 step 2) -- `fleet/templates/ui/inventory.html` only
    # shows the "Vorbereiten" link when this is set.
    prepare_href: str | None
    # P4.3: only the manual transitions `fleet.device_lifecycle` allows
    # *from this device's current state* -- an empty list (e.g. for a
    # `decommissioned` device, a terminal state) means the template renders
    # no state-change form at all for this row. `(value, label)` pairs --
    # `value` is the unchanged English `DeviceLifecycle` member the
    # `<option value="...">` submits, `label` is its German text.
    allowed_target_states: list[tuple[str, str]]
    state_action_href: str


@dataclass(frozen=True)
class ReportedDeviceRow:
    """One `reported` device on the "Bestätigen" page (P4.2, section 20.2
    step 4) -- **never the verification code itself** (work order's
    explicit instruction: the code is compared, never displayed on this
    listing). No key fingerprint either: the device never shows one."""

    device_id: str
    model: str
    reported_at: str
    confirm_href: str


@dataclass(frozen=True)
class ConfirmView:
    """Everything `fleet/templates/ui/inventory_device_confirm.html` needs:
    every `reported` device plus the apartments a landlord may confirm one
    against. **Retired apartments are left out of this list** (a UI
    convenience, decided while building this package -- `Storage
    .confirm_device` already refuses a retired apartment on its own, but
    offering it in the dropdown at all would only ever produce a failing
    submission)."""

    rows: list[ReportedDeviceRow]
    apartments: list[tuple[str, str]]  # (id, name to choose by)


#: Stored when a version was left empty at registration (the card is not written yet then).
UNKNOWN_VERSION = "unbekannt"


def _known_version(version: str) -> str:
    return "" if version == UNKNOWN_VERSION else version


@dataclass(frozen=True)
class RegisterDefaults:
    """What the "Gerät registrieren" form starts with: today's date and the
    model and versions of the device registered last, because a landlord
    registers a batch of the same hardware. Nothing is invented: with no
    device yet the three text fields stay empty."""

    acquisition_date: str
    model: str = ""
    image_version: str = ""
    watchdog_version: str = ""


@dataclass(frozen=True)
class InventoryView:
    property_groups: list[PropertyGroup]
    unassigned_apartments: list[ApartmentRow]
    devices_not_in_service: list[DeviceRow]
    active_filter: str | None
    # `(value, label)` pairs -- `value` is the unchanged English
    # `ApartmentState` member the `<option value="...">` submits, `label`
    # is its German text (see `APARTMENT_STATE_LABELS` above).
    apartment_states: list[tuple[str, str]]
    register_defaults: RegisterDefaults = field(
        default_factory=lambda: RegisterDefaults(acquisition_date=date.today().isoformat())
    )


@dataclass(frozen=True)
class ShelfDeviceRow:
    """One replacement candidate on the shelf (`in_storage`/`registered`),
    shown on the "Gerät ausbauen/tauschen" confirmation page."""

    id: str
    model: str
    state: str
    state_label: str
    prepare_href: str


@dataclass(frozen=True)
class ReplaceDeviceView:
    """"Gerät ausbauen / tauschen" (P4.3, section 20.2 device-swap steps
    1-2) -- everything `fleet/templates/ui/inventory_replace_device.html`
    needs, already derived and German-rendered.

    `current_assignment_id` -- the apartment's open assignment's own row
    id, rendered as a hidden form field and echoed back on submit
    (`Storage.remove_device`'s own `expected_assignment_id`, main-session
    decision following the confirm/remove race cross-review): this pins the
    form to the *exact* assignment the landlord actually saw, so a stale
    submit (someone else already replaced the device in the meantime) is
    refused instead of silently acting on whatever is open now."""

    apartment_id: str
    apartment_label: str
    apartment_name: str
    current_assignment_id: int
    current_device_id: str
    current_device_model: str
    # `(value, label)` pairs, same convention as `DeviceRow.
    # allowed_target_states` above.
    target_states: list[tuple[str, str]]
    shelf_devices: list[ShelfDeviceRow]


def _apartment_row(storage: Storage, apartment: ApartmentRecord) -> ApartmentRow:
    device = storage.get_current_device_for_apartment(apartment.id)
    return ApartmentRow(
        id=apartment.id,
        label=apartment.label,
        floor=apartment.floor,
        orientation=apartment.orientation,
        state=apartment.state,
        state_label=APARTMENT_STATE_LABELS.get(apartment.state, apartment.state),
        heating_circuits=apartment.heating_circuits,
        pilot_mode=apartment.pilot_mode,
        current_device_id=device.id if device is not None else None,
        current_device_model=device.model if device is not None else None,
        href=apartment_href(apartment.id),
        edit_href=inventory_edit_href(apartment.id),
        replace_device_href=replace_device_href(apartment.id) if device is not None else None,
    )


def _device_row(device: DeviceRecord) -> DeviceRow:
    return DeviceRow(
        id=device.id,
        model=device.model,
        state=device.state,
        state_label=DEVICE_LIFECYCLE_LABELS.get(device.state, device.state),
        acquisition_date=format_local_date(device.acquisition_date),
        image_version=device.image_version,
        watchdog_version=device.watchdog_version,
        prepare_href=(
            device_prepare_href(device.id) if device.state in _PREPARABLE_DEVICE_STATES else None
        ),
        allowed_target_states=[
            (target, DEVICE_LIFECYCLE_LABELS.get(target, target))
            for target in allowed_manual_target_states(device.state)
        ],
        state_action_href=device_state_href(device.id),
    )


def build_confirm_view(storage: Storage) -> ConfirmView:
    """Everything the "Bestätigen" page (P4.2, section 20.2 step 4) needs:
    every device currently `reported`, with its active registration's
    report time -- **never its verification code**
    (work order's explicit instruction) -- plus every non-`retired`
    apartment to offer in the form's dropdown."""

    rows: list[ReportedDeviceRow] = []
    for device in storage.list_devices():
        if device.state != DeviceLifecycle.REPORTED.value:
            continue
        registration = storage.get_active_registration_for_device(device.id)
        if registration is None or registration.public_key is None:
            # Defensive only -- `record_device_report` never moves a device
            # to `reported` without also filling these on the very same row
            # (see that method's own docstring), so this branch should be
            # unreachable in practice.
            continue  # pragma: no cover -- see comment above
        rows.append(
            ReportedDeviceRow(
                device_id=device.id,
                model=device.model,
                reported_at=(
                    format_local_datetime(registration.reported_at)
                    if registration.reported_at
                    else ""
                ),
                confirm_href=device_confirm_href(device.id),
            )
        )

    apartments = [
        apartment
        for apartment in storage.list_apartments()
        if apartment.state != ApartmentState.RETIRED.value
    ]
    choices = []
    for apartment in apartments:
        name = apartment_display_name(storage, apartment)
        if apartment.label and apartment.label != apartment.id:
            name = f"{name} · {apartment.id}"
        choices.append((apartment.id, name))
    return ConfirmView(rows=rows, apartments=sorted(choices, key=lambda c: c[1].casefold()))


def build_inventory_view(storage: Storage, device_filter: str | None) -> InventoryView:
    """Everything `fleet/templates/ui/inventory.html` needs (P4.1, section
    20.4): every property with its apartments (each apartment's *current*
    device via its open assignment, if any), apartments with no property
    (a legacy row `0006_inventory.py` migrated with `property_id = NULL`,
    see that migration's own docstring), and every device not currently
    `in_service`, optionally narrowed further to `in_storage` or `faulty`
    (section 20.4's own two named filters) -- any other value for
    `device_filter` is treated as "no filter", the same forgiving handling
    `fleet.ui_apartment.clamp_history_days` already applies to its own
    query parameter.
    """

    properties: list[PropertyRecord] = storage.list_properties()
    apartments = storage.list_apartments()
    apartments_by_property: dict[int | None, list[ApartmentRecord]] = {}
    for apartment in apartments:
        apartments_by_property.setdefault(apartment.property_id, []).append(apartment)

    property_groups = [
        PropertyGroup(
            id=property_.id,
            name=property_.name,
            address=property_.address,
            notes=property_.notes,
            apartments=[
                _apartment_row(storage, apartment)
                for apartment in apartments_by_property.get(property_.id, [])
            ],
        )
        for property_ in properties
    ]
    unassigned_apartments = [
        _apartment_row(storage, apartment) for apartment in apartments_by_property.get(None, [])
    ]

    active_filter = device_filter if device_filter in VALID_DEVICE_FILTERS else None
    devices_not_in_service = [
        _device_row(device)
        for device in storage.list_devices()
        if device.state != DeviceLifecycle.IN_SERVICE.value
        # "Außer Dienst" is not stock: it has its own filter.
        and (
            device.state == active_filter
            if active_filter is not None
            else device.state != DeviceLifecycle.DECOMMISSIONED.value
        )
    ]

    registered = sorted(storage.list_devices(), key=lambda d: (d.acquisition_date, d.id))
    newest = registered[-1] if registered else None
    register_defaults = RegisterDefaults(
        acquisition_date=date.today().isoformat(),
        model=newest.model if newest else "",
        image_version=_known_version(newest.image_version) if newest else "",
        watchdog_version=_known_version(newest.watchdog_version) if newest else "",
    )

    return InventoryView(
        register_defaults=register_defaults,
        property_groups=property_groups,
        unassigned_apartments=unassigned_apartments,
        devices_not_in_service=devices_not_in_service,
        active_filter=active_filter,
        apartment_states=[
            (state.value, APARTMENT_STATE_LABELS[state.value]) for state in ApartmentState
        ],
    )


def apartment_phrase(label: str) -> str:
    """"Wohnung <label>" without doubling labels such as "Wohnung 06"."""

    return label if label.startswith("Wohnung ") else f"Wohnung {label}"


def length_error(*fields: tuple[str, str, int]) -> str | None:
    """`fields` is `(german_field_name, value, max_length)` triples, checked in order;
    returns the first "too long" message, or `None`. Every free-text field is bounded to
    its column's length before `Storage` sees it: PostgreSQL and MariaDB (strict mode)
    raise on an over-length VARCHAR, SQLite (the test database) does not."""

    for name, value, max_length in fields:
        if len(value) > max_length:
            return f"{name} darf höchstens {max_length} Zeichen lang sein."
    return None


def new_apartment_error(
    storage: Storage,
    apartment_id: str,
    property_id: str,
    label: str,
    floor: str,
    orientation: str,
    heating_circuits: str,
) -> str | None:
    """Checks the fields of a new apartment (text fields already stripped), for UI and
    MCP. Without an error, `property_id` and `heating_circuits` both parse as `int`."""

    if not APARTMENT_ID_PATTERN.fullmatch(apartment_id):
        return (
            "Die Wohnungs-ID darf nur Kleinbuchstaben, Ziffern und '-' "
            "(nicht am Anfang oder Ende) enthalten und darf nicht leer sein."
        )
    error = length_error(("Die Wohnungs-ID", apartment_id, MAX_APARTMENT_ID_LENGTH))
    if error is not None:
        return error
    if not label:
        return "Bezeichnung darf nicht leer sein."
    error = length_error(
        ("Bezeichnung", label, MAX_LABEL_LENGTH),
        ("Etage", floor, MAX_FLOOR_LENGTH),
        ("Ausrichtung", orientation, MAX_ORIENTATION_LENGTH),
    )
    if error is not None:
        return error
    try:
        parsed_property_id = int(property_id)
    except ValueError:
        return "Ungültige Liegenschaft."
    try:
        if not 0 <= int(heating_circuits) <= 9999:
            raise ValueError
    except ValueError:
        return "Anzahl Heizkreise: Bitte nur Ziffern eingeben, z. B. 3."
    # Numbers outside the column overflow the database.
    if not 0 < parsed_property_id < 2**31 or storage.get_property(parsed_property_id) is None:
        return "Ungültige Liegenschaft."
    return None


def create_apartment(
    storage: Storage,
    apartment_id: str,
    property_id: str,
    label: str,
    floor: str,
    orientation: str,
    heating_circuits: str,
) -> str | None:
    """Checks and creates a new apartment (text fields already stripped), for UI and MCP.
    Returns the message for the operator, or `None` once it exists. A new apartment is
    always `occupied` and never in pilot mode (section 21.4)."""

    error = new_apartment_error(
        storage, apartment_id, property_id, label, floor, orientation, heating_circuits
    )
    if error is not None:
        return error
    try:
        storage.create_apartment(
            apartment_id,
            property_id=int(property_id),
            label=label,
            floor=floor or None,
            orientation=orientation or None,
            state=DEFAULT_APARTMENT_STATE,
            heating_circuits=int(heating_circuits),
            pilot_mode=False,
        )
    except ApartmentIdUsed:
        return (
            "Diese Wohnungs-ID war schon vergeben. Zu ihr gibt es noch einen Verlauf, "
            "wählen Sie eine andere."
        )
    except ValueError:
        return "Diese Wohnungs-ID ist schon vergeben. Wählen Sie eine andere."
    return None


def property_error(name: str, address: str) -> str | None:
    """Checks the (already stripped) fields of a property, for UI and MCP."""

    if not name or not address:
        return "Name und Adresse dürfen nicht leer sein."
    return length_error(
        ("Name", name, MAX_PROPERTY_NAME_LENGTH),
        ("Adresse", address, MAX_PROPERTY_ADDRESS_LENGTH),
    )


def apartment_error(
    label: str, floor: str, orientation: str, heating_circuits: str, reason: str
) -> str | None:
    """Checks the (already stripped) fields of an apartment change, for UI and MCP."""

    if not label:
        return "Bezeichnung darf nicht leer sein."
    if not reason:
        return "Ein Grund ist erforderlich."
    error = length_error(
        ("Bezeichnung", label, MAX_LABEL_LENGTH),
        ("Etage", floor, MAX_FLOOR_LENGTH),
        ("Ausrichtung", orientation, MAX_ORIENTATION_LENGTH),
        ("Grund", reason, MAX_REASON_LENGTH),
    )
    if error is not None:
        return error
    if not (heating_circuits.isdecimal() and len(heating_circuits) <= 4):
        return "Anzahl Heizkreise: Bitte nur Ziffern eingeben, z. B. 3."
    return None


# The action a blocker sends people to; the removal page turns the name into a link.
REPLACE_DEVICE_ACTION = "Basisstation ausbauen/austauschen"


def removal_blocker_texts(blockers: list[tuple[str, str]]) -> list[str]:
    """What `Storage.remove_apartment`/`remove_property` found, in plain words."""

    texts = []
    for kind, detail in blockers:
        if kind == "apartment":
            texts.append(f"Die {apartment_phrase(detail)} gehört noch zu dieser Liegenschaft.")
        elif kind == "device":
            texts.append(
                f"Die Basisstation {detail} ist hier eingebaut. Bauen Sie sie zuerst aus "
                f"(Einrichtung, „{REPLACE_DEVICE_ACTION}“)."
            )
        elif kind == "backups":
            stored = "ist 1 Sicherung" if detail == "1" else f"sind {detail} Sicherungen"
            texts.append(
                f"Zu dieser Wohnung {stored} gespeichert. Wird sie nicht mehr "
                "genutzt, setzen Sie sie beim Bearbeiten auf „Außer Betrieb“."
            )
        else:
            texts.append(
                "Die Wohnung gehört noch zu einer laufenden Softwareverteilung. "
                "Brechen Sie diese zuerst ab."
            )
    return texts


def apartment_display_name(storage: Storage, apartment: ApartmentRecord) -> str:
    """Label plus property name: labels such as "Wohnung 06" repeat across
    buildings."""

    label = apartment.label or apartment.id
    for property_ in storage.list_properties():
        if property_.id == apartment.property_id:
            return f"{label} ({property_.name})"
    return label


@dataclass(frozen=True)
class SuccessLine:
    title: str
    text: str = ""
    apartment_href: str | None = None


def build_success_line(storage: Storage, params: Mapping[str, str]) -> SuccessLine | None:
    """The line above "Einrichtung" after a redirect. The query string only
    says what to look up; every name and state comes from the database, and
    unknown ids or a device that is still installed show nothing."""

    if device_id := params.get("assigned"):
        assignment = storage.get_current_assignment_for_device(device_id)
        apartment = (
            storage.get_apartment(assignment.apartment_id) if assignment is not None else None
        )
        if apartment is None:
            return None
        return SuccessLine(
            f"Basisstation {device_id} ist jetzt der "
            f"{apartment_phrase(apartment_display_name(storage, apartment))} zugeordnet.",
            "Als verbunden erscheint die Wohnung, sobald sich die Basisstation zum ersten "
            "Mal meldet, meist innerhalb weniger Minuten.",
            apartment_href(apartment.id),
        )
    if device_id := params.get("removed"):
        device = storage.get_device(device_id)
        apartment = storage.get_apartment(params.get("removed_from", ""))
        if (
            device is None
            or apartment is None
            or storage.get_current_assignment_for_device(device_id) is not None
        ):
            return None
        return SuccessLine(
            f"Basisstation {device_id} ist aus der "
            f"{apartment_phrase(apartment_display_name(storage, apartment))} ausgebaut.",
            f"Sie steht jetzt auf „{DEVICE_LIFECYCLE_LABELS[device.state]}“.",
            apartment_href(apartment.id),
        )
    if (value := params.get("created_property")) and value.isdecimal() and len(value) < 10:
        created = storage.get_property(int(value))
        return SuccessLine(f"Liegenschaft „{created.name}“ angelegt.") if created else None
    if apartment_id := params.get("created"):
        apartment = storage.get_apartment(apartment_id)
        if apartment is None:
            return None
        return SuccessLine(
            f"{apartment_phrase(apartment_display_name(storage, apartment))} angelegt.",
            apartment_href=apartment_href(apartment.id),
        )
    if device_id := params.get("registered"):
        device = storage.get_device(device_id)
        return SuccessLine(f"Basisstation {device.id} registriert.") if device else None
    if device_id := params.get("state_changed"):
        device = storage.get_device(device_id)
        if device is None:
            return None
        return SuccessLine(
            f"Basisstation {device.id} steht jetzt auf „{DEVICE_LIFECYCLE_LABELS[device.state]}“."
        )
    if deleted := params.get("deleted"):
        title = {
            "apartment": "Die Wohnung wurde entfernt.",
            "property": "Die Liegenschaft wurde entfernt.",
        }.get(deleted)
        return SuccessLine(title) if title else None
    if (value := params.get("saved_property")) and value.isdecimal() and len(value) < 10:
        saved = storage.get_property(int(value))
        return SuccessLine(f"Änderungen an „{saved.name}“ gespeichert.") if saved else None
    if apartment_id := params.get("saved"):
        apartment = storage.get_apartment(apartment_id)
        if apartment is None:
            return None
        return SuccessLine(
            f"Änderungen an der "
            f"{apartment_phrase(apartment_display_name(storage, apartment))} gespeichert.",
            apartment_href=apartment_href(apartment.id),
        )
    return None


def build_apartment_success_line(
    params: Mapping[str, str], *, awaiting_report: bool
) -> SuccessLine | None:
    """The same line on "Eine Wohnung" (card E53881D2). The query string only
    names which fixed sentence applies."""

    if "tenant_changed" in params:
        # The sentence must agree with the status below it: not without a
        # device, and not once it has reported or stayed silent for too long.
        return SuccessLine(
            "Mieterwechsel durchgeführt.",
            "Die Basisstation meldet sich in wenigen Minuten neu." if awaiting_report else "",
        )
    if "desired_state_saved" in params:
        return SuccessLine("Sollzustand gespeichert.")
    if "restore_started" in params:
        return SuccessLine("Wiederherstellung angestoßen.")
    return None


def build_replace_device_view(storage: Storage, apartment_id: str) -> ReplaceDeviceView | None:
    """"Gerät ausbauen / tauschen" (P4.3, section 20.2 device-swap steps
    1-2) -- `None` for an unknown apartment or one with no open assignment
    (nothing to remove), both turned into a 404 by the route.

    `shelf_devices` links straight to P4.2's "Vorbereiten" route for each
    candidate (`fleet.ui_inventory.device_prepare_href`) -- **only a link,
    no assignment is made here** (project owner decision, 2026-09-26: "the
    new device of a swap always goes through P4.2's prepare/confirm flow --
    'no release without a confirmed verification code' (20.3) -- so this
    work package never assigns a device to an apartment"). P4.2 is merged
    (see its own STATUS.md section), so this link now resolves to a real
    page.
    """

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        return None
    assignment = storage.get_current_assignment(apartment_id)
    if assignment is None:
        return None
    device = storage.get_device(assignment.device_id)
    if device is None:
        return None  # pragma: no cover -- an open assignment always names a registered device

    shelf = [
        ShelfDeviceRow(
            id=candidate.id,
            model=candidate.model,
            state=candidate.state,
            state_label=DEVICE_LIFECYCLE_LABELS.get(candidate.state, candidate.state),
            prepare_href=device_prepare_href(candidate.id),
        )
        for candidate in storage.list_devices()
        if candidate.state in (DeviceLifecycle.IN_STORAGE.value, DeviceLifecycle.REGISTERED.value)
    ]

    return ReplaceDeviceView(
        apartment_id=apartment.id,
        apartment_name=apartment_display_name(storage, apartment),
        apartment_label=apartment.label,
        current_assignment_id=assignment.id,
        current_device_id=device.id,
        current_device_model=device.model,
        target_states=[
            (target, DEVICE_LIFECYCLE_LABELS.get(target, target))
            for target in REMOVE_DEVICE_TARGET_STATES
        ],
        shelf_devices=shelf,
    )


__all__ = [
    "APARTMENT_ID_PATTERN",
    "APARTMENT_STATE_LABELS",
    "DEFAULT_APARTMENT_STATE",
    "DEVICE_LIFECYCLE_LABELS",
    "FILTER_FAULTY",
    "FILTER_IN_STORAGE",
    "MAX_APARTMENT_ID_LENGTH",
    "MAX_DEVICE_ID_LENGTH",
    "MAX_DEVICE_MODEL_LENGTH",
    "MAX_FLOOR_LENGTH",
    "MAX_LABEL_LENGTH",
    "MAX_ORIENTATION_LENGTH",
    "MAX_PROPERTY_ADDRESS_LENGTH",
    "MAX_PROPERTY_NAME_LENGTH",
    "MAX_REASON_LENGTH",
    "MAX_VERSION_LENGTH",
    "ApartmentRow",
    "ConfirmView",
    "DeviceRow",
    "InventoryView",
    "PropertyGroup",
    "ReplaceDeviceView",
    "ReportedDeviceRow",
    "ShelfDeviceRow",
    "apartment_href",
    "build_confirm_view",
    "build_inventory_view",
    "build_replace_device_view",
    "device_confirm_href",
    "device_prepare_href",
    "device_state_href",
    "inventory_edit_href",
    "apartment_error",
    "create_apartment",
    "property_error",
    "removal_blocker_texts",
    "replace_device_href",
]
