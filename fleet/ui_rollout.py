"""View models for the rollout UI (P5.4c scope item 3: "a list of
rollouts and a detail page with per-apartment state, times, last
outcome").

Mirrors `fleet/ui_apartment.py`'s own separation: this module derives
plain, template-ready dataclasses from `fleet.storage` rows and does all
German-language rendering; `fleet/ui_routes.py` only wires the
authenticated request to it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from fleet.storage import RolloutApartmentRecord, RolloutRefused, Storage
from fleet.ui_format import format_local_datetime, format_technical_reason
from fleet.ui_inventory import apartment_phrase

ROLLOUT_SERVICE_LABELS: dict[str, str] = {
    "thermoctl": "thermoctl",
    "zigbee2mqtt": "Zigbee2MQTT",
    "mosquitto": "Mosquitto",
    "agent": "Programm auf der Basisstation",
}

_ROLLOUT_STATE_LABELS: dict[str, str] = {
    "running": "läuft",
    "stopped": "gestoppt",
    "completed": "abgeschlossen",
    "cancelled": "abgebrochen",
}

_APARTMENT_STATUS_LABELS: dict[str, str] = {
    "queued": "wartet",
    "in_progress": "läuft",
    "converged": "erfolgreich",
    "failed": "fehlgeschlagen",
    "timed_out": "Zeitüberschreitung",
    "skipped": "übersprungen",
}


_REFUSAL_TEXTS: dict[str, str] = {
    "service": "Unbekannter Dienst.",
    "digest": "Ungültiger Digest (sha256:<64 Hex-Zeichen> erwartet).",
    "version": "Eine Version ist erforderlich.",
    "reason": "Ein Grund ist erforderlich.",
    "stagger_hours": "Wartezeit darf nicht negativ sein.",
    "timeout_hours": "Zeitüberschreitung muss positiv sein.",
    "no_apartments": "Mindestens eine Wohnung ist erforderlich.",
    "unknown_apartment": "Nicht mehr vorhanden: {apartments}.",
    "retired_apartment": "Stillgelegt: {apartments}.",
    "no_desired_state": (
        "Unten steht, wo noch kein Sollzustand gespeichert ist. "
        "Er legt fest, welche Software dort laufen soll. "
        "Bitte erst eintragen, dann den Rollout neu starten."
    ),
    "test_apartment": (
        "Die markierte Testwohnung muss eine der ausgewählten Wohnungen sein."
    ),
    "already_active": (
        "Schon in einem anderen Rollout: {apartments}. Erst diesen beenden oder abbrechen."
    ),
}


@dataclass(frozen=True)
class RolloutRefusal:
    text: str
    #: Apartments without a desired state (id, label), listed below the text.
    missing_desired_state: list[tuple[str, str]] = field(default_factory=list)
    link_to_rollouts: bool = False


def apartment_names(storage: Storage) -> dict[str, str]:
    """Label plus id: labels such as "Wohnung 06" repeat across buildings."""

    return {
        a.id: a.id if a.label == a.id else f"{a.label} ({a.id})"
        for a in storage.list_apartments()
    }


def describe_refusal(storage: Storage, error: RolloutRefused) -> RolloutRefusal:
    names = apartment_names(storage)
    named = [(a, names.get(a, a)) for a in error.apartment_ids]
    return RolloutRefusal(
        text=_REFUSAL_TEXTS[error.code].replace(
            "{apartments}", ", ".join(label for _, label in named)
        ),
        missing_desired_state=named if error.code == "no_desired_state" else [],
        link_to_rollouts=error.code == "already_active",
    )


def _format_timestamp(moment: datetime | None) -> str | None:
    """German local date/time (`fleet.ui_format.format_local_datetime`),
    not a raw UTC string -- see that module's own docstring."""

    if moment is None:
        return None
    return format_local_datetime(moment)


def _with_apartment_names(reason: str | None, labels: dict[str, str]) -> str | None:
    """A stored stop reason starts "Wohnung '<id>':" (`Storage`); show the
    label instead, also for rollouts stopped earlier."""

    if reason is None:
        return None
    for apartment_id, label in labels.items():
        reason = reason.replace(f"Wohnung {apartment_id!r}", apartment_phrase(label))
    return reason


def _format_agent_reason(raw: str | None) -> str | None:
    """`stopped_reason`/`last_outcome_reason` are agent-echoed, not
    landlord-authored (unlike `RolloutDetail.reason`, the "Grund" a human
    typed on the start/resume/cancel form, left untouched) -- see
    `fleet.ui_format.format_technical_reason`'s own docstring."""

    if raw is None:
        return None
    return format_technical_reason(raw)


@dataclass(frozen=True)
class RolloutListEntry:
    rollout_id: str
    service_label: str
    version: str
    state: str
    state_label: str
    stopped_reason: str | None
    created_text: str
    created_by: str
    total_apartments: int
    converged_apartments: int
    apartments: list[RolloutListApartment] = field(default_factory=list)


@dataclass(frozen=True)
class RolloutListApartment:
    apartment_id: str
    label: str
    status: str
    progress_label: str
    result_label: str


def _list_apartment_display(
    record: RolloutApartmentRecord, labels: dict[str, str]
) -> RolloutListApartment:
    result = "Erfolgreich" if record.status == "converged" else (
        "Fehler" if record.status in ("failed", "timed_out") else "–"
    )
    return RolloutListApartment(
        apartment_id=record.apartment_id,
        label=labels.get(record.apartment_id, record.apartment_id),
        status=record.status,
        progress_label=_APARTMENT_STATUS_LABELS.get(record.status, record.status).capitalize(),
        result_label=result,
    )


def build_rollout_list(storage: Storage) -> list[RolloutListEntry]:
    entries = []
    labels = {apartment.id: apartment.label for apartment in storage.list_apartments()}
    for rollout in storage.list_rollouts():
        apartments = storage.rollout_apartments(rollout.id)
        entries.append(
            RolloutListEntry(
                rollout_id=rollout.id,
                service_label=ROLLOUT_SERVICE_LABELS.get(rollout.service, rollout.service),
                version=rollout.version,
                state=rollout.state,
                state_label=_ROLLOUT_STATE_LABELS.get(rollout.state, rollout.state),
                stopped_reason=_with_apartment_names(
                    _format_agent_reason(rollout.stopped_reason), labels
                ),
                created_text=_format_timestamp(rollout.created_at) or "",
                created_by=rollout.created_by,
                total_apartments=len(apartments),
                converged_apartments=sum(1 for a in apartments if a.status == "converged"),
                apartments=[_list_apartment_display(a, labels) for a in apartments],
            )
        )
    return entries


@dataclass(frozen=True)
class RolloutApartmentDisplay:
    apartment_id: str
    label: str
    property_name: str | None
    position: int
    is_pilot: bool
    status: str
    status_label: str
    revision: int | None
    started_text: str | None
    converged_text: str | None
    last_outcome_reason: str | None


def _apartment_display(
    record: RolloutApartmentRecord, labels: dict[str, str], properties: dict[str, str]
) -> RolloutApartmentDisplay:
    return RolloutApartmentDisplay(
        apartment_id=record.apartment_id,
        label=labels.get(record.apartment_id) or record.apartment_id,
        property_name=properties.get(record.apartment_id),
        position=record.position,
        is_pilot=record.is_pilot,
        status=record.status,
        status_label=_APARTMENT_STATUS_LABELS.get(record.status, record.status),
        revision=record.revision,
        started_text=_format_timestamp(record.started_at),
        converged_text=_format_timestamp(record.converged_at),
        last_outcome_reason=_format_agent_reason(record.last_outcome_reason),
    )


@dataclass(frozen=True)
class RolloutDetail:
    rollout_id: str
    service: str
    service_label: str
    version: str
    digest: str
    state: str
    state_label: str
    stopped_reason: str | None
    stagger_hours: float
    timeout_hours: float
    pilot_converged_text: str | None
    created_text: str
    created_by: str
    reason: str
    apartments: list[RolloutApartmentDisplay]
    can_resume: bool
    can_cancel: bool


def build_rollout_detail(storage: Storage, rollout_id: str) -> RolloutDetail | None:
    rollout = storage.get_rollout(rollout_id)
    if rollout is None:
        return None
    records = storage.list_apartments()
    labels = {apartment.id: apartment.label for apartment in records}
    buildings = {property_.id: property_.name for property_ in storage.list_properties()}
    properties = {a.id: buildings[a.property_id] for a in records if a.property_id in buildings}
    apartments = [
        _apartment_display(a, labels, properties)
        for a in storage.rollout_apartments(rollout_id)
    ]
    return RolloutDetail(
        rollout_id=rollout.id,
        service=rollout.service,
        service_label=ROLLOUT_SERVICE_LABELS.get(rollout.service, rollout.service),
        version=rollout.version,
        digest=rollout.digest,
        state=rollout.state,
        state_label=_ROLLOUT_STATE_LABELS.get(rollout.state, rollout.state),
        stopped_reason=_with_apartment_names(
            _format_agent_reason(rollout.stopped_reason), labels
        ),
        stagger_hours=rollout.stagger_hours,
        timeout_hours=rollout.timeout_hours,
        pilot_converged_text=_format_timestamp(rollout.pilot_converged_at),
        created_text=_format_timestamp(rollout.created_at) or "",
        created_by=rollout.created_by,
        reason=rollout.reason,
        apartments=apartments,
        can_resume=rollout.state == "stopped",
        can_cancel=rollout.state in ("running", "stopped"),
    )


__all__ = [
    "ROLLOUT_SERVICE_LABELS",
    "RolloutApartmentDisplay",
    "RolloutDetail",
    "RolloutListEntry",
    "RolloutListApartment",
    "RolloutRefusal",
    "apartment_names",
    "build_rollout_detail",
    "build_rollout_list",
    "describe_refusal",
]
