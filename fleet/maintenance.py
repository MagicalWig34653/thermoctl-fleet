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
"""

from __future__ import annotations

import functools
import hashlib
import math
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import DateTime, Integer, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from fleet.maintenance_signer import GrantSigner, HttpGrantSigner, SignerUnavailable
from fleet.storage import Base, Storage
from protocol.maintenance import (
    MAINTENANCE_REQUEST_EXPIRY,
    MAX_GRANT_DURATION,
    MCP_TOKEN_PREFIX,
    MaintenanceGrant,
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    SignedGrant,
    ToolClass,
)

DEFAULT_TOKEN_DAYS = 30
MAX_TOKEN_DAYS = 90

_SIGNER_URL_ENV = "FLEET_MAINTENANCE_SIGNER_URL"
_SIGNER_TOKEN_ENV = "FLEET_MAINTENANCE_SIGNER_TOKEN"  # noqa: S105 -- env var name


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC)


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


@dataclass(frozen=True)
class ActiveGrant:
    grant_id: str
    apartment_id: str
    user_id: int
    username: str
    reason: str
    expires_at: datetime
    signed: SignedGrant


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    person: str
    apartment_id: str
    grant_id: str | None
    tool: str
    status: str


@dataclass(frozen=True)
class TokenInfo:
    id: int
    created_at: datetime
    expires_at: datetime


class GrantError(ValueError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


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
    ) -> ActiveGrant:
        reason = reason.strip()
        if not reason:
            raise GrantError("Bitte einen Grund angeben.")
        if not math.isfinite(hours):
            raise GrantError("Eine Freigabe dauert höchstens 24 Stunden.")
        duration = timedelta(hours=hours)
        if duration <= timedelta(0) or duration > MAX_GRANT_DURATION:
            raise GrantError("Eine Freigabe dauert höchstens 24 Stunden.")
        apartment = self._storage.get_apartment(apartment_id)
        if apartment is None or apartment.state == "retired":
            raise GrantError("Unbekanntes oder stillgelegtes Gateway.")
        start = now.astimezone(UTC).replace(microsecond=0)
        grant = MaintenanceGrant(
            grant_id=uuid.uuid4().hex,
            apartment_id=apartment_id,
            classes=[ToolClass.SEE, ToolClass.CHECK],
            person=username,
            reason=reason[:500],
            not_before=start,
            expires_at=start + duration,
        )
        signed = signer.sign(grant)
        if signed.grant() != grant:
            raise SignerUnavailable("signer returned a different grant")
        with self._storage.session() as session:
            session.add(
                MaintenanceGrantRecord(
                    grant_id=grant.grant_id,
                    apartment_id=apartment_id,
                    user_id=user_id,
                    username=username,
                    reason=grant.reason,
                    classes=",".join(grant.classes),
                    created_at=_naive(start),
                    expires_at=_naive(grant.expires_at),
                    payload=signed.payload,
                    signature=signed.signature,
                )
            )
        self.audit(username, apartment_id, grant.grant_id, "grant", "created", now)
        return ActiveGrant(
            grant.grant_id, apartment_id, user_id, username, grant.reason, grant.expires_at, signed
        )

    def _active(self, record: MaintenanceGrantRecord) -> ActiveGrant:
        return ActiveGrant(
            grant_id=record.grant_id,
            apartment_id=record.apartment_id,
            user_id=record.user_id,
            username=record.username,
            reason=record.reason,
            expires_at=_aware(record.expires_at),
            signed=SignedGrant(payload=record.payload, signature=record.signature),
        )

    def list_active_grants(self, now: datetime, user_id: int | None = None) -> list[ActiveGrant]:
        with self._storage.session() as session:
            query = select(MaintenanceGrantRecord).where(
                MaintenanceGrantRecord.revoked_at.is_(None),
                MaintenanceGrantRecord.expires_at > _naive(now),
            )
            if user_id is not None:
                query = query.where(MaintenanceGrantRecord.user_id == user_id)
            rows = session.scalars(query.order_by(MaintenanceGrantRecord.created_at)).all()
            return [self._active(row) for row in rows]

    def active_grant(self, apartment_id: str, user_id: int, now: datetime) -> ActiveGrant | None:
        for grant in self.list_active_grants(now, user_id):
            if grant.apartment_id == apartment_id:
                return grant
        return None

    def revoke_grant(self, grant_id: str, username: str, now: datetime) -> bool:
        with self._storage.session() as session:
            record = session.get(MaintenanceGrantRecord, grant_id)
            if record is None or record.revoked_at is not None:
                return False
            record.revoked_at = _naive(now)
            record.revoked_by = username
            apartment_id = record.apartment_id
        self._enqueue(
            MaintenanceRequest(
                request_id=uuid.uuid4().hex,
                # A revocation stays deliverable for as long as the grant could
                # have been used -- the agent learns it on its next contact.
                expires_at=now + MAX_GRANT_DURATION,
                revoke_grant_id=grant_id,
            ),
            apartment_id,
            now,
        )
        self.audit(username, apartment_id, grant_id, "grant", "revoked", now)
        return True

    # -- requests to the agent ------------------------------------------------------

    def _enqueue(self, request: MaintenanceRequest, apartment_id: str, now: datetime) -> None:
        with self._storage.session() as session:
            session.add(
                MaintenanceRequestRecord(
                    request_id=request.request_id,
                    apartment_id=apartment_id,
                    body=request.model_dump_json(),
                    created_at=_naive(now),
                    expires_at=_naive(request.expires_at),
                )
            )

    def enqueue_call(
        self,
        grant: ActiveGrant,
        tool: MaintenanceTool,
        lines: int | None,
        person: str,
        now: datetime,
    ) -> MaintenanceRequest:
        request = MaintenanceRequest(
            request_id=uuid.uuid4().hex,
            expires_at=now + MAINTENANCE_REQUEST_EXPIRY,
            tool=tool,
            grant=grant.signed,
            lines=lines,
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
                    MaintenanceRequestRecord.expires_at > _naive(now),
                )
                .order_by(MaintenanceRequestRecord.created_at)
            ).all()
            for row in rows:
                if row.delivered_at is None:
                    row.delivered_at = _naive(now)
            return [MaintenanceRequest.model_validate_json(row.body) for row in rows]

    def store_result(self, apartment_id: str, result: MaintenanceResult, now: datetime) -> bool:
        with self._storage.session() as session:
            record = session.get(MaintenanceRequestRecord, result.request_id)
            if record is None or record.apartment_id != apartment_id:
                return False
            if record.result_at is None:
                record.result_json = result.model_dump_json()
                record.result_at = _naive(now)
            return True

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
                created_at=_naive(now),
                expires_at=_naive(now + timedelta(days=days)),
            )
            session.add(record)
            session.flush()
            info = TokenInfo(record.id, _aware(record.created_at), _aware(record.expires_at))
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
            if record.expires_at <= _naive(now):
                return None
            return record.user_id

    def list_tokens(self, user_id: int, now: datetime | None = None) -> list[TokenInfo]:
        moment = _naive(now or datetime.now(UTC))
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
            return [TokenInfo(r.id, _aware(r.created_at), _aware(r.expires_at)) for r in rows]

    def revoke_token(self, token_id: int, user_id: int, now: datetime) -> bool:
        with self._storage.session() as session:
            record = session.get(MaintenanceTokenRecord, token_id)
            if record is None or record.user_id != user_id or record.revoked_at is not None:
                return False
            record.revoked_at = _naive(now)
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
    ) -> None:
        with self._storage.session() as session:
            session.add(
                MaintenanceAuditRecord(
                    at=_naive(now),
                    person=person[:255],
                    apartment_id=apartment_id[:128],
                    grant_id=grant_id,
                    tool=tool[:32],
                    status=status[:32],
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
                AuditEntry(_aware(r.at), r.person, r.apartment_id, r.grant_id, r.tool, r.status)
                for r in rows
            ]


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
]
