"""One catalogue for Fleet's database-backed settings and environment precedence."""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fleet.alarms import (
    SMTP_FROM_ENV,
    SMTP_HOST_ENV,
    SMTP_PASSWORD_ENV,
    SMTP_PORT_ENV,
    SMTP_TLS_MODE_ENV,
    SMTP_TO_ENV,
    SMTP_USER_ENV,
    WEBHOOK_URLS_ENV,
    Notifier,
    load_notifiers_from_env,
)
from fleet.data_retention import FAULT_RETENTION_DAYS, HEARTBEAT_RETENTION_DAYS
from fleet.storage import BERLIN, Storage
from fleet.totp_crypto import TOTP_KEY_ENV, decrypt_secret, encrypt_secret, load_totp_key
from protocol.certificate_fingerprint import (
    InvalidCertificateFingerprint,
    parse_certificate_fingerprint,
)

PUBLIC_URL = "FLEET_PUBLIC_URL"
CERT_FINGERPRINT = "FLEET_CERT_FINGERPRINT"
TRUSTED_PROXIES = "FLEET_UI_TRUSTED_PROXIES"
WEBAUTHN_ORIGIN = "FLEET_WEBAUTHN_ORIGIN"
WEBAUTHN_RP_ID = "FLEET_WEBAUTHN_RP_ID"
WEBAUTHN_RP_NAME = "FLEET_WEBAUTHN_RP_NAME"
DISPLAY_TIMEZONE = "FLEET_DISPLAY_TIMEZONE"
EXTERNAL_STALE = "FLEET_EXTERNAL_STALE_AFTER_S"
BACKUP_STALE = "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S"
DEFAULT_EXTERNAL_STALE = 20 * 60
DEFAULT_BACKUP_STALE = 36 * 3600
RETENTION_HEARTBEAT_DAYS = "FLEET_RETENTION_HEARTBEAT_DAYS"
RETENTION_FAULT_DAYS = "FLEET_RETENTION_FAULT_DAYS"
RETENTION_LOG_DAYS = "FLEET_LOG_RETENTION_DAYS"
RETENTION_BUNDLE_DAYS = "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_DAYS"
# Fetched log excerpts and diagnostic bundles: two constants, so that a change to one never
# moves the other (they were two separate constants in `fleet.app` before).
LOG_RETENTION_DAYS = 14
BUNDLE_RETENTION_DAYS = 14
RETENTION_FIELDS = (
    RETENTION_HEARTBEAT_DAYS,
    RETENTION_FAULT_DAYS,
    RETENTION_LOG_DAYS,
    RETENTION_BUNDLE_DAYS,
)
MAX_RETENTION_DAYS = 3650
RETENTION_RANGE_HELP = f" Erlaubt sind 1 bis {MAX_RETENTION_DAYS} Tage."
RETENTION_DELETE_HELP = (
    " Ältere löscht Fleet beim nächsten stündlichen Lauf endgültig." + RETENTION_RANGE_HELP
)


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"
    default: str = ""
    help: str = ""
    length: int = 400
    # Stored in seconds, shown and typed in `unit` seconds (60 = minutes).
    unit: int = 1

    @property
    def secret(self) -> bool:
        return self.kind == "password"


SECTIONS: tuple[tuple[str, tuple[Field, ...]], ...] = (
    (
        "Adresse und Proxy",
        (
            Field(
                PUBLIC_URL,
                "Öffentliche Adresse",
                "url",
                help="Für Links, etwa Einladungen und die Einrichtung neuer Geräte.",
            ),
            Field(
                TRUSTED_PROXIES,
                "Vertrauenswürdige Proxys",
                help="IP-Adressen oder Netzbereiche, durch Kommas getrennt.",
            ),
            Field(
                CERT_FINGERPRINT,
                "Zertifikats-Fingerabdruck",
                help="Für neue Geräte. SHA-256 im Format sha256:… aus der Zertifikatsverwaltung.",
            ),
        ),
    ),
    (
        "Passkeys",
        (
            Field(WEBAUTHN_ORIGIN, "Adresse für Passkeys", "derived"),
            Field(WEBAUTHN_RP_ID, "Domain für Passkeys", "derived"),
            Field(WEBAUTHN_RP_NAME, "Angezeigter Name", default="thermoctl-fleet"),
        ),
    ),
    (
        "Benachrichtigungen",
        (
            Field(
                SMTP_HOST_ENV, "Mailserver (SMTP)", help="Der Server, der Alarm-Mails versendet."
            ),
            Field(
                SMTP_PORT_ENV,
                "SMTP-Port",
                "number",
                help="Leer übernimmt den Port der Verschlüsselung.",
            ),
            Field(SMTP_FROM_ENV, "Absenderadresse", "email"),
            Field(SMTP_TO_ENV, "Empfängeradressen", help="Mehrere Adressen durch Kommas trennen."),
            Field(SMTP_TLS_MODE_ENV, "SMTP-Verschlüsselung", "tls", "starttls"),
            Field(SMTP_USER_ENV, "SMTP-Benutzer", "password"),
            Field(SMTP_PASSWORD_ENV, "SMTP-Passwort", "password"),
            Field(
                WEBHOOK_URLS_ENV,
                "Webhook-Adressen",
                "password",
                help="HTTPS-Adressen, durch Kommas getrennt.",
                length=4096,
            ),
        ),
    ),
    (
        "Zeitzone und Grenzwerte",
        (
            Field(
                DISPLAY_TIMEZONE,
                "Zeitzone",
                default=BERLIN.key,
                help="Zeitzone für die Datums- und Uhrzeitanzeige, z. B. Europe/Berlin.",
            ),
            Field(
                EXTERNAL_STALE,
                "Externe Instanz überfällig nach (Minuten)",
                "number",
                str(DEFAULT_EXTERNAL_STALE),
                help="Meldet sich eine externe Instanz so lange nicht, gilt sie als ausgefallen.",
                unit=60,
            ),
            Field(
                BACKUP_STALE,
                "Sicherung überfällig nach (Stunden)",
                "number",
                str(DEFAULT_BACKUP_STALE),
                help="Ist die letzte Sicherung älter als dieser Wert, gilt sie als veraltet.",
                unit=3600,
            ),
        ),
    ),
    (
        "Aufbewahrung",
        (
            Field(
                RETENTION_HEARTBEAT_DAYS,
                "Statusmeldungen aufbewahren (Tage)",
                "number",
                str(HEARTBEAT_RETENTION_DAYS),
                help=(
                    "Ältere Statusmeldungen löscht Fleet beim nächsten stündlichen Lauf endgültig."
                    + RETENTION_RANGE_HELP
                ),
            ),
            Field(
                RETENTION_FAULT_DAYS,
                "Störungen aufbewahren (Tage)",
                "number",
                str(FAULT_RETENTION_DAYS),
                help=(
                    "Gilt für behobene Störungen, Alarme und Ereignisse; offene bleiben stehen."
                    + RETENTION_DELETE_HELP
                ),
            ),
            Field(
                RETENTION_LOG_DAYS,
                "Abgerufene Protokolle aufbewahren (Tage)",
                "number",
                str(LOG_RETENTION_DAYS),
                help="Aus Wohnungen abgerufene Protokoll-Auszüge." + RETENTION_DELETE_HELP,
            ),
            Field(
                RETENTION_BUNDLE_DAYS,
                "Diagnosepakete aufbewahren (Tage)",
                "number",
                str(BUNDLE_RETENTION_DAYS),
                help="Von Wohnungen abgerufene, verschlüsselte Diagnosepakete."
                + RETENTION_DELETE_HELP,
            ),
        ),
    ),
)
FIELDS = {field.name: field for _, fields in SECTIONS for field in fields}
SECRET_FIELDS = frozenset(name for name, field in FIELDS.items() if field.secret)
NOTIFIER_FIELDS = tuple(field.name for field in SECTIONS[2][1])


def to_display(field: Field, stored: str) -> str:
    """Stored seconds as the number the form shows (36 hours, not 129600)."""

    if field.unit == 1 or not stored.isascii() or not stored.isdigit():
        return stored
    return f"{int(stored) / field.unit:.2f}".rstrip("0").rstrip(".")


def from_display(field: Field, typed: str) -> str:
    """The typed number back to stored seconds; a value that is no number stays
    as typed so the usual validation rejects it."""

    if field.unit == 1 or not typed:
        return typed
    try:
        number = Decimal(typed) if typed.isascii() else Decimal("NaN")
        return str(int((number * field.unit).to_integral_value()))
    except (InvalidOperation, ValueError, OverflowError):
        return typed


def env_value(name: str) -> str | None:
    # Docker uses empty entries for unset optional fields in the .env template.
    return os.environ.get(name) or None


def _context(name: str) -> bytes:
    return f"fleet-setting:{name}".encode("ascii")


def encode_setting(name: str, value: str, key: bytes) -> str:
    return encrypt_secret(value, _context(name), key)


def decode_setting(name: str, value: str, key: bytes) -> str:
    return decrypt_secret(value, _context(name), key)


def rotate_setting_secrets(storage: Storage, old_key: bytes, new_key: bytes) -> None:
    from fleet.totp_crypto import TotpDecryptionError

    class Changed(Exception):
        pass

    for _ in range(5):
        stored = storage.fleet_settings(SECRET_FIELDS)
        replacements: dict[str, str | None] = {}
        for name, value in stored.items():
            try:
                plaintext = decode_setting(name, value, old_key)
            except TotpDecryptionError:
                decode_setting(name, value, new_key)
            else:
                replacements[name] = encode_setting(name, plaintext, new_key)
        if not replacements:
            return

        def unchanged(previous: dict[str, str], _: dict[str, str]) -> None:
            # Checked in the writing transaction: what the running service saved meanwhile wins.
            if any(previous.get(name) != stored[name] for name in replacements):  # noqa: B023
                raise Changed

        try:
            return storage.change_fleet_settings(replacements, unchanged)
        except Changed:
            continue
    raise TotpDecryptionError("The saved credentials keep changing; run the command again.")


def effective_values(
    names: Sequence[str], stored: Mapping[str, str], *, reveal: bool = False
) -> dict[str, str]:
    result = {}
    for name in names:
        field = FIELDS[name]
        if field.secret and not reveal:
            continue
        value = env_value(name)
        if value is None:
            value = stored.get(name, field.default)
            if value and field.secret:
                value = decode_setting(name, value, load_totp_key(env_value(TOTP_KEY_ENV)))
        if value:
            result[name] = value
    return result


def read_settings(storage: Storage, *names: str) -> dict[str, str]:
    from_database = [
        name for name in names if env_value(name) is None and FIELDS[name].kind != "derived"
    ]
    stored = storage.fleet_settings(from_database) if from_database else {}
    return effective_values(names, stored, reveal=True)


def passkey_values(values: Mapping[str, str]) -> tuple[str, str]:
    public = values.get(PUBLIC_URL, "")
    try:
        # Legacy deployments may provide an explicit alternate RP ID and origin.
        address = urlsplit(public)
        host = address.hostname or ""
        origin_host = f"[{host}]" if ":" in host else host
        port = address.port
        suffix = (
            f":{port}" if port and port != {"http": 80, "https": 443}.get(address.scheme) else ""
        )
        origin = f"{address.scheme}://{origin_host}{suffix}" if host else ""
    except ValueError:
        origin, host = "", ""
    return values.get(WEBAUTHN_ORIGIN, origin), values.get(WEBAUTHN_RP_ID, host)


def _https_address(value: str, *, origin_only: bool = False) -> bool:
    try:
        address = urlsplit(value)
        port = address.port
    except ValueError:
        return False
    return bool(
        address.scheme == "https"
        and address.hostname
        and address.hostname.isascii()
        and address.username is None
        and address.password is None
        and port != 0
        and not any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value)
        and not address.fragment
        and (not origin_only or (address.path in ("", "/") and not address.query))
    )


def valid_field(field: Field, value: str) -> bool:
    if len(value) > field.length or any(ord(char) < 32 for char in value):
        return False
    if not value:
        return True
    match field.name:
        case "FLEET_PUBLIC_URL":
            return _https_address(value, origin_only=True)
        case "FLEET_UI_TRUSTED_PROXIES":
            try:
                return all(
                    (network := ipaddress.ip_network(part.strip(), strict=True)).prefixlen
                    >= (16 if network.version == 4 else 32)
                    for part in value.split(",")
                )
            except ValueError:
                return False
        case "FLEET_CERT_FINGERPRINT":
            try:
                parse_certificate_fingerprint(value)
            except InvalidCertificateFingerprint:
                return False
            return True
        case "FLEET_ALERT_SMTP_PORT":
            return value.isascii() and value.isdigit() and 1 <= int(value) <= 65535
        case "FLEET_ALERT_SMTP_TLS_MODE":
            return value in {"starttls", "implicit"}
        case "FLEET_ALERT_WEBHOOK_URLS":
            return all(_https_address(part.strip()) for part in value.split(","))
        case "FLEET_DISPLAY_TIMEZONE":
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                return False
        case "FLEET_EXTERNAL_STALE_AFTER_S" | "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S":
            return value.isascii() and value.isdigit() and 60 <= int(value) <= 31 * 86400
        case name if name in RETENTION_FIELDS:
            return value.isascii() and value.isdigit() and 1 <= int(value) <= MAX_RETENTION_DAYS
    return True


def retention_days(storage: Storage) -> tuple[int, int, int, int]:
    """Heartbeat, fault, log and diagnostic-bundle retention in days, read on every run of
    the cleanup jobs: a value saved in the UI applies to the next run, no restart. The
    environment wins over the database; a value that is no number raises (logged by the
    job, retried at the next run) rather than silently falling back to the default."""

    values = read_settings(storage, *RETENTION_FIELDS)
    heartbeat, fault, log, bundle = (int(values[name]) for name in RETENTION_FIELDS)
    return heartbeat, fault, log, bundle


def notification_channels(storage: Storage, *, warn_if_empty: bool = False) -> list[Notifier]:
    values = read_settings(storage, *NOTIFIER_FIELDS)
    return configured_notifiers(values, warn_if_empty=warn_if_empty)


def configured_notifiers(
    values: dict[str, str],
    *,
    warn_if_empty: bool = False,
) -> list[Notifier]:
    return load_notifiers_from_env(
        values
        | {
            "FLEET_ALERT_SMTP_ALLOW_PLAINTEXT": os.environ.get(
                "FLEET_ALERT_SMTP_ALLOW_PLAINTEXT", ""
            )
        },
        warn_if_empty=warn_if_empty,
    )
