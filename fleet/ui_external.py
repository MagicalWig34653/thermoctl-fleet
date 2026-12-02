""" "Externe Instanzen" -- external thermoctl instances in the fleet UI (card
6ADE9278, step 1).

A landlord creates an instance (a name) and gets a one-time pairing code that
the owner enters in the add-on; afterwards the list shows version, state, number
of rooms and the last report. `fleet.external_api` is the instance's side.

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

from fleet.external_api import pairing_code_hash
from fleet.permissions import Permission
from fleet.storage import ExternalInstanceRecord, Storage, get_storage
from fleet.ui_auth import AuthenticatedUiSession, check_csrf, has_permission, require_permission
from fleet.ui_format import format_local_datetime
from fleet.ui_house import _relative_duration
from fleet.ui_routes import router, templates
from protocol.external import (
    PAIRING_CODE_ALPHABET,
    PAIRING_CODE_LENGTH,
    ExternalHealth,
    ExternalPlatform,
    format_pairing_code,
)

_NEEDS_VIEW = Depends(require_permission(Permission.VIEW))
_NEEDS_MANAGE = Depends(require_permission(Permission.INVENTORY_MANAGE))

PAIRING_CODE_LIFETIME = timedelta(hours=24)
MAX_NAME_LENGTH = 100  # mirrors migration 0021
_STALE_AFTER_ENV = "FLEET_EXTERNAL_STALE_AFTER_S"
_DEFAULT_STALE_AFTER_S = 20 * 60.0  # four missed reports at the 5-minute rhythm
_MAX_ID = 2**31 - 1
_InstanceIdPath = Annotated[int, Path(ge=1, le=_MAX_ID)]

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
    can_end: bool


def generate_pairing_code() -> str:
    """12 symbols from `PAIRING_CODE_ALPHABET`, `secrets` only."""

    return "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))


def _stale_after() -> timedelta:
    return timedelta(seconds=float(os.environ.get(_STALE_AFTER_ENV, _DEFAULT_STALE_AFTER_S)))


def _rooms_text(count: int | None) -> str:
    if count is None:
        return "–"
    return f"{count} Raum" if count == 1 else f"{count} Räume"


def build_row(record: ExternalInstanceRecord, now: datetime) -> ExternalRow:
    naive_now = now.astimezone(UTC).replace(tzinfo=None)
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
    elif record.last_seen_at is not None and naive_now - record.last_seen_at > _stale_after():
        status, badge = (
            f"Keine Meldung seit {_relative_duration(naive_now, record.last_seen_at)}",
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
            f"vor {_relative_duration(naive_now, record.last_seen_at)}"
            if record.last_seen_at
            else "–"
        ),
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
    rows = [build_row(record, now) for record in storage.list_external_instances()]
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
) -> Response:
    _check(authenticated, csrf_token)
    if storage.get_external_instance(instance_id) is None:
        raise HTTPException(status_code=404, detail="Instanz nicht gefunden.")
    # Already ended is fine: the page shows the same end state either way.
    storage.end_external_instance(instance_id, ended_by="landlord", now=datetime.now(UTC))
    return RedirectResponse(url="/ui/external", status_code=303)
