"""Maintenance access per gateway, "thermoctl-fleet-mcp" (specification section 7,
"Maintenance access"; thermoctl `docs/konzept-gateway-updates.md`, "Zwei MCP-Server").

Three things travel between fleet and agent here, and nothing else:

* `SignedGrant` -- a time-limited clearance for **one** gateway, signed by the
  maintenance signer (`fleet.maintenance_signer`), a separate process with its own
  key. The fleet web service never holds that private key; the agent holds only the
  public half, provisioned locally (never sent by the cloud).
* `MaintenanceRequest` -- one tool call (or one revocation) for the agent. It is an
  `event: maintenance` on the existing command stream, **not** a `CommandType`: the
  stage-1 command list stays exactly as it is.
* `MaintenanceResult` -- the agent's answer, structured and bounded. Every output
  model below forbids extra fields and carries only technical state: no room or
  device names, no temperatures, setpoints, schedules, absence periods, accounts or
  secrets (section 6). There is no free-text field except the already allowlist-
  filtered log lines (`agent.log_filter`).

`MaintenanceTool` is the closed tool list: stage "see" and "check", plus the
restricted shell (owner decision 2026-12-03, question 9; card 068303EB). The shell
has a grant of its own -- class `shell` alone, at most one hour -- runs one command
line at a time as an account without root (`image/common/shell/`), and its output
is never stored in fleet, only command and exit code. The "fix" tools (question 11)
and the control probe (question 10) are not here yet.
"""

from __future__ import annotations

import base64
import binascii
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

# Domain separation for the signature: a signature made for a grant can never be
# replayed as a signature over anything else this repository signs.
GRANT_SIGNATURE_CONTEXT = b"thermoctl-fleet-maintenance-grant-v1\n"

DEFAULT_GRANT_DURATION = timedelta(hours=8)
MAX_GRANT_DURATION = timedelta(hours=24)
# The restricted shell: a grant of its own, at most one hour (question 9).
MAX_SHELL_GRANT_DURATION = timedelta(hours=1)
# One command runs at most this long -- below the MCP call's wait in fleet.
SHELL_COMMAND_TIMEOUT_S = 15
MAX_SHELL_COMMAND_LENGTH = 2000
MAX_SHELL_OUTPUT_BYTES = 32 * 1024
# Clock skew the agent tolerates before `not_before`.
GRANT_CLOCK_SKEW = timedelta(minutes=5)
# One tool call is short-lived on the wire; an old call is never executed late.
MAINTENANCE_REQUEST_EXPIRY = timedelta(minutes=2)
MAX_LOG_LINES = 200
MAX_LOG_LINE_LENGTH = 500

MCP_SERVER_NAME = "thermoctl-fleet-mcp"
# Prefix of a personal maintenance MCP token. A thermoctl-mcp token, a device
# token or a UI session never carries it, and the lookup is by hash anyway.
MCP_TOKEN_PREFIX = "fmcp_"  # noqa: S105 -- a prefix, not a secret

_Hex32 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_ApartmentId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
# One line of printable text (tab allowed): no newline that could smuggle a second
# line past the runner's protocol, no NUL, no terminal control sequences (C0, DEL,
# C1 incl. CSI), no bidi controls that would make the audit read differently.
ShellCommand = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=MAX_SHELL_COMMAND_LENGTH,
        pattern=r"^[^\x00-\x08\x0a-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]+$",
    ),
]


class ToolClass(StrEnum):
    SEE = "see"
    CHECK = "check"
    SHELL = "shell"


class MaintenanceTool(StrEnum):
    """The closed tool list. A value that is not here cannot be constructed."""

    SYSTEM_STATUS = "system_status"
    SERVICES = "services"
    NETWORK = "network"
    ZIGBEE = "zigbee"
    LOGS = "logs"
    CONNECTIVITY_CHECK = "connectivity_check"
    SELF_TEST = "self_test"
    SHELL = "shell"


TOOL_CLASSES: dict[MaintenanceTool, ToolClass] = {
    MaintenanceTool.SYSTEM_STATUS: ToolClass.SEE,
    MaintenanceTool.SERVICES: ToolClass.SEE,
    MaintenanceTool.NETWORK: ToolClass.SEE,
    MaintenanceTool.ZIGBEE: ToolClass.SEE,
    MaintenanceTool.LOGS: ToolClass.SEE,
    MaintenanceTool.CONNECTIVITY_CHECK: ToolClass.CHECK,
    MaintenanceTool.SELF_TEST: ToolClass.CHECK,
    MaintenanceTool.SHELL: ToolClass.SHELL,
}


class MaintenanceGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant_id: _Hex32
    apartment_id: _ApartmentId
    classes: list[ToolClass] = Field(min_length=1, max_length=len(ToolClass))
    person: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=500)
    not_before: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _check(self) -> MaintenanceGrant:
        if len(set(self.classes)) != len(self.classes):
            raise ValueError("classes must not repeat")
        if self.expires_at <= self.not_before:
            raise ValueError("expires_at must be after not_before")
        if self.expires_at - self.not_before > MAX_GRANT_DURATION:
            raise ValueError("a grant lasts at most 24 hours")
        if ToolClass.SHELL in self.classes:
            if self.classes != [ToolClass.SHELL]:
                raise ValueError("the shell is granted alone, never with other classes")
            if self.expires_at - self.not_before > MAX_SHELL_GRANT_DURATION:
                raise ValueError("a shell grant lasts at most one hour")
        return self


def encode_signature(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_signature(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError("signature is not base64url") from error


def grant_signing_message(payload: str) -> bytes:
    return GRANT_SIGNATURE_CONTEXT + payload.encode("utf-8")


class SignedGrant(BaseModel):
    """`payload` is the exact JSON text that was signed -- verified byte for byte,
    never re-serialized before the check."""

    model_config = ConfigDict(extra="forbid")

    payload: str = Field(min_length=2, max_length=4096)
    signature: str = Field(min_length=80, max_length=96)

    def grant(self) -> MaintenanceGrant:
        return MaintenanceGrant.model_validate_json(self.payload)


class MaintenanceRequest(BaseModel):
    """Either one tool call (`tool` with `grant`) or one revocation
    (`revoke_grant_id`). A revocation needs no signature: it can only take a
    right away, never give one. `command` belongs to the shell and only to it."""

    model_config = ConfigDict(extra="forbid")

    request_id: _Hex32
    expires_at: AwareDatetime
    tool: MaintenanceTool | None = None
    grant: SignedGrant | None = None
    lines: int | None = Field(default=None, ge=1, le=MAX_LOG_LINES)
    revoke_grant_id: _Hex32 | None = None
    command: ShellCommand | None = None

    @model_validator(mode="after")
    def _check(self) -> MaintenanceRequest:
        is_call = self.tool is not None and self.grant is not None
        is_revoke = self.revoke_grant_id is not None
        if is_call == is_revoke or (is_revoke and (self.tool or self.grant)):
            raise ValueError("either a tool call with a grant or a revocation")
        if self.lines is not None and self.tool != MaintenanceTool.LOGS:
            raise ValueError("lines only for the logs tool")
        if (self.command is not None) != (self.tool == MaintenanceTool.SHELL):
            raise ValueError("a command for the shell, and the shell only with a command")
        return self


# -- outputs -------------------------------------------------------------------

ServiceName = Literal["thermoctl", "zigbee2mqtt", "mosquitto", "matter-bridge", "agent"]
SERVICE_NAMES: tuple[ServiceName, ...] = (
    "thermoctl",
    "zigbee2mqtt",
    "mosquitto",
    "matter-bridge",
    "agent",
)
_Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
_Version = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,39}$")]


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServiceState(_Output):
    name: ServiceName
    present: bool
    status: (
        Literal["created", "running", "paused", "restarting", "removing", "exited", "dead"] | None
    ) = None
    health: Literal["starting", "healthy", "unhealthy", "none"] | None = None
    restart_count: int | None = Field(default=None, ge=0)
    image_digest: _Digest | None = None


class ServicesOutput(_Output):
    kind: Literal["services"] = "services"
    services: list[ServiceState] = Field(max_length=len(SERVICE_NAMES))


class SystemStatusOutput(_Output):
    kind: Literal["system_status"] = "system_status"
    agent_version: _Version | None
    clock_utc: AwareDatetime
    clock_plausible: bool
    rtc_present: bool
    uptime_s: int | None = Field(default=None, ge=0)
    load_1m: float | None = Field(default=None, ge=0)
    memory_total_bytes: int | None = Field(default=None, ge=0)
    memory_available_bytes: int | None = Field(default=None, ge=0)
    disk_total_bytes: int | None = Field(default=None, ge=0)
    disk_free_bytes: int | None = Field(default=None, ge=0)
    soc_temperature_c: float | None = Field(default=None, ge=-40, le=150)
    throttled_flags: int | None = Field(default=None, ge=0)


class NetworkInterface(_Output):
    kind: Literal["ethernet", "wifi", "wireguard", "mobile", "other"]
    up: bool


class NetworkOutput(_Output):
    kind: Literal["network"] = "network"
    interfaces: list[NetworkInterface] = Field(max_length=16)
    default_route: bool | None
    dns_servers: int | None = Field(ge=0, le=16)


class ZigbeeNode(_Output):
    number: int = Field(ge=0)
    role: Literal["coordinator", "router", "end_device"]
    depth: int | None = Field(default=None, ge=0)
    lqi: int | None = Field(default=None, ge=0, le=255)


class ZigbeeOutput(_Output):
    kind: Literal["zigbee"] = "zigbee"
    snapshot_taken_at: AwareDatetime | None
    coordinator_present: bool
    routers: int = Field(ge=0)
    end_devices: int = Field(ge=0)
    weak_links: int = Field(ge=0)
    nodes: list[ZigbeeNode] = Field(max_length=512)


_LogLine = Annotated[str, StringConstraints(max_length=MAX_LOG_LINE_LENGTH)]


class LogsOutput(_Output):
    kind: Literal["logs"] = "logs"
    source: Literal["thermoctl"]
    lines: list[_LogLine] = Field(max_length=MAX_LOG_LINES)
    dropped_lines: int = Field(ge=0)


class CheckItem(_Output):
    name: Literal[
        "fleet_dns",
        "fleet_tcp",
        "fleet_tls",
        "state_dir_writable",
        "local_log_writable",
        "clock_plausible",
        "docker_socket",
        "maintenance_key_present",
    ]
    ok: bool
    duration_ms: int | None = Field(default=None, ge=0)
    error: Literal["timeout", "refused", "dns", "tls", "unreachable", "failed"] | None = None


class CheckOutput(_Output):
    kind: Literal["connectivity_check", "self_test"]
    checks: list[CheckItem] = Field(max_length=16)


class ShellOutput(_Output):
    """One command of the restricted shell. `output` goes to the caller only:
    fleet keeps command and exit code, never this text."""

    kind: Literal["shell"] = "shell"
    exit_code: int | None = Field(ge=0, le=255)
    timed_out: bool
    truncated: bool
    duration_ms: int = Field(ge=0)
    output: str = Field(max_length=MAX_SHELL_OUTPUT_BYTES)


MaintenanceOutput = Annotated[
    ServicesOutput
    | SystemStatusOutput
    | NetworkOutput
    | ZigbeeOutput
    | LogsOutput
    | CheckOutput
    | ShellOutput,
    Field(discriminator="kind"),
]


class RejectionReason(StrEnum):
    """Fixed reasons -- the agent never echoes raw exception text to the cloud."""

    NOT_CONFIGURED = "not_configured"
    BAD_SIGNATURE = "bad_signature"
    WRONG_GATEWAY = "wrong_gateway"
    CLOCK_IMPLAUSIBLE = "clock_implausible"
    NOT_YET_VALID = "not_yet_valid"
    EXPIRED = "expired"
    REVOKED = "revoked"
    CLASS_NOT_GRANTED = "class_not_granted"
    REQUEST_EXPIRED = "request_expired"
    DUPLICATE = "duplicate"
    NO_LOCAL_LOG = "no_local_log"
    TOOL_FAILED = "tool_failed"


class MaintenanceResult(_Output):
    request_id: _Hex32
    ok: bool
    tool: MaintenanceTool | None = None
    rejection: RejectionReason | None = None
    output: MaintenanceOutput | None = None

    @model_validator(mode="after")
    def _check(self) -> MaintenanceResult:
        if self.ok and self.rejection is not None:
            raise ValueError("a successful result carries no rejection")
        if not self.ok and self.rejection is None:
            raise ValueError("a failed result names its reason")
        return self


__all__ = [
    "DEFAULT_GRANT_DURATION",
    "GRANT_CLOCK_SKEW",
    "GRANT_SIGNATURE_CONTEXT",
    "MAINTENANCE_REQUEST_EXPIRY",
    "MAX_GRANT_DURATION",
    "MAX_LOG_LINES",
    "MAX_SHELL_COMMAND_LENGTH",
    "MAX_SHELL_GRANT_DURATION",
    "MAX_SHELL_OUTPUT_BYTES",
    "MCP_SERVER_NAME",
    "MCP_TOKEN_PREFIX",
    "SERVICE_NAMES",
    "SHELL_COMMAND_TIMEOUT_S",
    "TOOL_CLASSES",
    "CheckItem",
    "CheckOutput",
    "LogsOutput",
    "MaintenanceGrant",
    "MaintenanceOutput",
    "MaintenanceRequest",
    "MaintenanceResult",
    "MaintenanceTool",
    "NetworkInterface",
    "NetworkOutput",
    "RejectionReason",
    "ServiceState",
    "ServicesOutput",
    "ShellCommand",
    "ShellOutput",
    "SignedGrant",
    "SystemStatusOutput",
    "ToolClass",
    "ZigbeeNode",
    "ZigbeeOutput",
    "decode_signature",
    "encode_signature",
    "grant_signing_message",
]
