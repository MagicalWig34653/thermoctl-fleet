"""Fleet side of the maintenance access, thermoctl-fleet-mcp (specification
section 7, "Maintenance access"): grants, personal MCP tokens, the request queue
to the agent, the audit mirror.

Kept out of `fleet/storage.py` on purpose: its own tables, its own small store
class over the same engine. `fleet/storage.py` imports this module at its end only
so the tables are part of `Base.metadata` wherever the schema is compared.

What fleet does here is convenience and audit, **not** the security boundary:
the agent checks signature, gateway, expiry and revocation itself
(`agent/maintenance.py`). Fleet refuses early for a clear error message and so a
revoked grant does not even reach the device.

The restricted shell (card 068303EB): a grant of its own (class `shell` alone, at
most one hour). Fleet audits command and exit code; the command's **output** is
never written to the database -- it waits in this process's memory for the MCP
call that asked for it, at most `_SHELL_OUTPUT_KEPT`, and is handed over once.
"""

from __future__ import annotations

import functools
import hashlib
import math
import os
import secrets
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import ColumnElement, DateTime, Integer, String, Text, delete, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from fleet.maintenance_signer import GrantSigner, HttpGrantSigner, SignerUnavailable
from fleet.storage import ApartmentRecord, Base, Storage, aware_utc, naive_utc
from protocol.maintenance import (
    MAINTENANCE_REQUEST_EXPIRY,
    MAX_FIX_GRANT_DURATION,
    MAX_GRANT_DURATION,
    MAX_SHELL_GRANT_DURATION,
    MCP_TOKEN_PREFIX,
    MaintenanceGrant,
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    RejectionReason,
    ShellOutput,
    SignedGrant,
    ToolClass,
)

DEFAULT_TOKEN_DAYS = 30
MAX_TOKEN_DAYS = 90

_SIGNER_URL_ENV = "FLEET_MAINTENANCE_SIGNER_URL"
_SIGNER_TOKEN_ENV = "FLEET_MAINTENANCE_SIGNER_TOKEN"  # noqa: S105 -- env var name
# How long a shell output waits in memory for its MCP call (which waits ~20 s).
_SHELL_OUTPUT_KEPT = timedelta(minutes=2)
_shell_outputs: dict[str, tuple[datetime, str]] = {}
_shell_outputs_lock = threading.Lock()


class MaintenanceGrantRecord(Base):
    __tablename__ = "maintenance_grants"

    grant_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    apartment_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    classes: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[str] = mapped_column(Text(), nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)


class MaintenanceRequestRecord(Base):
    __tablename__ = "maintenance_requests"

    request_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    apartment_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text(), nullable=True)
    result_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


class MaintenanceTokenRecord(Base):
    __tablename__ = "maintenance_mcp_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


class MaintenanceAuditRecord(Base):
    __tablename__ = "maintenance_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    person: Mapped[str] = mapped_column(String(255), nullable=False)
    apartment_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    grant_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tool: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    # The restricted shell only: what was run and how it ended -- never its output.
    command: Mapped[str | None] = mapped_column(Text(), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)


@dataclass(frozen=True)
class ActiveGrant:
    grant_id: str
    apartment_id: str
    user_id: int
    username: str
    reason: str
    expires_at: datetime
    signed: SignedGrant
    classes: tuple[ToolClass, ...]


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    person: str
    apartment_id: str
    grant_id: str | None
    tool: str
    status: str
    command: str | None = None
    exit_code: int | None = None


@dataclass(frozen=True)
class TokenInfo:
    id: int
    created_at: datetime
    expires_at: datetime


class GrantError(ValueError):
    """`field`: the form field the person has to correct (the UI marks it)."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def _require_in_operation(apartment: ApartmentRecord | None) -> None:
    if apartment is None or apartment.state == "retired":
        raise GrantError("Unbekannte oder stillgelegte Basisstation.", "apartment_id")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _request_record(
    request: MaintenanceRequest, apartment_id: str, now: datetime
) -> MaintenanceRequestRecord:
    return MaintenanceRequestRecord(
        request_id=request.request_id,
        apartment_id=apartment_id,
        body=request.model_dump_json(),
        created_at=naive_utc(now),
        expires_at=naive_utc(request.expires_at),
    )


def _revoke(
    session: Session, record: MaintenanceGrantRecord, username: str, now: datetime
) -> None:
    """Ends one grant, tells the agent and writes the audit row, all in `session`."""

    record.revoked_at = naive_utc(now)
    record.revoked_by = username
    request = MaintenanceRequest(
        request_id=uuid.uuid4().hex,
        # A revocation stays deliverable for as long as the grant could have been
        # used -- the agent learns it on its next contact.
        expires_at=now + MAX_GRANT_DURATION,
        revoke_grant_id=record.grant_id,
    )
    session.add(_request_record(request, record.apartment_id, now))
    session.add(
        MaintenanceAuditRecord(
            at=naive_utc(now),
            person=username[:255],
            apartment_id=record.apartment_id[:128],
            grant_id=record.grant_id,
            tool="grant",
            status="revoked",
        )
    )


def _running_grants(
    session: Session, condition: ColumnElement[bool], now: datetime
) -> Sequence[MaintenanceGrantRecord]:
    return session.scalars(
        select(MaintenanceGrantRecord).where(
            condition,
            MaintenanceGrantRecord.revoked_at.is_(None),
            MaintenanceGrantRecord.expires_at > naive_utc(now),
        )
    ).all()


def end_access_of_user(session: Session, user_id: int, now: datetime) -> None:
    """Removes the account's MCP tokens and revokes its running grants."""

    session.execute(
        delete(MaintenanceTokenRecord).where(MaintenanceTokenRecord.user_id == user_id)
    )
    for grant in _running_grants(session, MaintenanceGrantRecord.user_id == user_id, now):
        _revoke(session, grant, grant.username, now)


def end_access_to_apartment(
    session: Session, apartment_id: str, username: str, now: datetime
) -> None:
    """Revokes every running grant for an apartment that goes out of operation."""

    of_apartment = MaintenanceGrantRecord.apartment_id == apartment_id
    for grant in _running_grants(session, of_apartment, now):
        _revoke(session, grant, username, now)


class MaintenanceStore:
    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    # -- grants --------------------------------------------------------------------

    def create_grant(
        self,
        signer: GrantSigner,
        *,
        apartment_id: str,
        user_id: int,
        username: str,
        reason: str,
        hours: float,
        now: datetime,
        shell: bool = False,
        probe: bool = False,
        confirm: Callable[[], None] | None = None,
    ) -> ActiveGrant:
        """`shell=True`: the restricted shell's own grant, at most one hour.
        `probe=True`: see, check and the control probe (class `fix`), at most one
        hour -- its own kind, because an agent older than the probe refuses any
        grant naming `fix`. The signer and the agent enforce the limits again on
        their own. `confirm` runs once everything else is in order, right before the
        grant is signed; it raises `GrantError` if the person is not confirmed."""

        reason = reason.strip()
        if not reason:
            raise GrantError("Bitte einen Grund angeben.", "reason")
        if shell and probe:
            raise GrantError("„Befehle ausführen“ wird nur allein freigegeben.")
        if shell:
            limit = MAX_SHELL_GRANT_DURATION
            message = "Die Freigabe „Befehle ausführen“ dauert höchstens 1 Stunde."
            classes = [ToolClass.SHELL]
        elif probe:
            limit = MAX_FIX_GRANT_DURATION
            message = "Eine Stellproben-Freigabe dauert höchstens 1 Stunde."
            classes = [ToolClass.SEE, ToolClass.CHECK, ToolClass.FIX]
        else:
            limit, message = MAX_GRANT_DURATION, "Eine Freigabe dauert höchstens 24 Stunden."
            classes = [ToolClass.SEE, ToolClass.CHECK]
        if not math.isfinite(hours):
            raise GrantError(message, "hours")
        duration = timedelta(hours=hours)
        if duration <= timedelta(0) or duration > limit:
            raise GrantError(message, "hours")
        _require_in_operation(self._storage.get_apartment(apartment_id))
        start = now.astimezone(UTC).replace(microsecond=0)
        grant = MaintenanceGrant(
            grant_id=uuid.uuid4().hex,
            apartment_id=apartment_id,
            classes=classes,
            person=username,
            reason=reason[:500],
            not_before=start,
            expires_at=start + duration,
        )
        if confirm is not None:
            confirm()
        signed = signer.sign(grant)
        if signed.grant() != grant:
            raise SignerUnavailable("signer returned a different grant")
        with self._storage.session() as session:
            # Again, under the lock: signing takes a while.
            _require_in_operation(self._storage.lock_apartment(session, apartment_id))
            session.add(
                MaintenanceGrantRecord(
                    grant_id=grant.grant_id,
                    apartment_id=apartment_id,
                    user_id=user_id,
                    username=username,
                    reason=grant.reason,
                    classes=",".join(grant.classes),
                    created_at=naive_utc(start),
                    expires_at=naive_utc(grant.expires_at),
                    payload=signed.payload,
                    signature=signed.signature,
                )
            )
        self.audit(username, apartment_id, grant.grant_id, "grant", "created", now)
        return ActiveGrant(
            grant.grant_id,
            apartment_id,
            user_id,
            username,
            grant.reason,
            grant.expires_at,
            signed,
            tuple(grant.classes),
        )

    def _active(self, record: MaintenanceGrantRecord) -> ActiveGrant:
        return ActiveGrant(
            grant_id=record.grant_id,
            apartment_id=record.apartment_id,
            user_id=record.user_id,
            username=record.username,
            reason=record.reason,
            expires_at=aware_utc(record.expires_at),
            signed=SignedGrant(payload=record.payload, signature=record.signature),
            classes=tuple(ToolClass(value) for value in record.classes.split(",")),
        )

    def list_active_grants(self, now: datetime, user_id: int | None = None) -> list[ActiveGrant]:
        with self._storage.session() as session:
            query = select(MaintenanceGrantRecord).where(
                MaintenanceGrantRecord.revoked_at.is_(None),
                MaintenanceGrantRecord.expires_at > naive_utc(now),
            )
            if user_id is not None:
                query = query.where(MaintenanceGrantRecord.user_id == user_id)
            rows = session.scalars(query.order_by(MaintenanceGrantRecord.created_at)).all()
            return [self._active(row) for row in rows]

    def active_grant(
        self, apartment_id: str, user_id: int, now: datetime, tool_class: ToolClass
    ) -> ActiveGrant | None:
        """The caller's own active grant for this gateway that covers the class --
        a maintenance grant never opens the shell, a shell grant nothing else."""

        for grant in self.list_active_grants(now, user_id):
            if grant.apartment_id == apartment_id and tool_class in grant.classes:
                return grant
        return None

    def revoke_grant(self, grant_id: str, username: str, now: datetime) -> bool:
        with self._storage.session() as session:
            record = session.get(MaintenanceGrantRecord, grant_id)
            if record is None or record.revoked_at is not None:
                return False
            _revoke(session, record, username, now)
            return True

    # -- requests to the agent ------------------------------------------------------

    def _enqueue(self, request: MaintenanceRequest, apartment_id: str, now: datetime) -> None:
        with self._storage.session() as session:
            session.add(_request_record(request, apartment_id, now))

    def enqueue_call(
        self,
        grant: ActiveGrant,
        tool: MaintenanceTool,
        lines: int | None,
        person: str,
        now: datetime,
        command: str | None = None,
        output: int | None = None,
    ) -> MaintenanceRequest:
        request = MaintenanceRequest(
            request_id=uuid.uuid4().hex,
            expires_at=now + MAINTENANCE_REQUEST_EXPIRY,
            tool=tool,
            grant=grant.signed,
            lines=lines,
            command=command,
            output=output,
        )
        self._enqueue(request, grant.apartment_id, now)
        return request

    def pending_requests(self, apartment_id: str, now: datetime) -> list[MaintenanceRequest]:
        with self._storage.session() as session:
            rows = session.scalars(
                select(MaintenanceRequestRecord)
                .where(
                    MaintenanceRequestRecord.apartment_id == apartment_id,
                    MaintenanceRequestRecord.result_at.is_(None),
                    MaintenanceRequestRecord.expires_at > naive_utc(now),
                )
                .order_by(MaintenanceRequestRecord.created_at)
            ).all()
            pending: list[MaintenanceRequest] = []
            for row in rows:
                request = MaintenanceRequest.model_validate_json(row.body)
                if request.grant is not None:
                    # A call queued before its grant was revoked is not handed out.
                    grant = session.get(
                        MaintenanceGrantRecord, request.grant.grant().grant_id
                    )
                    if grant is None or grant.revoked_at is not None:
                        continue
                if row.delivered_at is None:
                    row.delivered_at = naive_utc(now)
                pending.append(request)
            return pending

    def store_result(self, apartment_id: str, result: MaintenanceResult, now: datetime) -> bool:
        """A shell output goes to memory for the waiting MCP call; the database
        gets the result without it. An answer to a request the caller already
        gave up on (`give_up`) is accepted and dropped. An output of another kind
        than the request asked for counts as a failed tool: free text belongs to
        the shell alone."""

        with self._storage.session() as session:
            record = session.get(MaintenanceRequestRecord, result.request_id)
            if record is None or record.apartment_id != apartment_id:
                return False
            request = MaintenanceRequest.model_validate_json(record.body)
            if request.revoke_grant_id is not None and not result.ok:
                # Not stored on the device: hand the revocation out again.
                return True
            if record.result_at is None:
                if result.output is not None and result.output.kind != request.tool:
                    result = MaintenanceResult(
                        request_id=result.request_id,
                        ok=False,
                        tool=request.tool,
                        rejection=RejectionReason.TOOL_FAILED,
                    )
                output = result.output
                if isinstance(output, ShellOutput):
                    _keep_shell_output(result.request_id, output.output, now)
                    result = result.model_copy(
                        update={"output": output.model_copy(update={"output": ""})}
                    )
                record.result_json = result.model_dump_json()
                record.result_at = naive_utc(now)
            return True

    def give_up(self, request_id: str, now: datetime) -> None:
        """The MCP call stopped waiting: the request is not delivered any more, and
        a late answer is not kept."""

        with self._storage.session() as session:
            record = session.get(MaintenanceRequestRecord, request_id)
            if record is not None and record.result_at is None:
                record.result_at = naive_utc(now)
        take_shell_output(request_id)

    def get_result(self, request_id: str) -> MaintenanceResult | None:
        with self._storage.session() as session:
            record = session.get(MaintenanceRequestRecord, request_id)
            if record is None or record.result_json is None:
                return None
            return MaintenanceResult.model_validate_json(record.result_json)

    # -- personal MCP tokens -------------------------------------------------------

    def create_token(
        self, user_id: int, now: datetime, days: int = DEFAULT_TOKEN_DAYS
    ) -> tuple[str, TokenInfo]:
        if not 1 <= days <= MAX_TOKEN_DAYS:
            raise GrantError("Laufzeit 1 bis 90 Tage.")
        raw = MCP_TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self._storage.session() as session:
            record = MaintenanceTokenRecord(
                user_id=user_id,
                token_hash=_hash(raw),
                created_at=naive_utc(now),
                expires_at=naive_utc(now + timedelta(days=days)),
            )
            session.add(record)
            session.flush()
            info = TokenInfo(record.id, aware_utc(record.created_at), aware_utc(record.expires_at))
        return raw, info

    def user_for_token(self, raw: str, now: datetime) -> int | None:
        if not raw.startswith(MCP_TOKEN_PREFIX):
            return None
        with self._storage.session() as session:
            record = session.scalar(
                select(MaintenanceTokenRecord).where(
                    MaintenanceTokenRecord.token_hash == _hash(raw)
                )
            )
            if record is None or record.revoked_at is not None:
                return None
            if record.expires_at <= naive_utc(now):
                return None
            return record.user_id

    def list_tokens(self, user_id: int, now: datetime | None = None) -> list[TokenInfo]:
        moment = naive_utc(now or datetime.now(UTC))
        with self._storage.session() as session:
            rows = session.scalars(
                select(MaintenanceTokenRecord)
                .where(
                    MaintenanceTokenRecord.user_id == user_id,
                    MaintenanceTokenRecord.revoked_at.is_(None),
                    MaintenanceTokenRecord.expires_at > moment,
                )
                .order_by(MaintenanceTokenRecord.id)
            ).all()
            return [TokenInfo(r.id, aware_utc(r.created_at), aware_utc(r.expires_at)) for r in rows]

    def revoke_token(self, token_id: int, user_id: int, now: datetime) -> bool:
        with self._storage.session() as session:
            record = session.get(MaintenanceTokenRecord, token_id)
            if record is None or record.user_id != user_id or record.revoked_at is not None:
                return False
            record.revoked_at = naive_utc(now)
            return True

    # -- audit ---------------------------------------------------------------------

    def audit(
        self,
        person: str,
        apartment_id: str,
        grant_id: str | None,
        tool: str,
        status: str,
        now: datetime,
        command: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        with self._storage.session() as session:
            session.add(
                MaintenanceAuditRecord(
                    at=naive_utc(now),
                    person=person[:255],
                    apartment_id=apartment_id[:128],
                    grant_id=grant_id,
                    tool=tool[:32],
                    status=status[:32],
                    command=command,
                    exit_code=exit_code,
                )
            )

    def list_audit(self, apartment_id: str | None = None, limit: int = 100) -> list[AuditEntry]:
        with self._storage.session() as session:
            query = select(MaintenanceAuditRecord)
            if apartment_id is not None:
                query = query.where(MaintenanceAuditRecord.apartment_id == apartment_id)
            rows = session.scalars(
                query.order_by(MaintenanceAuditRecord.id.desc()).limit(limit)
            ).all()
            return [
                AuditEntry(
                    aware_utc(r.at),
                    r.person,
                    r.apartment_id,
                    r.grant_id,
                    r.tool,
                    r.status,
                    r.command,
                    r.exit_code,
                )
                for r in rows
            ]


def _keep_shell_output(request_id: str, text: str, now: datetime) -> None:
    with _shell_outputs_lock:
        for stale in [k for k, (at, _) in _shell_outputs.items() if now - at > _SHELL_OUTPUT_KEPT]:
            del _shell_outputs[stale]
        _shell_outputs[request_id] = (now, text)


def take_shell_output(request_id: str) -> str | None:
    """Hands a shell output over once and forgets it."""

    with _shell_outputs_lock:
        entry = _shell_outputs.pop(request_id, None)
    return entry[1] if entry is not None else None


def get_grant_signer() -> GrantSigner | None:
    """FastAPI dependency: the signer client, or `None` when the separate signer
    is not configured -- then no grant can be issued at all."""

    url = os.environ.get(_SIGNER_URL_ENV, "").strip()
    token = os.environ.get(_SIGNER_TOKEN_ENV, "").strip()
    if not url or not token:
        return None
    return _signer_for(url, token)


@functools.lru_cache(maxsize=4)
def _signer_for(url: str, token: str) -> HttpGrantSigner:
    # One client per configuration, not one per request (connection reuse, no leak).
    return HttpGrantSigner(httpx.Client(base_url=url), token)


__all__ = [
    "ActiveGrant",
    "AuditEntry",
    "GrantError",
    "MaintenanceStore",
    "SignerUnavailable",
    "TokenInfo",
    "get_grant_signer",
    "take_shell_output",
]
