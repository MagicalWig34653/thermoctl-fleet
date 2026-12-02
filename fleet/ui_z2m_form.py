"""The "external Zigbee2MQTT instance" section of the desired-state form (card
8B15C424): form values <-> `protocol.desired_state.Z2mExternalConfig`.

There is deliberately **no password field**: the form takes the path of a secret
file that already lies on the apartment's base station (`password_file`), and a
`z2m_password` value posted by anything else is simply never read.

`z2m_mode` has three meanings, mirroring the model: `unmanaged` (the fleet states
nothing, `None`), `off` (explicitly off, empty host) and `on`. A client that does
not send the section at all (`z2m_mode` empty -- an older form, a script) keeps
the apartment's *current* setting instead of silently dropping it with the next
image edit.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Form

from protocol.desired_state import DesiredState, Z2mExternalConfig

MODES = ("unmanaged", "off", "on")


@dataclass(frozen=True)
class Z2mFormValues:
    """The raw (string) form values of the section, as posted or prefilled."""

    mode: str = ""
    host: str = ""
    port: str = "1883"
    tls: bool = False
    ca_cert: str = ""
    username: str = ""
    password_file: str = ""
    client_id: str = ""
    base_topic: str = "zigbee2mqtt"
    devices: str = ""
    allow_switching: bool = False


def form_dependency(
    z2m_mode: str = Form(""),
    z2m_host: str = Form(""),
    z2m_port: str = Form("1883"),
    z2m_tls: str = Form(""),
    z2m_ca_cert: str = Form(""),
    z2m_username: str = Form(""),
    z2m_password_file: str = Form(""),
    z2m_client_id: str = Form(""),
    z2m_base_topic: str = Form("zigbee2mqtt"),
    z2m_devices: str = Form(""),
    z2m_allow_switching: str = Form(""),
) -> Z2mFormValues:
    return Z2mFormValues(
        mode=z2m_mode.strip(),
        host=z2m_host,
        port=z2m_port,
        tls=z2m_tls.strip() != "",
        ca_cert=z2m_ca_cert,
        username=z2m_username,
        password_file=z2m_password_file,
        client_id=z2m_client_id,
        base_topic=z2m_base_topic,
        devices=z2m_devices,
        allow_switching=z2m_allow_switching.strip() != "",
    )


def values_from_config(config: Z2mExternalConfig | None) -> Z2mFormValues:
    """Prefill: what the form shows for a stored configuration."""

    if config is None:
        return Z2mFormValues(mode="unmanaged")
    if not config.enabled:
        return Z2mFormValues(mode="off")
    return Z2mFormValues(
        mode="on",
        host=config.host,
        port=str(config.port),
        tls=config.tls,
        ca_cert=config.ca_cert or "",
        username=config.username or "",
        password_file=config.password_file or "",
        client_id=config.client_id or "",
        base_topic=config.base_topic,
        devices="\n".join(config.devices),
        allow_switching=config.allow_switching,
    )


def current_config(current: DesiredState | None) -> Z2mExternalConfig | None:
    return current.z2m_external if current is not None else None


def display_values(values: Z2mFormValues, current: DesiredState | None) -> Z2mFormValues:
    """What to show again: the posted values, or -- for a client that sent no
    section -- the current setting."""

    if values.mode == "":
        return values_from_config(current_config(current))
    return values


def config_from_form(
    values: Z2mFormValues, current: DesiredState | None
) -> Z2mExternalConfig | None:
    """The configuration the form states. Raises `ValueError` (pydantic's
    `ValidationError` is one) with a message fit for the page."""

    if values.mode == "":
        return current_config(current)
    if values.mode not in MODES:
        raise ValueError("Externe Zigbee2MQTT-Instanz: unbekannte Betriebsart.")
    if values.mode == "unmanaged":
        return None
    if values.mode == "off":
        return Z2mExternalConfig(host="")

    host = values.host.strip()
    if not host:
        raise ValueError("Externe Zigbee2MQTT-Instanz: Host fehlt.")
    try:
        port = int(values.port.strip() or "1883")
    except ValueError:
        raise ValueError("Externe Zigbee2MQTT-Instanz: Port muss eine Zahl sein.") from None
    return Z2mExternalConfig(
        host=host,
        port=port,
        tls=values.tls,
        ca_cert=values.ca_cert.strip() or None,
        username=values.username.strip() or None,
        password_file=values.password_file.strip() or None,
        client_id=values.client_id.strip() or None,
        base_topic=values.base_topic.strip() or "zigbee2mqtt",
        devices=[line.strip() for line in values.devices.splitlines() if line.strip()],
        allow_switching=values.allow_switching,
    )


def summary(config: Z2mExternalConfig | None) -> str:
    """One line for the confirmation page."""

    if config is None:
        return "wird von Fleet nicht verwaltet"
    if not config.enabled:
        return "ausdrücklich aus"
    count = len(config.devices)
    noun = "Gerät" if count == 1 else "Geräte"
    mode = "Schalten erlaubt" if config.allow_switching else "nur lesen"
    tls = "TLS" if config.tls else "ohne TLS"
    return (
        f"{config.host}:{config.port} ({tls}), Basis-Topic {config.base_topic}, "
        f"{count} {noun}, {mode}"
    )
