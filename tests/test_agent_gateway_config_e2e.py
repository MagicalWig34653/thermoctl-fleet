"""Card 8B15C424, end to end: the landlord's setting travels through the real fleet
app (TLS, SSE `desired_state` event, bearer token) into the agent's channel, and
`reconcile_desired_state` turns it into the start parameters of the thermoctl
container on the Docker Engine API double. No password appears anywhere on the way.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent.commands_channel import DesiredStateReceived, receive_commands
from agent.transport import build_client
from fleet.app import app
from fleet.storage import Storage, create_storage, get_storage, upgrade
from protocol.desired_state import Z2mExternalConfig
from tests.conftest import set_apartment_token
from tests.docker_api_support import run_fake_docker_api_with_app
from tests.test_agent_gateway_config import (
    PREFIX,
    _baseline_images,
    _env_of,
    _inspect,
    _reconcile,
    _release,
    _state,
)
from tests.tls_support import run_tls_fleet_app

APARTMENT = "house7-z2m-e2e"


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/z2m-e2e.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture(autouse=True)
def _override_storage(storage: Storage) -> Iterator[None]:
    app.dependency_overrides[get_storage] = lambda: storage
    yield
    app.dependency_overrides.pop(get_storage, None)


def test_the_landlords_setting_reaches_the_gateway_container(
    tmp_path: Path, storage: Storage
) -> None:
    token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, APARTMENT, token)
    storage.update_apartment(
        APARTMENT,
        label=APARTMENT,
        floor=None,
        orientation=None,
        heating_circuits=1,
        state="occupied",
        pilot_mode=True,
        ui_username="landlord",
        reason="pilot",
    )
    config = Z2mExternalConfig(
        host="192.168.1.20",
        port=8883,
        tls=True,
        ca_cert="/run/secrets/z2m_ca.pem",
        username="thermoctl",
        password_file="/run/secrets/z2m_mqtt_password",
        base_topic="wohnung/zigbee",
        devices=["Fühler Wohnzimmer"],
        allow_switching=False,
    )
    storage.create_desired_state_revision(
        APARTMENT, _state(config), ui_username="landlord", reason="z2m", now=datetime.now(UTC)
    )

    with run_tls_fleet_app(app, tmp_path / "tls") as (base_url, ca_file, fingerprint):
        with build_client(base_url, fingerprint, ca_file=ca_file, timeout=20.0) as client:
            client.headers["Authorization"] = f"Bearer {token}"
            gen = receive_commands(client, tmp_path / "last-event-id")
            try:
                item = next(gen)
            finally:
                gen.close()

    assert isinstance(item, DesiredStateReceived)
    delivered = item.event.desired_state
    assert delivered.z2m_external == config
    assert item.event.pilot_mode is True

    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app_docker,
    ):
        outcome = _reconcile(
            tmp_path, delivered, socket_path, release=_release(tmp_path), pilot_mode=True
        )
        assert outcome.successful is True, outcome.reason
        env = _env_of(app_docker)

    assert f"{PREFIX}HOST=192.168.1.20" in env
    assert f"{PREFIX}PORT=8883" in env
    assert f"{PREFIX}TLS=true" in env
    assert f"{PREFIX}PASSWORD_FILE=/run/secrets/z2m_mqtt_password" in env
    assert f"{PREFIX}BASE_TOPIC=wohnung/zigbee" in env
    assert f"{PREFIX}DEVICES=" + '["Fühler Wohnzimmer"]' in env
    assert f"{PREFIX}ALLOW_SWITCHING=false" in env
    # The only password-like thing in the container is what was already there locally.
    assert [e for e in env if e.startswith(f"{PREFIX}PASSWORD=")] == [
        f"{PREFIX}PASSWORD=local-only"
    ]
