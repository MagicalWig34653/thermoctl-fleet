"""The "Wartungszugang" page (specification section 7, "Maintenance access"):
grants per gateway and the personal MCP tokens for thermoctl-fleet-mcp.

Registered on the `/ui` router of `fleet.ui_routes` (imported at the bottom of
that module). Every route needs `Permission.MAINTENANCE_MCP`.

- **Grant:** one gateway, a reason, up to 24 hours (default 8; the restricted
  shell and the control probe up to 1 hour, default 1 -- an empty duration takes the kind's
  default, so the form's defaults never run into the limit). The grant is
  signed by the separate signer (`fleet.maintenance_signer`); without it, no
  grant is issued at all (503) -- the web service holds no signing key.
- **MCP token:** shown exactly once, only after a fresh TOTP code (replay
  guard shared with the login), valid 30 days, revocable. It opens the MCP
  endpoint only, never the UI or the device endpoints.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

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
from fleet.storage import Storage, UiUserRecord, get_storage
from fleet.totp_crypto import TotpDecryptionError, TotpKeyError, decrypt_totp_secret
from fleet.ui_auth import (
    AuthenticatedUiSession,
    lockout_duration_s,
    lockout_threshold,
    lockout_window_s,
    require_permission,
    totp_key,
    verify_totp,
)
from fleet.ui_format import format_local_datetime
from fleet.ui_routes import router, templates
from protocol.maintenance import (
    DEFAULT_GRANT_DURATION,
    MAX_FIX_GRANT_DURATION,
    MAX_GRANT_DURATION,
    MAX_SHELL_GRANT_DURATION,
    MaintenanceTool,
    RejectionReason,
    ToolClass,
)

logger = logging.getLogger(__name__)

_NEEDS_MAINTENANCE = Depends(require_permission(Permission.MAINTENANCE_MCP))
_PAGE = "/ui/maintenance"
_AUDIT_ROWS = 30
_LOCKED = "Das Konto ist vorübergehend gesperrt. Kein Zugangsschlüssel erstellt."

# The audit stores the internal values (tool names, MCP status, the agent's
# RejectionReason); people read these. Unknown values are shown as they are.
_TOOL_LABELS = {
    "grant": "Freigabe",
    MaintenanceTool.SYSTEM_STATUS: "Systemzustand",
    MaintenanceTool.SERVICES: "Dienste",
    MaintenanceTool.NETWORK: "Netzwerk",
    MaintenanceTool.ZIGBEE: "Zigbee",
    MaintenanceTool.LOGS: "Systemprotokoll",
    MaintenanceTool.CONNECTIVITY_CHECK: "Verbindungstest",
    MaintenanceTool.SELF_TEST: "Selbsttest",
    MaintenanceTool.SHELL: "Befehle ausführen",
    MaintenanceTool.CONTROL_PROBE: "Stellprobe",
    MaintenanceTool.CONTROL_PROBE_STATUS: "Stellprobe: Zustand",
}
# thermoctl's refusal of a control probe, audited as `probe_<code>`.
_PROBE_REFUSAL_LABELS = {
    "trockenlauf": "Basisstation im Probebetrieb",
    "unbekannter_ausgang": "unbekannter Ausgang",
    "probe_laeuft": "es läuft schon eine Stellprobe",
    "pause": "Pause nach der letzten Stellprobe",
    "notbetrieb": "Raum im Notbetrieb",
    "keine_entscheidung": "noch keine Regelentscheidung",
    "bereits_an": "Ausgang heizt schon",
    "mindestdauer": "Mindestschaltdauer",
}
_GRANT_KINDS = {
    "maintenance": "Ansehen und Prüfen",
    "probe": "Ansehen, Prüfen und Stellprobe",
    "shell": "Befehle ausführen",
}
_STATUS_LABELS = {
    "ok": "Ausgeführt",
    "no_grant": "Abgewiesen: keine Freigabe",
    "timeout": "Keine Antwort von der Basisstation",
    # Not "15 s": near the grant's end the agent's limit is shorter, and a command
    # that floods or keeps the output open is stopped the same way.
    "command_timeout": "Abgebrochen: Zeitlimit erreicht",
}
_GRANT_STATUS_LABELS = {"created": "Freigabe erteilt", "revoked": "Freigabe widerrufen"}
_REJECTION_LABELS = {
    RejectionReason.NOT_CONFIGURED: "Wartung dort nicht eingerichtet",
    RejectionReason.BAD_SIGNATURE: "Signatur ungültig",
    RejectionReason.WRONG_GATEWAY: "Freigabe für eine andere Basisstation",
    RejectionReason.CLOCK_IMPLAUSIBLE: "Uhrzeit der Basisstation unplausibel",
    RejectionReason.NOT_YET_VALID: "Freigabe noch nicht gültig",
    RejectionReason.EXPIRED: "Freigabe abgelaufen",
    RejectionReason.REVOKED: "Freigabe widerrufen",
    RejectionReason.CLASS_NOT_GRANTED: "Werkzeug nicht freigegeben",
    RejectionReason.REQUEST_EXPIRED: "Anfrage kam zu spät an",
    RejectionReason.DUPLICATE: "Anfrage doppelt",
    RejectionReason.NO_LOCAL_LOG: "lokales Protokoll nicht schreibbar",
    RejectionReason.TOOL_FAILED: "Werkzeug fehlgeschlagen",
}


def _status_label(tool: str, status: str) -> str:
    if tool == "grant":
        return _GRANT_STATUS_LABELS.get(status, status)
    if tool == MaintenanceTool.CONTROL_PROBE:
        if status == "ok":
            return "Gestartet, höchstens 5 Minuten"
        code = status.removeprefix("probe_")
        if status.startswith("probe_") and code in _PROBE_REFUSAL_LABELS:
            return "Von thermoctl abgelehnt: " + _PROBE_REFUSAL_LABELS[code]
    if status in _STATUS_LABELS:
        return _STATUS_LABELS[status]
    if status in _REJECTION_LABELS:
        return "Von der Basisstation abgelehnt: " + _REJECTION_LABELS[RejectionReason(status)]
    return status


def _exit_label(status: str, exit_code: int | None) -> str:
    """The shell's exit code with its meaning: a command can run ("Ausgeführt")
    and still report an error -- that is not a contradiction once it says so."""

    if exit_code is None:
        return ""
    if status == "command_timeout":
        return f"{exit_code} · abgebrochen"
    return f"{exit_code} · ohne Fehler" if exit_code == 0 else f"{exit_code} · Befehl meldet Fehler"


# Who can fix a missing signer: not the person in front of this page. One text
# for the page's hint and the refusal.
_SIGNER_SETUP = (
    "Wer den Fleet-Server betreibt, richtet ihn ein. Die Schritte stehen im "
    "Betriebshandbuch unter „Signierdienst einrichten“."
)
_SIGNER_MISSING = (
    "Der Signierdienst ist nicht eingerichtet. Ohne ihn wird keine Freigabe erteilt. "
    + _SIGNER_SETUP
)


def _created_notice(
    grants: list[dict[str, Any]], created: str | None, username: str
) -> dict[str, Any] | None:
    """The grant this person just issued (marks its row) and how many equal ones
    of theirs are still active -- a colleague's grant is not theirs to call
    superfluous, and someone else's grant id is not announced as their own."""

    new = next(
        (g for g in grants if created and g["grant_id"] == created and g["username"] == username),
        None,
    )
    if new is None:
        return None
    same = [
        g
        for g in grants
        if g is not new
        and g["username"] == username
        and g["apartment_id"] == new["apartment_id"]
        and g["kind"] == new["kind"]
    ]
    return {"grant": new, "same": len(same)}


def _render(
    request: Request,
    authenticated: AuthenticatedUiSession,
    storage: Storage,
    *,
    error: str | None = None,
    created: str | None = None,
    grant_form: dict[str, str] | None = None,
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
            "kind": _GRANT_KINDS[
                "shell"
                if ToolClass.SHELL in g.classes
                else "probe"
                if ToolClass.FIX in g.classes
                else "maintenance"
            ],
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
            "tool": _TOOL_LABELS.get(e.tool, e.tool),
            "status": _status_label(e.tool, e.status),
            "command": e.command,
            "exit": _exit_label(e.status, e.exit_code),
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
            "created": _created_notice(grants, created, authenticated.user.username),
            "signer_setup": _SIGNER_SETUP,
            "tokens": tokens,
            "audit": audit,
            "error": error,
            # The grant form as sent, with the refusal and the field it is about.
            "grant_form": grant_form or {"kind": "maintenance"},
            "new_token": new_token,
            "new_token_expires": (
                format_local_datetime(new_token_info.expires_at) if new_token_info else None
            ),
            "mcp_url": str(request.base_url).rstrip("/") + "/mcp/maintenance",
            "default_hours": _hours(DEFAULT_GRANT_DURATION),
            "max_hours": _hours(MAX_GRANT_DURATION),
            "max_shell_hours": _hours(MAX_SHELL_GRANT_DURATION),
            "max_probe_hours": _hours(MAX_FIX_GRANT_DURATION),
            "signer_ready": signer_ready,
        },
        status_code=status_code,
    )
    return response


def _hours(duration: timedelta) -> int:
    return int(duration.total_seconds() // 3600)


@router.get("/maintenance", response_class=HTMLResponse)
def maintenance_page(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    signer: GrantSigner | None = Depends(get_grant_signer),  # noqa: B008
    erteilt: str = "",
) -> HTMLResponse:
    return _render(
        request, authenticated, storage, created=erteilt, signer_ready=signer is not None
    )


def _second_factor_error(
    storage: Storage, user: UiUserRecord, totp_code: str, now: datetime
) -> str | None:
    """Checks and consumes a fresh code like a login does (`record_ui_login_success`),
    so a code seen once cannot be used again. `None` means confirmed."""

    # Imported here: `fleet.ui_account` imports this module's neighbours.
    from fleet.ui_account import release_confirmation, reserve_confirmation

    failure = "Der Code aus der Authenticator-App stimmt nicht."
    try:
        secret = decrypt_totp_secret(user.totp_secret, user.id, totp_key())
    except (TotpKeyError, TotpDecryptionError):
        logger.exception("Could not decrypt TOTP secret for user %r.", user.username)
        return failure
    if is_account_locked(user, now):
        return _LOCKED
    # Reserved before the code is checked, so that attempts sent at once are counted too.
    if not reserve_confirmation(storage, user.id, now):
        return "Zu viele Versuche. Warten Sie kurz und versuchen Sie es erneut."
    step = verify_totp(secret, totp_code.strip(), now, user.last_totp_step)
    if step is None:
        # Counts against the same account lockout as the login: a stolen session
        # cannot try codes without limit.
        storage.record_ui_login_failure(
            user.id, now, lockout_threshold(), lockout_window_s(), lockout_duration_s()
        )
        return failure
    if not storage.record_ui_login_success(user.id, step):
        return failure
    release_confirmation(storage, user.id, now)
    return None


@router.post("/maintenance/grants")
def maintenance_grant_create(
    request: Request,
    apartment_id: str = Form(...),
    reason: str = Form(""),
    hours: str = Form(""),
    kind: str = Form("maintenance"),
    totp_code: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
    signer: GrantSigner | None = Depends(get_grant_signer),  # noqa: B008
) -> Response:

    def _error(message: str, status_code: int = 400, field: str | None = None) -> HTMLResponse:
        # Everything as sent, so a refusal never silently changes or empties
        # the form; the message goes to the form (and the field), not the top.
        form = {
            "apartment_id": apartment_id,
            "kind": kind,
            "reason": reason,
            "hours": hours,
            "error": message,
            "field": field or "",
        }
        return _render(
            request,
            authenticated,
            storage,
            grant_form=form,
            status_code=status_code,
            signer_ready=signer is not None,
        )

    if signer is None:
        # First: no correction of the form would help without the signer.
        return _error(_SIGNER_MISSING, 503)
    if kind not in _GRANT_KINDS:
        return _error("Unbekannte Art der Freigabe.")
    shell = kind == "shell"
    probe = kind == "probe"
    if not hours.strip():
        # Empty: the kind's own default -- one prefilled number cannot fit all.
        default = {
            "shell": MAX_SHELL_GRANT_DURATION,
            "probe": MAX_FIX_GRANT_DURATION,
        }.get(kind, DEFAULT_GRANT_DURATION)
        duration_hours = default.total_seconds() / 3600
    else:
        try:
            duration_hours = float(hours.replace(",", "."))
        except ValueError:
            return _error(
                "Bitte die Dauer als Zahl in Stunden angeben, z. B. 1 oder 0,5.", field="hours"
            )
    now = datetime.now(UTC)

    def confirm() -> None:
        problem = _second_factor_error(storage, authenticated.user, totp_code, now)
        if problem is not None:
            raise GrantError(problem, "totp_code")

    try:
        grant = MaintenanceStore(storage).create_grant(
            signer,
            apartment_id=apartment_id,
            user_id=authenticated.user.id,
            username=authenticated.user.username,
            reason=reason,
            hours=duration_hours,
            now=now,
            shell=shell,
            probe=probe,
            confirm=confirm,
        )
    except GrantError as error:
        return _error(str(error), field=error.field)
    except SignerRefused:
        run_grants = "Freigaben für „Befehle ausführen“"
        return _error(
            "Der Signierdienst hat abgelehnt: In der letzten Stunde wurden schon so viele "
            f"{'Stellproben-Freigaben' if probe else run_grants} erteilt, wie er zulässt. "
            "Später erneut versuchen.",
            429,
        )
    except SignerUnavailable:
        logger.exception("Maintenance signer refused or unreachable.")
        return _error("Der Signierdienst ist nicht erreichbar. Keine Freigabe erteilt.", 503)
    # At the list that now shows -- and marks -- the new grant.
    return RedirectResponse(
        f"{_PAGE}?erteilt={quote(grant.grant_id, safe='')}#grants-heading", status_code=303
    )


@router.post("/maintenance/grants/{grant_id}/revoke")
def maintenance_grant_revoke(
    grant_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    if not MaintenanceStore(storage).revoke_grant(
        grant_id, authenticated.user.username, datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail="Unbekannte oder bereits beendete Freigabe.")
    return RedirectResponse(_PAGE, status_code=303)


@router.post("/maintenance/tokens", response_class=HTMLResponse)
def maintenance_token_create(
    request: Request,
    totp_code: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    """A fresh second factor for every token."""

    now = datetime.now(UTC)
    user = authenticated.user
    problem = _second_factor_error(storage, user, totp_code, now)
    if problem is not None:
        if problem != _LOCKED:
            problem += " Kein Zugangsschlüssel erstellt."
        return _render(request, authenticated, storage, error=problem, status_code=400)
    raw, info = MaintenanceStore(storage).create_token(user.id, now)
    return _render(request, authenticated, storage, new_token=raw, new_token_info=info)


@router.post("/maintenance/tokens/{token_id}/revoke")
def maintenance_token_revoke(
    token_id: int,
    authenticated: AuthenticatedUiSession = _NEEDS_MAINTENANCE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    if not MaintenanceStore(storage).revoke_token(
        token_id, authenticated.user.id, datetime.now(UTC)
    ):
        raise HTTPException(status_code=404, detail="Unbekannter Zugangsschlüssel.")
    return RedirectResponse(_PAGE, status_code=303)
