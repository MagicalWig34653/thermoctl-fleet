"""Card 8B15C424: the gateway configuration for an external Zigbee2MQTT instance
inside `DesiredState` (`protocol.desired_state.Z2mExternalConfig`).

The contract (ten start parameters of the thermoctl container, no password) is
the one thermoctl's card 24C621AA published; these tests pin the wire shape and
the syntax checks both sides share. Whether a value is *allowed* on a given
apartment is decided by the agent (`tests/test_agent_gateway_config.py`).
"""

from __future__ import annotations

import json

import pydantic
import pytest

from protocol.desired_state import (
    DesiredState,
    DesiredStateEvent,
    Services,
    ServiceState,
    UpdateWindow,
    Z2mExternalConfig,
)
from protocol.version import PROTOCOL_VERSION

_DIGEST = "sha256:" + "a" * 64


def _state(**extra: object) -> DesiredState:
    return DesiredState(
        revision=1,
        services=Services(
            thermoctl=ServiceState(image="x", version="1", digest=_DIGEST),
            zigbee2mqtt=ServiceState(image="x", version="1", digest=_DIGEST),
            mosquitto=ServiceState(image="x", version="1", digest=_DIGEST),
            agent=ServiceState(image="x", version="1", digest=_DIGEST),
        ),
        window=UpdateWindow(from_="09:00", until="16:00", not_below_outdoor_temp_c=-2.0),
        **extra,  # type: ignore[arg-type]
    )


def test_protocol_version_covers_the_new_field() -> None:
    assert PROTOCOL_VERSION >= 11


def test_defaults_follow_the_thermoctl_contract() -> None:
    config = Z2mExternalConfig(host="192.168.1.20")
    assert config.port == 1883
    assert config.tls is False
    assert config.base_topic == "zigbee2mqtt"
    assert config.devices == []
    assert config.allow_switching is False
    assert config.ca_cert is None
    assert config.username is None
    assert config.password_file is None
    assert config.client_id is None


def test_a_state_without_the_field_means_fleet_states_nothing() -> None:
    """Old stored revisions and old fleets have no `z2m_external` key."""

    payload = _state().model_dump(mode="json")
    payload.pop("z2m_external", None)
    assert DesiredState.model_validate(payload).z2m_external is None


def test_full_config_round_trips_through_the_event() -> None:
    config = Z2mExternalConfig(
        host="mqtt.example.lan",
        port=8883,
        tls=True,
        ca_cert="/run/secrets/z2m_ca.pem",
        username="thermoctl",
        password_file="/run/secrets/z2m_mqtt_password",
        client_id="thermoctl-z2m",
        base_topic="wohnung/zigbee",
        devices=["Fühler Wohnzimmer", "Ventil Wohnzimmer"],
        allow_switching=True,
    )
    event = DesiredStateEvent(desired_state=_state(z2m_external=config), pilot_mode=True)
    again = DesiredStateEvent.model_validate_json(event.model_dump_json())
    assert again.desired_state.z2m_external == config


def test_explicitly_off_is_an_empty_host_with_everything_else_at_default() -> None:
    off = Z2mExternalConfig(host="")
    assert off.enabled is False
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host="", devices=["x"])
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host="", port=8883)
    assert Z2mExternalConfig(host="10.0.0.2").enabled is True


@pytest.mark.parametrize("field", ["password", "secret", "token", "passwd"])
def test_a_password_can_never_be_carried(field: str) -> None:
    """`extra=forbid`: a secret field is rejected, not silently dropped."""

    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig.model_validate({"host": "10.0.0.2", field: "hunter2"})


def test_the_model_has_no_field_that_could_hold_a_secret_value() -> None:
    assert not [
        name
        for name in Z2mExternalConfig.model_fields
        if "pass" in name.replace("password_file", "")
    ]


@pytest.mark.parametrize(
    "host",
    [
        "http://10.0.0.2",
        "10.0.0.2:1883",
        "a b",
        "broker/path",
        "-bad.example",
        "x" * 254,
        "10.0.0.2\n",
        "mqtt@host",
    ],
)
def test_host_must_be_a_bare_dns_name_or_ip(host: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host=host)


@pytest.mark.parametrize(
    "host", ["192.168.1.20", "mqtt.local", "broker", "fd00::1", "Mqtt-1.Example.lan"]
)
def test_host_accepts_dns_names_and_ip_literals(host: str) -> None:
    assert Z2mExternalConfig(host=host).host == host


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_port_range(port: int) -> None:
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host="10.0.0.2", port=port)


@pytest.mark.parametrize("topic", ["", "#", "a/#", "a/+", "/a", "a/", "a//b", "a b\n", "x" * 129])
def test_base_topic_rejects_wildcards_and_malformed_levels(topic: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host="10.0.0.2", base_topic=topic)


def test_base_topic_accepts_nested_levels() -> None:
    assert (
        Z2mExternalConfig(host="10.0.0.2", base_topic="wohnung/zigbee").base_topic
        == "wohnung/zigbee"
    )


@pytest.mark.parametrize(
    "devices",
    [
        [""],
        ["a", "a"],
        ["bad\nname"],
        ["x" * 129],
        [f"d{i}" for i in range(65)],
    ],
)
def test_devices_must_be_unique_clean_names(devices: list[str]) -> None:
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig(host="10.0.0.2", devices=devices)


@pytest.mark.parametrize("field", ["ca_cert", "password_file"])
@pytest.mark.parametrize(
    "path", ["relative/file", "/run/secrets/../etc/passwd", "/run/secrets/a\nb", ""]
)
def test_file_references_are_clean_absolute_paths(field: str, path: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        Z2mExternalConfig.model_validate({"host": "10.0.0.2", field: path})


@pytest.mark.parametrize("field", ["username", "client_id"])
def test_text_fields_reject_control_characters_and_empty(field: str) -> None:
    for bad in ["", "a\nb", "x" * 129]:
        with pytest.raises(pydantic.ValidationError):
            Z2mExternalConfig.model_validate({"host": "10.0.0.2", field: bad})


def test_json_wire_shape_uses_the_contract_names() -> None:
    config = Z2mExternalConfig(host="10.0.0.2", devices=["Fühler"])
    assert json.loads(config.model_dump_json()) == {
        "host": "10.0.0.2",
        "port": 1883,
        "tls": False,
        "ca_cert": None,
        "username": None,
        "password_file": None,
        "client_id": None,
        "base_topic": "zigbee2mqtt",
        "devices": ["Fühler"],
        "allow_switching": False,
    }
