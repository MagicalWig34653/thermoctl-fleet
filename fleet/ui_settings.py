"""Role-protected server settings. Environment overrides are also checked on POST."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import FormData

from fleet.alarms import (
    SMTP_HOST_ENV,
    SMTP_PASSWORD_ENV,
    SMTP_USER_ENV,
    DeliveryProblem,
    send_test_notification,
)
from fleet.permissions import Permission
from fleet.server_settings import (
    FIELDS,
    MAX_RETENTION_DAYS,
    NOTIFIER_FIELDS,
    PUBLIC_URL,
    RETENTION_FIELDS,
    SECTIONS,
    WEBAUTHN_ORIGIN,
    WEBAUTHN_RP_ID,
    configured_notifiers,
    effective_values,
    encode_setting,
    env_value,
    from_display,
    notification_channels,
    passkey_values,
    to_display,
    valid_field,
)
from fleet.storage import Storage, get_storage
from fleet.totp_crypto import TotpKeyError
from fleet.ui_auth import AuthenticatedUiSession, require_permission, totp_key
from fleet.ui_routes import router, templates

logger = logging.getLogger(__name__)

_SettingsAdmin = Annotated[
    AuthenticatedUiSession, Depends(require_permission(Permission.SETTINGS_MANAGE))
]
_Db = Annotated[Storage, Depends(get_storage)]


class InputError(ValueError):
    """Validation message safe to display. Never includes submitted values.

    `field` names the form field the message is about; the page marks it."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class SettingsChanged(InputError):
    """The settings were edited since this form was opened."""


def _revision(values: Mapping[str, str]) -> str:
    fields = {name: value for name, value in values.items() if name in FIELDS}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _render(
    request: Request,
    admin: AuthenticatedUiSession,
    database: Storage,
    *,
    error: str = "",
    saved: bool = False,
    status: int = 200,
    draft: Mapping[str, str] | None = None,
    invalid_field: str | None = None,
    test_results: list[tuple[bool, str]] | None = None,
) -> HTMLResponse:
    try:
        stored = database.fleet_settings(FIELDS.keys())
    except SQLAlchemyError:
        logger.error("Server settings could not be read.")
        stored = {}
        error = "Die Einstellungen konnten nicht geladen werden. Laden Sie die Seite erneut."
        status = 503
    values = effective_values(tuple(FIELDS), stored)
    values[WEBAUTHN_ORIGIN], values[WEBAUTHN_RP_ID] = passkey_values(values)
    if draft:
        values.update(draft)
    sections: list[tuple[str, list[dict[str, Any]]]] = []
    for title, fields in SECTIONS:
        sections.append(
            (
                title,
                [
                    {
                        "field": field,
                        "value": (
                            values.get(field.name, "")
                            if draft and field.name in draft
                            else to_display(field, values.get(field.name, ""))
                        ),
                        "locked": env_value(field.name) is not None,
                        "configured": field.name in stored or env_value(field.name) is not None,
                        "invalid": field.name == invalid_field,
                    }
                    for field in fields
                ],
            )
        )
    response = templates.TemplateResponse(
        request,
        "settings.html",
        {
            "ui_session": admin,
            "csrf_token": admin.session.csrf_token,
            "sections": sections,
            "saved": saved and not error,
            "test_results": test_results,
            "error": error,
            "available": status != 503,
            "revision": _revision(stored),
        },
        status_code=status,
    )
    return response


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request, admin: _SettingsAdmin, database: _Db, saved: str = ""
) -> HTMLResponse:
    return _render(request, admin, database, saved=saved == "1")


async def _form_data(request: Request) -> FormData:
    return await request.form()


def _safe_draft(form: FormData) -> dict[str, str]:
    draft = {}
    for name, field in FIELDS.items():
        value = form.get(name)
        if (
            not isinstance(value, str)
            or field.secret
            or field.kind == "derived"
            or env_value(name) is not None
            or len(value) > field.length
            or (field.kind == "url" and "@" in value)
        ):
            continue
        draft[name] = value
    return draft


def _changes(form: FormData) -> dict[str, str | None]:
    changes: dict[str, str | None] = {}
    for name, field in FIELDS.items():
        clear = form.get(f"clear_{name}") == "1"
        value = form.get(name)
        if value is None:
            if not clear:
                continue
            value = ""
        if field.kind == "derived" or env_value(name) is not None:
            raise InputError(f"„{field.label}“ ist vorgegeben und kann hier nicht geändert werden.")
        if not isinstance(value, str):
            raise InputError(f"Prüfen Sie die Eingabe für „{field.label}“.", name)
        value = value if name == SMTP_PASSWORD_ENV else value.strip()
        value = from_display(field, value)
        if not valid_field(field, value):
            if name == PUBLIC_URL:
                raise InputError(
                    "Geben Sie unter „Öffentliche Adresse“ eine HTTPS-Adresse ohne Pfad ein.",
                    name,
                )
            if name in RETENTION_FIELDS:
                raise InputError(
                    f"„{field.label}“: Geben Sie eine ganze Zahl "
                    f"von 1 bis {MAX_RETENTION_DAYS} ein.",
                    name,
                )
            raise InputError(f"Prüfen Sie die Eingabe für „{field.label}“.", name)
        if clear and not field.secret:
            raise InputError(f"Leeren Sie das Feld „{field.label}“ direkt im Formular.")
        if field.secret:
            if clear and value:
                raise InputError(f"Ersetzen oder entfernen Sie „{field.label}“ in einem Schritt.")
            if clear:
                changes[name] = None
            elif value:
                changes[name] = encode_setting(name, value, totp_key())
        else:
            changes[name] = value or None
    return changes


def _validate_notifications(values: Mapping[str, str]) -> None:
    try:
        effective = effective_values(NOTIFIER_FIELDS, values, reveal=True)
        configured_notifiers(effective)
    except ValueError:
        raise InputError(
            "Prüfen Sie die Benachrichtigungen. Ein Mailserver benötigt eine "
            "Absenderadresse, mindestens eine Empfängeradresse und einen gültigen Port."
        ) from None

    if (
        effective.get(SMTP_HOST_ENV)
        and env_value(SMTP_HOST_ENV) is None
        and (env_value(SMTP_PASSWORD_ENV) or env_value(SMTP_USER_ENV))
    ):
        raise InputError(
            "Die SMTP-Zugangsdaten kommen aus der Serverkonfiguration. "
            "Hinterlegen Sie dort auch den zugehörigen Mailserver."
        )


_CHANNEL_NAMES = {"email": "E-Mail", "webhook": "Webhook"}
_DELIVERED_TEXTS = {
    "email": "Testnachricht an den Mailserver übergeben. Prüfen Sie das Postfach.",
    "webhook": "Testnachricht übergeben.",
}
_PROBLEM_TEXTS = {
    DeliveryProblem.UNREACHABLE: "Der Mailserver ist nicht erreichbar. "
    "Prüfen Sie Adresse und Port.",
    DeliveryProblem.LOGIN: "Der Mailserver hat Benutzername oder Passwort abgelehnt.",
    DeliveryProblem.ENCRYPTION: "Die verschlüsselte Verbindung kam nicht zustande. "
    "Prüfen Sie Verschlüsselung und Port.",
    DeliveryProblem.SENDER: "Der Mailserver hat die Absenderadresse abgelehnt.",
    DeliveryProblem.RECIPIENT: "Der Mailserver hat eine Empfängeradresse abgelehnt.",
    DeliveryProblem.REJECTED: "Der Mailserver hat die Nachricht abgelehnt.",
    DeliveryProblem.WEBHOOK: "Mindestens ein Webhook hat die Nachricht nicht angenommen. "
    "Prüfen Sie die Adressen.",
    DeliveryProblem.UNKNOWN: "Der Versand ist fehlgeschlagen. Details stehen im Serverprotokoll.",
}


@dataclass(frozen=True)
class _SaveFailure:
    error: str
    status: int
    draft: Mapping[str, str] | None = None
    invalid_field: str | None = None


def _values_in_effect(database: Storage) -> dict[str, str]:
    stored = database.fleet_settings(FIELDS.keys())
    return effective_values(tuple(FIELDS), stored, reveal=True)


def _save(database: Storage, form: FormData) -> bool | _SaveFailure:
    """Stores the submitted values; `True` if a value in effect changed. Storing
    the prefilled default of an untouched field is no change for the person."""

    def validate(previous: dict[str, str], candidate: dict[str, str]) -> None:
        if _revision(previous) != form.get("revision"):
            raise SettingsChanged(
                "Die Einstellungen wurden in der Zwischenzeit geändert. "
                "Prüfen Sie die aktuellen Werte und speichern Sie erneut."
            )
        if (
            candidate.get(SMTP_HOST_ENV)
            and previous.get(SMTP_HOST_ENV) != candidate.get(SMTP_HOST_ENV)
            and any(
                previous.get(name) and previous[name] == candidate.get(name)
                for name in (SMTP_USER_ENV, SMTP_PASSWORD_ENV)
            )
        ):
            raise InputError(
                "Der Mailserver wurde geändert. Geben Sie die SMTP-Zugangsdaten erneut ein "
                "oder entfernen Sie die gespeicherten Werte."
            )
        if any(previous.get(name) != candidate.get(name) for name in NOTIFIER_FIELDS):
            _validate_notifications(candidate)

    try:
        changes = _changes(form)
        changed = False
        if changes:
            before = _values_in_effect(database)
            database.change_fleet_settings(changes, validate)
            changed = _values_in_effect(database) != before
    except SettingsChanged as exc:
        return _SaveFailure(error=str(exc), status=409)
    except InputError as exc:
        return _SaveFailure(
            error=str(exc),
            status=400,
            draft=_safe_draft(form),
            invalid_field=exc.field,
        )
    except TotpKeyError:
        return _SaveFailure(
            error="Der Server kann Geheimnisse derzeit nicht speichern.",
            status=503,
        )
    except SQLAlchemyError:
        logger.error("Server settings could not be saved.")
        return _SaveFailure(
            error="Speichern fehlgeschlagen. Versuchen Sie es erneut.",
            status=500,
            draft=_safe_draft(form),
        )
    return changed


def _render_failure(
    request: Request,
    admin: AuthenticatedUiSession,
    database: Storage,
    failure: _SaveFailure,
    test_results: list[tuple[bool, str]] | None = None,
) -> HTMLResponse:
    return _render(
        request,
        admin,
        database,
        error=failure.error,
        status=failure.status,
        draft=failure.draft,
        invalid_field=failure.invalid_field,
        test_results=test_results,
    )


@router.post("/settings", response_class=HTMLResponse)
def settings_submit(
    request: Request,
    admin: _SettingsAdmin,
    database: _Db,
    form: Annotated[FormData, Depends(_form_data)],
) -> Response:
    saved = _save(database, form)
    if isinstance(saved, _SaveFailure):
        return _render_failure(request, admin, database, saved)
    return RedirectResponse("/ui/settings?saved=1", status_code=303)


@router.post("/settings/test-notification", response_class=HTMLResponse)
def settings_test_notification(
    request: Request,
    admin: _SettingsAdmin,
    database: _Db,
    form: Annotated[FormData, Depends(_form_data)],
) -> HTMLResponse:
    """Saves what was typed, then sends one test message with it, so the
    test never checks other values than the ones on the screen."""

    saved = _save(database, form)
    if isinstance(saved, _SaveFailure):
        note = f"Nicht gespeichert und nicht getestet. {saved.error}"
        return _render_failure(request, admin, database, saved, [(False, note)])

    try:
        results = send_test_notification(notification_channels(database), datetime.now(UTC))
    except (ValueError, TotpKeyError):
        logger.exception("Notification settings are unusable.")
        outcome = [(False, "Prüfen Sie die Benachrichtigungen. Die Angaben sind unvollständig.")]
    else:
        outcome = [
            (
                result.problem is None,
                f"{_CHANNEL_NAMES[result.channel]}: {_DELIVERED_TEXTS[result.channel]}"
                if result.problem is None
                else f"{_CHANNEL_NAMES[result.channel]}: Nicht zugestellt. "
                f"{_PROBLEM_TEXTS[result.problem]}",
            )
            for result in results
        ] or [
            (
                False,
                "Noch kein Mailserver eingerichtet. Tragen Sie ihn oben ein.",
            )
        ]
    if saved:
        outcome.insert(0, (True, "Einstellungen gespeichert."))
    return _render(request, admin, database, test_results=outcome)
