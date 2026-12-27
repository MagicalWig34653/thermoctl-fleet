"""Own-account routes. All credential changes are scoped to the current session."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from email.headerregistry import Address
from enum import StrEnum
from io import BytesIO
from typing import Annotated, NamedTuple

import segno
from fastapi import BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from fleet import webauthn_auth
from fleet.alarms import Notifier
from fleet.maintenance_mcp import is_account_locked
from fleet.storage import MANUAL_LOCK_UNTIL, Storage, UiUserRecord, get_storage, naive_utc
from fleet.totp_crypto import (
    TotpDecryptionError,
    TotpKeyError,
    decrypt_secret,
    decrypt_totp_secret,
    encrypt_secret,
    encrypt_totp_secret,
)
from fleet.ui_auth import (
    MIN_PASSWORD_LENGTH,
    AuthenticatedUiSession,
    _record_failure_and_maybe_notify,
    _verify_password,
    generate_totp_secret,
    hash_password,
    ip_throttle_duration_s,
    ip_throttle_threshold,
    ip_throttle_window_s,
    require_ui_user,
    session_idle_timeout_s,
    totp_key,
    totp_provisioning_uri,
    verify_totp,
    webauthn_begin_throttle_threshold,
)
from fleet.ui_format import format_local_datetime
from fleet.ui_routes import _clear_session_cookie, get_ui_notifiers, router, templates

logger = logging.getLogger(__name__)

_Account = Annotated[AuthenticatedUiSession, Depends(require_ui_user)]
_Db = Annotated[Storage, Depends(get_storage)]
_TOTP = Annotated[str, Form(max_length=12)]
_Password = Annotated[str, Form(max_length=1024)]
_Challenge = Annotated[int | None, Form(ge=1, le=2**31 - 1)]
_Assertion = Annotated[str, Form(max_length=16384)]
_Notifiers = Annotated[list[Notifier], Depends(get_ui_notifiers)]
_FRESH_FOR = timedelta(minutes=5)
_NOTICE = {
    "profile": ("Profil gespeichert.", "profil"),
    "confirmed": ("Identität bestätigt. Die Bestätigung gilt 5 Minuten.", "sicherheit"),
    "totp": ("Die Authenticator-App wurde neu eingerichtet.", "authenticator"),
    "cancelled": ("Einrichtung abgebrochen. Ihr bisheriger Code gilt weiter.", "authenticator"),
    "device": ("Das Gerät wurde abgemeldet.", "geraete"),
    "others": ("Alle anderen Geräte wurden abgemeldet.", "geraete"),
    "passkey_added": ("Passkey hinzugefügt.", "passkeys"),
    "passkey_removed": ("Passkey entfernt.", "passkeys"),
}


def recently_confirmed(account: AuthenticatedUiSession, now: datetime) -> bool:
    confirmed_at = account.session.reauthenticated_at
    return confirmed_at is not None and naive_utc(now) - _FRESH_FOR < confirmed_at


def _device(agent: str | None) -> str:
    if not agent:
        return "Unbekannter Browser"
    browser = "Browser"
    for marker, name in (
        ("Edg", "Edge"),
        ("Firefox", "Firefox"),
        ("FxiOS", "Firefox"),
        ("Chrome", "Chrome"),
        ("CriOS", "Chrome"),
        ("Safari", "Safari"),
    ):
        if marker in agent:
            browser = name
            break
    for marker, name in (
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("Macintosh", "Mac"),
        ("Linux", "Linux"),
    ):
        if marker in agent:
            return f"{browser} auf {name}"
    return browser


def _render(
    request: Request,
    account: AuthenticatedUiSession,
    database: Storage,
    *,
    notice: str = "",
    error: str = "",
    section: str = "",
    status: int = 200,
    confirm: bool = False,
) -> HTMLResponse:
    now = datetime.now(UTC)
    fresh = recently_confirmed(account, now)
    webauthn_enabled = webauthn_auth.is_configured(database)
    sessions = database.list_active_ui_sessions(account.user.id, now, session_idle_timeout_s())
    devices = [
        {
            "id": row.id,
            "current": row.id == account.session.id,
            "name": _device(row.user_agent),
            "last_seen": format_local_datetime(row.last_seen_at),
        }
        for row in sessions
    ]
    credentials = database.list_webauthn_credentials(account.user.id)
    # Two passkeys can carry the same label (the field is pre-filled), so the
    # list also says when each one was added and when it was last used.
    passkey_times = {
        credential.id: {
            "added": format_local_datetime(credential.created_at),
            "used": (
                format_local_datetime(credential.last_used_at)
                if credential.last_used_at
                else "noch nie"
            ),
        }
        for credential in credentials
    }
    notice_text, notice_section = _NOTICE.get(notice, ("", ""))
    return templates.TemplateResponse(
        request,
        "account.html",
        {
            "ui_session": account,
            "csrf_token": account.session.csrf_token,
            "devices": devices,
            "fresh": fresh,
            "pending": fresh and account.session.pending_totp_secret,
            "credentials": credentials,
            "passkey_times": passkey_times,
            "webauthn_enabled": webauthn_enabled,
            "can_passkey_confirm": webauthn_enabled and bool(credentials),
            "notice": notice_text,
            "notice_section": notice_section,
            "error": error,
            "error_section": section,
            "show_confirm": confirm,
            "min_password_length": MIN_PASSWORD_LENGTH,
        },
        status_code=status,
    )


@router.get("/account", response_class=HTMLResponse)
@router.get("/account/webauthn", response_class=HTMLResponse, name="webauthn_account_page")
def account_page(
    request: Request,
    account: _Account,
    database: _Db,
    confirm: str = "",
    saved: str = "",
) -> HTMLResponse:
    return _render(request, account, database, confirm=confirm == "1", notice=saved)


def _back(notice: str, section: str = "") -> RedirectResponse:
    fragment = f"#{section}" if section else ""
    return RedirectResponse(f"/ui/account?saved={notice}{fragment}", status_code=303)


@router.post("/account/profile", response_class=HTMLResponse)
def account_profile(
    request: Request,
    account: _Account,
    database: _Db,
    display_name: Annotated[str, Form(max_length=120)] = "",
    email: Annotated[str, Form(max_length=254)] = "",
) -> Response:
    display_name, email = display_name.strip(), email.strip()
    try:
        if email:
            address = Address(addr_spec=email)
            if not address.domain or not address.username:
                raise ValueError
        if not display_name.isprintable() and display_name:
            raise ValueError
    except ValueError:
        return _render(
            request,
            account,
            database,
            error="Prüfen Sie den Anzeigenamen und die E-Mail-Adresse.",
            section="profil",
            status=400,
        )
    database.update_ui_profile(account.user.id, display_name, email)
    return _back("profile", "profil")


def _reserve(database: Storage, key: str, now: datetime, threshold: int) -> bool:
    return database.reserve_ip_login_attempt(
        key,
        now,
        threshold,
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    )


def _confirmation_key(user_id: int) -> str:
    return f"confirm:{user_id}"


def reserve_confirmation(database: Storage, user_id: int, now: datetime) -> bool:
    """One budget per account for every confirmation with a second factor;
    `False` means too many attempts. Give it back on success."""

    return _reserve(database, _confirmation_key(user_id), now, ip_throttle_threshold())


def release_confirmation(database: Storage, user_id: int, now: datetime) -> None:
    database.release_ip_login_attempt(_confirmation_key(user_id), now)


class Factor(NamedTuple):
    code: str
    assertion: str
    challenge: int | None


class CodeProblem(StrEnum):
    LOCKED = "locked"
    THROTTLED = "throttled"
    UNREADABLE = "unreadable"
    WRONG = "wrong"


def lock_notice(user: UiUserRecord) -> str:
    """What a locked account is told: until when, or who lifts the lock."""

    until = user.locked_until
    if until is None or until >= MANUAL_LOCK_UNTIL:
        return "Das Konto ist gesperrt. Wenden Sie sich an eine Person, die Benutzer verwaltet."
    # Rounded up to the minute: at the named time the lock is over.
    end = format_local_datetime(until + timedelta(seconds=59))
    return f"Das Konto ist vorübergehend gesperrt. Versuchen Sie es nach {end} erneut."


def check_account_code(
    database: Storage,
    user: UiUserRecord,
    code: str,
    now: datetime,
    *,
    notifiers: list[Notifier],
    background_tasks: BackgroundTasks,
    reserve: bool = True,
) -> CodeProblem | None:
    """The one check of a signed-in account's authenticator code; `None` means
    confirmed and consumed. Callers word the message. `reserve=False`: the
    caller already holds the attempt (`reserve_confirmation`)."""

    # First: a successful code would lift a temporary lock.
    if is_account_locked(user, now):
        return CodeProblem.LOCKED
    # Reserved before the code is checked, so that attempts sent at once are counted too.
    if reserve and not reserve_confirmation(database, user.id, now):
        return CodeProblem.THROTTLED
    try:
        secret = decrypt_totp_secret(user.totp_secret, user.id, totp_key())
    except (TotpKeyError, TotpDecryptionError):
        logger.exception("Could not decrypt TOTP secret for user %r.", user.username)
        return CodeProblem.UNREADABLE
    step = verify_totp(secret, code.strip(), now, user.last_totp_step)
    if step is None or not database.record_ui_login_success(
        user.id, step, expected_secret=user.totp_secret
    ):
        # Same account lockout as the login: a stolen session cannot try codes without limit.
        _record_failure_and_maybe_notify(database, user, now, notifiers, background_tasks)
        return CodeProblem.WRONG
    if reserve:
        release_confirmation(database, user.id, now)
    return None


def _check_identity(
    database: Storage,
    account: AuthenticatedUiSession,
    password: str,
    factor: Factor,
    now: datetime,
    *,
    require_password: bool,
    notifiers: list[Notifier],
    background_tasks: BackgroundTasks,
) -> tuple[str, int]:
    user = account.user
    if not reserve_confirmation(database, user.id, now):
        return "Zu viele Versuche. Warten Sie kurz und versuchen Sie es erneut.", 429
    if (require_password or not factor.assertion) and not _verify_password(
        user.password_hash, password
    ):
        label = "Das bisherige Passwort" if require_password else "Das Passwort"
        return f"{label} stimmt nicht. Prüfen Sie Ihre Eingabe.", 400
    if factor.assertion:
        if factor.challenge is None or not webauthn_auth.is_configured(database):
            return "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut.", 400
        assertion = webauthn_auth.verify_login_assertion(
            database,
            user.id,
            account.session.token_hash,
            factor.challenge,
            factor.assertion,
            now,
            purpose=webauthn_auth.REAUTHENTICATION_PURPOSE,
        )
        if (
            not assertion.ok
            or assertion.credential is None
            or assertion.new_sign_count is None
            or not database.update_webauthn_sign_count(
                assertion.credential.id,
                assertion.new_sign_count,
                now,
            )
        ):
            return "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut.", 400
    else:
        problem = check_account_code(
            database,
            user,
            factor.code,
            now,
            notifiers=notifiers,
            background_tasks=background_tasks,
            reserve=False,
        )
        if problem == CodeProblem.LOCKED:
            return f"{lock_notice(user)} Ihre Identität wurde nicht bestätigt.", 403
        if problem == CodeProblem.UNREADABLE:
            return "Die Authenticator-App konnte nicht geprüft werden.", 503
        if problem is not None:
            return (
                "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein.",
                400,
            )
    release_confirmation(database, user.id, now)
    return "", 200


@router.post("/account/reauth", response_class=HTMLResponse)
def account_reauth(
    request: Request,
    account: _Account,
    database: _Db,
    background_tasks: BackgroundTasks,
    notifiers: _Notifiers,
    password: _Password = "",
    totp_code: _TOTP = "",
    webauthn_assertion: _Assertion = "",
    webauthn_challenge_id: _Challenge = None,
) -> Response:
    now = datetime.now(UTC)
    error, status = _check_identity(
        database,
        account,
        password,
        Factor(totp_code, webauthn_assertion, webauthn_challenge_id),
        now,
        require_password=False,
        notifiers=notifiers,
        background_tasks=background_tasks,
    )
    if error:
        return _render(
            request,
            account,
            database,
            error=error,
            section="bestaetigen",
            status=status,
            confirm=True,
        )
    if not database.mark_ui_reauthenticated(
        account.user.id, account.session.id, now, account.user.totp_secret
    ):
        return RedirectResponse("/ui/account?confirm=1", status_code=303)
    return _back("confirmed", "sicherheit")


@router.post("/account/reauth/passkey")
def account_reauth_passkey(account: _Account, database: _Db) -> Response:
    if not webauthn_auth.is_configured(database):
        raise HTTPException(404, "Passkeys sind noch nicht eingerichtet.")
    now = datetime.now(UTC)
    if not _reserve(
        database, f"confirm-options:{account.user.id}", now, webauthn_begin_throttle_threshold()
    ):
        raise HTTPException(429, "Zu viele Anfragen.")
    options = webauthn_auth.begin_login_authentication(
        database,
        account.user,
        account.session.token_hash,
        now,
        purpose=webauthn_auth.REAUTHENTICATION_PURPOSE,
    )
    return JSONResponse(json.loads(options))


@router.post("/account/password", response_class=HTMLResponse)
def account_password(
    request: Request,
    account: _Account,
    database: _Db,
    background_tasks: BackgroundTasks,
    notifiers: _Notifiers,
    old_password: _Password = "",
    new_password: _Password = "",
    new_password_again: _Password = "",
    totp_code: _TOTP = "",
    webauthn_assertion: _Assertion = "",
    webauthn_challenge_id: _Challenge = None,
) -> Response:
    if len(new_password) < MIN_PASSWORD_LENGTH or new_password != new_password_again:
        return _render(
            request,
            account,
            database,
            status=400,
            section="passwort",
            error=(
                "Beide Eingaben müssen übereinstimmen und mindestens "
                f"{MIN_PASSWORD_LENGTH} Zeichen haben."
            ),
        )
    now = datetime.now(UTC)
    error, status = _check_identity(
        database,
        account,
        old_password,
        Factor(totp_code, webauthn_assertion, webauthn_challenge_id),
        now,
        require_password=True,
        notifiers=notifiers,
        background_tasks=background_tasks,
    )
    if error:
        return _render(request, account, database, error=error, section="passwort", status=status)
    if not database.change_ui_password(
        account.user.id, account.session.id, account.user.password_hash, hash_password(new_password)
    ):
        return _render(
            request,
            account,
            database,
            status=409,
            section="passwort",
            error="Ihr Konto wurde zwischenzeitlich geändert. Laden Sie die Seite erneut.",
        )
    response = RedirectResponse("/ui/login?changed=password", status_code=303)
    _clear_session_cookie(response)
    return response


def _pending_context(account: AuthenticatedUiSession) -> bytes:
    return f"fleet-totp-enrolment:{account.session.token_hash}".encode("ascii")


def _totp_pending(account: AuthenticatedUiSession, now: datetime) -> tuple[str, str]:
    encrypted = account.session.pending_totp_secret
    if not recently_confirmed(account, now) or not encrypted:
        raise HTTPException(404, "Es läuft keine Einrichtung der Authenticator-App.")
    try:
        return encrypted, decrypt_secret(encrypted, _pending_context(account), totp_key())
    except (TotpKeyError, TotpDecryptionError):
        raise HTTPException(409, "Beginnen Sie die Einrichtung erneut.") from None


def _needs_confirmation(
    request: Request,
    account: AuthenticatedUiSession,
    database: Storage,
) -> HTMLResponse:
    return _render(
        request,
        account,
        database,
        confirm=True,
        status=403,
        section="bestaetigen",
        error="Bestätigen Sie Ihre Identität, um die Sicherheitseinstellungen zu ändern.",
    )


@router.post("/account/totp/start", response_class=HTMLResponse)
def account_totp_start(
    request: Request,
    account: _Account,
    database: _Db,
) -> Response:
    now = datetime.now(UTC)
    if not recently_confirmed(account, now):
        return _needs_confirmation(request, account, database)
    try:
        encrypted = encrypt_secret(generate_totp_secret(), _pending_context(account), totp_key())
    except TotpKeyError:
        return _render(
            request,
            account,
            database,
            status=503,
            section="authenticator",
            error="Die Authenticator-App kann gerade nicht eingerichtet werden.",
        )
    if not database.stage_ui_totp(
        account.user.id, account.session.id, encrypted, naive_utc(now) - _FRESH_FOR
    ):
        return _needs_confirmation(request, account, database)
    return RedirectResponse("/ui/account#authenticator", status_code=303)


@router.get("/account/totp/qr", response_class=Response)
def account_totp_qr(account: _Account) -> Response:
    _, secret = _totp_pending(account, datetime.now(UTC))
    image = BytesIO()
    segno.make(totp_provisioning_uri(account.user.username, secret)).save(
        image,
        kind="png",
        scale=4,
    )
    return Response(image.getvalue(), media_type="image/png")


@router.post("/account/totp/confirm", response_class=HTMLResponse)
def account_totp_confirm(
    request: Request,
    account: _Account,
    database: _Db,
    totp_code: _TOTP,
) -> Response:
    now = datetime.now(UTC)
    if not recently_confirmed(account, now):
        return _needs_confirmation(request, account, database)
    try:
        encrypted, secret = _totp_pending(account, now)
    except HTTPException as exc:
        return _render(
            request,
            account,
            database,
            status=exc.status_code,
            section="authenticator",
            error="Die Einrichtung ist abgelaufen. Starten Sie sie erneut.",
        )
    key = f"totp-setup:{account.user.id}"
    reserved = _reserve(database, key, now, ip_throttle_threshold())
    step = verify_totp(secret, totp_code, now, None) if reserved else None
    if step is None:
        return _render(
            request,
            account,
            database,
            status=400 if reserved else 429,
            section="authenticator",
            error=(
                "Der Code stimmt nicht. Geben Sie den Code aus dem neuen Eintrag ein."
                if reserved
                else "Zu viele Versuche. Versuchen Sie es später erneut."
            ),
        )
    if not database.replace_ui_totp(
        account.user.id,
        account.session.id,
        encrypted,
        naive_utc(now) - _FRESH_FOR,
        encrypt_totp_secret(secret, account.user.id, totp_key()),
        step,
    ):
        return _render(
            request,
            account,
            database,
            status=409,
            section="authenticator",
            error="Die Einrichtung wurde zwischenzeitlich geändert. Starten Sie sie erneut.",
        )
    database.release_ip_login_attempt(key, now)
    return _back("totp", "authenticator")


@router.post("/account/totp/cancel")
def account_totp_cancel(account: _Account, database: _Db) -> Response:
    database.stage_ui_totp(
        account.user.id,
        account.session.id,
        None,
        naive_utc(datetime.now(UTC)) - _FRESH_FOR,
    )
    return _back("cancelled", "authenticator")


@router.post("/account/devices/revoke", response_class=HTMLResponse)
def account_devices_revoke(
    request: Request,
    account: _Account,
    database: _Db,
    session_id: Annotated[int | None, Form(ge=1, le=2**31 - 1)] = None,
) -> Response:
    if session_id is None:
        database.revoke_ui_sessions(account.user.id, session_id=account.session.id, others=True)
        return _back("others", "geraete")
    removed = database.revoke_ui_sessions(account.user.id, session_id=session_id)
    if not removed:
        return _render(
            request,
            account,
            database,
            status=404,
            section="geraete",
            error="Dieses Gerät ist nicht mehr angemeldet.",
        )
    if session_id == account.session.id:
        response = RedirectResponse("/ui/login", status_code=303)
        _clear_session_cookie(response)
        return response
    return _back("device", "geraete")
