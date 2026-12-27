"""Maintenance access on the gateway: the agent half of thermoctl-fleet-mcp
(specification section 7, "Maintenance access").

**This module is the security boundary** (CLAUDE.md principle 5). Whatever the
fleet sends, a tool runs only if, checked here, locally and in this order:

1. a maintenance public key is provisioned on this device (`--maintenance-public-key`,
   from the image or the technician -- never from the cloud), and the local
   bookkeeping file is readable (fail closed);
2. the request itself has not expired and was not seen before;
3. the grant's signature verifies against that key, over the exact payload bytes;
4. the grant names **this** gateway;
5. the local clock is plausible, and now lies inside the grant's window -- so the
   expiry holds even when fleet is unreachable or lying;
6. the grant was not revoked (revocations are remembered across restarts);
7. the tool's class (see/check) is part of the grant, and the tool is in the closed
   list (`protocol.maintenance.MaintenanceTool`, enforced by the model);
8. for "check" tools, the shell and the control probe: the local log can be
   written (no audit, no action);
9. for the shell: at least one second of the grant is left, and the command is
   stopped when the grant ends (`SHELL_COMMAND_TIMEOUT_S` at most).

The restricted shell (owner decision 2026-12-03, question 9; card 068303EB) has
no `pilot_mode` gate -- the owner opened it for every gateway. What protects the
apartment is the grant (its own, at most one hour, signed outside the fleet web
service, checked here) and the account the command runs as: no root, none of the
groups docker/adm/systemd-journal, in a sandbox where tenant data, keys, Wi-Fi
profiles, the journal and the network do not exist (`image/common/shell/`). The
command reaches that account through a local socket, never a port. The local log
keeps command and exit code, never the output.

The control probe (class `fix`, owner decision 10, card E5305D78) has no
`pilot_mode` gate either: the grant is its own kind (see, check and fix, at most
one hour), and every rule of the probe itself -- one output, five minutes, back to
control by itself, refused in the dry run -- is thermoctl's, behind its own
permission `control.probe` (`agent.control_probe`). The agent passes the output
number and, from the signed grant, person and grant id; nothing fleet could word.

The other tools' outputs are built field by field from fixed sources into the closed output
models; nothing is passed through as raw text except log lines that already went
through `agent.log_filter`'s allowlist. No room or device names, no readings,
setpoints, schedules, accounts or secrets -- and no raw exception text either: a
failing reader becomes the fixed `tool_failed` reason.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent.log_filter import filter_log_lines
from agent.safe_io import append_bytes_safe, read_bytes_safe, write_bytes_safe
from agent.zigbee_report import read_snapshot
from protocol.maintenance import (
    GRANT_CLOCK_SKEW,
    MAINTENANCE_REQUEST_EXPIRY,
    MAX_GRANT_DURATION,
    MAX_LOG_LINE_LENGTH,
    MAX_LOG_LINES,
    MAX_SHELL_OUTPUT_BYTES,
    SERVICE_NAMES,
    SHELL_COMMAND_TIMEOUT_S,
    TOOL_CLASSES,
    CheckItem,
    CheckOutput,
    ControlProbeOutput,
    ControlProbeStatusOutput,
    LogsOutput,
    MaintenanceGrant,
    MaintenanceOutput,
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    NetworkInterface,
    NetworkOutput,
    RejectionReason,
    ServicesOutput,
    ServiceState,
    ShellOutput,
    SystemStatusOutput,
    ToolClass,
    ZigbeeNode,
    ZigbeeOutput,
    decode_signature,
    grant_signing_message,
)
from protocol.zigbee_topology import WEAK_BELOW

logger = logging.getLogger(__name__)

# Before this, the device clock is not trusted (no RTC, no time sync yet).
EARLIEST_PLAUSIBLE_TIME = datetime(2026, 1, 1, tzinfo=UTC)

# Written onto the boot partition by the image tool, next to the backup
# recipients (section 15.1) -- never fetched from the fleet.
DEFAULT_MAINTENANCE_PUBLIC_KEY = Path("/boot/firmware/thermoctl/maintenance-public-key.txt")
DEFAULT_MAINTENANCE_STATE_FILE = Path("maintenance_state.json")
# Seen request ids are kept until the request itself expires, revoked grant ids for
# the longest possible grant lifetime -- by time, not by count, so a flood of new
# entries cannot push a real one out. Beyond `_MAX_ENTRIES` live entries the agent
# refuses (fail closed) until entries expire.
_MAX_ENTRIES = 1000
_REVOCATION_KEPT = MAX_GRANT_DURATION + GRANT_CLOCK_SKEW
# Stands for every grant in the revocation list: used when it is full.
_EVERY_GRANT = "*"
_STATE_MAX_BYTES = 256 * 1024
# Answers of the last requests, in memory: a request delivered again because the
# result upload failed gets its answer again instead of `duplicate`.
_RECENT_RESULTS = 50
_FOREVER = datetime(9999, 1, 1, tzinfo=UTC)
DEFAULT_LOG_LINES = 100
_CHECK_TIMEOUT_S = 5.0
_DOCKER_STATUSES = frozenset(
    {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
)
_DOCKER_HEALTH = frozenset({"starting", "healthy", "unhealthy", "none"})


# thermoctl-shell.socket on the host, bind-mounted into the agent container.
DEFAULT_SHELL_SOCKET = Path("/run/thermoctl-shell/shell.sock")
_SHELL_TRAILER = re.compile(rb"\0thermoctl-shell-exit=([0-9]{1,3})\n\Z")
# Grace for connect and for the runner's own `timeout --kill-after`.
_SHELL_GRACE_S = 5.0
# How long after its limit a command may still be dying: the runner's
# `timeout --kill-after=2`, plus one second for the output copier. A command's
# limit is the time left on the grant minus this, so nothing runs past expiry.
SHELL_STOP_MARGIN_S = 3


def run_shell_via_socket(
    command: str, timeout_s: int, socket_path: Path = DEFAULT_SHELL_SOCKET
) -> ShellOutput:
    """Hands one command to `thermoctl-shell-run` on the host (as the account
    thermoctl-wartung) and reads its answer: output, then a NUL and the exit code.
    The trailer counts only as the very last bytes of a stream the runner closed
    before the deadline -- a command printing its own trailer and then keeping
    the stream open (or flooding it) gets `exit_code=None`, `timed_out`."""

    started = time.monotonic()
    deadline = started + timeout_s + _SHELL_GRACE_S
    received = bytearray()
    ended = False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_SHELL_GRACE_S)
        connection.connect(str(socket_path))
        connection.sendall(f"{timeout_s}\n{command}\n".encode())
        connection.shutdown(socket.SHUT_WR)
        # Output cap plus the longest trailer; more means the stream is not the runner's.
        while len(received) <= MAX_SHELL_OUTPUT_BYTES + len(b"\0thermoctl-shell-exit=255\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            connection.settimeout(remaining)
            try:
                chunk = connection.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                ended = True
                break
            received += chunk
    duration_ms = _ms(started)
    body = bytes(received)
    exit_code: int | None = None
    match = _SHELL_TRAILER.search(body) if ended else None
    if match is not None and int(match.group(1)) <= 255:
        exit_code = int(match.group(1))
        body = body[: match.start()]
    body = body[:MAX_SHELL_OUTPUT_BYTES]
    # 124/137: `timeout` stopped the command (TERM, then KILL).
    timed_out = exit_code is None or (exit_code in (124, 137) and duration_ms >= timeout_s * 1000)
    return ShellOutput(
        exit_code=exit_code,
        timed_out=timed_out,
        truncated=len(body) >= MAX_SHELL_OUTPUT_BYTES,
        duration_ms=duration_ms,
        output=body.decode("utf-8", errors="replace").replace("\x00", ""),
    )


def _default_log_reader(container: str, lines: int) -> list[str]:  # pragma: no cover - real Docker
    from agent.loop import read_container_log_lines

    return read_container_log_lines(container, lines)


def _default_container_state(container: str) -> dict[str, object]:  # pragma: no cover - real Docker
    from agent.loop import read_container_state

    return read_container_state(container)


class ProbeClient(Protocol):
    """thermoctl's control probe endpoint (`agent.control_probe.ThermoctlProbeClient`)."""

    def start(self, output: int, person: str, grant_id: str) -> ControlProbeOutput: ...

    def status(self) -> ControlProbeStatusOutput: ...


@dataclass(frozen=True)
class MaintenanceSources:
    """Where the tools read from -- all overridable, real paths by default."""

    state_dir: Path
    agent_version: str | None = None
    zigbee_snapshot_path: Path | None = None
    log_reader: Callable[[str, int], list[str]] = _default_log_reader
    container_state_reader: Callable[[str], dict[str, object]] = _default_container_state
    container_names: dict[str, str] = field(default_factory=dict)
    shell_runner: Callable[[str, int], ShellOutput] = run_shell_via_socket
    sys_class_net: Path = Path("/sys/class/net")
    resolv_conf: Path = Path("/etc/resolv.conf")
    proc_route: Path = Path("/proc/net/route")
    proc_dir: Path = Path("/proc")
    thermal_path: Path = Path("/sys/class/thermal/thermal_zone0/temp")
    throttled_path: Path = Path("/sys/devices/platform/soc/soc:firmware/get_throttled")
    rtc_path: Path = Path("/dev/rtc0")
    docker_socket: Path = Path("/var/run/docker.sock")
    fleet_host: str | None = None
    fleet_port: int = 443
    fleet_ca_file: str | None = None
    # None: no thermoctl configured -- both probe tools answer `tool_failed`.
    thermoctl_probe: ProbeClient | None = None


def load_maintenance_public_key(path: Path) -> Ed25519PublicKey | None:
    """The locally provisioned verification key (base64url of the 32 raw bytes).
    `None` -- maintenance stays off -- for a missing, unreadable or degenerate key."""

    raw_text = read_bytes_safe(path, 256)
    if raw_text is None:
        return None
    try:
        raw = decode_signature(raw_text.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError):
        return None
    # All-zero and the identity point are the obviously degenerate encodings.
    if len(raw) != 32 or raw in (bytes(32), b"\x01" + bytes(31)):
        return None
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:  # pragma: no cover - 32 bytes always load
        return None


def report_maintenance_result(client: httpx.Client, result: MaintenanceResult) -> None:
    """`POST /v1/maintenance/results`. A lost answer is not retried: the MCP call
    behind it has its own timeout, and a late answer helps nobody."""

    try:
        client.post(
            "/v1/maintenance/results",
            content=result.model_dump_json(),
            headers={"Content-Type": "application/json"},
        ).raise_for_status()
    except httpx.HTTPError as error:
        logger.warning("Maintenance result %s not delivered (%s).", result.request_id, error)


@dataclass
class _State:
    seen: dict[str, datetime]  # request id -> request expiry
    revoked: dict[str, datetime]  # grant id -> kept until


def _remember_revocation(revoked: dict[str, datetime], grant_id: str, until: datetime) -> None:
    """Never forgets one: with the list full, every grant counts as revoked for as
    long as this one would have been kept."""

    if grant_id not in revoked and len(revoked) >= _MAX_ENTRIES:
        grant_id = _EVERY_GRANT
    revoked[grant_id] = max(until, revoked.get(grant_id, until))


class MaintenanceExecutor:
    def __init__(
        self,
        *,
        apartment_id: str,
        public_key: Ed25519PublicKey | None,
        state_path: Path,
        local_log_path: Path,
        sources: MaintenanceSources,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._apartment_id = apartment_id
        self._public_key = public_key
        self._state_path = state_path
        self._local_log_path = local_log_path
        self._sources = sources
        self._now = now
        self._recent: dict[str, MaintenanceResult] = {}
        # Revocations that could not be written yet: they count all the same and
        # are written with the next change of the file.
        self._unsaved: dict[str, datetime] = {}

    # -- bookkeeping -------------------------------------------------------------

    def _load_state(self, now: datetime) -> _State | None:
        """`None` -- refuse everything -- for an unreadable, unsafe or corrupt file."""

        try:
            raw = read_bytes_safe(self._state_path, _STATE_MAX_BYTES)
        except OSError:  # includes UnsafeStateFileError
            return None
        if raw is None:
            return _State({}, {})
        if len(raw) > _STATE_MAX_BYTES:
            return None
        try:
            data = json.loads(raw)
            seen = {str(k): datetime.fromisoformat(v) for k, v in data["seen"].items()}
            revoked = {str(k): datetime.fromisoformat(v) for k, v in data["revoked"].items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if any(v.tzinfo is None for v in (*seen.values(), *revoked.values())):
            return None
        # Expired entries are dropped; nothing is ever dropped by count.
        return _State(
            {k: v for k, v in seen.items() if v > now},
            {k: v for k, v in revoked.items() if v > now},
        )

    def _save_state(self, state: _State) -> bool:
        body = json.dumps(
            {
                "seen": {k: v.isoformat() for k, v in state.seen.items()},
                "revoked": {k: v.isoformat() for k, v in state.revoked.items()},
            }
        )
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_safe(self._state_path, body.encode("utf-8"))
        except OSError as error:
            logger.warning("Maintenance state not writable: %r", error)
            return False
        self._unsaved.clear()  # `state` always contains them, see `_handle`
        return True

    def _log(self, message: str) -> bool:
        logger.info("%s", message)
        # One entry stays one line, whatever a name contains.
        message = "".join(c if c.isprintable() else "?" for c in message)
        line = f"{datetime.now(UTC).isoformat()} wartung: {message}\n"
        try:
            self._local_log_path.parent.mkdir(parents=True, exist_ok=True)
            return append_bytes_safe(self._local_log_path, line.encode("utf-8"))
        except OSError:
            return False

    def _reject(
        self, request: MaintenanceRequest, reason: RejectionReason, grant_id: str | None = None
    ) -> MaintenanceResult:
        self._log(
            f"abgelehnt id={request.request_id} werkzeug={request.tool} "
            f"freigabe={grant_id} grund={reason}"
        )
        return MaintenanceResult(
            request_id=request.request_id, ok=False, tool=request.tool, rejection=reason
        )

    # -- the checks ---------------------------------------------------------------

    def handle(self, request: MaintenanceRequest) -> MaintenanceResult:
        result = self._handle(request)
        if request.revoke_grant_id is not None and not result.ok:
            return result  # the fleet sends it again
        self._recent[request.request_id] = result
        while len(self._recent) > _RECENT_RESULTS:
            del self._recent[next(iter(self._recent))]
        return result

    def _handle(self, request: MaintenanceRequest) -> MaintenanceResult:
        now = self._now()
        plausible = now >= EARLIEST_PLAUSIBLE_TIME
        # With an implausible clock the expiry cannot be computed: keep it for good;
        # calls are refused anyway until the clock is fixed.
        kept_until = now + _REVOCATION_KEPT if plausible else _FOREVER
        if request.revoke_grant_id is not None:
            if request.request_id in self._recent:
                return self._recent[request.request_id]
            _remember_revocation(self._unsaved, request.revoke_grant_id, kept_until)
        state = self._load_state(now)
        if self._public_key is None or state is None:
            return self._reject(request, RejectionReason.NOT_CONFIGURED)
        for grant_id, until in self._unsaved.items():
            _remember_revocation(state.revoked, grant_id, until)
        if plausible:
            # Kept for good because of the clock: it can be bounded now.
            state.revoked = {
                k: kept_until if v == _FOREVER else v for k, v in state.revoked.items()
            }

        if request.revoke_grant_id is not None:
            if not self._save_state(state):
                return self._reject(request, RejectionReason.NOT_CONFIGURED)
            self._log(f"widerrufen freigabe={request.revoke_grant_id} id={request.request_id}")
            return MaintenanceResult(request_id=request.request_id, ok=True)

        if request.request_id in state.seen:
            # Delivered again (the upload of the answer failed): the same answer.
            if request.request_id in self._recent:
                return self._recent[request.request_id]
            return self._reject(request, RejectionReason.DUPLICATE)
        # A request lives two minutes; one that claims far more would only fill the list.
        latest = now + MAINTENANCE_REQUEST_EXPIRY + GRANT_CLOCK_SKEW
        if plausible and not now < request.expires_at <= latest:
            return self._reject(request, RejectionReason.REQUEST_EXPIRED)
        if request.expires_at <= now:
            return self._reject(request, RejectionReason.REQUEST_EXPIRED)
        if len(state.seen) >= _MAX_ENTRIES or _EVERY_GRANT in state.revoked:
            return self._reject(request, RejectionReason.NOT_CONFIGURED)
        state.seen[request.request_id] = request.expires_at
        if not self._save_state(state):
            return self._reject(request, RejectionReason.NOT_CONFIGURED)

        signed = request.grant
        assert signed is not None and request.tool is not None  # model invariant
        try:
            self._public_key.verify(
                decode_signature(signed.signature), grant_signing_message(signed.payload)
            )
            grant = signed.grant()
        except (InvalidSignature, ValueError):
            return self._reject(request, RejectionReason.BAD_SIGNATURE)

        reason = self._check_grant(grant, request.tool, now, state.revoked)
        if reason is not None:
            return self._reject(request, reason, grant.grant_id)

        tool_class = TOOL_CLASSES[request.tool]
        shell_seconds = int((grant.expires_at - now).total_seconds()) - SHELL_STOP_MARGIN_S
        if tool_class == ToolClass.SHELL and shell_seconds < 1:
            # Not even one second plus the stop margin left: it would outlive the grant.
            return self._reject(request, RejectionReason.EXPIRED, grant.grant_id)
        command = (
            f" befehl={json.dumps(request.command, ensure_ascii=False)}"
            if request.command is not None
            else ""
        )
        if request.output is not None:
            command = f" ausgang={request.output}"
        logged = self._log(
            f"werkzeug={request.tool} id={request.request_id} freigabe={grant.grant_id} "
            f"person={grant.person}{command}"
        )
        if tool_class != ToolClass.SEE and not logged:
            return self._reject(request, RejectionReason.NO_LOCAL_LOG, grant.grant_id)

        try:
            if request.command is not None:
                output: MaintenanceOutput = self._shell(request, shell_seconds)
            elif request.output is not None:
                output = self._control_probe(request, request.output, grant)
            else:
                output = self._run(request)
        except Exception as error:  # every reader failure, reported by code only
            logger.warning("Maintenance tool %s failed: %r", request.tool, error)
            return self._reject(request, RejectionReason.TOOL_FAILED, grant.grant_id)
        return MaintenanceResult(
            request_id=request.request_id, ok=True, tool=request.tool, output=output
        )

    def _check_grant(
        self,
        grant: MaintenanceGrant,
        tool: MaintenanceTool,
        now: datetime,
        revoked: dict[str, datetime],
    ) -> RejectionReason | None:
        if grant.apartment_id != self._apartment_id:
            return RejectionReason.WRONG_GATEWAY
        if now < EARLIEST_PLAUSIBLE_TIME:
            return RejectionReason.CLOCK_IMPLAUSIBLE
        if now < grant.not_before - GRANT_CLOCK_SKEW:
            return RejectionReason.NOT_YET_VALID
        if now >= grant.expires_at:
            return RejectionReason.EXPIRED
        if grant.grant_id in revoked:
            return RejectionReason.REVOKED
        if TOOL_CLASSES[tool] not in grant.classes:
            return RejectionReason.CLASS_NOT_GRANTED
        return None

    # -- the tools ----------------------------------------------------------------

    def _shell(self, request: MaintenanceRequest, seconds_left: int) -> ShellOutput:
        assert request.command is not None  # model invariant: the shell has a command
        output = self._sources.shell_runner(
            request.command, min(SHELL_COMMAND_TIMEOUT_S, seconds_left)
        )
        code = "zeitueberschreitung" if output.exit_code is None else str(output.exit_code)
        # Command and exit code are the audit; the output is never written down.
        self._log(
            f"shell-ende id={request.request_id} rueckgabe={code} dauer_ms={output.duration_ms}"
        )
        return output

    def _probe_client(self) -> ProbeClient:
        if self._sources.thermoctl_probe is None:
            raise RuntimeError("no thermoctl configured for the control probe")
        return self._sources.thermoctl_probe

    def _control_probe(
        self, request: MaintenanceRequest, output: int, grant: MaintenanceGrant
    ) -> ControlProbeOutput:
        answer = self._probe_client().start(output, grant.person, grant.grant_id)
        self._log(
            f"stellprobe-ende id={request.request_id} ausgang={output} "
            f"angenommen={'ja' if answer.accepted else 'nein'} grund={answer.rejection or '-'}"
        )
        return answer

    def _run(self, request: MaintenanceRequest) -> MaintenanceOutput:
        tool = request.tool
        if tool == MaintenanceTool.SYSTEM_STATUS:
            return self._system_status()
        if tool == MaintenanceTool.SERVICES:
            return self._services()
        if tool == MaintenanceTool.NETWORK:
            return self._network()
        if tool == MaintenanceTool.ZIGBEE:
            return self._zigbee()
        if tool == MaintenanceTool.LOGS:
            return self._logs(request.lines or DEFAULT_LOG_LINES)
        if tool == MaintenanceTool.CONNECTIVITY_CHECK:
            return self._connectivity_check()
        if tool == MaintenanceTool.CONTROL_PROBE_STATUS:
            return self._probe_client().status()
        return self._self_test()

    def _read_text(self, path: Path) -> str | None:
        raw = read_bytes_safe(path, 64 * 1024)
        return raw.decode("utf-8", errors="replace") if raw is not None else None

    def _system_status(self) -> SystemStatusOutput:
        s = self._sources
        now = self._now()
        uptime = self._read_text(s.proc_dir / "uptime")
        load = self._read_text(s.proc_dir / "loadavg")
        meminfo = self._read_text(s.proc_dir / "meminfo") or ""
        memory: dict[str, int] = {}
        for line in meminfo.splitlines():
            key, _, rest = line.partition(":")
            parts = rest.split()
            if key in ("MemTotal", "MemAvailable") and parts and parts[0].isdigit():
                memory[key] = int(parts[0]) * 1024
        try:
            disk = os.statvfs(s.state_dir)
            disk_total: int | None = disk.f_blocks * disk.f_frsize
            disk_free: int | None = disk.f_bavail * disk.f_frsize
        except OSError:  # pragma: no cover - state_dir exists by construction
            disk_total = disk_free = None
        thermal = self._read_text(s.thermal_path)
        throttled = self._read_text(s.throttled_path)
        return SystemStatusOutput(
            agent_version=s.agent_version,
            clock_utc=now,
            clock_plausible=now >= EARLIEST_PLAUSIBLE_TIME,
            rtc_present=s.rtc_path.exists(),
            uptime_s=int(float(uptime.split()[0])) if uptime else None,
            load_1m=float(load.split()[0]) if load else None,
            memory_total_bytes=memory.get("MemTotal"),
            memory_available_bytes=memory.get("MemAvailable"),
            disk_total_bytes=disk_total,
            disk_free_bytes=disk_free,
            soc_temperature_c=int(thermal.strip()) / 1000 if thermal else None,
            throttled_flags=int(throttled.strip().partition("=")[2], 16) if throttled else None,
        )

    def _services(self) -> ServicesOutput:
        services: list[ServiceState] = []
        for name in SERVICE_NAMES:
            container = self._sources.container_names.get(name, name)
            try:
                raw = self._sources.container_state_reader(container)
            except Exception:
                services.append(ServiceState(name=name, present=False))
                continue
            status = raw.get("status")
            health = raw.get("health") or "none"
            image = raw.get("image")
            restarts = raw.get("restart_count")
            services.append(
                ServiceState(
                    name=name,
                    present=True,
                    status=cast(Any, status) if status in _DOCKER_STATUSES else None,
                    health=cast(Any, health) if health in _DOCKER_HEALTH else None,
                    restart_count=restarts if isinstance(restarts, int) and restarts >= 0 else None,
                    image_digest=image
                    if isinstance(image, str) and image.startswith("sha256:") and len(image) == 71
                    else None,
                )
            )
        return ServicesOutput(services=services)

    def _network(self) -> NetworkOutput:
        s = self._sources
        interfaces: list[NetworkInterface] = []
        try:
            names = sorted(p.name for p in s.sys_class_net.iterdir())
        except OSError:
            names = []
        for name in names:
            if name == "lo" or len(interfaces) >= 16:
                continue
            kind: Literal["ethernet", "wifi", "wireguard", "mobile", "other"]
            if name.startswith(("eth", "en")):
                kind = "ethernet"
            elif name.startswith(("wlan", "wl")):
                kind = "wifi"
            elif name.startswith("wg"):
                kind = "wireguard"
            elif name.startswith(("wwan", "ppp", "usb", "rmnet")):
                kind = "mobile"
            else:
                kind = "other"
            operstate = (self._read_text(s.sys_class_net / name / "operstate") or "").strip()
            # WireGuard reports "unknown" while it is up (no carrier concept).
            up = operstate == "up" or (kind == "wireguard" and operstate == "unknown")
            interfaces.append(NetworkInterface(kind=kind, up=up))
        route = self._read_text(s.proc_route)
        default_route = (
            any(line.split()[1:2] == ["00000000"] for line in route.splitlines()[1:])
            if route is not None
            else None
        )
        # Often a link (systemd-resolved): read the file it points to.
        resolv = self._read_text(s.resolv_conf.resolve())
        dns = (
            min(sum(1 for line in resolv.splitlines() if line.startswith("nameserver")), 16)
            if resolv is not None
            else None
        )
        return NetworkOutput(interfaces=interfaces, default_route=default_route, dns_servers=dns)

    def _zigbee(self) -> ZigbeeOutput:
        path = self._sources.zigbee_snapshot_path
        snapshot = read_snapshot(path) if path is not None else None
        if snapshot is None:
            return ZigbeeOutput(
                snapshot_taken_at=None,
                coordinator_present=False,
                routers=0,
                end_devices=0,
                weak_links=0,
                nodes=[],
            )
        roles = [node.role for node in snapshot.nodes]
        return ZigbeeOutput(
            snapshot_taken_at=snapshot.taken_at,
            coordinator_present="coordinator" in roles,
            routers=roles.count("router"),
            end_devices=roles.count("end_device"),
            weak_links=sum(1 for link in snapshot.links if link.lqi < WEAK_BELOW),
            nodes=[
                ZigbeeNode(number=i, role=node.role, depth=node.depth, lqi=node.lqi)
                for i, node in enumerate(snapshot.nodes)
            ],
        )

    def _logs(self, lines: int) -> LogsOutput:
        container = self._sources.container_names.get("thermoctl", "thermoctl")
        raw = self._sources.log_reader(container, min(lines, MAX_LOG_LINES))
        filtered = filter_log_lines(raw)
        kept = [line[:MAX_LOG_LINE_LENGTH] for line in filtered.lines[-MAX_LOG_LINES:]]
        return LogsOutput(source="thermoctl", lines=kept, dropped_lines=filtered.dropped)

    def _connectivity_check(self) -> CheckOutput:
        s = self._sources
        checks: list[CheckItem] = []
        if s.fleet_host is None:
            return CheckOutput(
                kind="connectivity_check",
                checks=[CheckItem(name="fleet_dns", ok=False, error="failed")],
            )
        start = time.monotonic()
        # getaddrinfo has no timeout of its own: a hanging resolver must not hold up
        # the command loop, so it runs in a helper thread that is abandoned on timeout.
        resolver = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            infos = resolver.submit(
                socket.getaddrinfo, s.fleet_host, s.fleet_port, type=socket.SOCK_STREAM
            ).result(timeout=_CHECK_TIMEOUT_S)
        except (OSError, concurrent.futures.TimeoutError):
            checks.append(CheckItem(name="fleet_dns", ok=False, error="dns"))
            return CheckOutput(kind="connectivity_check", checks=checks)
        finally:
            resolver.shutdown(wait=False)
        checks.append(CheckItem(name="fleet_dns", ok=True, duration_ms=_ms(start)))
        start = time.monotonic()
        try:
            address = (str(infos[0][4][0]), int(infos[0][4][1]))
            sock = socket.create_connection(address, timeout=_CHECK_TIMEOUT_S)
        except TimeoutError:
            checks.append(CheckItem(name="fleet_tcp", ok=False, error="timeout"))
            return CheckOutput(kind="connectivity_check", checks=checks)
        except ConnectionRefusedError:
            checks.append(CheckItem(name="fleet_tcp", ok=False, error="refused"))
            return CheckOutput(kind="connectivity_check", checks=checks)
        except OSError:
            checks.append(CheckItem(name="fleet_tcp", ok=False, error="unreachable"))
            return CheckOutput(kind="connectivity_check", checks=checks)
        checks.append(CheckItem(name="fleet_tcp", ok=True, duration_ms=_ms(start)))
        start = time.monotonic()
        context = ssl.create_default_context(cafile=s.fleet_ca_file)
        try:
            with context.wrap_socket(sock, server_hostname=s.fleet_host):
                pass
            checks.append(CheckItem(name="fleet_tls", ok=True, duration_ms=_ms(start)))
        except (ssl.SSLError, OSError):
            checks.append(CheckItem(name="fleet_tls", ok=False, error="tls"))
        finally:
            sock.close()
        return CheckOutput(kind="connectivity_check", checks=checks)

    def _self_test(self) -> CheckOutput:
        s = self._sources
        probe = s.state_dir / ".maintenance-self-test"
        try:
            write_bytes_safe(probe, b"ok")
            probe.unlink()
            writable = True
        except OSError:
            writable = False
        docker = False
        try:
            import stat

            docker = stat.S_ISSOCK(s.docker_socket.stat().st_mode)
        except OSError:
            docker = False
        return CheckOutput(
            kind="self_test",
            checks=[
                CheckItem(name="state_dir_writable", ok=writable),
                CheckItem(name="local_log_writable", ok=self._log("selbsttest")),
                CheckItem(name="clock_plausible", ok=self._now() >= EARLIEST_PLAUSIBLE_TIME),
                CheckItem(name="docker_socket", ok=docker),
                CheckItem(name="maintenance_key_present", ok=self._public_key is not None),
            ],
        )


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


__all__ = [
    "EARLIEST_PLAUSIBLE_TIME",
    "MaintenanceExecutor",
    "MaintenanceSources",
    "load_maintenance_public_key",
    "report_maintenance_result",
]
