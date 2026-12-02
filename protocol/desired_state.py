"""Desired state for the four containers of an apartment (section 13).

The cloud **states** which revision is desired -- applying it is done exclusively
by the agent, with local pre-checks and a backup (procedure in section 13). The
four service names are fixed: "The agent knows exactly these four names; anything
else is rejected and reported." Hence named fields here instead of an open
`dict[str, ServiceState]` -- a fifth service name simply cannot be transported with
this model.
"""

from __future__ import annotations

import ipaddress
import re
from datetime import time

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ServiceState(BaseModel):
    """Image, version, and digest of a single service.

    Per section 13 the agent starts **only** images whose digest matches the
    desired state -- "latest" or a tag without a digest is rejected. `digest` is
    therefore not a "should have" here, but a required field.
    """

    image: str = Field(min_length=1)
    version: str = Field(min_length=1)
    digest: str = Field(min_length=1, pattern=r"^sha256:[0-9a-f]{64}$")


class Services(BaseModel):
    """The four known services of a base station, taken literally from section 13."""

    thermoctl: ServiceState
    zigbee2mqtt: ServiceState
    mosquitto: ServiceState
    agent: ServiceState


class UpdateWindow(BaseModel):
    """Time window and weather condition for updates (section 13)."""

    from_: time
    until: time
    not_below_outdoor_temp_c: float


_DNS_LABEL = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _has_control_character(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _checked_absolute_path(value: str | None) -> str | None:
    if value is None:
        return None
    if (
        not value.startswith("/")
        or len(value) > 255
        or _has_control_character(value)
        or ".." in value.split("/")
    ):
        raise ValueError("must be a clean absolute path without '..'.")
    return value


class Z2mExternalConfig(BaseModel):
    """Gateway configuration for an **external** Zigbee2MQTT instance (card
    8B15C424): the start parameters of the thermoctl container
    (`THERMOCTL_Z2M_EXTERNAL_*`, contract from thermoctl card 24C621AA),
    transported as data -- the agent maps them to container environment
    variables after its own checks (`agent.gateway_config`).

    **No password, by construction.** `password_file` is only the path of a
    secret that already lies on the apartment's base station and is mounted
    into the thermoctl container; the cloud never holds or sends the secret
    itself (CLAUDE.md security principle 3/4 in spirit: no credentials in the
    cloud). `extra="forbid"` makes a `password` field in a payload a
    validation error instead of something silently dropped.

    **`host=""` means explicitly off** (thermoctl's own default: an empty host
    leaves the existing MQTT configuration untouched) -- the agent then
    removes the managed variables. In that case every other field must stay at
    its default so there is exactly one way to say "off". A `DesiredState`
    whose `z2m_external` is `None` says nothing at all: the agent leaves
    whatever is configured locally.

    These are syntax checks both sides share. *Allowed* values (host
    released on the apartment, secret directory, mounted file) are the
    agent's job (security principle 5), not this model's.
    """

    model_config = ConfigDict(extra="forbid")

    host: str = Field(max_length=253)
    port: int = Field(default=1883, ge=1, le=65535)
    tls: bool = False
    ca_cert: str | None = None
    username: str | None = Field(default=None, min_length=1, max_length=128)
    password_file: str | None = None
    client_id: str | None = Field(default=None, min_length=1, max_length=128)
    base_topic: str = Field(default="zigbee2mqtt", min_length=1, max_length=128)
    devices: list[str] = Field(default_factory=list, max_length=64)
    allow_switching: bool = False

    @property
    def enabled(self) -> bool:
        return self.host != ""

    @field_validator("host")
    @classmethod
    def _host_is_a_bare_name_or_ip(cls, value: str) -> str:
        if value == "":
            return value
        try:
            ipaddress.ip_address(value)
        except ValueError:
            labels = value.split(".")
            if not all(_DNS_LABEL.fullmatch(label) for label in labels):
                raise ValueError("must be a bare DNS name or IP address.") from None
        return value

    @field_validator("ca_cert", "password_file")
    @classmethod
    def _file_reference(cls, value: str | None) -> str | None:
        return _checked_absolute_path(value)

    @field_validator("username", "client_id")
    @classmethod
    def _plain_text(cls, value: str | None) -> str | None:
        if value is not None and _has_control_character(value):
            raise ValueError("must not contain control characters.")
        return value

    @field_validator("base_topic")
    @classmethod
    def _topic_without_wildcards(cls, value: str) -> str:
        if _has_control_character(value) or "#" in value or "+" in value or " " in value:
            raise ValueError("must not contain wildcards, spaces or control characters.")
        if any(level == "" for level in value.split("/")):
            raise ValueError("must not start/end with '/' or contain empty levels.")
        return value

    @field_validator("devices")
    @classmethod
    def _device_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not 1 <= len(name) <= 128 or _has_control_character(name):
                raise ValueError("device names are 1-128 characters without control characters.")
        if len(set(value)) != len(value):
            raise ValueError("device names must be unique.")
        return value

    @model_validator(mode="after")
    def _off_is_only_the_empty_host(self) -> Z2mExternalConfig:
        if self.host == "":
            defaults = {
                name: field.get_default(call_default_factory=True)
                for name, field in type(self).model_fields.items()
                if name != "host"
            }
            if self.model_dump(exclude={"host"}) != defaults:
                raise ValueError("an empty host (off) must leave every other field at its default.")
        return self


class DesiredState(BaseModel):
    """The complete desired state of an apartment, as the cloud holds it."""

    revision: int = Field(ge=0)
    services: Services
    window: UpdateWindow
    # Card 8B15C424. `None` = fleet states nothing (older revisions, older
    # fleets); the agent then leaves its local gateway settings alone.
    z2m_external: Z2mExternalConfig | None = None


class DesiredStateEvent(BaseModel):
    """The payload of the SSE `desired_state` event (P5.4b, section 13).

    **Deliberately not a `Command` and not a `CommandType` value** (P5.4b's
    own work order, CLAUDE.md security principle 1: the closed command list
    stays closed) -- this travels over the same `GET /v1/commands` stream as
    an SSE event of its own name (`event: desired_state`, `fleet.app
    ._stream_command_events`), carrying a *state* the agent reconciles
    toward, not an instruction it executes once.

    `pilot_mode` rides along with every delivery, not as a separate lookup
    the agent would have to make -- `agent.loop.reconcile_desired_state`
    already takes it as an explicit parameter (P5.4) and stays fail-closed
    on it; this is exactly, and only, the wire shape that lets P5.4b hand it
    that value from the fleet. As the owner decision recorded in section 13
    ("Decided afterward", 2026-09-28) already states: the agent learning
    `pilot_mode` from the cloud protects against *accidental* arming, not
    against a compromised cloud -- that protection stays with the hard-coded
    sources, the digest check, and the local pre-check (principles 2 and 5).
    """

    desired_state: DesiredState
    pilot_mode: bool


class DesiredStateOutcomeReport(BaseModel):
    """Body of `POST /v1/desired-state/result` (P5.4b) -- the agent's own
    report of what `reconcile_desired_state` did with a delivered revision.

    Mirrors `protocol.commands.CommandResult`'s shape (`successful`,
    `reason` standing in for `error_text`) but is deliberately its own,
    separate model, not a reuse of `CommandResult` -- a desired-state
    reconciliation pass is not a `Command` (see `DesiredStateEvent`'s own
    docstring) and carries no command `id` to key a result against; it is
    keyed by `revision` instead, since revisions are the currency
    `DesiredState` itself already uses to mean "which state was this an
    attempt at".

    `service` is `None` exactly when `agent.loop.ReconcileOutcome.service`
    is (nothing needed reconciling, or the pre-check rejected before a
    service was ever selected) -- carried through unchanged, not
    re-derived. No tenant data, no room temperature, no setpoint -- only
    the revision number and the outcome of applying it.
    """

    revision: int = Field(ge=0)
    successful: bool
    reason: str
    service: str | None = None
