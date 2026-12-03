"""The agent side of the SSE command channel (P5.1, docs/specification.md
sections 3, 7; P5.4b adds the `desired_state` event, section 13).

`receive_commands(client, last_event_id_path, ...)`:

1. Opens `GET /v1/commands` as an SSE stream (`httpx_sse.connect_sse`) over
   P5.0's **pinned**, always-verifying HTTPS client (`agent.transport
   .build_client`) -- never a plain `httpx.Client` (CLAUDE.md security
   principle 5 applies to this channel exactly as it does to the transport
   itself: a compromised or merely mistaken DNS/network path must not be
   able to feed this agent commands over an unpinned connection). Sends
   `Last-Event-ID` from what was last persisted, so a reconnect resumes
   instead of re-seeing every still-pending command from the start.
2. Parses each event's `data:` into `protocol.commands.Command`. A
   structurally malformed event, or one naming a `CommandType` this
   scaffold's closed enumeration does not know (both collapse into the
   same `pydantic.ValidationError` -- the command list being closed *at
   the model level*, section 7/CLAUDE.md principle 1, is exactly what
   makes "malformed" and "unknown command" indistinguishable here), is
   never turned into a `Command` at all -- it is surfaced as a
   `RejectedCommand` instead, for P5.2's executor to report back as a
   failed result. A `Command` whose own `protocol_version` is *newer* than
   this agent's `protocol.version.PROTOCOL_VERSION` is parsed successfully
   but still rejected the same way (section 18.2: "the agent rejects
   commands of a newer version it does not know ... reports that as a
   result, and keeps running").
3. **Persists `Last-Event-ID` only after the caller has finished with the
   item -- never before.** This is a transport-level bookmark -- "which
   events has this SSE stream already delivered" -- but `fleet.app
   .pending_commands` resumes a reconnect strictly *after* this bookmark
   (sequence greater than, not greater-or-equal), so persisting it early is
   not merely "a caller re-sees one extra event", it is **permanent loss**
   of whatever was yielded but not yet durably handled: the next reconnect
   never asks for it again, and no later poll surfaces it either (a command
   already past this bookmark is gone from both delivery paths at once,
   until -- and unless -- it simply expires unreported on the cloud side).
   An earlier version of this module persisted the bookmark eagerly, right
   after the event came off the wire and before `yield`, reasoning that
   section 7's "the agent remembers the last 200 ids"
   (`agent.loop.AgentState.executed_ids`) was the only guard that actually
   mattered; cross-review found the gap this leaves: a crash *after* that
   early write but *before* the caller durably records the id (P5.2's own
   `_record_executed`, which itself now runs before the handler for the
   matching reason) loses the command outright, with neither mechanism
   left to redeliver it. The code after each `yield` below therefore only
   runs once the `for item in receive_commands(...):` loop in the caller
   calls back in for the next item -- i.e. once the caller's own body for
   the previous item has returned -- and this generator relies on exactly
   that: the bookmark for an item is written in the gap between "caller's
   body for it finished" and "this generator asks the wire for what comes
   next", never any earlier. Written atomically (temporary file plus
   `Path.replace`, the same pattern `agent.heartbeat_sender`'s buffer file
   and `agent.loop.report_watchdog_state` both already use).
4. On a dropped or failed stream (a transport error, or a non-200 response
   this module cannot make sense of as SSE), falls back to polling
   `GET /v1/commands?wait=0` once (section 3's own fallback), honouring
   the fleet's own `Retry-After` header (clamped exactly like
   `agent.registration._parse_and_clamp_retry_after` already clamps the
   registration poll's own `Retry-After` -- the cloud's stated interval is
   never trusted as-is, defaulting to and bounded around the documented
   60 s cadence either way), then tries the SSE stream again. This module
   does **not** itself loop "polling every 60 s forever" as a separate code
   path -- the outer `while True` in `receive_commands` already produces
   exactly that cadence: stream attempt, (on failure) one poll, sleep,
   repeat.

**Execution, id de-duplication, and expiry checking are explicitly not
this module's job** (P5.2) -- `receive_commands` only ever yields
`Command`/`RejectedCommand` items to its caller; nothing here executes
anything.

`report_result(client, result, outbox_path=...)`: reports a `CommandResult`
via `POST /v1/commands/{id}/result`. On a transport failure, `result` is
appended to a small persisted outbox (a JSON list, the same file shape and
atomic-write pattern as `agent.heartbeat_sender`'s own buffer) and flushed
on the next call, capped so an agent that can never reach the cloud again
does not grow the outbox without bound.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pydantic
from httpx_sse import SSEError, connect_sse
from pydantic import TypeAdapter

from agent.registration import _parse_and_clamp_retry_after
from agent.safe_io import UnsafeStateFileError, read_text_safe
from protocol.commands import COMMANDS_SSE_PING_INTERVAL_S, Command, CommandResult
from protocol.desired_state import DesiredStateEvent
from protocol.maintenance import MaintenanceRequest
from protocol.version import PROTOCOL_VERSION

logger = logging.getLogger(__name__)

# Section 3's own fallback cadence: "the agent polls every 60 s".
DEFAULT_FALLBACK_POLL_INTERVAL_S = 60.0

# Sim finding 42: the SSE stream is idle between commands, so its read
# timeout must clearly exceed the fleet's keep-alive ping interval -- the
# client's ordinary 10 s request timeout cut every idle stream before the
# next 15 s ping. Three missed pings of headroom; only the stream gets this,
# ordinary requests keep the short timeout (`agent.transport.build_client`).
SSE_READ_TIMEOUT_MULTIPLE = 3
SSE_READ_TIMEOUT_S = SSE_READ_TIMEOUT_MULTIPLE * COMMANDS_SSE_PING_INTERVAL_S

# P5.1c: a persisted `Last-Event-ID` is sent verbatim into an HTTP request
# header (`_stream_once`/`_poll_once`) -- bounded in both length and
# charset before that ever happens, so a corrupted or tampered state file
# can never smuggle a CR/LF or other unexpected byte into a header
# (header-injection). `fleet.app`'s own current shape is `<epoch>.<sequence>`
# (`_EVENT_ID_PATTERN` there: 32 hex characters, a dot, up to 20 digits --
# 53 characters at most), but this agent treats the value as opaque and
# does not hard-code that exact shape; the charset (`[0-9a-f.]`) and a
# generous length ceiling are the only properties actually needed to rule
# out header injection, not a specific format this module has no business
# assuming will never change server-side.
_MAX_LAST_EVENT_ID_LENGTH = 64
# **Matched with `.fullmatch()`, not `.match()`** (cross-review): a
# `$`-anchored pattern used with `.match()` still matches a value with a
# trailing `\n` (`re`'s `$` matches "end of string, or just before a
# trailing newline"), which would have let a value like `"<...>.1\n"`
# through despite not being exactly the persisted bookmark. `.fullmatch()`
# requires the entire string to match; no `^`/`$` anchors needed.
_LAST_EVENT_ID_PATTERN = re.compile(r"[0-9a-f.]+")


def _is_bounded_last_event_id(value: str) -> bool:
    return len(value) <= _MAX_LAST_EVENT_ID_LENGTH and bool(
        _LAST_EVENT_ID_PATTERN.fullmatch(value)
    )

# Bounded, the same reasoning as `agent.heartbeat_sender`'s own buffer cap
# (`protocol.heartbeat.MAX_CATCH_UP_HEARTBEATS`): an agent that can never
# reach the cloud again must not grow this file without bound. Section 7's
# own "the agent remembers the last 200 ids" is not directly about this
# outbox (that is P5.2's executed-ids memory, a different list), but is
# the closest existing number this specification anchors any per-command
# bookkeeping list to, and is reused here for the same order of magnitude
# rather than inventing an unrelated constant.
MAX_OUTBOX_RESULTS = 200

_RESULT_LIST_ADAPTER: TypeAdapter[list[CommandResult]] = TypeAdapter(list[CommandResult])


@dataclass(frozen=True)
class RejectedCommand:
    """A command this agent refuses to execute at all -- surfaced instead
    of raising, so P5.2's executor can still turn it into a result the
    cloud sees (section 7: "[the agent] rejects everything else and
    reports the attempt").

    `id` is `None` when the event was too malformed to even extract an
    `id` field from (best effort, via `_best_effort_command_id`) -- P5.2
    then has nothing to report a result *for*, which is itself an accurate
    reflection of how malformed the input was.
    """

    id: str | None
    reason: str


@dataclass(frozen=True)
class DesiredStateReceived:
    """One successfully validated `event: desired_state` SSE event (P5.4b,
    section 13) -- carries the full `protocol.desired_state
    .DesiredStateEvent` (the `DesiredState` plus the apartment's current
    `pilot_mode`), for `agent.loop.run` to hand to `reconcile_desired_state`
    after its own stale-revision check.

    **Deliberately not a `Command`, not a `CommandType` value** -- see
    `protocol.desired_state.DesiredStateEvent`'s own docstring
    (CLAUDE.md security principle 1). A malformed `desired_state` event is
    never surfaced as an item at all (unlike a malformed `Command`, which
    becomes a `RejectedCommand` so P5.2's executor has something to report
    a result *for*) -- there is no command id to report a result against
    for a state delivery in the first place, so this module only logs a
    warning and drops it (`_parse_desired_state_event`).
    """

    event: DesiredStateEvent


@dataclass(frozen=True)
class MaintenanceReceived:
    """One validated `event: maintenance` SSE event (thermoctl-fleet-mcp,
    section 7 "Maintenance access") -- a tool call or a revocation for
    `agent.maintenance.MaintenanceExecutor`, which does every check itself.
    Like `DesiredStateReceived`, deliberately not a `Command`: the stage-1
    command list stays untouched. A malformed event is logged and dropped."""

    request: MaintenanceRequest


CommandChannelItem = Command | RejectedCommand | DesiredStateReceived | MaintenanceReceived


class CommandStreamError(Exception):
    """A non-200, non-401/403 response from `GET /v1/commands` this module
    does not otherwise know how to interpret (neither a usable SSE stream
    nor a successful `wait=0` poll) -- treated exactly like a transport
    failure by `receive_commands`'s own fallback logic. **Not** raised for
    401/403 -- see `CommandStreamAuthError` for that case, deliberately a
    separate, non-overlapping exception, not a subclass of this one (a
    `except CommandStreamError` clause must never accidentally also catch
    an auth failure by inheritance)."""


class CommandStreamAuthError(Exception):
    """401/403 from `GET /v1/commands` (either the SSE path or the
    `wait=0` poll) -- the token is revoked, or not valid for the reported
    apartment (`fleet/auth.py`'s own two indistinguishable reasons for a
    403). **Never treated as a transient failure** -- cross-review found
    that `receive_commands`'s own fallback logic used to catch this the
    same way as a dropped connection, silently retrying a revoked token
    forever instead of surfacing it, unlike `agent.heartbeat_sender
    .HeartbeatAuthError` (the equivalent case for the heartbeat channel)
    and `CommandResultError` (which already propagated any non-204,
    401/403 included). This exception is therefore deliberately **not**
    a `CommandStreamError` and is never listed in either of
    `receive_commands`'s two `except` tuples -- it always propagates
    straight to the caller, exactly like `HeartbeatAuthError` does for
    `agent.heartbeat_sender.send_heartbeat`."""


class CommandStreamReauthRequired(CommandStreamAuthError):
    """P6.1: the specific 401 `fleet.auth` sends when the presented token is
    exactly the one a tenant-change rotation just revoked
    (`WWW-Authenticate: Bearer error="reauth_required"`) -- distinguishable
    from every other 401/403 (`CommandStreamAuthError`, raised for those),
    which means "this token was never going to work again, give up".
    **This** one instead means "this device's own agent token was rotated
    away by the landlord; run the signed-challenge recovery flow
    (`agent.token_rotation.reauthenticate`) and retry" -- the caller
    (`agent.__main__._run_agent`) catches this subclass specifically,
    before the broader `CommandStreamAuthError`, and retries **exactly
    once** with a freshly obtained token; it must never loop on this by
    itself (see that module's own docstring for why)."""


class CommandResultError(Exception):
    """A non-204 response from `POST /v1/commands/{id}/result` that is not
    a transport failure -- the cloud explicitly refused this result (e.g.
    unknown command, a path/body id mismatch this caller constructed
    wrong, a conflicting second report). **Not buffered** -- mirrors
    `agent.heartbeat_sender.HeartbeatAuthError`'s own reasoning: retrying
    an explicit rejection with the exact same content will not make the
    cloud accept it later."""


def _best_effort_command_id(raw: object) -> str | None:
    """Best-effort extraction of an `id` field from data this module could
    not validate as a `Command` -- for `RejectedCommand.id`, so P5.2 has
    something to report a result against even for a command that failed
    validation, as long as at least its `id` was legible."""

    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None
    else:
        parsed = raw
    if isinstance(parsed, dict):
        value = parsed.get("id")
        if isinstance(value, str):
            return value
    return None


def _classify(command: Command) -> CommandChannelItem:
    """A `Command` that parsed successfully is still rejected if it was
    created under a newer `protocol_version` than this agent understands
    (section 18.2) -- see the module docstring."""

    if command.protocol_version > PROTOCOL_VERSION:
        return RejectedCommand(
            id=command.id,
            reason=(
                f"command protocol_version {command.protocol_version} is newer "
                f"than this agent understands (PROTOCOL_VERSION={PROTOCOL_VERSION}) "
                "-- section 18.2: rejected, not executed."
            ),
        )
    return command


def _parse_event_data(raw_data: str) -> CommandChannelItem:
    """Parses one SSE event's `data:` field (a JSON `Command`) -- a
    structural failure or an unknown `CommandType` both raise
    `pydantic.ValidationError` (the command list is closed at the model
    level, CLAUDE.md principle 1) and are both surfaced the same way, as a
    `RejectedCommand`, never executed."""

    try:
        command = Command.model_validate_json(raw_data)
    except pydantic.ValidationError as error:
        return RejectedCommand(
            id=_best_effort_command_id(raw_data),
            reason=f"malformed command or unknown command type: {error}",
        )
    return _classify(command)


def _parse_desired_state_event(raw_data: str) -> DesiredStateReceived | None:
    """Parses one SSE `event: desired_state`'s `data:` field (P5.4b). `None`
    on any validation failure -- logged (`logger.warning`), never raised
    and never surfaced as an item: there is no command id a malformed
    desired-state delivery could be reported against (see
    `DesiredStateReceived`'s own docstring), so the caller
    (`_stream_once`) simply skips yielding anything for this event and
    waits for the next one."""

    try:
        event = DesiredStateEvent.model_validate_json(raw_data)
    except pydantic.ValidationError as error:
        logger.warning("Malformed desired_state event, ignoring it (%s).", error)
        return None
    return DesiredStateReceived(event=event)


def _parse_maintenance_event(raw_data: str) -> MaintenanceReceived | None:
    try:
        request = MaintenanceRequest.model_validate_json(raw_data)
    except pydantic.ValidationError as error:
        logger.warning("Malformed maintenance event, ignoring it (%s).", error)
        return None
    return MaintenanceReceived(request=request)


def _parse_command_obj(raw: object) -> CommandChannelItem:
    """The `wait=0` fallback's counterpart to `_parse_event_data` -- the
    same classification, applied to one already-JSON-decoded list entry
    from the plain `Command` list `GET /v1/commands?wait=0` returns
    (`fleet.app.commands_stream`'s own documented response shape for this
    path)."""

    try:
        command = Command.model_validate(raw)
    except pydantic.ValidationError as error:
        return RejectedCommand(
            id=_best_effort_command_id(raw),
            reason=f"malformed command or unknown command type: {error}",
        )
    return _classify(command)


def _read_last_event_id(path: Path) -> str | None:
    """**Fails safe, not closed** (cross-review, main-session decision): if
    `path` is a symlink or not a regular file (`agent.safe_io
    .UnsafeStateFileError`), this is treated exactly like "no bookmark
    persisted yet" -- `None`, meaning "everything still pending" -- rather
    than propagated. Losing this bookmark only ever means re-seeing
    already-delivered commands on the next resume, which P5.2's own id
    de-duplication (`AgentState.executed_ids`) already makes harmless (see
    this module's own docstring); it is not an execution-safety mechanism,
    so there is nothing to fail *closed* about here.

    **P5.1c:** this value is still treated as an opaque bookmark string
    end to end -- it is never parsed as an integer here, only persisted and
    replayed verbatim (`fleet.app._last_event_id` is the only place that
    ever interprets its structure, `<epoch>.<sequence>`). It *is*, however,
    sent straight into an HTTP request header (`_stream_once`/`_poll_once`,
    `headers["Last-Event-ID"] = last_event_id`) -- so before it is ever
    returned to a caller, `_is_bounded_last_event_id` checks it is short
    and plain enough (`[0-9a-f.]`, at most `_MAX_LAST_EVENT_ID_LENGTH`
    characters) to rule out header injection (a CR/LF or otherwise
    unexpected byte smuggled into the persisted file, whether from a
    corrupted write or a tampered state file) before it is ever bound as a
    header value. A value that fails this check is treated exactly like a
    missing one: `None`, "everything still pending" -- never propagated as
    a malformed header, and never a reason to crash this channel."""

    try:
        raw = read_text_safe(path)
    except (OSError, UnsafeStateFileError):
        return None
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    if not _is_bounded_last_event_id(raw):
        logger.warning(
            "Persisted Last-Event-ID failed the charset/length check; "
            "ignoring it and resuming from 0."
        )
        return None
    return raw


def _write_last_event_id(path: Path, value: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(value, encoding="utf-8")
    temp.replace(path)


def _raise_for_non_200(response: httpx.Response, description: str) -> None:
    """Shared status-code check for `_stream_once` and `_poll_once`: 401/403
    is `CommandStreamAuthError` (never retried by `receive_commands`, see
    that class's own docstring), any other non-200 is the ordinary,
    fallback-triggering `CommandStreamError`.

    **P6.1**: a 401 whose `WWW-Authenticate` header carries
    `error="reauth_required"` (`fleet.auth._reauth_required`) raises the
    more specific `CommandStreamReauthRequired` instead -- checked before
    the generic 401/403 branch, since it is a subclass and would otherwise
    never be distinguishable by an `except CommandStreamAuthError` clause
    that wants to tell the two apart. A bare string-equality check against
    the header value, not a full RFC 7235 challenge parse -- this header's
    one value is entirely this codebase's own, not a general-purpose
    `WWW-Authenticate` consumer.
    """

    status_code = response.status_code
    if status_code == 401 and "error=\"reauth_required\"" in response.headers.get(
        "WWW-Authenticate", ""
    ):
        raise CommandStreamReauthRequired(f"{description} was refused: {status_code}")
    if status_code in (401, 403):
        raise CommandStreamAuthError(f"{description} was refused: {status_code}")
    if status_code != 200:
        raise CommandStreamError(f"{description} was refused: {status_code}")


def _stream_once(
    client: httpx.Client,
    last_event_id_path: Path,
    on_contact: Callable[[bool], None] = lambda ok: None,
) -> Iterator[CommandChannelItem]:
    """One attempt at holding the SSE stream open -- raises (never
    swallows) on a transport failure or a non-200 response, so
    `receive_commands`'s own `except` clause decides what "dropped" means
    in one place. A 401/403 (`CommandStreamAuthError`) is the one exception
    to "swallows nothing" that still applies here too, by construction --
    it is not listed in that `except` clause at all, see that class's own
    docstring.

    `on_contact` (cross-review of P5.2, main-session decision): called
    with `True` exactly once, right after the stream has actually
    connected (past `_raise_for_non_200`, so never for a 401/403/other
    non-200) -- an **additive**, optional parameter (default a no-op), so
    every existing caller and test of this function is unaffected. Exists
    so a caller like `agent.loop.run` can know "the command channel just
    worked" without watching this module's own log output for it (an
    earlier draft of that caller did exactly that, via a `logging.Handler`
    -- reverted in favor of this explicit, first-class signal)."""

    headers: dict[str, str] = {}
    last_event_id = _read_last_event_id(last_event_id_path)
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id

    stream_timeout = httpx.Timeout(client.timeout.connect, read=SSE_READ_TIMEOUT_S)
    with connect_sse(
        client, "GET", "/v1/commands", headers=headers, timeout=stream_timeout
    ) as event_source:
        _raise_for_non_200(event_source.response, "GET /v1/commands (SSE)")
        on_contact(True)
        for sse in event_source.iter_sse():
            if not sse.data:
                # Nothing was (or could be) yielded for this one -- no item
                # exists for a crash to lose, so there is nothing gained by
                # delaying this particular write.
                if sse.id:
                    _write_last_event_id(last_event_id_path, sse.id)
                continue
            # P5.4b: `event: desired_state` carries a `DesiredStateEvent`,
            # never a `Command` -- dispatched by the SSE event name
            # (`fleet.app._stream_command_events` is the only place that
            # ever sets it to something other than the default `"message"`).
            if sse.event in ("desired_state", "maintenance"):
                item = (
                    _parse_desired_state_event(sse.data)
                    if sse.event == "desired_state"
                    else _parse_maintenance_event(sse.data)
                )
                if item is not None:
                    yield item
                # Reached only once the caller's own handling of `item` has
                # returned (see the module docstring, point 3) -- `None`
                # (a malformed event, nothing yielded) falls straight
                # through from the `if` above with nothing to wait for.
                if sse.id:
                    _write_last_event_id(last_event_id_path, sse.id)
                continue
            yield _parse_event_data(sse.data)
            # Persisted here, not above the `yield` -- see the module
            # docstring, point 3: this is the earliest point at which the
            # caller is known to be done with the item (a `Command` or
            # `RejectedCommand`) this `sse.id` belongs to, whether that
            # means it was durably recorded as executed, rejected, or (for
            # a duplicate) simply re-recognized as already seen.
            if sse.id:
                _write_last_event_id(last_event_id_path, sse.id)


def _poll_once(
    client: httpx.Client, last_event_id_path: Path
) -> tuple[list[CommandChannelItem], str | None]:
    """One `GET /v1/commands?wait=0` call (section 3's fallback) -- returns
    the parsed items plus the response's own `Retry-After` header (`None`
    if absent), for the caller to clamp and sleep on.

    Deliberately does **not** persist `Last-Event-ID` from this path: the
    `wait=0` response is a plain `Command` list with no sequence number
    attached to each entry (`fleet.app.commands_stream`'s own documented
    choice), so there is nothing here to advance the bookmark with. This is
    not a correctness gap -- a command already executed and reported via
    `POST /v1/commands/{id}/result` stops being "pending" at all
    (`Storage.pending_commands`'s own `result_received_at IS NULL` filter),
    regardless of sequence; re-seeing a still-*unexecuted* command on a
    later poll or stream reconnect is exactly what P5.2's own id
    de-duplication (`AgentState.executed_ids`) exists to make harmless.
    """

    last_event_id = _read_last_event_id(last_event_id_path)
    headers: dict[str, str] = {}
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id

    response = client.get("/v1/commands", params={"wait": 0}, headers=headers)
    _raise_for_non_200(response, "GET /v1/commands?wait=0")
    items = [_parse_command_obj(raw) for raw in response.json()]
    items.extend(_poll_maintenance(client))
    return items, response.headers.get("Retry-After")


def _poll_maintenance(client: httpx.Client) -> list[CommandChannelItem]:
    """Section 7, "Maintenance access": the poll counterpart of the SSE
    `event: maintenance`. Best effort -- a failure here never costs the
    commands of the same poll, the next poll or stream reconnect retries."""

    try:
        response = client.get("/v1/maintenance/requests")
    except httpx.TransportError as error:
        logger.warning("Maintenance poll failed (%s).", error)
        return []
    if response.status_code != 200:
        logger.warning("Maintenance poll answered %s.", response.status_code)
        return []
    try:
        raw_items = response.json()
    except ValueError:
        logger.warning("Maintenance poll returned no JSON, ignoring it.")
        return []
    if not isinstance(raw_items, list):
        return []
    found: list[CommandChannelItem] = []
    for raw in raw_items:
        item = _parse_maintenance_event(json.dumps(raw))
        if item is not None:
            found.append(item)
    return found


def receive_commands(
    client: httpx.Client,
    last_event_id_path: Path,
    *,
    fallback_poll_interval_s: float = DEFAULT_FALLBACK_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    on_contact: Callable[[bool], None] = lambda ok: None,
) -> Generator[CommandChannelItem]:
    """Reads the SSE command channel, falling back to `wait=0` polling on
    an interrupted or refused stream, forever -- see the module docstring
    for the full contract.

    Typed as `Generator`, not the narrower `Iterator` (unlike this
    module's own internal `_stream_once`/`_poll_once` helpers) --
    deliberately, so a caller can call `.close()` on it (every test in
    `tests/test_agent_commands_channel.py` that only wants one or two
    items does exactly that, rather than leaving this otherwise-infinite
    generator, and the SSE connection it may be holding open, running
    forever in the background).

    One iteration of the outer loop: attempt the SSE stream (yielding
    everything it delivers, for as long as it stays open); on failure (or
    if the stream simply ends, which is treated identically -- the server
    closed the connection, section 3's fallback applies just the same), do
    exactly one `wait=0` poll, yield what it returned, then sleep for the
    (clamped) fallback interval before trying the stream again. Never
    executes anything -- only yields `Command`/`RejectedCommand`/`DesiredStateReceived` items to
    the caller (P5.2's job).

    `on_contact` (cross-review of P5.2, main-session decision): an
    **additive**, optional callback (default a no-op) invoked with `True`
    exactly where the stream connects (`_stream_once`'s own call) or a
    `wait=0` poll succeeds, and `False` exactly where either fails --
    never inferred from this module's log output by a caller, which is
    what an earlier draft of `agent.loop.run` did instead. Every existing
    call site and test of `receive_commands` is unaffected (the parameter
    defaults to doing nothing).
    """

    while True:
        try:
            yield from _stream_once(client, last_event_id_path, on_contact)
        except (httpx.TransportError, SSEError, CommandStreamError) as error:
            on_contact(False)
            logger.warning(
                "SSE command stream unavailable (%s); falling back to polling.", error
            )

        retry_after_s = fallback_poll_interval_s
        try:
            items, retry_after_raw = _poll_once(client, last_event_id_path)
        except (httpx.TransportError, CommandStreamError) as error:
            on_contact(False)
            logger.warning("Command poll fallback failed too (%s); retrying later.", error)
        else:
            on_contact(True)
            yield from items
            retry_after_s = _parse_and_clamp_retry_after(retry_after_raw, fallback_poll_interval_s)

        sleep(retry_after_s)


def _load_outbox(path: Path) -> list[CommandResult]:
    """**Fails safe, not closed** (cross-review, main-session decision): a
    symlink or non-regular file at `path` (`agent.safe_io
    .UnsafeStateFileError`) is treated as "nothing buffered", the same as
    a genuinely absent file -- not propagated. The worst case is a result
    that was already buffered becoming unreachable until the path is fixed
    by hand, which only delays a result report; it can never cause a
    command to be executed twice (that guarantee lives entirely in
    P5.2's own `AgentState.executed_ids`, a different file)."""

    try:
        raw = read_text_safe(path)
    except (OSError, UnsafeStateFileError):
        return []
    if raw is None:
        return []
    raw = raw.strip()
    if not raw:
        return []
    return _RESULT_LIST_ADAPTER.validate_json(raw)


def _save_outbox(path: Path, results: list[CommandResult]) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(_RESULT_LIST_ADAPTER.dump_json(results))
    temp.replace(path)


def _append_to_outbox(path: Path, result: CommandResult) -> None:
    outbox = _load_outbox(path)
    outbox.append(result)
    if len(outbox) > MAX_OUTBOX_RESULTS:
        outbox = outbox[-MAX_OUTBOX_RESULTS:]
    _save_outbox(path, outbox)


def _post_result(client: httpx.Client, result: CommandResult) -> httpx.Response:
    return client.post(
        f"/v1/commands/{result.id}/result", json=result.model_dump(mode="json")
    )


def _flush_outbox_if_any(client: httpx.Client, outbox_path: Path) -> None:
    outbox = _load_outbox(outbox_path)
    if not outbox:
        return

    remaining: list[CommandResult] = []
    for index, result in enumerate(outbox):
        try:
            response = _post_result(client, result)
        except httpx.TransportError as error:
            logger.warning(
                "Flushing %d buffered command result(s) failed (%s); keeping the rest.",
                len(outbox) - index,
                error,
            )
            remaining.extend(outbox[index:])
            break
        if response.status_code != 204:
            # The cloud explicitly refused this one on retry too -- dropped,
            # not kept forever (mirrors `CommandResultError`'s own "not
            # buffered" reasoning, applied to an item already in the
            # outbox rather than a fresh call).
            logger.warning(
                "Buffered result for command %r was refused on retry (%s); dropping it.",
                result.id,
                response.status_code,
            )
            continue
        logger.info("Flushed buffered result for command %r.", result.id)

    _save_outbox(outbox_path, remaining)


def flush_outbox(client: httpx.Client, outbox_path: Path) -> None:
    """Public entry point for retrying buffered results **independent of
    reporting a new one** (cross-review of P5.2, main-session decision:
    "idle flush of the result outbox") -- `report_result` below already
    flushes as a side effect of reporting a fresh result, but a result
    that failed to report earlier must not have to wait for the *next*
    command to arrive at all. `agent.loop.run` calls this from its
    `on_contact(True)` handler, i.e. on every successful poll or stream
    (re)connect, not only when there happens to be a new result to send.
    A thin, named wrapper around the existing `_flush_outbox_if_any`
    rather than a caller reaching into that private helper directly."""

    _flush_outbox_if_any(client, outbox_path)


def report_result(client: httpx.Client, result: CommandResult, *, outbox_path: Path) -> None:
    """Reports `result` via `POST /v1/commands/{id}/result` (section 7),
    buffering it locally on a transport failure -- see the module docstring
    for the full contract."""

    _flush_outbox_if_any(client, outbox_path)

    try:
        response = _post_result(client, result)
    except httpx.TransportError as error:
        logger.warning("Reporting command result failed (%s); buffering.", error)
        _append_to_outbox(outbox_path, result)
        return

    if response.status_code != 204:
        raise CommandResultError(
            f"POST .../result was refused: {response.status_code} {response.text}"
        )
    logger.debug("Command result reported.")
