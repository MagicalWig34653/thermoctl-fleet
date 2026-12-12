""" "Externe Instanzen" -- external thermoctl instances in the fleet UI (card
6ADE9278, step 1).

A landlord creates an instance (a name) and gets a one-time pairing code that
the owner enters in the add-on; afterwards the list shows version, state, number
of rooms and the last report. `fleet.external_api` is the instance's side.

Step 2 adds the backups of an instance: `/ui/external/{id}/backups` lists them (metadata
only, `view`), "Backup jetzt" sets a flag the instance can read, and the ciphertext
download (the owner decrypts it with the key only they hold) -- both behind
`backups.manage`. The fleet cannot read a backup.

Registered on the `/ui` router of `fleet.ui_routes` (imported at the bottom of
that module), so the route-coverage test sees every route here. Viewing needs
`view`; creating and ending a connection need `inventory.manage` (the same
permission as the other "what is connected to the fleet" changes). The page
only displays: no route here sends anything to an instance.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, Form, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.external_api import end_instance_and_remove_backups, pairing_code_hash
from fleet.permissions import Permission
from fleet.server_settings import (
    BACKUP_STALE,
    DEFAULT_BACKUP_STALE,
    DEFAULT_EXTERNAL_STALE,
    EXTERNAL_STALE,
    read_settings,
)
from fleet.storage import ExternalInstanceRecord, Storage, get_storage
from fleet.ui_auth import AuthenticatedUiSession, check_csrf, has_permission, require_permission
from fleet.ui_format import format_local_datetime, naive_utc, relative_duration
from fleet.ui_routes import router, templates
from fleet.ui_users_routes import MAX_ID
from protocol.external import (
    PAIRING_CODE_ALPHABET,
    PAIRING_CODE_LENGTH,
    ExternalHealth,
    ExternalPlatform,
    format_pairing_code,
)

_NEEDS_VIEW = Depends(require_permission(Permission.VIEW))
_NEEDS_MANAGE = Depends(require_permission(Permission.INVENTORY_MANAGE))
_NEEDS_BACKUPS = Depends(require_permission(Permission.BACKUPS_MANAGE))

PAIRING_CODE_LIFETIME = timedelta(hours=24)
MAX_NAME_LENGTH = 100  # mirrors migration 0021
_InstanceIdPath = Annotated[int, Path(ge=1, le=MAX_ID)]

_PLATFORM_LABELS = {
    ExternalPlatform.HOME_ASSISTANT.value: "Home Assistant",
    ExternalPlatform.STANDALONE.value: "Eigenständig",
}
_HEALTH_LABELS = {
    ExternalHealth.OK.value: ("In Ordnung", ""),
    ExternalHealth.DEGRADED.value: ("Eingeschränkt", "warn"),
    ExternalHealth.FAULT.value: ("Störung", "error"),
}


@dataclass(frozen=True)
class ExternalRow:
    id: int
    name: str
    status: str
    badge: str  # "", "warn", "error" or "gray" -- the CSS modifier
    detail: str
    version: str
    platform: str
    rooms: str
    last_seen: str
    backup: str
    backup_badge: str  # same CSS modifiers as `badge`
    can_end: bool


def generate_pairing_code() -> str:
    """12 symbols from `PAIRING_CODE_ALPHABET`, `secrets` only."""

    return "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))


def _backup_cell(
    record: ExternalInstanceRecord, latest: datetime | None, naive_now: datetime,
    backup_stale_after: timedelta
) -> tuple[str, str]:
    """`(text, badge)` of the "Backup" cell. Only a paired, active instance can have
    a backup state; an open request wins over the age so the landlord sees that the
    button was pressed."""

    if record.ended_at is not None or record.token_hash is None:
        return "–", ""
    if record.backup_requested_at is not None:
        return "Backup angefordert", "warn"
    if latest is None:
        return "Noch kein Backup", "gray"
    age = relative_duration(naive_now, latest)
    if naive_now - latest > backup_stale_after:
        return f"Backup überfällig (vor {age})", "warn"
    return f"vor {age}", ""


def _rooms_text(count: int | None) -> str:
    if count is None:
        return "–"
    return f"{count} Raum" if count == 1 else f"{count} Räume"


def build_row(
    record: ExternalInstanceRecord, now: datetime, latest_backup_at: datetime | None = None,
    *, stale_after: timedelta | None = None, backup_stale_after: timedelta | None = None,
) -> ExternalRow:
    """`latest_backup_at` is aware UTC (as `Storage.latest_external_backup_at_by_instance`
    returns it)."""

    naive_now = naive_utc(now)
    latest = naive_utc(latest_backup_at) if latest_backup_at else None
    if stale_after is None:
        stale_after = timedelta(
            seconds=float(os.environ.get(EXTERNAL_STALE, DEFAULT_EXTERNAL_STALE))
        )
    if backup_stale_after is None:
        backup_stale_after = timedelta(
            seconds=float(os.environ.get(BACKUP_STALE, DEFAULT_BACKUP_STALE))
        )
    backup, backup_badge = _backup_cell(record, latest, naive_now, backup_stale_after)
    detail = ""
    if record.ended_at is not None:
        who = "Vom Besitzer" if record.ended_by == "owner" else "Von Ihnen"
        status, badge = "Getrennt", "gray"
        detail = f"{who} getrennt am {format_local_datetime(record.ended_at)}"
    elif record.token_hash is None:
        expires = record.pairing_expires_at
        if expires is not None and expires >= naive_now:
            status, badge = "Wartet auf Kopplung", "warn"
            detail = f"Code gültig bis {format_local_datetime(expires)}"
        else:
            status, badge = "Code abgelaufen", "gray"
            detail = "Trennen und neu registrieren, um einen neuen Code zu erhalten."
    elif record.health is None:
        status, badge = "Gekoppelt", ""
        detail = "Noch keine Statusmeldung."
    elif record.last_seen_at is not None and naive_now - record.last_seen_at > stale_after:
        status, badge = (
            f"Keine Meldung seit {relative_duration(naive_now, record.last_seen_at)}",
            "warn",
        )
    else:
        status, badge = _HEALTH_LABELS.get(record.health, (record.health, "gray"))
    return ExternalRow(
        id=record.id,
        name=record.name,
        status=status,
        badge=badge,
        detail=detail,
        version=record.thermoctl_version or "–",
        platform=_PLATFORM_LABELS.get(record.platform or "", "–"),
        rooms=_rooms_text(record.room_count),
        last_seen=(
            f"vor {relative_duration(naive_now, record.last_seen_at)}"
            if record.last_seen_at
            else "–"
        ),
        backup=backup,
        backup_badge=backup_badge,
        can_end=record.ended_at is None,
    )


def _render(
    request: Request,
    template: str,
    authenticated: AuthenticatedUiSession,
    context: dict[str, Any],
    status_code: int = 200,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        template,
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "can_manage": has_permission(authenticated, Permission.INVENTORY_MANAGE),
            **context,
        },
        status_code=status_code,
    )
    # Pairing codes and connection state: never cached.
    response.headers["Cache-Control"] = "no-store"
    return response


def _status_limits(storage: Storage) -> tuple[timedelta, timedelta]:
    values = read_settings(storage, EXTERNAL_STALE, BACKUP_STALE)
    return (
        timedelta(seconds=float(values[EXTERNAL_STALE])),
        timedelta(seconds=float(values[BACKUP_STALE])),
    )


def _list_response(
    request: Request,
    storage: Storage,
    authenticated: AuthenticatedUiSession,
    *,
    error: str | None = None,
    name: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    now = datetime.now(UTC)
    latest = storage.latest_external_backup_at_by_instance()
    stale_after, backup_stale_after = _status_limits(storage)
    rows = [
        build_row(record, now, latest.get(record.id),
                  stale_after=stale_after, backup_stale_after=backup_stale_after)
        for record in storage.list_external_instances()
    ]
    return _render(
        request,
        "external.html",
        authenticated,
        {"rows": rows, "error": error, "name": name},
        status_code,
    )


def _check(authenticated: AuthenticatedUiSession, csrf_token: str) -> None:
    if not check_csrf(authenticated.session.csrf_token, csrf_token):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token.")


@router.get("/external", response_class=HTMLResponse)
def external_page(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    return _list_response(request, storage, authenticated)


@router.post("/external")
def external_create(
    request: Request,
    name: str = Form(""),
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    _check(authenticated, csrf_token)
    clean = name.strip()
    error = None
    if not clean:
        error = "Bitte einen Namen für die Instanz eingeben."
    elif len(clean) > MAX_NAME_LENGTH:
        error = f"Der Name darf höchstens {MAX_NAME_LENGTH} Zeichen lang sein."
    if error is not None:
        return _list_response(
            request, storage, authenticated, error=error, name=name, status_code=400
        )
    now = datetime.now(UTC)
    code = generate_pairing_code()
    record = storage.create_external_instance(
        name=clean,
        pairing_code_hash=pairing_code_hash(code),
        created_by=authenticated.user.id,
        created_at=now,
        expires_at=now + PAIRING_CODE_LIFETIME,
    )
    return _render(
        request,
        "external_created.html",
        authenticated,
        {
            "instance": record,
            "code": format_pairing_code(code),
            "expires_text": format_local_datetime(now + PAIRING_CODE_LIFETIME),
        },
    )


@router.post("/external/{instance_id}/revoke")
def external_revoke(
    instance_id: _InstanceIdPath,
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    backup_storage: BackupBlobStorage = Depends(get_backup_storage),  # noqa: B008
) -> Response:
    _check(authenticated, csrf_token)
    if storage.get_external_instance(instance_id) is None:
        raise HTTPException(status_code=404, detail="Instanz nicht gefunden.")
    # Already ended is fine: the page shows the same end state either way. Ending
    # also deletes the instance's backups (the owner's data does not stay behind).
    end_instance_and_remove_backups(
        storage, backup_storage, instance_id, ended_by="landlord", now=datetime.now(UTC)
    )
    return RedirectResponse(url="/ui/external", status_code=303)


@dataclass(frozen=True)
class BackupRow:
    id: str
    created: str
    age: str
    size: str
    hash_short: str


def _size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _require_instance(storage: Storage, instance_id: int) -> ExternalInstanceRecord:
    record = storage.get_external_instance(instance_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Instanz nicht gefunden.")
    return record


@router.get("/external/{instance_id}/backups", response_class=HTMLResponse)
def external_backups_page(
    request: Request,
    instance_id: _InstanceIdPath,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    record = _require_instance(storage, instance_id)
    now = datetime.now(UTC)
    summaries = storage.list_external_backups(instance_id)
    rows = [
        BackupRow(
            id=summary.backup_id,
            created=format_local_datetime(summary.created_at),
            age=f"vor {relative_duration(now, summary.created_at)}",
            size=_size_text(summary.size_bytes),
            hash_short=summary.content_hash[:12],
        )
        for summary in summaries
    ]
    stale_after, backup_stale_after = _status_limits(storage)
    row = build_row(
        record, now, summaries[0].created_at if summaries else None,
        stale_after=stale_after, backup_stale_after=backup_stale_after,
    )
    return _render(
        request,
        "external_backups.html",
        authenticated,
        {
            "instance": record,
            "row": row,
            "backups": rows,
            "can_backups": has_permission(authenticated, Permission.BACKUPS_MANAGE),
            "can_request": record.token_hash is not None and record.ended_at is None,
        },
    )


@router.post("/external/{instance_id}/backups/request")
def external_backup_request(
    instance_id: _InstanceIdPath,
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_BACKUPS,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    _check(authenticated, csrf_token)
    _require_instance(storage, instance_id)
    if not storage.request_external_backup(instance_id, datetime.now(UTC)):
        raise HTTPException(
            status_code=409, detail="Die Instanz ist nicht gekoppelt oder getrennt."
        )
    return RedirectResponse(url=f"/ui/external/{instance_id}/backups", status_code=303)


@router.get("/external/{instance_id}/backups/{backup_id}/download")
def external_backup_download(
    instance_id: _InstanceIdPath,
    backup_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_BACKUPS,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    backup_storage: BackupBlobStorage = Depends(get_backup_storage),  # noqa: B008
) -> Response:
    """The stored age file, byte for byte; decryptable only with the owner's key."""

    storage_path = storage.get_external_backup_storage_path(instance_id, backup_id)
    if storage_path is None:
        raise HTTPException(status_code=404, detail="Unbekanntes Backup.")
    try:
        content = backup_storage.read(storage_path)
    except FileNotFoundError as error:  # pragma: no cover -- row without blob, a storage fault
        raise HTTPException(status_code=404, detail="Backup-Datei fehlt.") from error
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="external-{instance_id}-{backup_id}.age"',
            "Cache-Control": "no-store",
        },
    )
