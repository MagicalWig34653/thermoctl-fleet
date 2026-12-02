"""`/v1/external/*`: the outgoing API of external thermoctl instances (card
6ADE9278, step 1; wire shapes in `protocol.external`).

Three endpoints, all initiated by the instance (works behind NAT):

- `POST /v1/external/pair` -- spends the one-time pairing code and returns the
  token. Every failure is one uniform `400`; per-IP throttle first, before any
  lookup (same reasoning as `POST /v1/registration`).
- `POST /v1/external/status` -- the periodic report (version, platform, health,
  number of rooms), authenticated by the token.
- `POST /v1/external/unpair` -- the owner ends the connection from the instance.

**A separate token namespace.** The token is looked up in `external_instances`
only; an apartment token never matches here and vice versa. There is no
endpoint that hands anything *to* an external instance: no commands, no desired
state, no backups to fetch -- the fleet can only look (the instance stays with
its owner).
"""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from fleet.auth import extract_bearer_token
from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.storage import ExternalInstanceRecord, Storage, get_storage, hash_token
from fleet.ui_auth import resolve_client_ip
from fleet.upload_streaming import (
    AGE_PLAUSIBILITY_PREFIX_BYTES,
    looks_like_an_age_file,
    stream_upload_body,
)
from protocol.backups import AGE_HEADER_MAGIC, MAX_BACKUP_UPLOAD_BYTES, BackupKind
from protocol.external import (
    ExternalBackupAccepted,
    ExternalBackupRequestState,
    ExternalPairAccepted,
    ExternalPairRequest,
    ExternalStatusReport,
)

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}
_THROTTLE_PURPOSE_EXTERNAL_PAIR = "external_pair"
_CONTENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def blob_owner(instance_id: int) -> str:
    """Directory of an instance's blobs under the backup root. The metadata lives in
    its own table (`external_backups`), so this never collides with an apartment."""

    return f"external-{instance_id}"


def end_instance_and_remove_backups(
    storage: Storage,
    blob_storage: BackupBlobStorage,
    instance_id: int,
    *,
    ended_by: str,
    now: datetime,
) -> bool:
    """Ends the connection and deletes the instance's backups (rows first, then
    blobs). The one place both ends (owner `unpair`, landlord revoke) go through."""

    ended = storage.end_external_instance(instance_id, ended_by=ended_by, now=now)
    ids = [summary.backup_id for summary in storage.list_external_backups(instance_id)]
    for storage_path in storage.delete_external_backups(ids):
        blob_storage.delete(storage_path)
    return ended


def pairing_code_hash(canonical_code: str) -> str:
    return hash_token(canonical_code)


def _pairing_failure() -> HTTPException:
    """The one answer for an unknown, expired, spent or ended code."""

    return HTTPException(status_code=400, detail="Pairing failed.", headers=_NO_STORE)


def _not_authorized() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail="Not authorized.",
        headers={**_NO_STORE, "WWW-Authenticate": "Bearer"},
    )


def require_external_instance(
    authorization: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> ExternalInstanceRecord:
    token = extract_bearer_token(authorization)
    record = storage.get_external_instance_by_token_hash(hash_token(token))
    if record is None:
        raise _not_authorized()
    return record


@router.post("/v1/external/pair", status_code=201, response_model=ExternalPairAccepted)
def pair_external_instance(
    payload: ExternalPairRequest,
    request: Request,
    response: Response,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> ExternalPairAccepted:
    response.headers.update(_NO_STORE)
    # Imported late: `fleet.app` includes this router, and the throttle
    # helpers live there next to the registration endpoints they belong to.
    from fleet.app import _enforce_registration_throttle

    ip = resolve_client_ip(request)
    now = datetime.now(UTC)
    _enforce_registration_throttle(storage, ip, _THROTTLE_PURPOSE_EXTERNAL_PAIR, now)
    token = secrets.token_urlsafe(32)
    record = storage.pair_external_instance(
        pairing_code_hash(payload.pairing_code),
        hash_token(token),
        thermoctl_version=payload.thermoctl_version,
        platform=payload.platform.value,
        now=now,
    )
    if record is None:
        raise _pairing_failure()
    storage.release_registration_throttle(ip, _THROTTLE_PURPOSE_EXTERNAL_PAIR, now)
    return ExternalPairAccepted(instance_id=record.id, token=token)


@router.post("/v1/external/status", status_code=204)
def receive_external_status(
    report: ExternalStatusReport,
    instance: ExternalInstanceRecord = Depends(require_external_instance),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    stored = storage.record_external_status(
        instance.id,
        thermoctl_version=report.thermoctl_version,
        platform=report.platform.value,
        health=report.health.value,
        room_count=report.room_count,
        now=datetime.now(UTC),
    )
    if not stored:  # ended between the token lookup and the write
        raise _not_authorized()
    return Response(status_code=204, headers=_NO_STORE)


@router.post("/v1/external/unpair", status_code=204)
def unpair_external_instance(
    instance: ExternalInstanceRecord = Depends(require_external_instance),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    backup_storage: BackupBlobStorage = Depends(get_backup_storage),  # noqa: B008
) -> Response:
    end_instance_and_remove_backups(
        storage, backup_storage, instance.id, ended_by="owner", now=datetime.now(UTC)
    )
    return Response(status_code=204, headers=_NO_STORE)


@router.get("/v1/external/backups/request", response_model=ExternalBackupRequestState)
def external_backup_requested(
    response: Response,
    instance: ExternalInstanceRecord = Depends(require_external_instance),  # noqa: B008
) -> ExternalBackupRequestState:
    response.headers.update(_NO_STORE)
    return ExternalBackupRequestState(requested=instance.backup_requested_at is not None)


@router.post("/v1/external/backups", status_code=201, response_model=ExternalBackupAccepted)
async def upload_external_backup(
    request: Request,
    response: Response,
    content_hash: str,
    instance: ExternalInstanceRecord = Depends(require_external_instance),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    backup_storage: BackupBlobStorage = Depends(get_backup_storage),  # noqa: B008
) -> ExternalBackupAccepted:
    """One encrypted backup, streamed to disk. Checked in order: the claimed hash
    is well-formed, a declared `Content-Length` over the cap is refused before a
    byte is read, the running total is capped while streaming, the body is not
    empty, its SHA-256 matches the claim, and it **looks like an age file**
    (header plus a recipient stanza -- never a decrypt attempt, the fleet holds no
    key). Anything else is removed again; nothing half-written stays."""

    response.headers.update(_NO_STORE)
    normalized_hash = content_hash.lower()
    if not _CONTENT_HASH_PATTERN.fullmatch(normalized_hash):
        raise HTTPException(
            status_code=400, detail="content_hash must be 64 hex characters (SHA-256)."
        )
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            too_large = int(declared_length) > MAX_BACKUP_UPLOAD_BYTES
        except ValueError:
            too_large = False  # the streaming cap below is the real check
        if too_large:
            raise HTTPException(
                status_code=413, detail=f"Backup upload exceeds {MAX_BACKUP_UPLOAD_BYTES} bytes."
            )

    pending = backup_storage.begin_upload(blob_owner(instance.id), BackupKind.OPERATIONAL_DATA)
    try:
        total_bytes, actual_hash = await stream_upload_body(
            request.stream(), pending, MAX_BACKUP_UPLOAD_BYTES, what="Backup upload"
        )
    except BaseException:
        pending.abort()
        raise
    if total_bytes == 0:
        pending.abort()
        raise HTTPException(status_code=400, detail="Backup upload is empty.")
    if not hmac.compare_digest(actual_hash, normalized_hash):
        pending.abort()
        raise HTTPException(
            status_code=400, detail="content_hash does not match the received body."
        )
    with pending.temp_path.open("rb") as handle:
        prefix = handle.read(AGE_PLAUSIBILITY_PREFIX_BYTES)
    if not looks_like_an_age_file(prefix):
        pending.abort()
        raise HTTPException(
            status_code=422,
            detail=(
                f"Backup is not an age file (missing the {AGE_HEADER_MAGIC!r} header and a "
                "recipient stanza) -- refusing to store unencrypted data."
            ),
        )

    storage_path = pending.finalize()
    try:
        summary = storage.create_external_backup_record(
            instance.id,
            size_bytes=total_bytes,
            content_hash=actual_hash,
            storage_path=storage_path,
            now=datetime.now(UTC),
        )
    except ValueError as error:  # ended between the token lookup and the write
        backup_storage.delete(storage_path)
        raise _not_authorized() from error
    except Exception:  # pragma: no cover -- storage failure, blob must not be orphaned
        backup_storage.delete(storage_path)
        raise
    return ExternalBackupAccepted(
        id=summary.backup_id,
        received_at=summary.created_at,
        size_bytes=summary.size_bytes,
        content_hash=summary.content_hash,
    )
