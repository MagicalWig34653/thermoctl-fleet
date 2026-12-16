"""Card 8B15C424: fleet side of the external-Zigbee2MQTT gateway configuration --
storage, audit trail, migration of revisions written before the field existed,
SSE delivery to the agent and the rollout carrying the setting forward.

Real, migrated SQLite database per test, no mocks (same method as
`tests/test_fleet_desired_state.py`).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

import fleet.app as fleet_app
from fleet.rollout import advance_rollout
from fleet.storage import DesiredStateRecord, Storage, create_storage, upgrade
from protocol.desired_state import (
    DesiredState,
    DesiredStateEvent,
    Services,
    ServiceState,
    UpdateWindow,
    Z2mExternalConfig,
)
from tests.conftest import list_audit_log_for_entity

APARTMENT = "house7-z2m"
T0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
_DIGEST = "sha256:" + "a" * 64
_TARGET = "sha256:" + "b" * 64


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/z2m-external-test.db"
    upgrade(url)
    return create_storage(url)


def _config(**changes: object) -> Z2mExternalConfig:
    base: dict[str, object] = {
        "host": "192.168.1.20",
        "port": 8883,
        "tls": True,
        "ca_cert": "/run/secrets/z2m_ca.pem",
        "username": "thermoctl",
        "password_file": "/run/secrets/z2m_mqtt_password",
        "base_topic": "wohnung/zigbee",
        "devices": ["Fühler Wohnzimmer", "Ventil Wohnzimmer"],
        "allow_switching": True,
    }
    base.update(changes)
    return Z2mExternalConfig.model_validate(base)


def _state(z2m: Z2mExternalConfig | None = None) -> DesiredState:
    return DesiredState(
        revision=0,
        services=Services(
            thermoctl=ServiceState(image="ghcr.io/x/thermoctl", version="1.0", digest=_DIGEST),
            zigbee2mqtt=ServiceState(image="koenkk/zigbee2mqtt", version="2.0", digest=_DIGEST),
            mosquitto=ServiceState(image="eclipse-mosquitto", version="3.0", digest=_DIGEST),
            agent=ServiceState(image="ghcr.io/x/agent", version="4.0", digest=_DIGEST),
        ),
        window=UpdateWindow(from_="09:00", until="16:00", not_below_outdoor_temp_c=-2.0),
        z2m_external=z2m,
    )


def _apartment(storage: Storage, apartment_id: str = APARTMENT, *, pilot: bool = True) -> None:
    prop = storage.create_property(f"Property {apartment_id}", "Address")
    storage.create_apartment(
        apartment_id,
        property_id=prop.id,
        label=apartment_id,
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=pilot,
    )


def _stream(storage: Storage, apartment_id: str) -> list[dict[str, object]]:
    calls = {"n": 0}

    async def is_disconnected() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    async def run() -> list[dict[str, object]]:
        return [
            event
            async for event in fleet_app._stream_command_events(
                storage, apartment_id, 0, 0.001, 5000, is_disconnected, storage.get_epoch()
            )
        ]

    return asyncio.run(run())


def test_the_configuration_is_stored_and_read_back_unchanged(storage: Storage) -> None:
    _apartment(storage)
    storage.create_desired_state_revision(
        APARTMENT, _state(_config()), ui_username="landlord", reason="z2m", now=T0
    )
    current = storage.get_desired_state(APARTMENT)
    assert current is not None
    assert DesiredState.model_validate_json(current.state_json).z2m_external == _config()


def test_the_audit_trail_names_the_setting_without_any_secret(storage: Storage) -> None:
    _apartment(storage)
    storage.create_desired_state_revision(
        APARTMENT, _state(_config()), ui_username="landlord", reason="z2m", now=T0
    )
    rows = list_audit_log_for_entity(storage, "desired_state", APARTMENT)
    assert rows[0].after_json is not None
    after = json.loads(rows[0].after_json)
    assert after["z2m_external"] == {
        "host": "192.168.1.20",
        "port": 8883,
        "tls": True,
        "base_topic": "wohnung/zigbee",
        "device_count": 2,
        "allow_switching": True,
    }
    assert "hunter2" not in rows[0].after_json
    assert "password" not in {key for key in after["z2m_external"]}


def test_a_revision_without_the_setting_audits_as_not_managed(storage: Storage) -> None:
    _apartment(storage)
    storage.create_desired_state_revision(
        APARTMENT, _state(None), ui_username="landlord", reason="plain", now=T0
    )
    rows = list_audit_log_for_entity(storage, "desired_state", APARTMENT)
    assert rows[0].after_json is not None
    assert json.loads(rows[0].after_json)["z2m_external"] is None


def test_migration_a_revision_written_before_the_field_existed_still_loads(
    storage: Storage,
) -> None:
    """No SQL migration is needed (`state_json` is the JSON envelope) -- but a
    row written by the previous fleet version must keep loading, and keep
    being delivered, with the setting 'not managed'."""

    _apartment(storage)
    legacy = _state(None).model_dump(mode="json", exclude={"z2m_external"})
    legacy["revision"] = 1
    assert "z2m_external" not in legacy
    with storage.session() as session:
        session.add(
            DesiredStateRecord(
                apartment_id=APARTMENT,
                revision=1,
                state_json=json.dumps(legacy),
                created_at=T0.replace(tzinfo=None),
                created_by="legacy",
                reason="written by the previous version",
            )
        )
        session.commit()

    record = storage.get_desired_state(APARTMENT)
    assert record is not None
    assert DesiredState.model_validate_json(record.state_json).z2m_external is None

    events = [e for e in _stream(storage, APARTMENT) if e["event"] == "desired_state"]
    assert len(events) == 1
    delivered = DesiredStateEvent.model_validate_json(str(events[0]["data"]))
    assert delivered.desired_state.revision == 1
    assert delivered.desired_state.z2m_external is None

    # The next revision (any edit) starts from there without trouble.
    second = storage.create_desired_state_revision(
        APARTMENT, _state(_config()), ui_username="landlord", reason="add", now=T0
    )
    assert second.revision == 2


def test_the_sse_event_carries_the_configuration_to_the_agent(storage: Storage) -> None:
    _apartment(storage)
    storage.create_desired_state_revision(
        APARTMENT, _state(_config()), ui_username="landlord", reason="z2m", now=T0
    )
    events = [e for e in _stream(storage, APARTMENT) if e["event"] == "desired_state"]
    assert len(events) == 1
    raw = str(events[0]["data"])
    delivered = DesiredStateEvent.model_validate_json(raw)
    assert delivered.desired_state.z2m_external == _config()
    # The wire carries a path reference only -- no secret field exists to leak.
    assert "password_file" in raw
    assert '"password"' not in raw


def test_a_rollout_keeps_the_setting_of_the_apartment(storage: Storage) -> None:
    """A rollout builds a new revision from the current one; losing the setting
    there would silently drop the gateway configuration of the apartment."""

    _apartment(storage, "pilot")
    storage.create_desired_state_revision(
        "pilot", _state(_config()), ui_username="landlord", reason="z2m", now=T0
    )
    rollout = storage.create_rollout(
        service="thermoctl",
        version="1.1",
        digest=_TARGET,
        apartment_ids=["pilot"],
        stagger_hours=48.0,
        timeout_hours=2.0,
        ui_username="landlord",
        reason="rollout",
        test_apartment_id=None,
        now=T0,
    )
    advance_rollout(storage, rollout.id, T0 + timedelta(minutes=1))

    current = storage.get_desired_state("pilot")
    assert current is not None
    assert current.revision == 2
    new_state = DesiredState.model_validate_json(current.state_json)
    assert new_state.services.thermoctl.digest == _TARGET
    assert new_state.z2m_external == _config()
