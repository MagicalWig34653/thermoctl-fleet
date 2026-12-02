"""Two independent fleet addresses: main path and fallback path (card B307C101).

The agent knows two ways to reach the fleet service -- a **primary** and an
optional **fallback** address on a different host (other domain, DNS provider,
hoster, IP network), both read from `agent-registration.json` on the device
(`protocol.registration.AgentRegistrationFile`). Nothing here ever takes an
address from the cloud or from a command (CLAUDE.md security principle 5: the
agent is the security boundary).

**Equally strict on both paths.** Every connection -- primary, fallback and the
health probes alike -- goes through the very same pinned transport as before
(`agent.transport`): ordinary certificate verification, always on, plus the
path's *own* SHA-256 pin, checked before a single request byte is written. A
fallback presenting any other certificate is never used and never sees a
token; there is no weaker "emergency" mode.

**Switching rules (fixed, not configurable at runtime -- `FailoverPolicy`):**

* A *path failure* is a connection, timeout or pin error, or a 502/503/504
  answer. 401/403 and every other status are not path failures: a bad token is
  not a bad path.
* `failure_threshold` (3) failures in a row on the active path -> switch to
  the other path, **but only after an immediate probe of it succeeds**
  (`GET /healthz`, its own pin). Two dead paths never flap: the active one is
  kept and tried again. After a failed switch probe the next one happens only
  after another full threshold of failures, not on every request.
* The way back to the primary has a **hysteresis**: while on the fallback the
  primary is probed every `return_probe_interval_s` (60 s); the agent returns
  after `return_successes` (3) good probes in a row *and* at least
  `min_fallback_dwell_s` (300 s) on the fallback; one failed probe restarts the
  count. A fallback that itself fails (threshold) is left at once if the
  primary proves healthy -- the dwell time only protects against flapping
  between two *working* paths.
* The standby path is probed every `standby_probe_interval_s` (15 min) even
  when nothing is wrong, so the fallback cannot rot unnoticed. The result is
  reported to the fleet (`report()` -> `protocol.heartbeat.FleetPathReport`).

A request already in flight (an open SSE stream) stays on the path it started
on; every *new* request follows the active path. All clients built from one
`FleetConnection` (the agent builds one per background thread) share the one
switching state.

**Not here:** the WireGuard hub (section 14) is not built yet; its second
endpoint with its own identity is a requirement for that feature (see
`docs/BETRIEB.md`), not code in this module.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agent.transport import (
    InvalidFleetAddress,
    _build_ssl_context,
    _PinnedTransport,
    build_client,
    parse_certificate_fingerprint,
)
from protocol.heartbeat import FleetPath, FleetPathReport, PathState
from protocol.registration import AgentRegistrationFile

logger = logging.getLogger(__name__)

# 502/503/504: the answer of a proxy or load balancer in front of a dead
# service. Anything else (401, 403, 404, 500, ...) came from the service
# itself, so the path works.
_PATH_FAILURE_STATUS = frozenset({502, 503, 504})
_HEALTH_PATH = "/healthz"


class PathRole(StrEnum):
    PRIMARY = "primary"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class PathConfig:
    """One fleet address and the pin of the certificate it must present.
    `ca_file` is for tests only (a throwaway CA), exactly as in
    `agent.transport.build_client`."""

    address: str
    certificate_fingerprint: str
    ca_file: Path | str | None = None


@dataclass(frozen=True)
class FailoverPolicy:
    failure_threshold: int = 3
    probe_timeout_s: float = 5.0
    return_probe_interval_s: float = 60.0
    return_successes: int = 3
    min_fallback_dwell_s: float = 300.0
    standby_probe_interval_s: float = 900.0


Probe = Callable[[PathConfig], bool]


def _http_probe(path: PathConfig, timeout: float) -> bool:
    """`GET /healthz` over the path's own pinned client -- the same
    verification as any other request, never relaxed for a probe."""

    try:
        with build_client(
            path.address,
            path.certificate_fingerprint,
            ca_file=path.ca_file,
            timeout=timeout,
        ) as client:
            return client.get(_HEALTH_PATH).status_code == 200
    except httpx.TransportError:
        return False


def _validate(path: PathConfig) -> tuple[str, str]:
    """Same strictness as `build_client`, checked once at construction so a
    bad configuration fails at start, not at the first outage. Returns
    `(lowercase host, path prefix)`."""

    parts = urlsplit(path.address)
    if parts.scheme != "https" or not parts.hostname:
        raise InvalidFleetAddress(
            f"fleet address must be an https:// URL, got {path.address!r} -- see "
            "docs/specification.md sections 3 and 4."
        )
    parse_certificate_fingerprint(path.certificate_fingerprint)
    return parts.hostname.lower(), parts.path.rstrip("/")


class FleetConnection:
    """The switching state of one agent process and the factory for the
    clients that follow it. See the module docstring for the rules."""

    def __init__(
        self,
        primary: PathConfig,
        fallback: PathConfig | None = None,
        *,
        policy: FailoverPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
        probe: Probe | None = None,
    ) -> None:
        primary_host, primary_prefix = _validate(primary)
        if fallback is not None:
            fallback_host, fallback_prefix = _validate(fallback)
            if fallback_host == primary_host:
                raise InvalidFleetAddress(
                    "the fallback address must be on a different host than the primary "
                    "-- the same host is not an independent path."
                )
            if fallback_prefix != primary_prefix:
                raise InvalidFleetAddress(
                    "the fallback address must have the same path prefix as the primary."
                )
        self._paths: dict[PathRole, PathConfig | None] = {
            PathRole.PRIMARY: primary,
            PathRole.FALLBACK: fallback,
        }
        self._policy = policy or FailoverPolicy()
        self._clock = clock
        self._probe: Probe = probe or (
            lambda path: _http_probe(path, self._policy.probe_timeout_s)
        )
        self._lock = threading.Lock()
        self._active = PathRole.PRIMARY
        self._failures = 0
        self._states: dict[PathRole, PathState] = {
            PathRole.PRIMARY: PathState.UNKNOWN,
            PathRole.FALLBACK: PathState.UNKNOWN,
        }
        self._on_fallback_since = 0.0
        self._last_return_probe = 0.0
        self._return_successes = 0
        self._last_standby_probe: float | None = None

    @classmethod
    def from_registration(
        cls,
        config: AgentRegistrationFile,
        *,
        policy: FailoverPolicy | None = None,
        ca_file: Path | str | None = None,
    ) -> FleetConnection:
        fallback = None
        if config.fallback_fleet_address is not None:
            assert config.fallback_certificate_fingerprint is not None  # model validator
            fallback = PathConfig(
                config.fallback_fleet_address,
                config.fallback_certificate_fingerprint,
                ca_file=ca_file,
            )
        primary = PathConfig(config.fleet_address, config.certificate_fingerprint, ca_file=ca_file)
        return cls(primary, fallback, policy=policy)

    # -- state ---------------------------------------------------------------

    @property
    def active(self) -> PathRole:
        with self._lock:
            return self._active

    def path(self, role: PathRole) -> PathConfig | None:
        return self._paths[role]

    def report(self) -> FleetPathReport:
        """What the heartbeat's `fleet_path` field carries."""

        with self._lock:
            has_fallback = self._paths[PathRole.FALLBACK] is not None
            return FleetPathReport(
                active=FleetPath(self._active.value),
                primary=self._states[PathRole.PRIMARY],
                fallback=self._states[PathRole.FALLBACK] if has_fallback else None,
            )

    @staticmethod
    def _other(role: PathRole) -> PathRole:
        return PathRole.FALLBACK if role is PathRole.PRIMARY else PathRole.PRIMARY

    def _switch_to(self, role: PathRole) -> None:
        """Caller holds the lock."""

        now = self._clock()
        logger.warning("Fleet path switched to the %s address.", role.value)
        self._active = role
        self._failures = 0
        self._return_successes = 0
        self._on_fallback_since = now
        self._last_return_probe = now

    def record_success(self, role: PathRole) -> None:
        with self._lock:
            if role is not self._active:
                return  # a request routed before a switch says nothing about the new path
            self._failures = 0
            self._states[role] = PathState.OK

    def record_failure(self, role: PathRole) -> None:
        with self._lock:
            if role is not self._active:
                return
            self._failures += 1
            if self._failures < self._policy.failure_threshold:
                return
            # Threshold reached: restart the count, so a dead standby is
            # probed again only after another full threshold of failures.
            self._failures = 0
            self._states[role] = PathState.FAILING
            standby = self._other(role)
            target = self._paths[standby]
        if target is None:
            return
        healthy = self._probe(target)
        with self._lock:
            if self._active is not role:
                return
            self._states[standby] = PathState.OK if healthy else PathState.FAILING
            if standby is PathRole.FALLBACK:
                self._last_standby_probe = self._clock()
            if healthy:
                self._switch_to(standby)

    # -- scheduled checks ----------------------------------------------------

    def maintenance(self) -> None:
        """One tick of the scheduled checks (the way back to the primary, the
        standby probe). Cheap to call often -- it only probes when due."""

        with self._lock:
            fallback = self._paths[PathRole.FALLBACK]
            if fallback is None:
                return
            now = self._clock()
            active = self._active
            if active is PathRole.PRIMARY:
                last = self._last_standby_probe
                if last is not None and now - last < self._policy.standby_probe_interval_s:
                    return
                role, target = PathRole.FALLBACK, fallback
            else:
                if now - self._last_return_probe < self._policy.return_probe_interval_s:
                    return
                primary = self._paths[PathRole.PRIMARY]
                assert primary is not None
                role, target = PathRole.PRIMARY, primary
        healthy = self._probe(target)
        with self._lock:
            if self._active is not active:
                return
            now = self._clock()
            self._states[role] = PathState.OK if healthy else PathState.FAILING
            if active is PathRole.PRIMARY:
                self._last_standby_probe = now
                return
            self._last_return_probe = now
            self._return_successes = self._return_successes + 1 if healthy else 0
            if (
                self._return_successes >= self._policy.return_successes
                and now - self._on_fallback_since >= self._policy.min_fallback_dwell_s
            ):
                self._switch_to(PathRole.PRIMARY)

    def select_initial_path(self) -> None:
        """Choose the path to start on: the primary if it answers, else the
        fallback if *that* answers, else stay on the primary. A restart during
        an outage must not need three failed requests first -- a one-shot
        request such as the registration would never get there."""

        with self._lock:
            primary = self._paths[PathRole.PRIMARY]
            fallback = self._paths[PathRole.FALLBACK]
        if fallback is None or primary is None:
            return
        primary_ok = self._probe(primary)
        with self._lock:
            self._states[PathRole.PRIMARY] = PathState.OK if primary_ok else PathState.FAILING
        if primary_ok:
            return
        fallback_ok = self._probe(fallback)
        with self._lock:
            self._states[PathRole.FALLBACK] = PathState.OK if fallback_ok else PathState.FAILING
            self._last_standby_probe = self._clock()
            if fallback_ok and self._active is PathRole.PRIMARY:
                self._switch_to(PathRole.FALLBACK)

    def run_maintenance(self, stop: threading.Event, tick_s: float = 5.0) -> None:
        """Blocks, running `maintenance` every `tick_s` until `stop` is set
        (the agent runs this on a daemon thread)."""

        while True:
            try:
                self.maintenance()
            except Exception:
                # A probe bug must never end the thread that keeps the
                # fallback honest.
                logger.exception("Fleet path maintenance failed; continuing.")
            if stop.wait(tick_s):
                return

    # -- clients -------------------------------------------------------------

    def client(self, *, timeout: float = 10.0) -> httpx.Client:
        """A client that follows the active path. Its `base_url` is the
        primary address; the transport swaps in the fallback's origin while
        the fallback is active."""

        primary = self._paths[PathRole.PRIMARY]
        assert primary is not None
        return httpx.Client(
            base_url=primary.address,
            transport=_FailoverTransport(self),
            timeout=timeout,
        )


class _FailoverTransport(httpx.BaseTransport):
    """One pinned transport per configured path (each with its own pin),
    chosen per request by the shared `FleetConnection` state. Outcomes are
    reported back so the state machine counts failures."""

    def __init__(self, connection: FleetConnection) -> None:
        self._connection = connection
        self._transports: dict[PathRole, _PinnedTransport] = {}
        for role in PathRole:
            path = connection.path(role)
            if path is not None:
                self._transports[role] = _PinnedTransport(
                    _build_ssl_context(path.ca_file),
                    parse_certificate_fingerprint(path.certificate_fingerprint),
                )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        role = self._connection.active
        path = self._connection.path(role)
        assert path is not None
        if role is PathRole.FALLBACK:
            target = httpx.URL(path.address)
            request.url = request.url.copy_with(
                scheme=target.scheme, host=target.host, port=target.port
            )
            request.headers["Host"] = target.netloc.decode("ascii")
        try:
            response = self._transports[role].handle_request(request)
        except httpx.TransportError:
            self._connection.record_failure(role)
            raise
        if response.status_code in _PATH_FAILURE_STATUS:
            self._connection.record_failure(role)
        else:
            self._connection.record_success(role)
        return response

    def close(self) -> None:
        for transport in self._transports.values():
            transport.close()
