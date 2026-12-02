# ruff: noqa: F811 -- fixtures are imported from tests/test_ui_desired_state.py
"""Card 8B15C424: the external-Zigbee2MQTT section of the desired-state form
(`/ui/apartments/{id}/desired-state/edit` and `.../confirm`).

Same fixtures as `tests/test_ui_desired_state.py`. The form has no password field
at all; an old client that does not send the section keeps the apartment's current
setting instead of silently dropping it.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from protocol.desired_state import DesiredState, Z2mExternalConfig
from tests.test_ui_desired_state import (  # noqa: F401 -- fixtures
    APARTMENT,
    _extract_hidden_field,
    _login,
    _make_apartment,
    _valid_form,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

_Z2M_ON = {
    "z2m_mode": "on",
    "z2m_host": "192.168.1.20",
    "z2m_port": "8883",
    "z2m_tls": "1",
    "z2m_ca_cert": "/run/secrets/z2m_ca.pem",
    "z2m_username": "thermoctl",
    "z2m_password_file": "/run/secrets/z2m_mqtt_password",
    "z2m_client_id": "",
    "z2m_base_topic": "wohnung/zigbee",
    "z2m_devices": "Fühler Wohnzimmer\nVentil Wohnzimmer\n\n",
    "z2m_allow_switching": "1",
}
_EXPECTED = Z2mExternalConfig(
    host="192.168.1.20",
    port=8883,
    tls=True,
    ca_cert="/run/secrets/z2m_ca.pem",
    username="thermoctl",
    password_file="/run/secrets/z2m_mqtt_password",
    base_topic="wohnung/zigbee",
    devices=["Fühler Wohnzimmer", "Ventil Wohnzimmer"],
    allow_switching=True,
)


def _csrf(client: TestClient) -> str:
    return _extract_hidden_field(
        client.get(f"/ui/apartments/{APARTMENT}/desired-state/edit").text, "csrf_token"
    )


def _confirm(client: TestClient, extra: dict[str, str], *, reason: str = "z2m") -> int:
    response = client.post(
        f"/ui/apartments/{APARTMENT}/desired-state/confirm",
        data={**_valid_form(), **extra, "csrf_token": _csrf(client), "reason": reason},
        follow_redirects=False,
    )
    return response.status_code


def _current(storage: Storage) -> DesiredState:
    record = storage.get_desired_state(APARTMENT)
    assert record is not None
    return DesiredState.model_validate_json(record.state_json)


@pytest.fixture
def logged_in(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> TestClient:
    _make_apartment(storage)
    _login(client, password, totp_secret)
    return client


def test_the_edit_form_offers_the_section_without_any_password_field(
    logged_in: TestClient,
) -> None:
    html = logged_in.get(f"/ui/apartments/{APARTMENT}/desired-state/edit").text
    for name in (
        "z2m_mode",
        "z2m_host",
        "z2m_port",
        "z2m_tls",
        "z2m_ca_cert",
        "z2m_username",
        "z2m_password_file",
        "z2m_client_id",
        "z2m_base_topic",
        "z2m_devices",
        "z2m_allow_switching",
    ):
        assert f'name="{name}"' in html
    assert 'type="password"' not in html
    assert 'name="z2m_password"' not in html
    assert "Passwort" in html  # the page says the password is never sent, only the file path


def test_a_new_revision_stores_the_setting_and_audits_it(
    logged_in: TestClient, storage: Storage
) -> None:
    assert _confirm(logged_in, _Z2M_ON) == 303
    assert _current(storage).z2m_external == _EXPECTED


def test_the_edit_form_is_prefilled_from_the_current_revision(
    logged_in: TestClient, storage: Storage
) -> None:
    _confirm(logged_in, _Z2M_ON)
    html = logged_in.get(f"/ui/apartments/{APARTMENT}/desired-state/edit").text
    assert 'value="192.168.1.20"' in html
    assert 'value="8883"' in html
    assert 'value="wohnung/zigbee"' in html
    assert "Fühler Wohnzimmer\nVentil Wohnzimmer" in html
    assert "/run/secrets/z2m_mqtt_password" in html


def test_the_confirmation_page_summarises_and_passes_the_section_on(
    logged_in: TestClient,
) -> None:
    response = logged_in.post(
        f"/ui/apartments/{APARTMENT}/desired-state/edit",
        data={**_valid_form(), **_Z2M_ON, "csrf_token": _csrf(logged_in)},
    )
    assert response.status_code == 200
    html = response.text
    assert "192.168.1.20" in html
    assert "wohnung/zigbee" in html
    assert "2 Geräte" in html
    assert _extract_hidden_field(html, "z2m_mode") == "on"
    assert _extract_hidden_field(html, "z2m_host") == "192.168.1.20"
    assert 'type="password"' not in html


def test_an_old_client_without_the_section_keeps_the_current_setting(
    logged_in: TestClient, storage: Storage
) -> None:
    _confirm(logged_in, _Z2M_ON)
    assert _confirm(logged_in, {}, reason="image only") == 303  # no z2m_* fields at all
    record = storage.get_desired_state(APARTMENT)
    assert record is not None and record.revision == 2
    assert _current(storage).z2m_external == _EXPECTED


def test_a_first_revision_without_the_section_leaves_it_unmanaged(
    logged_in: TestClient, storage: Storage
) -> None:
    assert _confirm(logged_in, {}) == 303
    assert _current(storage).z2m_external is None


def test_mode_off_states_an_explicit_off(logged_in: TestClient, storage: Storage) -> None:
    _confirm(logged_in, _Z2M_ON)
    assert _confirm(logged_in, {"z2m_mode": "off"}) == 303
    config = _current(storage).z2m_external
    assert config == Z2mExternalConfig(host="")
    assert config is not None and config.enabled is False


def test_mode_unmanaged_makes_the_fleet_state_nothing_again(
    logged_in: TestClient, storage: Storage
) -> None:
    _confirm(logged_in, _Z2M_ON)
    assert _confirm(logged_in, {"z2m_mode": "unmanaged"}) == 303
    assert _current(storage).z2m_external is None


def test_defaults_fill_blank_optional_fields(logged_in: TestClient, storage: Storage) -> None:
    form = {"z2m_mode": "on", "z2m_host": "mqtt.local"}
    assert _confirm(logged_in, form) == 303
    assert _current(storage).z2m_external == Z2mExternalConfig(host="mqtt.local")


def test_a_posted_password_is_ignored_and_never_stored(
    logged_in: TestClient, storage: Storage
) -> None:
    assert _confirm(logged_in, {**_Z2M_ON, "z2m_password": "hunter2"}) == 303
    record = storage.get_desired_state(APARTMENT)
    assert record is not None
    assert "hunter2" not in record.state_json


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("z2m_host", "http://10.0.0.2"),
        ("z2m_host", ""),
        ("z2m_port", "70000"),
        ("z2m_port", "abc"),
        ("z2m_base_topic", "a/#"),
        ("z2m_devices", "Fühler\nFühler"),
        ("z2m_password_file", "relative/path"),
        ("z2m_ca_cert", "/run/secrets/../etc/passwd"),
        ("z2m_mode", "maybe"),
    ],
)
def test_invalid_values_are_rejected_on_both_steps(
    logged_in: TestClient, storage: Storage, field: str, value: str
) -> None:
    form = {**_Z2M_ON, field: value}
    edit = logged_in.post(
        f"/ui/apartments/{APARTMENT}/desired-state/edit",
        data={**_valid_form(), **form, "csrf_token": _csrf(logged_in)},
    )
    assert edit.status_code == 400
    assert "Ungültige Eingabe" in edit.text or "Externe" in edit.text
    # Re-validated on the write itself, even without visiting step one.
    assert _confirm(logged_in, form) == 400
    assert storage.get_desired_state(APARTMENT) is None
