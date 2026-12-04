"""The "Wartungszugang" page (specification section 7, "Maintenance access"):
grants per gateway and the personal MCP tokens for thermoctl-fleet-mcp.

Registered on the `/ui` router of `fleet.ui_routes` (imported at the bottom of
that module). Every route needs `Permission.MAINTENANCE_MCP`.

- **Grant:** one gateway, a reason, 1 to 24 hours (default 8). The grant is
  signed by the separate signer (`fleet.maintenance_signer`); without it, no
  grant is issued at all (503) -- the web service holds no signing key.
- **MCP token:** shown exactly once, only after a fresh TOTP code (replay
  guard shared with the login), valid 30 days, revocable. It opens the MCP
  endpoint only, never the UI or the device endpoints.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from fleet.maintenance import (
    GrantError,
    MaintenanceStore,
    TokenInfo,
    get_grant_signer,
)
from fleet.maintenance_mcp import is_account_locked
from fleet.maintenance_signer import GrantSigner, SignerRefused, SignerUnavailable
from fleet.permissions import Permission
from fleet.storage import Storage, get_storage
from fleet.totp_crypto import TotpDecryptionError, TotpKeyError, decrypt_totp_secret
from fleet.ui_auth import (
    AuthenticatedUiSession,
    check_csrf,
    lockout_duration_s,
    lockout_threshold,
    lockout_window_s,
    require_permission,
    totp_key,
    verify_totp,
)
from fleet.ui_format import format_audit_result, format_audit_tool, format_local_datetime
from fleet.ui_routes import router, templates
from protocol.maintenance import (
    DEFAULT_GRANT_DURATION,
    MAX_GRANT_DURATION,
    MAX_SHELL_GRANT_DURATION,
    ToolClass,
)

logger = logging.getLogger(__name__)

_NEEDS_MAINTENANCE = Depends(require_permission(Permission.MAINTENANCE_MCP))
_PAGE = "/ui/maintenance"
_AUDIT_ROWS = 30
_LOCKED = "Das Konto ist vorübergehend gesperrt. Kein Token erstellt."


def _render(
    request: Request,
    authenticated: AuthenticatedUiSession,
    storage: Storage,
    *,
    error: str | None = None,
    new_token: str | None = None,
    new_token_info: TokenInfo | None = None,
    status_code: int = 200,
    signer_ready: bool = True,
) -> HTMLResponse:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    labels = {a.id: a.label for a in storage.list_apartments()}
    gateways = sorted(
        (a for a in storage.list_apartments() if a.state != "retired"), key=lambda a: a.id
    )
    grants = [
        {
            "grant_id": g.grant_id,
            "apartment_id": g.apartment_id,
            "label": labels.get(g.apartment_id, ""),
            "username": g.username,
            "reason": g.reason,
            "expires": format_local_datetime(g.expires_at),
            "shell": ToolClass.SHELL in g.classes,
        }
        for g in store.list_active_grants(now)
    ]
    tokens = [
        {
            "id": t.id,
            "created": format_local_datetime(t.created_at),
            "expires": format_local_datetime(t.expires_at),
        }
        for t in store.list_tokens(authenticated.user.id, now)
    ]
    audit = [
        {
            "at": format_local_datetime(e.at),
            "person": e.person,
            "apartment_id": e.apartment_id,
            "tool": format_audit_tool(e.tool),
            "status": format_audit_result(e.tool, e.status),
            "command": e.command,
            "exit_code": e.exit_code,
        }
        for e in store.list_audit(limit=_AUDIT_ROWS)
    ]
    response = templates.TemplateResponse(
        request,
        "maintenance.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "gateways": [{"id": a.id, "label": a.label} for a in gateways],
            "grants": grants,
            "tokens": tokens,
            "audit": audit,
            "error": error,
            "new_token": new_token,
            "new_token_expires": (
                format_local_datetime(new_token_info.expires_at) if new_token_info else None
            ),
            "mcp_url": str(request.base_url).rstrip("/") + "/mcp/maintenance",
            "default_hours": int(DEFAULT_GRANT_DURATION.total_seconds() // 3600),
            "max_hours": int(MAX_GRANT_DURATION.total_seconds() // 3600),
            "max_shell_hours": int(MAX_SHELL_GRANT_DURATION.total_seconds() // 3600),
            "signer_ready": signer_ready,
        },
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _require_csrf(authenticated: AuthenticatedUiSession, presented: str) -> None:
    if not check_csrf(authenticated.session.csrf_token, presented):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token.")


@router.get("/maintenance", response_class=HTMLResponse)
def maintenance_page(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    signer: GrantSigner | None = Depends(get_grant_signer),  # noqa: B008
) -> HTMLResponse:
    return _render(request, authenticated, storage, signer_ready=signer is not None)


@router.post("/maintenance/grants")
def maintenance_grant_create(
    request: Request,
    apartment_id: str = Form(...),
    reason: str = Form(""),
    hours: str = Form(...),
    kind: str = Form("maintenance"),
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
    signer: GrantSigner | None = Depends(get_grant_signer),  # noqa: B008
) -> Response:
    _require_csrf(authenticated, csrf_token)

    def _error(message: str, status_code: int = 400) -> HTMLResponse:
        return _render(
            request,
            authenticated,
            storage,
            error=message,
            status_code=status_code,
            signer_ready=signer is not None,
        )

    if kind not in ("maintenance", "shell"):
        return _error("Unbekannte Art der Freigabe.")
    try:
        duration_hours = float(hours.replace(",", "."))
    except ValueError:
        return _error("Bitte eine Dauer in Stunden angeben.")
    if signer is None:
        return _error(
            "Der Signierdienst ist nicht eingerichtet. Ohne ihn wird keine Freigabe erteilt.",
            503,
        )
    try:
        MaintenanceStore(storage).create_grant(
            signer,
            apartment_id=apartment_id,
            user_id=authenticated.user.id,
            username=authenticated.user.username,
            reason=reason,
            hours=duration_hours,
            now=datetime.now(UTC),
            shell=kind == "shell",
        )
    except GrantError as error:
        return _error(str(error))
    except SignerRefused:
        return _error(
            "Der Signierdienst hat abgelehnt: In der letzten Stunde wurden schon so viele "
            "Shell-Freigaben erteilt, wie er zulässt. Später erneut versuchen.",
            429,
        )
    except SignerUnavailable:
        logger.exception("Maintenance signer refused or unreachable.")
        return _error("Der Signierdienst ist nicht erreichbar. Keine Freigabe erteilt.", 503)
    return RedirectResponse(_PAGE, status_code=303)


@router.post("/maintenance/grants/{grant_id}/revoke")
def maintenance_grant_revoke(
    grant_id: str,
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    _require_csrf(authenticated, csrf_token)
    if not MaintenanceStore(storage).revoke_grant(
        grant_id, authenticated.user.username, datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail="Unbekannte oder bereits beendete Freigabe.")
    return RedirectResponse(_PAGE, status_code=303)


@router.post("/maintenance/tokens", response_class=HTMLResponse)
def maintenance_token_create(
    request: Request,
    totp_code: str = Form(...),
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    """A fresh second factor for every token: the TOTP step is consumed like a
    login (`record_ui_login_success`), so a code seen once cannot mint a token."""

    _require_csrf(authenticated, csrf_token)
    now = datetime.now(UTC)
    user = authenticated.user
    failure = "Der Code aus der Authenticator-App stimmt nicht. Kein Token erstellt."
    try:
        secret = decrypt_totp_secret(user.totp_secret, user.id, totp_key())
    except (TotpKeyError, TotpDecryptionError):
        logger.exception("Could not decrypt TOTP secret for user %r.", user.username)
        return _render(request, authenticated, storage, error=failure, status_code=400)
    if is_account_locked(user, now):
        return _render(request, authenticated, storage, error=_LOCKED, status_code=400)
    step = verify_totp(secret, totp_code.strip(), now, user.last_totp_step)
    if step is None:
        # Counts against the same account lockout as the login: a stolen session
        # cannot try codes without limit.
        storage.record_ui_login_failure(
            user.id, now, lockout_threshold(), lockout_window_s(), lockout_duration_s()
        )
        return _render(request, authenticated, storage, error=failure, status_code=400)
    if not storage.record_ui_login_success(user.id, step):
        return _render(request, authenticated, storage, error=failure, status_code=400)
    raw, info = MaintenanceStore(storage).create_token(user.id, now)
    return _render(request, authenticated, storage, new_token=raw, new_token_info=info)


@router.post("/maintenance/tokens/{token_id}/revoke")
def maintenance_token_revoke(
    token_id: int,
    csrf_token: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    _require_csrf(authenticated, csrf_token)
    if not MaintenanceStore(storage).revoke_token(
        token_id, authenticated.user.id, datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail="Unbekanntes Token.")
    return RedirectResponse(_PAGE, status_code=303)
