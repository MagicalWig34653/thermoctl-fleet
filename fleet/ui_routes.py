"""HTTP routes for the fleet UI's login (P3.0).

Mounted under `/ui` in `fleet/app.py`. Every route here uses
`fleet/ui_auth.py` for the actual auth logic -- this module is deliberately
thin: cookie handling, CSRF wiring, template rendering, and the security
headers this package's requirements list. See `fleet/ui_auth.py`'s module
docstring for why this is a completely separate path from agent auth
(`fleet/auth.py`).
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
import re
import secrets
from datetime import UTC, date, datetime
from datetime import time as time_of_day
from pathlib import Path
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pydantic
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from fleet import ui_z2m_form, webauthn_auth
from fleet.age_key_block import AgeKeyBlockError, validate_single_x25519_stanza
from fleet.alarms import (
    LogNotifier,
    Notifier,
    load_notifiers_from_env,
)
from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.bundle_storage import DiagnosticBundleBlobStorage, get_bundle_storage
from fleet.desired_state_sources import DISPLAY_SOURCES
from fleet.device_lifecycle import STALE_ASSIGNMENT_MESSAGE
from fleet.permissions import Permission
from fleet.rollout import DEFAULT_STAGGER_HOURS, DEFAULT_TIMEOUT_HOURS
from fleet.server_settings import (
    CERT_FINGERPRINT,
    DISPLAY_TIMEZONE,
    PUBLIC_URL,
    TRUSTED_PROXIES,
    notification_channels,
    read_settings,
)
from fleet.storage import (
    COMMAND_EXPIRY,
    ApartmentIdUsed,
    DeviceExistsError,
    RolloutRefused,
    Storage,
    UiUserRecord,
    get_storage,
    place_text,
)
from fleet.totp_crypto import TotpDecryptionError, TotpKeyError, decrypt_totp_secret
from fleet.ui_apartment import (
    COMMAND_TYPE_LABELS,
    DEFAULT_FETCH_LOGS_LINES,
    DESIRED_STATE_SERVICE_LABELS,
    DESIRED_STATE_SERVICE_ORDER,
    MAX_FAULT_ACK_NOTE_LENGTH,
    MAX_FETCH_LOGS_LINES,
    MIN_FETCH_LOGS_LINES,
    DesiredStateServiceDisplay,
    build_apartment_detail,
)
from fleet.ui_apartments_list import build_apartments_list_view
from fleet.ui_auth import (
    MIN_PASSWORD_LENGTH,
    PRE_SESSION_CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    AuthenticatedUiSession,
    authenticate,
    authenticate_with_passkey,
    create_session,
    delete_session,
    generate_totp_secret,
    has_permission,
    ip_throttle_duration_s,
    ip_throttle_threshold,
    ip_throttle_window_s,
    require_csrf,
    require_permission,
    require_ui_user,
    resolve_client_ip,
    session_absolute_lifetime_s,
    totp_key,
    totp_provisioning_uri,
    verify_totp,
    webauthn_begin_throttle_key,
    webauthn_begin_throttle_threshold,
)
from fleet.ui_format import display_timezone, format_local_datetime
from fleet.ui_house import status_tone
from fleet.ui_inventory import (
    APARTMENT_ID_PATTERN,
    APARTMENT_STATE_LABELS,
    DEFAULT_APARTMENT_STATE,
    DEVICE_LIFECYCLE_LABELS,
    MAX_APARTMENT_ID_LENGTH,
    MAX_DEVICE_ID_LENGTH,
    MAX_DEVICE_MODEL_LENGTH,
    MAX_FLOOR_LENGTH,
    MAX_LABEL_LENGTH,
    MAX_ORIENTATION_LENGTH,
    MAX_REASON_LENGTH,
    MAX_VERSION_LENGTH,
    UNKNOWN_VERSION,
    apartment_display_name,
    apartment_error,
    apartment_href,
    apartment_phrase,
    build_confirm_view,
    build_inventory_view,
    build_replace_device_view,
    build_success_line,
    property_error,
    removal_blocker_texts,
)
from fleet.ui_nav import (
    nav_context,
    remember_overview,
)
from fleet.ui_overview import build_overview, build_undelivered_alarms
from fleet.ui_portfolio import ApartmentSign, apartment_sign
from fleet.ui_rollout import (
    ROLLOUT_SERVICE_LABELS,
    RolloutRefusal,
    apartment_names,
    build_rollout_detail,
    build_rollout_list,
    describe_refusal,
)
from fleet.ui_signal import build_signal_view
from fleet.ui_users import accept_invitation, get_open_invitation
from fleet.ui_zigbee import build_topology_view
from protocol.commands import CommandType
from protocol.desired_state import (
    DesiredState,
    Services,
    ServiceState,
    UpdateWindow,
    Z2mExternalConfig,
)
from protocol.heartbeat import FaultKind
from protocol.inventory import ApartmentState
from protocol.registration import AgentRegistrationFile

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ui")

# F11: one dependency per permission, used as the `authenticated` default of
# every route. `tests/test_ui_route_coverage.py` fails when a route of this
# router has none. Own-account routes (logout, passkeys) keep
# `require_ui_user`: they need a session, not a role.
_NEEDS_VIEW = Depends(require_permission(Permission.VIEW))
_NEEDS_FAULTS_ACKNOWLEDGE = Depends(require_permission(Permission.FAULTS_ACKNOWLEDGE))
_NEEDS_COMMANDS_SEND = Depends(require_permission(Permission.COMMANDS_SEND))
_NEEDS_BACKUPS_MANAGE = Depends(require_permission(Permission.BACKUPS_MANAGE))
_NEEDS_TENANT_CHANGE = Depends(require_permission(Permission.TENANT_CHANGE))
_NEEDS_DESIRED_STATE_EDIT = Depends(require_permission(Permission.DESIRED_STATE_EDIT))
_NEEDS_INVENTORY_MANAGE = Depends(require_permission(Permission.INVENTORY_MANAGE))
_NEEDS_ROLLOUTS_MANAGE = Depends(require_permission(Permission.ROLLOUTS_MANAGE))

_TEMPLATES_DIR = Path(__file__).parent / "templates" / "ui"
# `nav_context` (fleet.ui_nav) provides the lazy `nav_counts()` the base
# template's sidebar badges read -- on every page, without each route passing it.
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR), context_processors=[nav_context])
# P3.2 review of P3.1's tile link: `urllib.parse.quote(value, safe="")`
# as a Jinja filter, not Jinja's own built-in `urlencode` (which leaves "/"
# unescaped -- fine for a query string, wrong for a path *segment* that may
# itself legitimately contain "/", since an unescaped one would otherwise
# split into two path segments at the routing layer). Used for every link
# to `/ui/apartments/{id}` -- `index.html` (P3.1) and nowhere yet in
# `apartment.html` itself, which only ever links relatively (`?days=...`).
templates.env.filters["device_state_label"] = lambda state: DEVICE_LIFECYCLE_LABELS.get(
    state, state
)
templates.env.filters["apartment_phrase"] = apartment_phrase
templates.env.filters["urlpath"] = lambda value: quote(str(value), safe="")

# "Technik" tab (UI-redesign stage 2): a digest/hash is shown shortened
# with a copy affordance (brief) -- the full value is still always in the
# DOM (this filter only changes what is *printed*, `fleet/static/ui/copy.js`
# copies the untouched full string carried separately in the same
# element's `data-copy` attribute), so nothing here ever discards the
# real value, only how much of it is shown inline.
def _short_digest(value: str) -> str:
    text = str(value)
    return text if len(text) <= 24 else f"{text[:12]}…{text[-8:]}"


templates.env.filters["shortdigest"] = _short_digest

_STATIC_DIR = Path(__file__).parent / "static" / "ui"
# Serves `fleet/static/ui/fleet-ui.css` (and any future same-origin asset)
# under `/ui/static/...` -- same-origin, so `default-src 'self'` (the CSP
# the security-headers middleware below sends) already allows loading it,
# no policy relaxation needed. Mounted on the router itself (not `app`
# directly), so it only ever exists under the `/ui` prefix, consistent
# with every other route in this module.
router.mount("/ui/static", StaticFiles(directory=str(_STATIC_DIR)), name="ui-static")

_GENERIC_LOGIN_ERROR = (
    "Anmeldung fehlgeschlagen. Bitte Benutzername, Passwort und Bestätigungscode prüfen."
)

# `Path=/ui` on both cookies (P3.0 requirement) -- neither is ever sent to
# `/v1/...` (the agent API), and an agent token presented there in turn
# never reaches a `/ui` route, since `require_apartment_token*` (fleet/auth.py)
# only ever reads the `Authorization` header, never a cookie.
_COOKIE_PATH = "/ui"


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=int(session_absolute_lifetime_s()),
        path=_COOKIE_PATH,
        httponly=True,
        secure=True,
        samesite="strict",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path=_COOKIE_PATH)


def _set_pre_csrf_cookie(response: Response, value: str) -> None:
    # Short-lived on purpose (5 minutes -- comfortably long enough to fill
    # in a login form, short enough that a stale, unused pair is not a
    # lingering credential of any kind -- it authorizes nothing by itself).
    response.set_cookie(
        key=PRE_SESSION_CSRF_COOKIE_NAME,
        value=value,
        max_age=300,
        path="/ui/login",
        httponly=True,
        secure=True,
        samesite="strict",
    )


def _alert_channel_configured(storage: Storage) -> bool:
    """True when a real channel is set up (database values, environment first).
    A broken configuration counts as "no channel": startup refuses it loudly,
    this only keeps the overview honest."""

    try:
        return any(not isinstance(n, LogNotifier) for n in notification_channels(storage))
    except (ValueError, SQLAlchemyError):
        return False


def get_ui_notifiers(
    storage: Annotated[Storage | None, Depends(get_storage)] = None,
) -> list[Notifier]:
    """Reads live notifier settings. Bad alert configuration never prevents login."""

    try:
        if storage is not None:
            return notification_channels(storage)
        return load_notifiers_from_env(os.environ)
    except (ValueError, SQLAlchemyError):
        logger.error(
            "FLEET_ALERT_* configuration is invalid -- UI account-lock "
            "notifications are disabled until it is fixed (login itself is "
            "unaffected)."
        )
        return []


@router.get("/login", response_class=HTMLResponse)
def login_form(
    request: Request,
    invited: str | None = None,
    changed: str | None = None,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    """Renders the login form with a fresh pre-session CSRF cookie/field
    pair (P3.0 requirement: "SameSite plus a pre-session CSRF cookie/token
    pair" -- there is no session yet at this point for a server-side CSRF
    token to attach to, so this is the classic double-submit-cookie
    pattern instead)."""

    pre_csrf = secrets.token_urlsafe(32)
    webauthn_enabled = webauthn_auth.is_configured(storage)
    notice = _INVITE_DONE_NOTICE if invited == "1" else None
    if changed == "password":
        notice = (
            "Passwort geändert. Sie sind auf allen Geräten abgemeldet. Melden Sie sich "
            "mit dem neuen Passwort an. Den Code liefert weiterhin Ihre Authenticator-App "
            "(warten Sie auf den nächsten), oder nutzen Sie Ihren Passkey."
        )
    response = templates.TemplateResponse(
        request,
        "login.html",
        {
            "pre_csrf": pre_csrf,
            "error": None,
            "notice": notice,
            "first_start": storage.count_ui_users() == 0,
            "webauthn_enabled": webauthn_enabled,
        },
    )
    _set_pre_csrf_cookie(response, pre_csrf)
    return response


def _generic_login_failure_response(
    request: Request, storage: Storage, *, passkey_failed: bool = False
) -> Response:
    # Same generic response for every failure reason (P3.0 requirement) --
    # (the passkey form only adds a hint on how to renew an old passkey; it
    # is the same text whatever the reason, so it reveals nothing) --
    # a fresh pre-session CSRF pair, same as the GET form, so the form the
    # user is looking at keeps working for a retry. Shared between the
    # "IP blocked" short-circuit and an ordinary `authenticate` failure
    # below -- both must be indistinguishable from each other too, not
    # just from each other's individual failure reasons.
    new_pre_csrf = secrets.token_urlsafe(32)
    webauthn_enabled = webauthn_auth.is_configured(storage)
    response: Response = templates.TemplateResponse(
        request,
        "login.html",
        {
            "pre_csrf": new_pre_csrf,
            "error": _GENERIC_LOGIN_ERROR,
            "passkey_failed": passkey_failed,
            "webauthn_enabled": webauthn_enabled,
        },
        status_code=401,
    )
    _set_pre_csrf_cookie(response, new_pre_csrf)
    return response


def _reserve_webauthn_begin(
    request: Request, storage: Storage, pre_csrf: str, pre_csrf_cookie: str | None
) -> datetime:
    """What both `begin` endpoints check before they create a challenge row:
    the pre-session CSRF pair, passkeys configured, and the separate per-IP
    budget described on `login_webauthn_begin`. Returns the time used."""

    require_csrf(pre_csrf_cookie, pre_csrf)
    if not webauthn_auth.is_configured(storage):
        raise HTTPException(status_code=404, detail="WebAuthn is not configured.")

    now = datetime.now(UTC)
    client_ip = resolve_client_ip(
        request, trusted_proxies=read_settings(storage, TRUSTED_PROXIES).get(TRUSTED_PROXIES, "")
    )
    if not storage.reserve_ip_login_attempt(
        webauthn_begin_throttle_key(client_ip),
        now,
        webauthn_begin_throttle_threshold(),
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    ):
        raise HTTPException(status_code=429, detail="Too many requests.")
    return now


@router.post("/login/webauthn/begin")
def login_webauthn_begin(
    request: Request,
    pre_csrf: str = Form(...),
    pre_csrf_cookie: str | None = Cookie(default=None, alias=PRE_SESSION_CSRF_COOKIE_NAME),
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    """Starts the passkey ceremony for the password form's "Mit Passkey
    bestätigen" button (the second factor), called by `fleet/static/ui
    /webauthn.js` before `navigator.credentials.get()`.

    **Names no passkey and takes no username** (card 272FEDB8): this runs
    before anything is proven, so an `allowCredentials` list for a typed name
    would hand out real credential ids and tell that the account exists. The
    list is always empty; the browser offers the discoverable passkeys it
    holds, and `verify_login_assertion` still refuses one that belongs to a
    different account than the password. A passkey registered without a
    resident key (possible only before 2026-12-13) cannot be offered this
    way -- the code from the authenticator app remains.

    **Throttled under its own, separate budget** (2026-10-03 fix, main-
    session review of an earlier version of this fix): each call creates a
    new `webauthn_challenges` row via `Storage.create_webauthn_challenge`,
    and nothing ever required a successful login first -- an
    unauthenticated caller could otherwise flood this endpoint to grow that
    table without bound. **Deliberately does *not* reserve against
    `login_submit`'s own per-IP counter** -- an earlier version of this fix
    did exactly that and turned out to be a usability regression: at the
    login throttle's default (5 per 15 minutes), a passkey login spends
    *two* reservations (`begin`, then the `login_submit` call presenting
    the assertion) and `begin` never releases its reservation (it
    authenticates nothing, so there is nothing to give back) -- an office
    NAT's shared IP could reach the shared budget after two or three
    ordinary passkey logins plus one mistyped password, locking out
    *password* logins from that IP too, for the full throttle duration.
    Instead, this reserves under `webauthn_begin_throttle_key(client_ip)`
    (a distinct string, not `client_ip` itself) via the identical
    `reserve_ip_login_attempt` mechanism `login_submit` uses -- the same
    table, the same atomic reserve-then-verify semantics, but a genuinely
    separate counter row with its own, much more generous threshold
    (`webauthn_begin_throttle_threshold`, default 30 -- a bare `begin` call
    alone proves nothing, no password or assertion, so it is far cheaper to
    allow generously than an actual login attempt). A throttled IP gets a
    `429` here, no challenge row is created; `begin` calls never spend
    `login_submit`'s budget, and `login_submit` never spends this one.
    """

    now = _reserve_webauthn_begin(request, storage, pre_csrf, pre_csrf_cookie)
    options_json = webauthn_auth.begin_login_authentication(storage, None, pre_csrf, now)
    return JSONResponse(content=json.loads(options_json))


@router.post("/login/passkey/begin")
def login_passkey_begin(
    request: Request,
    pre_csrf: str = Form(...),
    pre_csrf_cookie: str | None = Cookie(default=None, alias=PRE_SESSION_CSRF_COOKIE_NAME),
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    """Starts "Mit Passkey anmelden" (card 9F48F785): no username, an empty
    `allowCredentials` list, user verification required. Because nothing is
    asked and nothing about an account is looked up, the answer is the same
    for everybody -- there is nothing here that could tell whether an account
    exists. Same pre-session CSRF binding and the same separate per-IP budget
    as `login_webauthn_begin` (every call writes a challenge row)."""

    now = _reserve_webauthn_begin(request, storage, pre_csrf, pre_csrf_cookie)
    options_json = webauthn_auth.begin_passkey_login(storage, pre_csrf, now)
    return JSONResponse(content=json.loads(options_json))


@router.post("/login/passkey")
def login_passkey_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    pre_csrf: str = Form(...),
    webauthn_assertion: str = Form(default=""),
    webauthn_challenge_id: str = Form(default=""),
    pre_csrf_cookie: str | None = Cookie(default=None, alias=PRE_SESSION_CSRF_COOKIE_NAME),
    storage: Storage = Depends(get_storage),  # noqa: B008
    notifiers: list[Notifier] = Depends(get_ui_notifiers),  # noqa: B008
) -> Response:
    """Completes "Mit Passkey anmelden": the passkey alone logs in (a
    user-verifying passkey is possession plus PIN/biometrics), from any
    address. It spends the *same* per-IP budget as the password form
    (`reserve_ip_login_attempt` under the plain client address, released on
    success), runs before any passkey work, and ends in the same generic
    failure page -- plus one fixed hint on renewing an old passkey, shown for
    every failure reason alike."""

    require_csrf(pre_csrf_cookie, pre_csrf)

    now = datetime.now(UTC)
    proxies = read_settings(storage, TRUSTED_PROXIES).get(TRUSTED_PROXIES, "")
    client_ip = resolve_client_ip(request, trusted_proxies=proxies)
    if not storage.reserve_ip_login_attempt(
        client_ip,
        now,
        ip_throttle_threshold(),
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    ):
        return _generic_login_failure_response(request, storage, passkey_failed=True)

    # A challenge id is a small database row number: anything else (or a
    # number too large for the database) is just another failed attempt.
    if not webauthn_assertion or not (
        webauthn_challenge_id.isascii()
        and webauthn_challenge_id.isdecimal()
        and len(webauthn_challenge_id) <= 18
    ):
        return _generic_login_failure_response(request, storage, passkey_failed=True)
    if not webauthn_auth.is_configured(storage):
        return _generic_login_failure_response(request, storage, passkey_failed=True)
    user = authenticate_with_passkey(
        storage,
        webauthn_assertion,
        int(webauthn_challenge_id),
        pre_csrf,
        now,
        notifiers,
        background_tasks,
    )
    if user is None:
        return _generic_login_failure_response(request, storage, passkey_failed=True)

    storage.release_ip_login_attempt(client_ip, now)
    return _start_session_response(request, storage, user, now)


@router.post("/login")
def login_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    username: str = Form(...),
    password: str = Form(default=""),
    pre_csrf: str = Form(...),
    totp_code: str = Form(default=""),
    webauthn_assertion: str | None = Form(default=None),
    webauthn_challenge_id: str | None = Form(default=None),
    pre_csrf_cookie: str | None = Cookie(default=None, alias=PRE_SESSION_CSRF_COOKIE_NAME),
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    notifiers: list[Notifier] = Depends(get_ui_notifiers),  # noqa: B008
) -> Response:
    require_csrf(pre_csrf_cookie, pre_csrf)

    now = datetime.now(UTC)
    proxies = read_settings(storage, TRUSTED_PROXIES).get(TRUSTED_PROXIES, "")
    client_ip = resolve_client_ip(request, trusted_proxies=proxies)

    # Per-IP throttle (P3.0 round 4: **reserve-then-verify**, replacing
    # round 3's check-then-act "read the block, then record a failure
    # afterward" -- that left a race a single IP with enough concurrent
    # connections could exploit to force the account-level lock (30
    # concurrent requests at threshold 5 all passed the read before any of
    # them wrote anything, cross-review reproduced 30/30 reaching Argon2).
    # `reserve_ip_login_attempt` atomically increments *before* any Argon2
    # work and reports whether this specific request is still within the
    # limit -- over the limit means the same generic failure, no Argon2,
    # no account-counter credit, exactly as round 3 intended but now
    # actually race-free. Applies identically to a passkey attempt (P6.2
    # task requirement) -- this check runs before either second-factor
    # branch, not duplicated per branch.
    if not storage.reserve_ip_login_attempt(
        client_ip,
        now,
        ip_throttle_threshold(),
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    ):
        return _generic_login_failure_response(request, storage)

    # P6.2: a non-empty `webauthn_assertion` selects the passkey second
    # factor instead of `totp_code` -- never both (a malformed/missing
    # `webauthn_challenge_id` alongside a present assertion is treated as
    # "no valid passkey attempt" -- the generic failure response, same as
    # any other malformed input, not a 400/422 that would distinguish this
    # failure mode from any other).
    parsed_challenge_id: int | None = None
    if webauthn_assertion:
        try:
            parsed_challenge_id = int(webauthn_challenge_id) if webauthn_challenge_id else None
        except ValueError:
            parsed_challenge_id = None
        if parsed_challenge_id is None:
            return _generic_login_failure_response(request, storage)
        user = authenticate(
            storage,
            username,
            password,
            "",
            now,
            notifiers,
            background_tasks,
            webauthn_assertion=webauthn_assertion,
            webauthn_challenge_id=parsed_challenge_id,
            webauthn_pre_csrf=pre_csrf,
        )
    else:
        user = authenticate(
            storage, username, password, totp_code, now, notifiers, background_tasks
        )

    if user is None:
        return _generic_login_failure_response(request, storage)

    # Give this request's reservation back -- a legitimate, successful
    # login must not spend down the IP's failure budget (P3.0 round 4:
    # "a legitimate user is not penalised for their successful attempt").
    storage.release_ip_login_attempt(client_ip, now)

    return _start_session_response(request, storage, user, now)


def _start_session_response(
    request: Request, storage: Storage, user: UiUserRecord, now: datetime
) -> Response:
    """The tail every successful login shares (password + code, password +
    passkey, passkey alone): mint the session, set its cookie, drop the
    pre-session pair."""

    new_session = create_session(
        storage, user.id, now, user_agent=request.headers.get("user-agent"),
        expected_credentials=(user.password_hash, user.totp_secret),
    )
    if new_session is None:
        return _generic_login_failure_response(request, storage)
    response: Response = RedirectResponse(url="/ui/", status_code=303)
    _set_session_cookie(response, new_session.token)
    # The pre-session pair authorized nothing beyond this one POST; clearing
    # it after a successful login leaves no unused credential-shaped cookie
    # behind.
    response.delete_cookie(key=PRE_SESSION_CSRF_COOKIE_NAME, path="/ui/login")
    return response


# -- invitation acceptance (F11, public) ---------------------------------------

_INVITE_COOKIE_PATH = "/ui/invite"
_INVITE_DONE_NOTICE = "Ihr Konto wurde angelegt. Sie können sich jetzt anmelden."


def _set_invite_csrf_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        key=PRE_SESSION_CSRF_COOKIE_NAME,
        value=value,
        max_age=900,
        path=_INVITE_COOKIE_PATH,
        httponly=True,
        secure=True,
        samesite="strict",
    )


def _invite_throttle_key(client_ip: str) -> str:
    # Own counter row (same table, same thresholds as the login): token
    # guessing must not lock the login of an office NAT, and vice versa.
    return f"invite:{client_ip}"


def _invite_totp_signature(token: str, totp_secret: str) -> str:
    """HMAC binding the server-generated TOTP secret to one invitation token,
    so the POST cannot swap in a chosen secret. Domain-separated from the
    key's encryption use."""

    subkey = hmac.new(totp_key(), b"invite-hmac-v1", "sha256").digest()
    message = f"{token}:{totp_secret}".encode()
    return hmac.new(subkey, message, "sha256").hexdigest()


def _invalid_invite_response(request: Request) -> Response:
    # One response for unknown, expired, used and throttled: same status,
    # same body, nothing about the account.
    response: Response = templates.TemplateResponse(
        request, "invite_invalid.html", {}, status_code=404
    )
    response.delete_cookie(key=PRE_SESSION_CSRF_COOKIE_NAME, path=_INVITE_COOKIE_PATH)
    return response


def _invite_form_response(
    request: Request,
    token: str,
    username: str,
    totp_secret: str,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    pre_csrf = secrets.token_urlsafe(32)
    response: Response = templates.TemplateResponse(
        request,
        "invite.html",
        {
            "token": token,
            "username": username,
            "pre_csrf": pre_csrf,
            "totp_secret": totp_secret,
            "totp_signature": _invite_totp_signature(token, totp_secret),
            "provisioning_uri": totp_provisioning_uri(username, totp_secret),
            "min_password_length": MIN_PASSWORD_LENGTH,
            "error": error,
        },
        status_code=status_code,
    )
    _set_invite_csrf_cookie(response, pre_csrf)
    return response


@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_form(
    request: Request,
    token: str,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    now = datetime.now(UTC)
    client_ip = resolve_client_ip(request)
    if not storage.reserve_ip_login_attempt(
        _invite_throttle_key(client_ip),
        now,
        ip_throttle_threshold(),
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    ):
        return _invalid_invite_response(request)
    invitation = get_open_invitation(storage, token, now)
    if invitation is None:
        return _invalid_invite_response(request)
    # Opening a valid link is not a failed guess: give the reservation back.
    storage.release_ip_login_attempt(_invite_throttle_key(client_ip), now)
    return _invite_form_response(request, token, invitation.username, generate_totp_secret())


@router.post("/invite/{token}")
def invite_submit(
    request: Request,
    token: str,
    password: str = Form(default=""),
    password_confirm: str = Form(default=""),
    totp_secret: str = Form(default=""),
    totp_signature: str = Form(default=""),
    totp_code: str = Form(default=""),
    pre_csrf: str = Form(default=""),
    pre_csrf_cookie: str | None = Cookie(default=None, alias=PRE_SESSION_CSRF_COOKIE_NAME),
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    require_csrf(pre_csrf_cookie, pre_csrf)

    now = datetime.now(UTC)
    client_ip = resolve_client_ip(request)
    throttle_key = _invite_throttle_key(client_ip)
    if not storage.reserve_ip_login_attempt(
        throttle_key,
        now,
        ip_throttle_threshold(),
        ip_throttle_window_s(),
        ip_throttle_duration_s(),
    ):
        return _invalid_invite_response(request)

    invitation = get_open_invitation(storage, token, now)
    if invitation is None:
        return _invalid_invite_response(request)

    expected_signature = _invite_totp_signature(token, totp_secret)
    if not hmac.compare_digest(expected_signature, totp_signature):
        # Tampered or stale secret: start over with a fresh, server-signed one.
        return _invite_form_response(
            request,
            token,
            invitation.username,
            generate_totp_secret(),
            error="Die Eingaben waren ungültig. Bitte richten Sie die Authenticator-App neu ein.",
            status_code=400,
        )

    def retry(message: str) -> Response:
        return _invite_form_response(
            request, token, invitation.username, totp_secret, error=message, status_code=400
        )

    if password != password_confirm:
        return retry("Die Passwörter stimmen nicht überein.")
    if len(password) < MIN_PASSWORD_LENGTH:
        return retry(f"Das Passwort muss mindestens {MIN_PASSWORD_LENGTH} Zeichen lang sein.")

    user = accept_invitation(storage, token, password, totp_secret, totp_code, now)
    if user is None:
        # Wrong code, or the link was used / the name taken in the meantime:
        # the latter re-checks to the same page as any dead link.
        if (
            get_open_invitation(storage, token, now) is None
            or storage.get_ui_user_by_username(invitation.username) is not None
        ):
            return _invalid_invite_response(request)
        return retry("Der Bestätigungscode ist nicht korrekt. Bitte erneut versuchen.")

    storage.release_ip_login_attempt(throttle_key, now)
    response: Response = RedirectResponse(
        url="/ui/login?invited=1", status_code=303
    )
    response.delete_cookie(key=PRE_SESSION_CSRF_COOKIE_NAME, path=_INVITE_COOKIE_PATH)
    return response


@router.post("/logout")
def logout(
    request: Request,
    session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authenticated: AuthenticatedUiSession = Depends(require_ui_user),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    del request  # not needed once `require_ui_user` has already run
    assert session_token is not None  # `require_ui_user` would have redirected otherwise
    delete_session(storage, session_token)
    response = RedirectResponse(url="/ui/login", status_code=303)
    _clear_session_cookie(response)
    return response


# -- passkeys / WebAuthn account management (P6.2) -----------------------------------


@router.post("/account/webauthn/register/begin")
def webauthn_register_begin(
    request: Request,
    totp_code: str = Form(default=""),
    authenticated: AuthenticatedUiSession = Depends(require_ui_user),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    """Starts a passkey registration ceremony -- task requirement:
    "registration (logged-in user, CSRF, re-auth with current second
    factor)". Every account always has a TOTP secret (P6.2 keeps TOTP
    mandatory, passkeys are an *additional* option -- see
    `fleet/ui_auth.py`'s module docstring), so a fresh TOTP code is always
    available as the re-auth channel regardless of whether this is the
    user's first passkey or a later one.

    **Re-auth failure uses a generic 403**, deliberately not distinguishing
    "wrong code" from "WebAuthn not configured" or any other reason, for
    the same "do not hand an attacker a more precise oracle" reasoning as
    the login form's own generic failure (this is a *second* factor check,
    exactly as security-sensitive as the login one)."""

    del request
    if not webauthn_auth.is_configured(storage):
        raise HTTPException(status_code=404, detail="WebAuthn is not configured.")

    from fleet.ui_account import recently_confirmed

    now = datetime.now(UTC)
    user = authenticated.user
    if not recently_confirmed(authenticated, now):
        # Keep the original account's fresh TOTP re-check for direct callers.
        try:
            totp_secret = decrypt_totp_secret(user.totp_secret, user.id, totp_key())
        except (TotpKeyError, TotpDecryptionError):
            raise HTTPException(status_code=403, detail="Re-authentication failed.") from None
        matched_step = verify_totp(totp_secret, totp_code, now, user.last_totp_step)
        if matched_step is None or not storage.record_ui_login_success(
            user.id, matched_step, expected_secret=user.totp_secret,
        ):
            raise HTTPException(status_code=403, detail="Re-authentication failed.")

    options_json = webauthn_auth.begin_registration(
        storage, user, authenticated.session.token_hash, now
    )
    return JSONResponse(content=json.loads(options_json))


@router.post("/account/webauthn/register/complete")
def webauthn_register_complete(
    request: Request,
    challenge_id: str = Form(...),
    credential_json: str = Form(...),
    label: str = Form(...),
    authenticated: AuthenticatedUiSession = Depends(require_ui_user),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    del request
    if not webauthn_auth.is_configured(storage):
        raise HTTPException(status_code=404, detail="WebAuthn is not configured.")

    stripped_label = label.strip()[:255] or "Passkey"
    try:
        parsed_challenge_id = int(challenge_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid challenge id.") from None

    now = datetime.now(UTC)
    outcome = webauthn_auth.complete_registration(
        storage,
        authenticated.user,
        authenticated.session.token_hash,
        parsed_challenge_id,
        credential_json,
        stripped_label,
        now,
    )
    if not outcome.ok or outcome.credential_id is None:
        raise HTTPException(status_code=400, detail="Could not register this passkey.")

    storage.write_webauthn_credential_audit_log(
        authenticated.user.username, "created", outcome.credential_id, stripped_label
    )
    return RedirectResponse(url="/ui/account/webauthn", status_code=303)


@router.post("/account/webauthn/delete")
def webauthn_delete_credential(
    request: Request,
    credential_id: str = Form(...),
    authenticated: AuthenticatedUiSession = Depends(require_ui_user),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    """Removes one of the logged-in user's own passkeys (task requirement:
    "removable in the UI"). Scoped to `authenticated.user.id` by
    `Storage.delete_webauthn_credential` itself -- a crafted `credential_id`
    belonging to a different account simply matches no row."""

    del request
    try:
        raw_credential_id = bytes.fromhex(credential_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid credential id.") from None

    from fleet.ui_account import recently_confirmed

    if not recently_confirmed(authenticated, datetime.now(UTC)):
        return RedirectResponse("/ui/account?confirm=1#sicherheit", status_code=303)

    deleted = storage.delete_webauthn_credential(raw_credential_id, authenticated.user.id)
    if deleted:
        storage.write_webauthn_credential_audit_log(
            authenticated.user.username, "deleted", raw_credential_id, ""
        )
    return RedirectResponse(url="/ui/account?saved=passkey_removed#passkeys", status_code=303)


@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    ansicht: str = "",
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Übersicht" (UI rebuild, phase 1: the owner's design draft) -- the
    start page: four portfolio metrics, the "Hier braucht es Sie" cards, one
    building card per property (a window per apartment), the "Zuletzt
    passiert" feed and, only while one is in flight, the rollout card. All
    derivation/German rendering happens in `fleet.ui_overview.build_overview`
    (and `fleet.ui_portfolio`); this route only wires the authenticated
    request to it and renders the template.

    `?ansicht=liste` switches the building cards to the flat apartment table
    (the draft's "Gebäude | Liste" toggle, as plain links -- no JavaScript);
    any other value is the building view."""

    now = datetime.now(UTC)
    overview = build_overview(storage, now)
    remember_overview(request, overview, now)
    list_view = (
        build_apartments_list_view(
            overview.tiles, overview.inbox, query="", property_filter="", state_filter=""
        )
        if ansicht == "liste"
        else None
    )
    response = templates.TemplateResponse(
        request,
        "index.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "overview": overview,
            "list_view": list_view,
            "alerts_nowhere": not _alert_channel_configured(storage),
            "undelivered": build_undelivered_alarms(storage, now),
            "can_manage_settings": Permission.SETTINGS_MANAGE in authenticated.permissions,
        },
    )
    return response


@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Aufgaben" -- the full action inbox (the same items "Hier braucht es
    Sie" on the Übersicht shows the first three of), in the draft's task-list
    style. Still behind `require_ui_user` like every `/ui` page. The data
    comes from the same `fleet.ui_overview.build_overview` as the Übersicht,
    so the sidebar badge, the Übersicht card counter and this page can never
    disagree."""

    now = datetime.now(UTC)
    overview = build_overview(storage, now)
    remember_overview(request, overview, now)
    response = templates.TemplateResponse(
        request,
        "tasks.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "overview": overview,
        },
    )
    return response


@router.get("/funk", response_class=HTMLResponse)
def signal_page(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """Show reported Zigbee reception for every apartment with view permission."""

    now = datetime.now(UTC)
    view = build_signal_view(storage.get_house_overview(include_zigbee=True), now)
    response = templates.TemplateResponse(
        request,
        "signal.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "view": view,
        },
    )
    return response


@router.get("/apartments", response_class=HTMLResponse)
def apartments_list(
    request: Request,
    q: str = "",
    property: str = "",  # noqa: A002 -- matches the `?property=` query parameter name
    state: str = "",
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Wohnungen" (UI-redesign stage 2, information-architecture area 2)
    -- a searchable (`?q=`), filterable (`?property=`, `?state=`) flat list
    of every apartment, reusing `fleet.ui_overview.build_overview`
    sorted tiles and task list (see `fleet.ui_apartments_list`'s own docstring).
    Every filter is a plain `GET` query parameter -- this page works
    without JavaScript, a plain `<form method="get">` round-trips exactly
    these three parameters."""

    overview = build_overview(storage, datetime.now(UTC))
    view = build_apartments_list_view(
        overview.tiles, overview.inbox, query=q, property_filter=property, state_filter=state
    )
    response = templates.TemplateResponse(
        request,
        "apartments_list.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "view": view,
        },
    )
    return response


# -----------------------------------------------------------------------------
# "Inventar" (P4.1, section 9's fourth view, section 20.4) -- properties,
# apartments, devices; create-property/create-apartment/register-device/
# edit-apartment forms. All derivation/German rendering happens in
# `fleet.ui_inventory`; these routes stay the thin HTTP layer this module's
# own docstring describes -- CSRF checked on every POST, a mandatory
# "Grund" (`reason`) field on the one form that changes an existing
# apartment's state/pilot_mode (`apartment_edit_submit`), none on the three
# pure-creation forms (`Storage.create_property`/`create_apartment`/
# `register_device` are not audit-logged, see their own docstrings).
# -----------------------------------------------------------------------------


def _first_length_error(*fields: tuple[str, str, int]) -> str | None:
    """`fields` is `(german_field_name, value, max_length)` triples, checked
    in order -- returns the first "too long" message, or `None` if every
    field fits. Cross-review, 2026-09-26: every free-text field is bounded
    to its column's length here, before `Storage` ever sees it -- "on
    PostgreSQL an over-length VARCHAR raises instead of truncating"
    (unlike SQLite, which the test suite runs against), so a value that
    fits in this repository's own tests could still 500 in a PostgreSQL
    or MariaDB (strict mode, `fleet/db_dialect.py`) deployment without
    this check. Mirrors the other validation errors in
    this file: a message, re-rendered with a 400, never a raised
    `DataError`/`IntegrityError` from the database layer."""

    for name, value, max_length in fields:
        if len(value) > max_length:
            return f"{name} darf höchstens {max_length} Zeichen lang sein."
    return None


def _inventory_response(
    request: Request,
    storage: Storage,
    authenticated: AuthenticatedUiSession,
    *,
    device_filter: str | None,
    error: str | None,
    status_code: int = 200,
    bereich: str | None = None,
    apartment_values: dict[str, str] | None = None,
) -> HTMLResponse:
    view = build_inventory_view(storage, device_filter)
    if bereich not in {"objekte", "basisstationen", "vorbereiten"}:
        requested = request.query_params.get("bereich")
        if requested in {"objekte", "basisstationen", "vorbereiten"}:
            bereich = requested
        elif device_filter is not None:
            bereich = "basisstationen"
        elif request.url.path.startswith("/ui/inventory/devices"):
            bereich = "basisstationen"
        else:
            bereich = "objekte"
    response = templates.TemplateResponse(
        request,
        "inventory.html",
        {
            "success": build_success_line(storage, request.query_params),
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "view": view,
            "error": error,
            "bereich": bereich,
            # Set only after a rejected "create apartment" form: it reopens
            # with the entered values and shows the error inside.
            "apartment_values": apartment_values,
        },
        status_code=status_code,
    )
    return response


@router.get("/inventory", response_class=HTMLResponse)
def inventory(
    request: Request,
    filter: str | None = None,
    bereich: str | None = None,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Inventar" (P4.1, section 9's fourth view) -- properties, apartments
    (each with its current device, if any), and every device not currently
    `in_service`, optionally narrowed by `?filter=in_storage` or
    `?filter=faulty` (section 20.4's own two named filters -- any other
    value is silently treated as "no filter", see
    `fleet.ui_inventory.build_inventory_view`)."""

    return _inventory_response(
        request, storage, authenticated, device_filter=filter, error=None, bereich=bereich
    )


@router.post("/inventory/properties")
def create_property_submit(
    request: Request,
    name: str = Form(...),
    address: str = Form(...),
    notes: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Creates a property (section 20.1). No `reason`/audit log -- a brand-
    new property changes no prior assignment, state, or token (see
    `Storage.create_property`'s own docstring)."""

    error = property_error(name.strip(), address.strip())
    if error is not None:
        return _inventory_response(
            request, storage, authenticated, device_filter=None, error=error, status_code=400
        )

    storage.create_property(name.strip(), address.strip(), notes.strip() or None)
    return RedirectResponse(url="/ui/inventory?bereich=objekte", status_code=303)


@router.post("/inventory/apartments")
def create_apartment_submit(
    request: Request,
    id: str = Form(...),
    property_id: str = Form(...),
    label: str = Form(...),
    floor: str = Form(""),
    orientation: str = Form(""),
    heating_circuits: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Creates an apartment (section 20.1/20.2 step 1). **The id is
    permanent and validated here** (`APARTMENT_ID_PATTERN`) -- non-empty,
    restricted charset, and (via `Storage.create_apartment`'s own primary
    key) unique; there is no field on this form, or any other, that could
    ever change it afterward. `state` always starts at
    `DEFAULT_APARTMENT_STATE` (`occupied`) and `pilot_mode` always at
    `False` -- section 21.4: "a newly created apartment is never
    accidentally in pilot mode" -- both changeable only via the separate
    "edit apartment" form, which requires a reason. No `reason`/audit log
    on *this* form either, same reasoning as `create_property_submit`."""

    def _rejected(message: str) -> HTMLResponse:
        return _inventory_response(
            request,
            storage,
            authenticated,
            device_filter=None,
            error=message,
            status_code=400,
            apartment_values={
                "id": id,
                "property_id": property_id,
                "label": label,
                "floor": floor,
                "orientation": orientation,
                "heating_circuits": heating_circuits,
            },
        )

    error: str | None = None
    parsed_property_id: int | None = None
    parsed_heating_circuits: int | None = None

    if not APARTMENT_ID_PATTERN.match(id):
        error = (
            "Die Wohnungs-ID darf nur Kleinbuchstaben, Ziffern und '-' "
            "(nicht am Anfang oder Ende) enthalten und darf nicht leer sein."
        )
    elif len(id) > MAX_APARTMENT_ID_LENGTH:
        error = f"Die Wohnungs-ID darf höchstens {MAX_APARTMENT_ID_LENGTH} Zeichen lang sein."
    elif not label.strip():
        error = "Bezeichnung darf nicht leer sein."
    else:
        error = _first_length_error(
            ("Bezeichnung", label.strip(), MAX_LABEL_LENGTH),
            ("Etage", floor.strip(), MAX_FLOOR_LENGTH),
            ("Ausrichtung", orientation.strip(), MAX_ORIENTATION_LENGTH),
        )
    if error is None:
        try:
            parsed_property_id = int(property_id)
        except ValueError:
            error = "Ungültige Liegenschaft."
        if error is None:
            try:
                parsed_heating_circuits = int(heating_circuits)
                if parsed_heating_circuits < 0:
                    raise ValueError
            except ValueError:
                error = "Anzahl Heizkreise: Bitte nur Ziffern eingeben, z. B. 3."

    if error is None and parsed_property_id is not None and storage.get_property(
        parsed_property_id
    ) is None:
        error = "Ungültige Liegenschaft."

    if error is not None:
        return _rejected(error)

    assert parsed_property_id is not None
    assert parsed_heating_circuits is not None

    try:
        storage.create_apartment(
            id,
            property_id=parsed_property_id,
            label=label.strip(),
            floor=floor.strip() or None,
            orientation=orientation.strip() or None,
            state=DEFAULT_APARTMENT_STATE,
            heating_circuits=parsed_heating_circuits,
            pilot_mode=False,
        )
    except ValueError as exc:
        error = (
            "Diese Wohnungs-ID war schon vergeben. Zu ihr gibt es noch einen Verlauf, "
            "wählen Sie eine andere."
            if isinstance(exc, ApartmentIdUsed)
            else "Diese Wohnungs-ID gibt es schon. Wählen Sie eine andere."
        )
        return _rejected(error)

    return RedirectResponse(url="/ui/inventory?bereich=objekte", status_code=303)


@router.post("/inventory/devices")
def register_device_submit(
    request: Request,
    id: str = Form(...),
    model: str = Form(...),
    acquisition_date: str = Form(...),
    image_version: str = Form(""),
    watchdog_version: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Registers a device (section 20.1/20.2 step 1). **`state` is always
    `registered`** -- there is no `state` field on this form at all
    (`Storage.register_device` itself has no `state` parameter, see its own
    docstring: "structurally impossible to violate, not merely validated
    away"). No `reason`/audit log, same reasoning as the two forms above."""

    required_fields = (id, model)
    image_version = image_version.strip() or UNKNOWN_VERSION
    watchdog_version = watchdog_version.strip() or UNKNOWN_VERSION
    if any(not field.strip() for field in required_fields):
        return _inventory_response(
            request,
            storage,
            authenticated,
            device_filter=None,
            error="Hardware-ID und Modell sind Pflichtfelder.",
            status_code=400,
        )

    length_error = _first_length_error(
        ("Seriennummer / Hardware-ID", id.strip(), MAX_DEVICE_ID_LENGTH),
        ("Modell", model.strip(), MAX_DEVICE_MODEL_LENGTH),
        ("Image-Version", image_version.strip(), MAX_VERSION_LENGTH),
        ("Watchdog-Version", watchdog_version.strip(), MAX_VERSION_LENGTH),
    )
    if length_error is not None:
        return _inventory_response(
            request, storage, authenticated, device_filter=None, error=length_error,
            status_code=400,
        )

    try:
        parsed_date = date.fromisoformat(acquisition_date)
    except ValueError:
        return _inventory_response(
            request,
            storage,
            authenticated,
            device_filter=None,
            error="Ungültiges Anschaffungsdatum (Format: JJJJ-MM-TT).",
            status_code=400,
        )

    try:
        storage.register_device(
            id.strip(),
            model=model.strip(),
            acquisition_date=parsed_date,
            image_version=image_version.strip(),
            watchdog_version=watchdog_version.strip(),
        )
    except DeviceExistsError:
        return _inventory_response(
            request, storage, authenticated, device_filter=None,
            error=f"Diese Hardware-ID ist schon registriert: {id.strip()}. "
            "Jede Basisstation hat eine eigene.",
            status_code=400,
        )
    except ValueError as exc:
        return _inventory_response(
            request, storage, authenticated, device_filter=None, error=str(exc), status_code=400
        )

    return RedirectResponse(url="/ui/inventory?bereich=basisstationen", status_code=303)


@router.get("/inventory/apartments/{apartment_id}/edit", response_class=HTMLResponse)
def apartment_edit_form(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """Renders the "edit apartment" form (label, floor, orientation,
    heating circuits, state, `pilot_mode`) -- section 20.3: "an apartment
    is not deleted, it is retired", so `state` includes `retired` as an
    ordinary choice here, not a separate delete action anywhere in this
    module."""

    record = storage.get_apartment(apartment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    response = templates.TemplateResponse(
        request,
        "inventory_apartment_edit.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment": record,
            "apartment_name": apartment_display_name(storage, record),
            "apartment_states": [
                (state.value, APARTMENT_STATE_LABELS[state.value]) for state in ApartmentState
            ],
            "error": None,
        },
    )
    return response


@router.post("/inventory/apartments/{apartment_id}/edit")
def apartment_edit_submit(
    request: Request,
    apartment_id: str,
    label: str = Form(...),
    floor: str = Form(""),
    orientation: str = Form(""),
    heating_circuits: str = Form(...),
    state: str = Form(...),
    pilot_mode: str = Form(""),
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Applies the "edit apartment" form (P4.1) -- **a non-empty `reason`
    is mandatory** (section 20.3: "every change to ... state ... is
    logged: who, when, why"; CLAUDE.md principle 5: `pilot_mode` changes
    are security-relevant and always logged with a mandatory reason) --
    `Storage.update_apartment` enforces this again itself and writes the
    audit entry in the same transaction as the change, see its own
    docstring for why this form does not special-case which fields
    actually changed. `pilot_mode` is an HTML checkbox: present (any
    value) means checked/`True`, absent means unchecked/`False` -- the
    same convention every HTML form uses, since an unchecked checkbox
    submits no field at all.
    """

    def _error(message: str) -> HTMLResponse:
        record = storage.get_apartment(apartment_id)
        assert record is not None  # an unknown id was a 404 above
        response = templates.TemplateResponse(
            request,
            "inventory_apartment_edit.html",
            {
                "ui_session": authenticated,
                "csrf_token": authenticated.session.csrf_token,
                "apartment": record,
                "apartment_name": apartment_display_name(storage, record),
                "apartment_states": [
                    (s.value, APARTMENT_STATE_LABELS[s.value]) for s in ApartmentState
                ],
                "error": message,
            },
            status_code=400,
        )
        return response

    existing_apartment = storage.get_apartment(apartment_id)
    if existing_apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    field_error = apartment_error(
        label.strip(),
        floor.strip(),
        orientation.strip(),
        heating_circuits.strip(),
        reason.strip(),
    )
    if field_error is not None:
        return _error(field_error)
    if state not in {s.value for s in ApartmentState}:
        return _error("Ungültiger Zustand.")
    parsed_heating_circuits = int(heating_circuits.strip())
    # F11: the pilot_mode toggle needs its own permission. Without it the
    # submitted field is ignored and the stored value stays (an absent
    # checkbox would otherwise silently switch pilot_mode off). The agent
    # still refuses `open_access` without pilot_mode on its own
    # (CLAUDE.md principle 5) -- this only protects the UI.
    new_pilot_mode = (
        bool(pilot_mode)
        if has_permission(authenticated, Permission.PILOT_MODE_SET)
        else existing_apartment.pilot_mode
    )
    storage.update_apartment(
        apartment_id,
        label=label.strip(),
        floor=floor.strip() or None,
        orientation=orientation.strip() or None,
        heating_circuits=parsed_heating_circuits,
        state=state,
        pilot_mode=new_pilot_mode,
        ui_username=authenticated.user.username,
        reason=reason.strip(),
    )
    return RedirectResponse(
        url=f"/ui/inventory?bereich=objekte&saved={quote(apartment_id, safe='')}",
        status_code=303,
    )


# -- edit a property, remove an empty property or apartment --------------------


def _property_edit_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    property_id: int,
    values: dict[str, str],
    *,
    error: str | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "inventory_property_edit.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "property_id": property_id,
            "values": values,
            "error": error,
        },
        status_code=400 if error else 200,
    )


@router.get("/inventory/properties/{property_id}/edit", response_class=HTMLResponse)
def property_edit_form(
    request: Request,
    property_id: int,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    record = storage.get_property(property_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unbekannte Liegenschaft.")
    values = {"name": record.name, "address": record.address, "notes": record.notes or ""}
    return _property_edit_response(request, authenticated, property_id, values)


@router.post("/inventory/properties/{property_id}/edit")
def property_edit_submit(
    request: Request,
    property_id: int,
    name: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    if storage.get_property(property_id) is None:
        raise HTTPException(status_code=404, detail="Unbekannte Liegenschaft.")
    values = {"name": name.strip(), "address": address.strip(), "notes": notes.strip()}
    error = property_error(values["name"], values["address"])
    if error is not None:
        return _property_edit_response(request, authenticated, property_id, values, error=error)
    storage.update_property(
        property_id,
        name=values["name"],
        address=values["address"],
        notes=values["notes"] or None,
        ui_username=authenticated.user.username,
    )
    return RedirectResponse(
        url=f"/ui/inventory?bereich=objekte&saved_property={property_id}", status_code=303
    )


def _removal_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    *,
    kind: str,
    name: str,
    action: str,
    back: str,
    blockers: list[tuple[str, str]],
    status_code: int = 200,
) -> HTMLResponse:
    """The question before removing: either the button or what is in the way."""

    return templates.TemplateResponse(
        request,
        "inventory_remove.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "kind": kind,
            "name": name,
            "action": action,
            "back": back,
            "blockers": removal_blocker_texts(blockers),
        },
        status_code=status_code,
    )


def _property_removal(
    request: Request,
    storage: Storage,
    authenticated: AuthenticatedUiSession,
    property_id: int,
    blockers: list[tuple[str, str]],
    status_code: int = 200,
) -> HTMLResponse:
    record = storage.get_property(property_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unbekannte Liegenschaft.")
    return _removal_response(
        request,
        authenticated,
        kind="Liegenschaft",
        name=record.name,
        action=f"/ui/inventory/properties/{property_id}/remove",
        back=f"/ui/inventory/properties/{property_id}/edit",
        blockers=blockers,
        status_code=status_code,
    )


@router.get("/inventory/properties/{property_id}/remove", response_class=HTMLResponse)
def property_remove_form(
    request: Request,
    property_id: int,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    blockers = storage.property_removal_blockers(property_id)
    return _property_removal(request, storage, authenticated, property_id, blockers)


@router.post("/inventory/properties/{property_id}/remove")
def property_remove_submit(
    request: Request,
    property_id: int,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    blockers = storage.remove_property(property_id, ui_username=authenticated.user.username)
    if blockers is None:
        raise HTTPException(status_code=404, detail="Unbekannte Liegenschaft.")
    if blockers:
        return _property_removal(request, storage, authenticated, property_id, blockers, 409)
    return RedirectResponse(
        url="/ui/inventory?bereich=objekte&deleted=property", status_code=303
    )


def _apartment_removal(
    request: Request,
    storage: Storage,
    authenticated: AuthenticatedUiSession,
    apartment_id: str,
    blockers: list[tuple[str, str]],
    status_code: int = 200,
) -> HTMLResponse:
    record = storage.get_apartment(apartment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")
    return _removal_response(
        request,
        authenticated,
        kind="Wohnung",
        name=apartment_display_name(storage, record),
        action=f"/ui/inventory/apartments/{quote(apartment_id, safe='')}/remove",
        back=f"/ui/inventory/apartments/{quote(apartment_id, safe='')}/edit",
        blockers=blockers,
        status_code=status_code,
    )


@router.get("/inventory/apartments/{apartment_id}/remove", response_class=HTMLResponse)
def apartment_remove_form(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> HTMLResponse:
    blockers = storage.apartment_removal_blockers(apartment_id)
    return _apartment_removal(request, storage, authenticated, apartment_id, blockers)


@router.post("/inventory/apartments/{apartment_id}/remove")
def apartment_remove_submit(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008
) -> Response:
    blockers = storage.remove_apartment(apartment_id, ui_username=authenticated.user.username)
    if blockers is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")
    if blockers:
        return _apartment_removal(request, storage, authenticated, apartment_id, blockers, 409)
    return RedirectResponse(
        url="/ui/inventory?bereich=objekte&deleted=apartment", status_code=303
    )


# -----------------------------------------------------------------------------
# "Vorbereiten"/"Bestätigen" (P4.2, section 20.2 steps 2/4, 15.3, 20.3) --
# prepare a device (generate a one-time registration code, shown exactly
# once), and confirm a `reported` device's verification code to release the
# assignment. Device-side registration itself (Ed25519 + signed challenge)
# is P4.2b, not this package -- see `fleet/storage.py`'s own "device
# registration" section for the storage-level rules these routes are a thin
# HTTP layer over.
#
# `agent-registration.json`'s address/fingerprint (section 15.3 step 1,
# 19.5) come from two environment variables, **deliberately with no
# default** (CLAUDE.md: "nothing hard-coded except the security
# principles"; no plausible placeholder value for either exists that would
# not itself look like a real deployment's configuration) -- if either is
# unset, the result page shows a clear hint instead of inventing one.
# -----------------------------------------------------------------------------

# Format (fixed by P5.0, docs/STATUS.md's own P5.0 section):
# `sha256:<64 lowercase hex characters>` -- the SHA-256 digest of the fleet
# server's own leaf certificate's raw DER bytes. This value is passed
# through as an opaque string here (never parsed or validated fleet-side --
# it is the *agent*'s pin to check, not this service's own), but must match
# what `agent.transport.parse_certificate_fingerprint` accepts, or a
# correctly-configured device would reject its own cloud.


@router.get("/inventory/devices/{device_id}/prepare", response_class=HTMLResponse)
def device_prepare_form(
    request: Request,
    device_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """Renders the "Vorbereiten" form (P4.2, section 20.2 step 2) -- the
    "Gerät wurde zurückgesetzt" checkbox is only shown/required for a
    device currently `in_storage` (`Storage.prepare_device` enforces this
    again itself; this is only the form's own rendering choice)."""

    device = storage.get_device(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Unbekanntes Gerät.")

    response = templates.TemplateResponse(
        request,
        "inventory_device_prepare.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "device": device,
            "error": None,
        },
    )
    return response


@router.post("/inventory/devices/{device_id}/prepare")
def device_prepare_submit(
    request: Request,
    device_id: str,
    confirmed_reset: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Generates a fresh one-time registration code (`Storage
    .prepare_device`) and renders the result page showing it **exactly
    once** -- the code is never logged (this route logs nothing at all)
    and never stored in plain text (only its hash, see `Storage
    .prepare_device`'s own docstring). `confirmed_reset` is an HTML
    checkbox, same convention as `apartment_edit_submit`'s `pilot_mode`
    above: present means checked/`True`, absent means unchecked/`False`.
    """

    device = storage.get_device(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Unbekanntes Gerät.")

    try:
        raw_code = storage.prepare_device(
            device_id,
            ui_username=authenticated.user.username,
            confirmed_reset=bool(confirmed_reset),
            now=datetime.now(UTC),
        )
    except ValueError as exc:
        response = templates.TemplateResponse(
            request,
            "inventory_device_prepare.html",
            {
                "ui_session": authenticated,
                "csrf_token": authenticated.session.csrf_token,
                "device": device,
                # the storage message names the stored state; the page shows the German label
                "error": str(exc).replace(
                    f"{device.state!r}",
                    f"„{DEVICE_LIFECYCLE_LABELS.get(device.state, device.state)}“",
                ),
            },
            status_code=400,
        )
        return response

    settings = read_settings(storage, PUBLIC_URL, CERT_FINGERPRINT)
    fleet_address = settings.get(PUBLIC_URL)
    certificate_fingerprint = settings.get(CERT_FINGERPRINT)
    registration_file_json: str | None = None
    if fleet_address and certificate_fingerprint:
        registration_file_json = AgentRegistrationFile(
            fleet_address=fleet_address,
            certificate_fingerprint=certificate_fingerprint,
            registration_code=raw_code,
        ).model_dump_json(indent=2)

    registration = storage.get_active_registration_for_device(device_id)
    expires_at = (
        format_local_datetime(registration.expires_at) if registration is not None else ""
    )

    response = templates.TemplateResponse(
        request,
        "inventory_device_prepared.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "device_id": device_id,
            "registration_code": raw_code,
            "registration_file_json": registration_file_json,
            "expires_at": expires_at,
        },
    )
    return response


def _confirm_response(
    request: Request,
    storage: Storage,
    authenticated: AuthenticatedUiSession,
    *,
    error: str | None,
    status_code: int = 200,
    submitted: dict[str, str] | None = None,
) -> HTMLResponse:
    view = build_confirm_view(storage)
    response = templates.TemplateResponse(
        request,
        "inventory_device_confirm.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "rows": view.rows,
            "apartments": view.apartments,
            "error": error,
            # A rejected form keeps its choices: otherwise a second try could
            # go to another apartment unnoticed.
            "submitted": submitted or {},
        },
        status_code=status_code,
    )
    return response


@router.get("/inventory/devices/confirm", response_class=HTMLResponse)
def device_confirm_list(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Bestätigen" (P4.2, section 20.2 step 4) -- every `reported` device,
    with its display fingerprint and report time, **never its verification
    code** (work order's explicit instruction -- see `fleet.ui_inventory
    .build_confirm_view`'s own docstring)."""

    return _confirm_response(request, storage, authenticated, error=None)


@router.post("/inventory/devices/{device_id}/confirm")
def device_confirm_submit(
    request: Request,
    device_id: str,
    apartment_id: str = Form(...),
    verification_code: str = Form(...),
    reason: str = Form(...),
    replace_previous: str = Form(""),
    previous_device_target_state: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Applies one device's confirmation form (P4.2, section 20.2 step 4,
    15.3 step 3, 20.3) -- **every rule (wrong code, retired apartment,
    "replace_previous" required, device already assigned elsewhere) is
    enforced by `Storage.confirm_device` itself**, this route only turns
    its `ValueError` into a re-rendered 400 with the message, the same
    pattern every other form in this module already follows.
    `replace_previous` is an HTML checkbox, same convention as `pilot_mode`/
    `confirmed_reset` above."""

    def _rejected(message: str) -> HTMLResponse:
        # The code itself is not filled in again: it was wrong or has to be read anew.
        return _confirm_response(
            request,
            storage,
            authenticated,
            error=message,
            status_code=400,
            submitted={
                "device_id": device_id,
                "apartment_id": apartment_id,
                "reason": reason,
                "replace_previous": replace_previous,
                "previous_device_target_state": previous_device_target_state,
            },
        )

    if not verification_code.strip():
        return _rejected("Bestätigungscode darf nicht leer sein.")
    if not reason.strip():
        return _rejected("Ein Grund ist erforderlich.")
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _rejected(length_error)

    try:
        storage.confirm_device(
            device_id,
            apartment_id,
            verification_code,
            ui_user=authenticated.user.username,
            reason=reason.strip(),
            replace_previous=bool(replace_previous),
            previous_device_target_state=previous_device_target_state or None,
            now=datetime.now(UTC),
        )
    except ValueError as exc:
        return _rejected(str(exc))

    return RedirectResponse(
        url=f"/ui/inventory?bereich=objekte&assigned={quote(device_id, safe='')}",
        status_code=303,
    )


# -----------------------------------------------------------------------------
# "Gerät ausbauen/tauschen" and "Zustand ändern" (P4.3, section 20.1/20.2) --
# remove/replace the device currently assigned to an apartment (closes the
# assignment, revokes the apartment's token, sets the removed device's new
# state, all in one transaction -- `Storage.remove_device`), and change a
# device's state manually outside that flow (`Storage.change_device_state`,
# `fleet.device_lifecycle`'s own transition table). Merged in here
# alongside P4.2's routes above -- both packages extend
# `fleet.ui_inventory`'s `ApartmentRow`/`DeviceRow` shapes rather than each
# keeping a competing one, see that module's own "Merged with P4.3" note.
# -----------------------------------------------------------------------------


@router.get(
    "/inventory/apartments/{apartment_id}/replace-device", response_class=HTMLResponse
)
def replace_device_form(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Gerät ausbauen / tauschen" (P4.3, section 20.2 device-swap steps
    1-2) -- the confirmation form: target state of the removed device
    (`faulty`/`in_storage`), a mandatory reason, and an optional
    pre-selected replacement device off the shelf linking straight to
    P4.2's "Vorbereiten" route (only a link, no assignment happens here --
    see `fleet.ui_inventory.build_replace_device_view`'s own docstring).
    404 for an unknown apartment or one with no device currently assigned
    (nothing to remove)."""

    view = build_replace_device_view(storage, apartment_id)
    if view is None:
        raise HTTPException(
            status_code=404, detail="Unbekannte Wohnung oder kein Gerät zugewiesen."
        )

    response = templates.TemplateResponse(
        request,
        "inventory_replace_device.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "view": view,
            "error": None,
        },
    )
    return response


@router.post("/inventory/apartments/{apartment_id}/replace-device")
def replace_device_submit(
    request: Request,
    apartment_id: str,
    expected_assignment_id: str | None = Form(None),
    target_state: str = Form(...),
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Applies "Gerät ausbauen / tauschen" -- closes the apartment's open
    assignment, sets the removed device's state, and revokes the
    apartment's agent token, all in one transaction
    (`Storage.remove_device`, see its own docstring for why an agent
    request with the old token gets 403 immediately afterward).

    `expected_assignment_id` -- a hidden field carrying the assignment id
    the form was rendered against (`fleet.ui_inventory
    .ReplaceDeviceView.current_assignment_id`), echoed back here and passed
    straight through to `Storage.remove_device`'s own parameter of the same
    name: a stale submit (someone else already replaced or removed the
    device in the meantime) or a tampered value naming a different
    assignment is refused there with a clear message, never silently acting
    on whatever happens to be open now (main-session decision following the
    confirm/remove race cross-review).

    **Typed `str | None`, not `int` (cross-review round 2 fix, same
    reasoning as `fleet.ui_apartment.clamp_history_days`'s own docstring):
    an `int`-typed `Form` parameter makes FastAPI/Pydantic reject a
    missing or non-integer value with a raw `422` *before* this route body
    ever runs** -- unlike `days` there is no sensible silent-fallback
    default here (there is no "default assignment"), so a missing/malformed
    value is instead treated as exactly the same "stale form" case
    `Storage.remove_device` itself refuses: the same `400` re-render, the
    same `fleet.device_lifecycle.STALE_ASSIGNMENT_MESSAGE` text, validated
    in the same place and order as every other field below -- after the
    CSRF check, same as `reason`/`target_state`."""

    view = build_replace_device_view(storage, apartment_id)
    if view is None:
        raise HTTPException(
            status_code=404, detail="Unbekannte Wohnung oder kein Gerät zugewiesen."
        )

    def _error(message: str) -> HTMLResponse:
        response = templates.TemplateResponse(
            request,
            "inventory_replace_device.html",
            {
                "ui_session": authenticated,
                "csrf_token": authenticated.session.csrf_token,
                "view": view,
                "error": message,
            },
            status_code=400,
        )
        return response

    try:
        parsed_expected_assignment_id = (
            int(expected_assignment_id) if expected_assignment_id is not None else None
        )
    except ValueError:
        parsed_expected_assignment_id = None
    if parsed_expected_assignment_id is None:
        return _error(STALE_ASSIGNMENT_MESSAGE)

    if not reason.strip():
        return _error("Ein Grund ist erforderlich.")
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _error(length_error)

    assignment = storage.get_current_assignment(apartment_id)
    try:
        storage.remove_device(
            apartment_id,
            expected_assignment_id=parsed_expected_assignment_id,
            target_state=target_state,
            reason=reason.strip(),
            ui_username=authenticated.user.username,
            now=datetime.now(UTC),
        )
    except ValueError as exc:
        return _error(str(exc))

    url = "/ui/inventory?bereich=objekte"
    if assignment is not None:
        url += (
            f"&removed={quote(assignment.device_id, safe='')}"
            f"&removed_from={quote(apartment_id, safe='')}"
        )
    return RedirectResponse(url=url, status_code=303)


@router.post("/inventory/devices/{device_id}/state")
def device_state_submit(
    request: Request,
    device_id: str,
    target_state: str = Form(...),
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_INVENTORY_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """The per-device "change state" form on `/ui/inventory` (P4.3, section
    20.1). Only the manual transitions
    `fleet.device_lifecycle.ALLOWED_MANUAL_DEVICE_TRANSITIONS` permits are
    ever applied -- `Storage.change_device_state` re-checks this itself
    (the same table, not a second one) and raises `ValueError` for
    anything else, including every transition out of `in_service` (only
    "Gerät ausbauen/tauschen" -- `replace_device_submit` above -- may end
    an `in_service` device's state) and out of `decommissioned` (terminal).
    **Cross-review integration (2026-09-26, main session):** a transition
    that leaves `prepared`/`reported`, or that moves into `decommissioned`,
    also invalidates the device's active registration in the same
    transaction (`Storage.change_device_state`'s own updated docstring) --
    a device manually reclassified away from an in-progress registration,
    or permanently retired, must not leave a still-valid registration/
    verification code pair around for `record_device_report`/
    `confirm_device` to still honor.
    """

    if storage.get_device(device_id) is None:
        raise HTTPException(status_code=404, detail="Unbekanntes Gerät.")

    if not reason.strip():
        return _inventory_response(
            request,
            storage,
            authenticated,
            device_filter=None,
            error="Ein Grund ist erforderlich.",
            status_code=400,
        )
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _inventory_response(
            request, storage, authenticated, device_filter=None, error=length_error,
            status_code=400,
        )

    try:
        storage.change_device_state(
            device_id, target_state, reason.strip(), authenticated.user.username,
            now=datetime.now(UTC),
        )
    except ValueError as exc:
        return _inventory_response(
            request, storage, authenticated, device_filter=None, error=str(exc),
            status_code=400,
        )

    return RedirectResponse(url="/ui/inventory?bereich=basisstationen", status_code=303)


# -----------------------------------------------------------------------------
# Stage-1 command buttons with confirmation (P5.1b, section 9: "the four to
# seven allowed commands as buttons with confirmation"). Two steps, both
# `require_ui_user`-gated: `command_confirm_form` (GET) names the apartment
# and the command in words and asks for a mandatory reason; only
# `command_confirm_submit` (POST, CSRF-checked) actually calls
# `Storage.create_command`. **Both routes are registered here, above
# `apartment_detail`'s own `{apartment_id:path}` route below** -- the same
# route-ordering rule that route's own comment already states: a fixed
# suffix under `/ui/apartments/...` must be registered before the greedy
# `:path` converter, or it is never reached.
#
# **`command` is a plain `str` path parameter, not `CommandType`-typed**,
# deliberately: a FastAPI/Pydantic-typed enum path parameter that fails to
# parse is a `422`, not the `404` the work package asks for ("an unknown
# command value in the URL -> 404, never reaches storage") -- mirrors
# `fleet/ui_routes.py::apartment_detail`'s own `days: str | None` reasoning
# for the identical "never a 422 for a value this module wants to validate
# itself" rule. `_parse_command_type` below is the one place both routes
# convert it, raising the 404 before `storage` is ever touched.
# -----------------------------------------------------------------------------


def _parse_command_type(command: str) -> CommandType:
    try:
        return CommandType(command)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Unbekannter Befehl.") from exc


def _command_confirm_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    *,
    apartment_id: str,
    apartment_label: str,
    command_type: CommandType,
    retired: bool,
    error: str | None,
    station_offline: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "command_confirm.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment_id": apartment_id,
            "apartment_label": apartment_label,
            "command": command_type.value,
            "command_label": COMMAND_TYPE_LABELS[command_type],
            "requires_lines": command_type == CommandType.FETCH_LOGS,
            "default_lines": DEFAULT_FETCH_LOGS_LINES,
            "min_lines": MIN_FETCH_LOGS_LINES,
            "max_lines": MAX_FETCH_LOGS_LINES,
            "retired": retired,
            "error": error,
            "station_offline": station_offline,
            "expiry_minutes": int(COMMAND_EXPIRY.total_seconds() // 60),
        },
        status_code=status_code,
    )
    return response


def _station_offline(storage: Storage, apartment_id: str) -> bool:
    """Convenience only (C10): True when the base station currently does not
    report (open absence alarm) or never reported. Used solely to show a
    warning on the confirm page; whether a command is executed is decided by
    the agent (expiry, id check), never by this flag."""

    detail = build_apartment_detail(storage, apartment_id, datetime.now(UTC), None)
    if detail is None:  # pragma: no cover -- callers checked the apartment exists
        return False
    return detail.never_reported or any(alarm.open for alarm in detail.alarms)


@router.get("/apartments/{apartment_id}/commands/{command}/confirm", response_class=HTMLResponse)
def command_confirm_form(
    request: Request,
    apartment_id: str,
    command: str,
    authenticated: AuthenticatedUiSession = _NEEDS_COMMANDS_SEND,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """Step one of two (section 9): names the apartment and the command in
    words, asks for a mandatory reason. Never calls `Storage.create_command`
    itself -- only the POST below does."""

    command_type = _parse_command_type(command)

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    return _command_confirm_response(
        request,
        authenticated,
        apartment_id=apartment_id,
        apartment_label=apartment.label,
        command_type=command_type,
        retired=apartment.state == "retired",
        error=None,
        station_offline=_station_offline(storage, apartment_id),
    )


async def _command_lines_submitted(request: Request) -> bool:
    """Distinguish an omitted field from a submitted empty string."""
    return "lines" in await request.form()


@router.post("/apartments/{apartment_id}/commands/{command}/confirm")
def command_confirm_submit(
    request: Request,
    apartment_id: str,
    command: str,
    reason: str = Form(...),
    lines: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_COMMANDS_SEND,
    lines_submitted: bool = Depends(_command_lines_submitted),  # noqa: B008
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Validate the confirmation and atomically create the command and audit.

    Invalid fields re-render with HTTP 400, including any `lines` field on
    commands other than `fetch_logs`. Duplicate submissions within the
    storage window redirect like a success without creating another row.
    """

    command_type = _parse_command_type(command)

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    def _error(message: str) -> HTMLResponse:
        return _command_confirm_response(
            request,
            authenticated,
            apartment_id=apartment_id,
            apartment_label=apartment.label,
            command_type=command_type,
            retired=apartment.state == "retired",
            error=message,
            station_offline=_station_offline(storage, apartment_id),
            status_code=400,
        )

    if apartment.state == "retired":
        return _error("Diese Wohnung ist außer Betrieb, Befehle sind nicht möglich.")

    if not reason.strip():
        return _error("Ein Grund ist erforderlich.")
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _error(length_error)

    parsed_lines: int | None = None
    if command_type == CommandType.FETCH_LOGS:
        try:
            parsed_lines = int(lines)
        except ValueError:
            return _error(
                f"Anzahl Zeilen muss eine Zahl zwischen {MIN_FETCH_LOGS_LINES} und "
                f"{MAX_FETCH_LOGS_LINES} sein."
            )
        if not (MIN_FETCH_LOGS_LINES <= parsed_lines <= MAX_FETCH_LOGS_LINES):
            return _error(
                f"Anzahl Zeilen muss zwischen {MIN_FETCH_LOGS_LINES} und "
                f"{MAX_FETCH_LOGS_LINES} liegen."
            )
    elif lines_submitted:
        return _error("Dieser Befehl unterstützt keine Zeilenzahl.")

    storage.create_command_unless_duplicate(
        apartment_id,
        command_type,
        lines=parsed_lines,
        ui_username=authenticated.user.username,
        reason=reason.strip(),
        now=datetime.now(UTC),
    )

    # C02: one-shot confirmation via the same query-parameter pattern as
    # `bundle_cleanup_failed`; the value is validated against `CommandType`
    # when rendered, so nothing arbitrary is ever echoed.
    return RedirectResponse(
        url=(
            apartment_href(apartment_id)
            + f"?ansicht=wartung&befehl_gesendet={quote(command_type.value, safe='')}"
        ),
        status_code=303,
    )


# -----------------------------------------------------------------------------
# Desired state (P5.4b, section 13). Per-apartment only ("the fleet service
# knows no 'for all'") -- two steps, the same "GET renders, POST confirmed
# by the second POST writes" shape as the command-confirmation routes above,
# adapted for the extra data-entry step a desired state needs that a plain
# command confirmation does not (a command carries at most a reason and an
# optional line count, never per-service version/digest/window values).
#
# Both routes are registered here, above `apartment_detail`'s own
# `{apartment_id:path}` route below -- same route-ordering rule as the
# command-confirmation routes' own comment already states.
# -----------------------------------------------------------------------------

_WINDOW_TIME_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def _parse_window_time(value: str, field_label: str) -> time_of_day:
    if not _WINDOW_TIME_PATTERN.fullmatch(value):
        raise ValueError(f"{field_label} muss im Format HH:MM (00:00–23:59) sein.")
    hours, minutes = value.split(":")
    return time_of_day(hour=int(hours), minute=int(minutes))


def _parse_window_temp(value: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError("Außentemperatur muss eine Zahl sein.") from exc


def _desired_state_service_display_from_form(
    name: str, version: str, digest: str
) -> DesiredStateServiceDisplay:
    return DesiredStateServiceDisplay(
        name=name,
        label=DESIRED_STATE_SERVICE_LABELS[name],
        image=DISPLAY_SOURCES[name],
        version=version,
        digest=digest,
    )


def _build_desired_state_from_form(
    service_versions: dict[str, str], service_digests: dict[str, str],
    window_from: str, window_until: str, window_temp: str,
    z2m_external: Z2mExternalConfig | None = None,
) -> DesiredState:
    """Validates and assembles a `DesiredState` from raw form fields --
    used both by the edit step (first validation) and the confirm step
    (re-validation of the same, now hidden, fields -- **never trusted
    blindly just because they were already shown once**, the same
    "re-check everything server-side on the write itself" rule this
    codebase applies throughout, e.g. `apartment_edit_submit`).

    `revision=0` is a placeholder only -- `Storage.create_desired_state_revision`
    always recomputes the real revision number server-side and ignores
    this one (see that method's own docstring); a `DesiredState` value
    cannot be constructed without *some* `revision`, so this is the
    least meaningful value satisfying `Field(ge=0)`, not a hint.

    Raises `ValueError`/`pydantic.ValidationError` on any invalid field --
    both are treated identically by both call sites (a 400 with a message).
    """

    services = Services(
        **{
            name: ServiceState(
                image=DISPLAY_SOURCES[name],
                version=service_versions[name].strip(),
                digest=service_digests[name].strip(),
            )
            for name in DESIRED_STATE_SERVICE_ORDER
        }
    )
    window = UpdateWindow(
        from_=_parse_window_time(window_from, "Von"),
        until=_parse_window_time(window_until, "Bis"),
        not_below_outdoor_temp_c=_parse_window_temp(window_temp),
    )
    return DesiredState(
        revision=0, services=services, window=window, z2m_external=z2m_external
    )


def _desired_state_edit_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    *,
    apartment_id: str,
    apartment_label: str,
    retired: bool,
    services: list[DesiredStateServiceDisplay],
    window_from: str,
    window_until: str,
    window_temp: str,
    active_rollout_id: str | None,
    error: str | None,
    pilot_mode: bool = True,
    status_code: int = 200,
    z2m: ui_z2m_form.Z2mFormValues | None = None,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "desired_state_edit.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment_id": apartment_id,
            "apartment_label": apartment_label,
            "retired": retired,
            "services": services,
            "window_from": window_from,
            "window_until": window_until,
            "window_temp": window_temp,
            "max_version_length": MAX_VERSION_LENGTH,
            "active_rollout_id": active_rollout_id,
            "error": error,
            "pilot_mode": pilot_mode,
            "z2m": z2m if z2m is not None else ui_z2m_form.Z2mFormValues(mode="unmanaged"),
        },
        status_code=status_code,
    )
    return response


@router.get("/apartments/{apartment_id}/desired-state/edit", response_class=HTMLResponse)
def desired_state_edit_form(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_DESIRED_STATE_EDIT,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    current = storage.get_desired_state(apartment_id)
    if current is not None:
        desired = DesiredState.model_validate_json(current.state_json)
        services = [
            DesiredStateServiceDisplay(
                name=name,
                label=DESIRED_STATE_SERVICE_LABELS[name],
                image=DISPLAY_SOURCES[name],
                version=getattr(desired.services, name).version,
                digest=getattr(desired.services, name).digest,
            )
            for name in DESIRED_STATE_SERVICE_ORDER
        ]
        window_from = desired.window.from_.strftime("%H:%M")
        window_until = desired.window.until.strftime("%H:%M")
        window_temp = str(desired.window.not_below_outdoor_temp_c)
        z2m_prefill = ui_z2m_form.values_from_config(desired.z2m_external)
    else:
        z2m_prefill = ui_z2m_form.values_from_config(None)
        services = [
            _desired_state_service_display_from_form(name, "", "")
            for name in DESIRED_STATE_SERVICE_ORDER
        ]
        window_from = "09:00"
        window_until = "16:00"
        window_temp = "-2"

    active_rollout = storage.get_active_rollout_for_apartment(apartment_id)

    return _desired_state_edit_response(
        request,
        authenticated,
        apartment_id=apartment_id,
        apartment_label=apartment.label,
        retired=apartment.state == "retired",
        services=services,
        window_from=window_from,
        window_until=window_until,
        window_temp=window_temp,
        active_rollout_id=active_rollout.id if active_rollout is not None else None,
        error=None,
        pilot_mode=apartment.pilot_mode,
        z2m=z2m_prefill,
    )


@router.post("/apartments/{apartment_id}/desired-state/edit", response_class=HTMLResponse)
def desired_state_edit_submit(
    request: Request,
    apartment_id: str,
    version_thermoctl: str = Form(""),
    digest_thermoctl: str = Form(""),
    version_zigbee2mqtt: str = Form(""),
    digest_zigbee2mqtt: str = Form(""),
    version_mosquitto: str = Form(""),
    digest_mosquitto: str = Form(""),
    version_agent: str = Form(""),
    digest_agent: str = Form(""),
    window_from: str = Form(""),
    window_until: str = Form(""),
    window_temp: str = Form(""),
    z2m: ui_z2m_form.Z2mFormValues = Depends(ui_z2m_form.form_dependency),  # noqa: B008
    authenticated: AuthenticatedUiSession = _NEEDS_DESIRED_STATE_EDIT,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Step one's own submit: validates every field server-side and, on
    success, renders the confirmation page (step two) -- never writes a
    revision itself (`desired_state_confirm_submit` below is the only
    place `Storage.create_desired_state_revision` is ever called)."""

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    service_versions = {
        "thermoctl": version_thermoctl,
        "zigbee2mqtt": version_zigbee2mqtt,
        "mosquitto": version_mosquitto,
        "agent": version_agent,
    }
    service_digests = {
        "thermoctl": digest_thermoctl,
        "zigbee2mqtt": digest_zigbee2mqtt,
        "mosquitto": digest_mosquitto,
        "agent": digest_agent,
    }
    services_display = [
        _desired_state_service_display_from_form(
            name, service_versions[name], service_digests[name]
        )
        for name in DESIRED_STATE_SERVICE_ORDER
    ]
    active_rollout = storage.get_active_rollout_for_apartment(apartment_id)
    active_rollout_id = active_rollout.id if active_rollout is not None else None
    current = storage.get_desired_state(apartment_id)
    current_state = (
        DesiredState.model_validate_json(current.state_json) if current is not None else None
    )

    def _error(message: str) -> HTMLResponse:
        return _desired_state_edit_response(
            request,
            authenticated,
            apartment_id=apartment_id,
            apartment_label=apartment.label,
            retired=apartment.state == "retired",
            services=services_display,
            window_from=window_from,
            window_until=window_until,
            window_temp=window_temp,
            active_rollout_id=active_rollout_id,
            error=message,
            pilot_mode=apartment.pilot_mode,
            status_code=400,
            z2m=ui_z2m_form.display_values(z2m, current_state),
        )

    if apartment.state == "retired":
        return _error("Diese Wohnung ist außer Betrieb, ein Sollzustand kann nicht gesetzt werden.")

    for name in DESIRED_STATE_SERVICE_ORDER:
        length_error = _first_length_error(
            (
                DESIRED_STATE_SERVICE_LABELS[name] + " Version",
                service_versions[name].strip(),
                MAX_VERSION_LENGTH,
            )
        )
        if length_error is not None:
            return _error(length_error)

    try:
        desired = _build_desired_state_from_form(
            service_versions,
            service_digests,
            window_from,
            window_until,
            window_temp,
            ui_z2m_form.config_from_form(z2m, current_state),
        )
    except (ValueError, pydantic.ValidationError) as error:
        return _error(f"Ungültige Eingabe: {error}")

    both_changed = False
    if current is not None:
        previous = DesiredState.model_validate_json(current.state_json)
        both_changed = (
            previous.services.thermoctl.digest != desired.services.thermoctl.digest
            and previous.services.zigbee2mqtt.digest != desired.services.zigbee2mqtt.digest
        )

    response = templates.TemplateResponse(
        request,
        "desired_state_confirm.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment_id": apartment_id,
            "apartment_label": apartment.label,
            "services": [
                DesiredStateServiceDisplay(
                    name=name,
                    label=DESIRED_STATE_SERVICE_LABELS[name],
                    image=DISPLAY_SOURCES[name],
                    version=getattr(desired.services, name).version,
                    digest=getattr(desired.services, name).digest,
                )
                for name in DESIRED_STATE_SERVICE_ORDER
            ],
            "window_from": desired.window.from_.strftime("%H:%M"),
            "window_until": desired.window.until.strftime("%H:%M"),
            "window_temp": str(desired.window.not_below_outdoor_temp_c),
            "both_thermoctl_and_zigbee_changed": both_changed,
            "active_rollout_id": active_rollout_id,
            "error": None,
            "pilot_mode": apartment.pilot_mode,
            "z2m": ui_z2m_form.values_from_config(desired.z2m_external),
            "z2m_summary": ui_z2m_form.summary(desired.z2m_external),
        },
    )
    return response


@router.post("/apartments/{apartment_id}/desired-state/confirm")
def desired_state_confirm_submit(
    apartment_id: str,
    reason: str = Form(...),
    version_thermoctl: str = Form(""),
    digest_thermoctl: str = Form(""),
    version_zigbee2mqtt: str = Form(""),
    digest_zigbee2mqtt: str = Form(""),
    version_mosquitto: str = Form(""),
    digest_mosquitto: str = Form(""),
    version_agent: str = Form(""),
    digest_agent: str = Form(""),
    window_from: str = Form(""),
    window_until: str = Form(""),
    window_temp: str = Form(""),
    z2m: ui_z2m_form.Z2mFormValues = Depends(ui_z2m_form.form_dependency),  # noqa: B008
    authenticated: AuthenticatedUiSession = _NEEDS_DESIRED_STATE_EDIT,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """The actual write -- `Storage.create_desired_state_revision` is only
    ever called from here. Re-validates every field again (see
    `_build_desired_state_from_form`'s own docstring for why the hidden
    fields carried over from step one are never trusted blindly)."""

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")
    if apartment.state == "retired":
        raise HTTPException(
            status_code=400,
            detail="Diese Wohnung ist außer Betrieb, ein Sollzustand kann nicht gesetzt werden.",
        )

    if not reason.strip():
        raise HTTPException(status_code=400, detail="Ein Grund ist erforderlich.")
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        raise HTTPException(status_code=400, detail=length_error)

    service_versions = {
        "thermoctl": version_thermoctl,
        "zigbee2mqtt": version_zigbee2mqtt,
        "mosquitto": version_mosquitto,
        "agent": version_agent,
    }
    service_digests = {
        "thermoctl": digest_thermoctl,
        "zigbee2mqtt": digest_zigbee2mqtt,
        "mosquitto": digest_mosquitto,
        "agent": digest_agent,
    }
    current = storage.get_desired_state(apartment_id)
    current_state = (
        DesiredState.model_validate_json(current.state_json) if current is not None else None
    )
    try:
        desired = _build_desired_state_from_form(
            service_versions,
            service_digests,
            window_from,
            window_until,
            window_temp,
            ui_z2m_form.config_from_form(z2m, current_state),
        )
    except (ValueError, pydantic.ValidationError) as error:
        raise HTTPException(status_code=400, detail=f"Ungültige Eingabe: {error}") from error

    try:
        storage.create_desired_state_revision(
            apartment_id,
            desired,
            ui_username=authenticated.user.username,
            reason=reason.strip(),
            now=datetime.now(UTC),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    return RedirectResponse(
        url=apartment_href(apartment_id), status_code=303
    )


# -- rollouts (P5.4c, section 13, "Rules for the rollout") ----------------------


@router.get("/rollouts", response_class=HTMLResponse)
def rollout_list(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "rollout_list.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "entries": build_rollout_list(storage),
        },
    )
    return response


def _rollout_new_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    storage: Storage,
    *,
    service: str,
    version: str,
    digest: str,
    stagger_hours: str,
    timeout_hours: str,
    selected_apartment_ids: set[str],
    selected_test_apartment_id: str,
    error: str | None,
    status_code: int = 200,
) -> HTMLResponse:
    apartments = []
    property_names: dict[int | None, str] = {
        property_.id: property_.name for property_ in storage.list_properties()
    }
    for apartment in storage.list_apartments():
        if apartment.state == "retired":
            continue
        apartments.append(
            {
                "apartment_id": apartment.id,
                "label": apartment.label,
                "property_name": property_names.get(apartment.property_id, "Ohne Liegenschaft"),
                "pilot_mode": apartment.pilot_mode,
                "has_desired_state": storage.get_desired_state(apartment.id) is not None,
            }
        )
    response = templates.TemplateResponse(
        request,
        "rollout_new.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "service_options": list(ROLLOUT_SERVICE_LABELS.items()),
            "service": service,
            "version": version,
            "digest": digest,
            "stagger_hours": stagger_hours,
            "timeout_hours": timeout_hours,
            "max_version_length": MAX_VERSION_LENGTH,
            "apartments": apartments,
            "selected_apartment_ids": selected_apartment_ids,
            "selected_test_apartment_id": selected_test_apartment_id,
            "error": error,
        },
        status_code=status_code,
    )
    return response


@router.get("/rollouts/new", response_class=HTMLResponse)
def rollout_new_form(
    request: Request,
    authenticated: AuthenticatedUiSession = _NEEDS_ROLLOUTS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    return _rollout_new_response(
        request,
        authenticated,
        storage,
        service="thermoctl",
        version="",
        digest="",
        stagger_hours=f"{DEFAULT_STAGGER_HOURS:g}",
        timeout_hours=f"{DEFAULT_TIMEOUT_HOURS:g}",
        selected_apartment_ids=set(),
        selected_test_apartment_id="",
        error=None,
    )


@router.post("/rollouts/new", response_class=HTMLResponse)
def rollout_new_submit(
    request: Request,
    service: str = Form(""),
    version: str = Form(""),
    digest: str = Form(""),
    stagger_hours: str = Form(str(DEFAULT_STAGGER_HOURS)),
    timeout_hours: str = Form(str(DEFAULT_TIMEOUT_HOURS)),
    apartment_ids: list[str] = Form(default_factory=list),  # noqa: B008
    test_apartment_id: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_ROLLOUTS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Step one's own submit -- validates and, on success, renders the
    confirmation page (step two). Never calls `Storage.create_rollout`
    itself, same "the confirm step is the only writer" convention as
    `desired_state_edit_submit`/`desired_state_confirm_submit` above.

    **The apartment order sent to `Storage.create_rollout` is this
    route's own displayed apartment order (`storage.list_apartments()`,
    filtered to the checked ids), not the order the checkboxes happened to
    be clicked in** -- an HTML form does not preserve click order, and
    `Storage.create_rollout` moves the rollout's own test apartment to the
    front regardless, so any deterministic order is sufficient here.

    **P5.4e (project owner, 2026-10-02):** the landlord may mark exactly
    one apartment of the list as the rollout's own test apartment
    (`test_apartment_id`, a radio button in the template, deliberately not
    a checkbox -- exactly one or none). When none is marked, the first
    apartment of this route's own displayed order is the test apartment --
    resolved here (not left to `Storage.create_rollout`'s own identical
    fallback) so the confirm page can show the landlord which apartment
    that will be, explicitly, rather than leaving it implicit. This is
    independent of `ApartmentRecord.pilot_mode` -- the former "at least one
    selected apartment must carry `pilot_mode=True`" refusal is removed."""

    selected = set(apartment_ids)

    def _error(message: str) -> HTMLResponse:
        return _rollout_new_response(
            request,
            authenticated,
            storage,
            service=service,
            version=version,
            digest=digest,
            stagger_hours=stagger_hours,
            timeout_hours=timeout_hours,
            selected_apartment_ids=selected,
            selected_test_apartment_id=test_apartment_id.strip(),
            error=message,
            status_code=400,
        )

    if service not in ROLLOUT_SERVICE_LABELS:
        return _error("Unbekannter Dienst.")
    length_error = _first_length_error(("Version", version.strip(), MAX_VERSION_LENGTH))
    if length_error is not None:
        return _error(length_error)
    if not version.strip():
        return _error("Eine Version ist erforderlich.")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest.strip()):
        return _error("Ungültiger Digest (sha256:<64 Hex-Zeichen> erwartet).")
    try:
        stagger_hours_value = float(stagger_hours)
        timeout_hours_value = float(timeout_hours)
    except ValueError:
        return _error("Wartezeit und Zeitüberschreitung müssen Zahlen sein.")
    if stagger_hours_value < 0:
        return _error("Wartezeit darf nicht negativ sein.")
    if timeout_hours_value <= 0:
        return _error("Zeitüberschreitung muss positiv sein.")
    if not selected:
        return _error("Mindestens eine Wohnung ist erforderlich.")

    ordered_ids = [a.id for a in storage.list_apartments() if a.id in selected]

    test_apartment_id_stripped = test_apartment_id.strip()
    if test_apartment_id_stripped and test_apartment_id_stripped not in selected:
        return _error(
            "Die markierte Testwohnung muss eine der ausgewählten Wohnungen sein."
        )
    chosen_test_apartment_id = test_apartment_id_stripped or ordered_ids[0]
    ordered_ids = [chosen_test_apartment_id] + [
        a for a in ordered_ids if a != chosen_test_apartment_id
    ]

    return _rollout_confirm_response(
        request,
        authenticated,
        storage,
        service=service,
        version=version.strip(),
        digest=digest.strip(),
        stagger_hours=stagger_hours_value,
        timeout_hours=timeout_hours_value,
        apartment_ids=ordered_ids,
        test_apartment_id=chosen_test_apartment_id,
    )


def _rollout_confirm_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    storage: Storage,
    *,
    service: str,
    version: str,
    digest: str,
    stagger_hours: float,
    timeout_hours: float,
    apartment_ids: list[str],
    test_apartment_id: str,
    reason: str = "",
    refusal: RolloutRefusal | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "rollout_confirm.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "service": service,
            "service_label": ROLLOUT_SERVICE_LABELS.get(service, service),
            "version": version,
            "digest": digest,
            "stagger_hours": stagger_hours,
            "timeout_hours": timeout_hours,
            "ordered_apartment_ids": apartment_ids,
            "apartment_names": apartment_names(storage),
            "test_apartment_id": test_apartment_id,
            "reason": reason,
            "refusal": refusal,
            "can_edit_desired_state": has_permission(
                authenticated, Permission.DESIRED_STATE_EDIT
            ),
        },
        status_code=200 if refusal is None else 400,
    )


@router.post("/rollouts/confirm")
def rollout_confirm_submit(
    request: Request,
    reason: str = Form(...),
    service: str = Form(""),
    version: str = Form(""),
    digest: str = Form(""),
    stagger_hours: str = Form(str(DEFAULT_STAGGER_HOURS)),
    timeout_hours: str = Form(str(DEFAULT_TIMEOUT_HOURS)),
    apartment_ids: list[str] = Form(default_factory=list),  # noqa: B008
    test_apartment_id: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_ROLLOUTS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """The actual write -- `Storage.create_rollout` is only ever called
    from here, and re-validates every field again (the hidden fields
    carried over from step one are never trusted blindly, same rule
    `desired_state_confirm_submit` already applies).

    `test_apartment_id` is carried over as a hidden field from step one
    (where it was already resolved to an explicit value, never left
    blank, see `rollout_new_submit`'s own docstring) and passed straight
    through to `Storage.create_rollout`, which re-validates it against
    `apartment_ids` itself. A refusal shows the confirmation page again,
    in German, instead of an error response."""

    try:
        stagger_hours_value = float(stagger_hours)
        timeout_hours_value = float(timeout_hours)
    except ValueError as error:
        raise HTTPException(
            status_code=400, detail="Wartezeit und Zeitüberschreitung müssen Zahlen sein."
        ) from error

    def _refused(refusal: RolloutRefusal) -> HTMLResponse:
        return _rollout_confirm_response(
            request,
            authenticated,
            storage,
            service=service,
            version=version.strip(),
            digest=digest.strip(),
            stagger_hours=stagger_hours_value,
            timeout_hours=timeout_hours_value,
            apartment_ids=list(apartment_ids),
            test_apartment_id=test_apartment_id.strip(),
            reason=reason,
            refusal=refusal,
        )

    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _refused(RolloutRefusal(length_error))

    try:
        rollout = storage.create_rollout(
            service=service,
            version=version.strip(),
            digest=digest.strip(),
            apartment_ids=list(apartment_ids),
            stagger_hours=stagger_hours_value,
            timeout_hours=timeout_hours_value,
            ui_username=authenticated.user.username,
            reason=reason.strip(),
            test_apartment_id=test_apartment_id.strip() or None,
            now=datetime.now(UTC),
        )
    except RolloutRefused as error:
        return _refused(describe_refusal(storage, error))

    return RedirectResponse(
        url=f"/ui/rollouts/{quote(rollout.id, safe='')}", status_code=303
    )


@router.get("/rollouts/{rollout_id}", response_class=HTMLResponse)
def rollout_detail_view(
    request: Request,
    rollout_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    detail = build_rollout_detail(storage, rollout_id)
    if detail is None:
        raise HTTPException(status_code=404)  # the app's "Diese Seite gibt es nicht."
    response = templates.TemplateResponse(
        request,
        "rollout_detail.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "detail": detail,
        },
    )
    return response


@router.post("/rollouts/{rollout_id}/resume")
def rollout_resume_submit(
    rollout_id: str,
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_ROLLOUTS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """P5.4c scope item 2: "resumed ... only by explicit UI action"."""

    if not reason.strip():
        raise HTTPException(status_code=400, detail="Ein Grund ist erforderlich.")

    try:
        storage.resume_rollout(
            rollout_id,
            ui_username=authenticated.user.username,
            reason=reason.strip(),
            now=datetime.now(UTC),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    return RedirectResponse(
        url=f"/ui/rollouts/{quote(rollout_id, safe='')}", status_code=303
    )


@router.post("/rollouts/{rollout_id}/cancel")
def rollout_cancel_submit(
    rollout_id: str,
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_ROLLOUTS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """P5.4c scope item 2: "cancelled ... only by explicit UI action"."""

    if not reason.strip():
        raise HTTPException(status_code=400, detail="Ein Grund ist erforderlich.")

    try:
        storage.cancel_rollout(
            rollout_id,
            ui_username=authenticated.user.username,
            reason=reason.strip(),
            now=datetime.now(UTC),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    return RedirectResponse(
        url=f"/ui/rollouts/{quote(rollout_id, safe='')}", status_code=303
    )


# P5.5b, owner decision 2026-09-28: expiry 15 min. A constant (card AC4045E5): the
# project rule "nothing hard-coded" means identifiers, addresses and credentials.
RESTORE_KEY_BLOCK_TTL_S = 15 * 60.0


@router.post("/apartments/{apartment_id:path}/restore")
def apartment_restore_create(
    apartment_id: str,
    backup_id: str = Form(...),
    key_block_b64: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_BACKUPS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Creates one pending restore (P5.5b, the "Wiederherstellen" form) --
    login required, same CSRF check as every other state-changing `/ui`
    route (`require_ui_user`).

    **What this route receives, and does not:** `key_block_b64` is the
    *ciphertext* the landlord's browser produced
    (`fleet/static/ui/restore_form.js`, encrypted locally with the
    vendored age implementation to the assigned device's own recipient) --
    this route never reads, and `fleet.templates.ui.apartment.html`'s own
    key-input field never even has a `name` attribute for, the plaintext
    key itself (owner decision: "the key input field has NO `name`
    attribute, so it is never submitted, not even with JS disabled").

    **Validated, in order, before anything is stored:**

    1. `key_block_b64` must be valid base64 (`400` otherwise -- a
       malformed value here means the browser-side encryption step did
       not run correctly, or JS is disabled and something else posted to
       this endpoint by hand).
    2. The decoded bytes must be a real age file with **exactly one**
       X25519 recipient stanza (`fleet.age_key_block
       .validate_single_x25519_stanza`) -- refuses a plaintext key, a
       multi-recipient block, or anything else that does not structurally
       look like a single-recipient age ciphertext, `400`.
    3. `Storage.create_pending_restore` re-validates `backup_id` server-
       side (never trusts the form's own hidden field alone) and requires
       a currently assigned device -- `400` (`ValueError`'s own message)
       for either failure.

    Redirects back to the apartment page on success (`303`, the same
    "POST, then redirect" convention every other `/ui` mutation in this
    codebase already follows)."""

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    try:
        key_block = base64.b64decode(key_block_b64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Ungültiger Schlüssel-Block.") from error

    try:
        validate_single_x25519_stanza(key_block)
    except AgeKeyBlockError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    try:
        storage.create_pending_restore(
            apartment_id,
            backup_id,
            key_block,
            ui_username=authenticated.user.username,
            now=datetime.now(UTC),
            ttl_s=RESTORE_KEY_BLOCK_TTL_S,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    return RedirectResponse(
        url=apartment_href(apartment_id), status_code=303
    )


@router.get("/apartments/{apartment_id:path}/backups/{backup_id}/download")
def apartment_backup_download(
    apartment_id: str,
    backup_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_BACKUPS_MANAGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    backup_storage: BackupBlobStorage = Depends(get_backup_storage),  # noqa: B008
) -> Response:
    """Downloads one backup's raw stored bytes (P5.5a) -- **behind login**
    (`require_ui_user`, same as every other `/ui` route; an unauthenticated
    request redirects to the login page, never even reaching the lookup
    below), the work order's own explicit condition.

    Unknown `backup_id`, or one that belongs to a different apartment
    (`Storage.get_backup_for_apartment` returns `None` for both,
    deliberately indistinguishable -- see that method's own docstring) ->
    404. Served as `application/octet-stream` with a `Content-Disposition:
    attachment` filename that already carries the backup's own kind and id
    (so a landlord who downloads several does not end up with a folder of
    identically-named files) -- **not** re-encrypted, re-parsed, or
    otherwise touched: for `operational_data`, this is exactly the age
    file the agent produced, decryptable with `age -d -i <key> ...`
    unchanged (the "real age format" decision, `agent/encryption.py`'s own
    docstring); for `device_config`, the plain JSON the agent uploaded.
    """

    summary = storage.get_backup_for_apartment(apartment_id, backup_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="Unknown backup.")
    storage_path = storage.get_backup_storage_path(apartment_id, backup_id)
    if storage_path is None:  # pragma: no cover -- would mean the row above vanished mid-request
        raise HTTPException(status_code=404, detail="Unknown backup.")
    content = backup_storage.read(storage_path)

    extension = "age" if summary.kind == "operational_data" else "json"
    filename = f"{summary.kind}-{summary.backup_id}.{extension}"
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.get("/apartments/{apartment_id:path}/commands/{command_id}/bundle/download")
def apartment_diagnostic_bundle_download(
    apartment_id: str,
    command_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_COMMANDS_SEND,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    bundle_storage: DiagnosticBundleBlobStorage = Depends(get_bundle_storage),  # noqa: B008
) -> Response:
    """Downloads one `diagnostic_bundle`'s raw, still-encrypted stored
    bytes (P5.3b) -- **behind login** (`require_ui_user`, same as every
    other `/ui` route and the same explicit condition `apartment_backup_download`
    above already documents), keyed by the *command* it belongs to rather
    than by a separate bundle id (a diagnostic bundle is displayed next to
    its command in the "Befehle" history, not in its own list the way
    backups are -- there is no second id the template would otherwise need
    to carry).

    Unknown `command_id`, or one that belongs to a different apartment
    (`Storage.get_diagnostic_bundle_for_apartment_command` returns `None`
    for both, deliberately indistinguishable -- see that method's own
    docstring) -> 404. Served as `application/octet-stream`, **not**
    decrypted, re-parsed, or otherwise touched -- exactly the age file the
    agent produced, decryptable with `age -d -i <key> -o diagnose.tar
    <file>` unchanged (the ready-made command
    `fleet/templates/ui/apartment.html` already shows next to the download
    link, `DiagnosticBundleDisplay.age_decrypt_command`)."""

    summary = storage.get_diagnostic_bundle_for_apartment_command(apartment_id, command_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="Unknown diagnostic bundle.")
    storage_path = storage.get_diagnostic_bundle_storage_path(apartment_id, command_id)
    if storage_path is None:  # pragma: no cover -- would mean the row above vanished mid-request
        raise HTTPException(status_code=404, detail="Unknown diagnostic bundle.")
    content = bundle_storage.read(storage_path)

    filename = f"diagnostic-bundle-{summary.bundle_id}.age"
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


# -----------------------------------------------------------------------------
# Tenant change (P6.1, section 12's "Decided afterward" 2026-10-01): "an
# explicit UI action (confirmation, mandatory reason, audited) rotates the
# apartment's device token ... and deletes the apartment's heartbeats,
# events, faults, alarms and command log excerpts." Same two-step,
# GET-renders/POST-confirms shape as `command_confirm_form`/
# `command_confirm_submit` above -- `Storage.rotate_apartment_token_for_
# tenant_change` is the only place this actually happens, called only from
# the POST below, never the GET.
#
# Registered here, above `apartment_detail`'s own `{apartment_id:path}`
# route below -- the same route-ordering rule that route's own comment
# already states.
# -----------------------------------------------------------------------------


def _tenant_change_confirm_response(
    request: Request,
    authenticated: AuthenticatedUiSession,
    *,
    apartment_id: str,
    apartment_label: str,
    error: str | None,
    status_code: int = 200,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "tenant_change_confirm.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment_id": apartment_id,
            "apartment_label": apartment_label,
            "error": error,
        },
        status_code=status_code,
    )
    return response


@router.get("/apartments/{apartment_id}/tenant-change/confirm", response_class=HTMLResponse)
def tenant_change_confirm_form(
    request: Request,
    apartment_id: str,
    authenticated: AuthenticatedUiSession = _NEEDS_TENANT_CHANGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """Step one of two: names the apartment and spells out, in words, what
    the action does (rotates the token, deletes the apartment's history),
    and asks for a mandatory reason. Never calls `Storage.rotate_apartment
    _token_for_tenant_change` itself -- only the POST below does."""

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    return _tenant_change_confirm_response(
        request,
        authenticated,
        apartment_id=apartment_id,
        apartment_label=apartment.label,
        error=None,
    )


@router.post("/apartments/{apartment_id}/tenant-change/confirm")
def tenant_change_confirm_submit(
    request: Request,
    apartment_id: str,
    reason: str = Form(...),
    authenticated: AuthenticatedUiSession = _NEEDS_TENANT_CHANGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
    bundle_storage: DiagnosticBundleBlobStorage = Depends(get_bundle_storage),  # noqa: B008
) -> Response:
    """Validates the confirmation and performs the tenant change -- token
    rotation plus history deletion plus the audit entry, all in
    `Storage.rotate_apartment_token_for_tenant_change`'s one transaction
    (see that method's own docstring). Owner decision, 2026-10-02: also
    deletes the apartment's diagnostic bundles -- the metadata rows are
    gone by the time that call returns; this route deletes each returned
    blob path afterward (filesystem writes are not transactional with the
    database, same "row first, then blob" ordering
    `apartment_diagnostic_bundle_download`'s own sibling retention job
    already uses).

    **The blob-deletion loop never fails the request (cross-review fix,
    2026-10-02).** The tenant change itself -- the security-relevant part
    (token rotation, history deletion, the audit entry) -- has already
    committed by the time this loop runs; a single `OSError` deleting one
    blob file (a permissions problem, the file already gone, a transient
    disk error) must not turn an already-successful tenant change into a
    `500` or orphan every blob *after* the one that failed. Each delete is
    therefore wrapped individually: a failure is logged (the storage
    *path* only, never any blob content -- nothing sensitive to begin
    with, since this fleet never holds the decryption key) and the loop
    continues; the redirect always happens. If anything failed, a short,
    one-line notice is carried to the apartment page via a query
    parameter (`apartment_detail` reads it) -- a landlord who wants the
    file gone still learns it is not, rather than silently believing
    everything was cleaned up."""

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    def _error(message: str) -> HTMLResponse:
        return _tenant_change_confirm_response(
            request,
            authenticated,
            apartment_id=apartment_id,
            apartment_label=apartment.label,
            error=message,
            status_code=400,
        )

    if not reason.strip():
        return _error("Ein Grund ist erforderlich.")
    length_error = _first_length_error(("Grund", reason.strip(), MAX_REASON_LENGTH))
    if length_error is not None:
        return _error(length_error)

    outcome = storage.rotate_apartment_token_for_tenant_change(
        apartment_id, reason.strip(), authenticated.user.username, datetime.now(UTC)
    )
    bundle_cleanup_failed = False
    for storage_path in outcome.diagnostic_bundle_storage_paths:
        try:
            bundle_storage.delete(storage_path)
        except OSError:
            logger.warning(
                "Tenant change for %r: could not delete diagnostic bundle blob %r "
                "(continuing with the remaining ones).",
                apartment_id,
                storage_path,
            )
            bundle_cleanup_failed = True

    redirect_url = apartment_href(apartment_id)
    if bundle_cleanup_failed:
        redirect_url += "?bundle_cleanup_failed=1"
    return RedirectResponse(url=redirect_url, status_code=303)


# Fault acknowledgement (P6.3, section 12's "Decided afterward", 2026-10-01).
# Registered here, above `apartment_detail`'s own `{apartment_id:path}` route
# below -- same route-ordering rule as the command-confirmation/desired-state
# routes' own comments already state.
@router.post("/apartments/{apartment_id:path}/faults/acknowledge")
def fault_acknowledge_submit(
    apartment_id: str,
    fault_kind: str = Form(...),
    # Empty for a fault of the whole installation (the Zigbee bridge).
    zone: str = Form(""),
    since: str = Form(...),
    note: str = Form(""),
    authenticated: AuthenticatedUiSession = _NEEDS_FAULTS_ACKNOWLEDGE,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> Response:
    """Acknowledges one fault occurrence on "Eine Wohnung" (P6.3). Only ever
    called from that page's own "Quittieren" form -- `fault_kind`/`zone`/
    `since` are its hidden fields, carrying exactly the occurrence key
    `fleet.storage.FaultAcknowledgementRecord`'s docstring defines.

    **Re-validated against the apartment's *current* `open_faults`
    (`Storage.get_latest_heartbeat`), not trusted from the form alone** --
    an unknown `fault_kind` value, or a `(fault_kind, zone, since)` triple
    that does not match any fault the apartment's latest heartbeat actually
    reports as open right now, is rejected with 400 before
    `Storage.acknowledge_fault` is ever called. This is what keeps a
    stale or hand-crafted form from creating an acknowledgement row for an
    occurrence that was never genuinely open -- the same "the agent/cloud
    is not trusted to self-report what's valid" reasoning this package's
    other state-changing routes already apply to their own inputs.
    """

    apartment = storage.get_apartment(apartment_id)
    if apartment is None:
        raise HTTPException(status_code=404, detail="Unbekannte Wohnung.")

    try:
        parsed_kind = FaultKind(fault_kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Unbekannte Störungsart.") from exc

    try:
        parsed_since = datetime.fromisoformat(since)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ungültiger Zeitpunkt.") from exc

    stripped_note = note.strip() or None
    if stripped_note is not None:
        length_error = _first_length_error(("Hinweis", stripped_note, MAX_FAULT_ACK_NOTE_LENGTH))
        if length_error is not None:
            raise HTTPException(status_code=400, detail=length_error)

    latest = storage.get_latest_heartbeat(apartment_id)
    currently_open = latest is not None and any(
        fault.kind == parsed_kind
        and fault.zone == zone
        and fault.since.replace(tzinfo=None) == parsed_since.replace(tzinfo=None)
        for fault in latest.heartbeat.open_faults
    )
    if not currently_open:
        raise HTTPException(
            status_code=400,
            detail="Diese Störung ist derzeit nicht offen.",
        )

    storage.acknowledge_fault(
        apartment_id,
        parsed_kind.value,
        zone,
        parsed_since,
        acknowledged_by=authenticated.user.username,
        note=stripped_note,
        now=datetime.now(UTC),
    )

    return RedirectResponse(
        url=apartment_href(apartment_id), status_code=303
    )


# P3.2 review: any future `/ui/apartments/...` sub-route (a fixed suffix,
# not a `{apartment_id}`) **must** be registered above this one -- FastAPI/
# Starlette matches routes in registration order, and `{apartment_id:path}`
# below greedily matches everything after the prefix, including a literal
# segment like `/ui/apartments/export` that was meant for a different,
# more specific route. `/tasks` above is unaffected (a different top-level
# `/ui/...` path, not a `/ui/apartments/...` suffix).
#: The three tabs of "Eine Wohnung" (UI-redesign stage 2) -- "Überblick"
#: (faults with acknowledge, reachability timeline, battery/signal per
#: device), "Wartung" (commands, backups, restore, tenant change in a
#: separated danger zone), "Technik" (versions, system values, desired
#: state). Server-rendered via `?ansicht=`, not JavaScript (brief: "tabs
#: must work without JS") -- `apartment.html` shows only the active tab's
#: sections and marks its own nav link `aria-current="page"`.
APARTMENT_TABS = ("ueberblick", "wartung", "technik")
_DEFAULT_APARTMENT_TAB = "ueberblick"


def _normalize_apartment_tab(value: str | None) -> str:
    """An unknown/missing `?ansicht=` value falls back to the default tab
    rather than 404ing or 422ing -- the same "don't punish a stale or
    hand-typed URL" rule this module's other query parameters (e.g.
    `days` on this same route) already follow."""

    return value if value in APARTMENT_TABS else _DEFAULT_APARTMENT_TAB


@router.get("/apartments/{apartment_id:path}", response_class=HTMLResponse)
def apartment_detail(
    request: Request,
    apartment_id: str,
    days: str | None = None,
    ansicht: str | None = None,
    alarme_seite: str | None = None,
    stoerungen_seite: str | None = None,
    authenticated: AuthenticatedUiSession = _NEEDS_VIEW,
    storage: Storage = Depends(get_storage),  # noqa: B008 -- FastAPI's own idiom
) -> HTMLResponse:
    """"Eine Wohnung" (P3.2, section 9's second view). **`apartment_id` uses
    Starlette's `:path` converter, not the plain (default) `str` one.**
    `index.html`'s `urlpath` filter (`urllib.parse.quote(value, safe="")`)
    percent-encodes even a `/` inside an apartment id, exactly so it stays
    one path segment on the wire (a raw, unencoded `/` would otherwise be
    ambiguous with the route's own `/ui/apartments/` separator) -- but a
    `%2F` inside a URL is decoded by the ASGI server/client *before*
    Starlette's router ever splits the path into segments, so a plain
    `str` parameter (whose regex excludes `/`) never actually matches an id
    that contained one (**confirmed empirically**: a plain `{apartment_id}`
    route 404s for exactly this case). `:path` matches everything after the
    prefix, encoded slash included once decoded, and still round-trips a
    space/`<`/every other quoted character correctly -- verified for all of
    `/`, space, and `<` by this package's own tests.

    **`days` is `str | None`, not `int`, deliberately (cross-review round
    1 fix):** an `int`-typed FastAPI query parameter makes FastAPI/Pydantic
    itself reject a non-integer value (`?days=abc`, `?days=3.5`,
    `?days=1e400`) with a 422 *before* this function body ever runs --
    contradicting both this docstring's own earlier claim and
    `docs/STATUS.md`'s "never a 422" for this parameter. Accepting the raw
    string and handing it to `fleet.ui_apartment.clamp_history_days` lets
    *that* function be the single place that decides what counts as a
    valid `days` value; any value it cannot parse as a positive int
    degrades to the default (3), same as an out-of-range one.

    Unknown apartment -> 404, same layout (`base.html`'s nav/header still
    render), no data (`build_apartment_detail` returns `None`,
    `apartment.html` branches on that itself). All derivation/German
    rendering happens in `fleet.ui_apartment.build_apartment_detail`; this
    route only wires the authenticated request (plus the `days` query
    parameter) to it and renders the template.
    """

    detail = build_apartment_detail(
        storage, apartment_id, datetime.now(UTC), days, alarme_seite, stoerungen_seite
    )
    # Cross-review fix (2026-10-02): a one-shot notice carried via a query
    # parameter from `tenant_change_confirm_submit`'s own redirect -- the
    # tenant change itself always succeeds by the time that redirect
    # happens; this only ever says "some diagnostic bundle blob files
    # could not be removed", never anything about the rotation/deletion
    # itself. Deliberately just a presence check (`"1"` or anything else),
    # not parsed as a count or a list of paths -- the exact failure is
    # only ever in the server log, never echoed back into a URL a browser
    # history/referrer could carry.
    bundle_cleanup_failed = request.query_params.get("bundle_cleanup_failed") is not None
    command_sent_label: str | None = None
    sent_raw = request.query_params.get("befehl_gesendet")
    if sent_raw is not None:
        try:
            command_sent_label = COMMAND_TYPE_LABELS[CommandType(sent_raw)]
        except ValueError:
            command_sent_label = None
    active_tab = _normalize_apartment_tab(ansicht)
    report = storage.get_zigbee_topology(apartment_id) if active_tab == "ueberblick" else None
    topology = build_topology_view(report, datetime.now(UTC)) if report is not None else None
    # Human heading of the page (rebuilt UI): "Liegenschaft · Wohnung", floor
    # as eyebrow. Presentation only -- the technical id stays secondary text.
    place = apartment_id
    floor: str | None = None
    tone = ""
    sign: ApartmentSign | None = None
    if detail is not None:
        record = storage.get_apartment(apartment_id)
        property_record = (
            storage.get_property(record.property_id)
            if record is not None and record.property_id is not None
            else None
        )
        place = place_text(
            property_record.name if property_record is not None else None,
            detail.label,
            apartment_id,
        )
        floor = record.floor if record is not None else None
        tone = status_tone(detail.status)
        # The badge is the list's: same function, same open tasks (card 995FADF5).
        apartment_tasks = [
            item
            for item in build_overview(storage, datetime.now(UTC)).inbox
            if item.apartment_id == apartment_id
        ]
        sign = apartment_sign(detail.status, detail.status_label, apartment_tasks)
    response = templates.TemplateResponse(
        request,
        "apartment.html",
        {
            "ui_session": authenticated,
            "csrf_token": authenticated.session.csrf_token,
            "apartment_id": apartment_id,
            "detail": detail,
            "bundle_cleanup_failed": bundle_cleanup_failed,
            "command_sent_label": command_sent_label,
            "command_expiry_minutes": int(COMMAND_EXPIRY.total_seconds() // 60),
            "active_tab": active_tab,
            "topology": topology,
            "place": place,
            "floor": floor,
            "tone": tone,
            "sign": sign,
        },
        status_code=200 if detail is not None else 404,
    )
    return response


def _request_timezone(request: Request) -> ZoneInfo:
    provider = request.app.dependency_overrides.get(get_storage, get_storage)
    return ZoneInfo(read_settings(provider(), DISPLAY_TIMEZONE)[DISPLAY_TIMEZONE])


def install_security_headers(app: object) -> None:
    """Registers the `/ui`-scoped security-header middleware on `app`
    (a `fastapi.FastAPI` instance -- typed `object` here only to avoid a
    circular import with `fleet.app`, which imports this module).

    P3.0 requirement, applied to **every** `/ui` response, success or error
    (a redirect or a 403 needs the same headers as a rendered page -- an
    attacker does not stop mattering once a request fails): CSP without
    inline scripts (`default-src 'self'`), `X-Frame-Options: DENY`,
    `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` on
    everything but the static files -- set only here, so a new route cannot
    forget it.
    """

    @app.middleware("http")  # type: ignore[attr-defined,untyped-decorator]
    async def _security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        path = request.url.path
        zone_token = None
        if path.startswith("/ui/") and SESSION_COOKIE_NAME in request.cookies:
            if not path.startswith("/ui/static/"):
                try:
                    zone = await run_in_threadpool(_request_timezone, request)
                    zone_token = display_timezone.set(zone)
                except (SQLAlchemyError, ZoneInfoNotFoundError, ValueError):
                    logger.error("Fleet display time zone unavailable. Using Europe/Berlin.")
        try:
            response = await call_next(request)
        finally:
            if zone_token is not None:
                display_timezone.reset(zone_token)
        # Every response, API and UI alike (sim findings 20/21).
        response.headers["X-Content-Type-Options"] = "nosniff"
        if path == "/healthz" or path.startswith("/v1/"):
            # JSON only, never framed or rendered: the strictest policy.
            response.headers["Content-Security-Policy"] = "default-src 'none'"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/ui"):
            # `script-src 'self'` explicit, not merely inherited from
            # `default-src` (P5.5b: the restore form's vendored age JS,
            # `fleet/static/ui/vendor/age-encryption.vendor.js`, is the
            # first script this application ever serves) -- same-origin
            # only, no CDN, no inline (`'unsafe-inline'` is never added).
            # Redundant with `default-src 'self'` today (no other
            # `script-src`-governed directive is set), but explicit on
            # purpose: a future, narrower `default-src` change must not
            # silently loosen script loading along with it.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'"
            )
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            if not path.startswith("/ui/static/"):
                response.headers["Cache-Control"] = "no-store"
        return response


# The "Benutzer und Rollen" pages (F11) register on this router. Imported last
# because that module imports `router` and `templates` from here.
import fleet.ui_account  # noqa: E402,F401
import fleet.ui_external  # noqa: E402,F401
import fleet.ui_maintenance  # noqa: E402,F401
import fleet.ui_settings  # noqa: E402,F401
import fleet.ui_users_routes  # noqa: E402,F401
