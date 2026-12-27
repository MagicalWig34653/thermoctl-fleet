"""Absence alarming (P2.2, section 8, layered on P2.1's storage).

Section 8's table lists nine alarm rules; all of them are built and listed in
`AlarmKind`. "Apartment not reporting" (three heartbeats missing, 6 minutes,
urgency high) is judged by receipt times alone, the other eight are read from
the apartment's heartbeats.
`AlarmKind` is a closed enum for the same reason `protocol.commands
.CommandType` is closed (CLAUDE.md): a new kind is a deliberate addition,
not a side effect of some other change.

**Against alarm fatigue (section 8):**

- **Exactly one alarm, not one per check run.** `check_absence_alarms`
  below is meant to run periodically (see `fleet/app.py`'s background
  task); an apartment that stays absent across many runs gets exactly one
  `AlarmRecord` (`fleet.storage.Storage.raise_alarm`) and, once it is
  notified, no further notification -- "repeated alarms of the same kind
  for the same apartment are bundled".
- **Every alarm has an all-clear.** When a heartbeat arrives again, the
  open alarm is cleared (`Storage.clear_alarm`) and the all-clear is
  notified once. A later, separate outage raises a *new* alarm row, not a
  reopening of the cleared one.
- **Never-reporting apartments are not alarmed.** Section 8 is silent on an
  apartment that has never sent a single heartbeat; inventing a rule for it
  here would be exactly the kind of guess CLAUDE.md warns against -- open
  point, see `docs/STATUS.md`.
- **"high, during the heating season"**: the heating season is not defined
  anywhere in the specification. Urgency is stored as `high` unconditionally;
  no season window is invented -- open point, see `docs/STATUS.md`.

**Notification channels are all configurable** (project owner decision,
2026-09-24, recorded in the work package): a small `Notifier` protocol with
two real implementations, `WebhookNotifier` (generic HTTP POST of JSON,
TLS verification never disabled) and `SmtpNotifier` (SMTP, TLS required by
default -- STARTTLS or implicit TLS; plaintext only via an explicit opt-in,
refused otherwise at config-parsing time, not at send time). Several
channels may be active at once (`_try_notify` below calls all of them; the
notification only counts as sent, and gets marked as such, if *all*
configured channels succeeded -- a single failing channel must not hide
behind a succeeding one, since a landlord relying on the failing channel
would otherwise never see the alarm). With no channel configured, alarms
are still recorded and logged (`LogNotifier`, the log-only fallback), and
`load_notifiers_from_env` logs a warning once at startup.

**A notification payload carries only apartment id, alarm kind, urgency,
and times** (the mail names the apartment by property and label instead of the
id) -- nothing from section 6 (no room temperature, setpoint,
schedule, absence period, tenant data) and nothing from an event's
`titel`/`text` (section 6 forbids these in the cloud outright; this module
never reads an `Event`, and no heartbeat value goes into a notification).
"""

from __future__ import annotations

import logging
import re
import smtplib
import ssl
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from enum import StrEnum
from typing import Literal, Protocol
from urllib.parse import quote

import httpx

from fleet.storage import AlarmRecord, Storage, aware_utc, naive_utc
from fleet.ui_format import format_local_datetime
from protocol import Heartbeat

logger = logging.getLogger(__name__)

# Section 8: "three heartbeats missing" -- the heartbeat interval itself is
# not part of this package (P2.3, agent side); six minutes is the number
# the specification's table gives directly, so it is used as a literal
# threshold here rather than derived from an interval this module has no
# other reason to know.
ABSENCE_THRESHOLD = timedelta(minutes=6)

# Section 8 "control stalled": older than three control cycles. The heartbeat
# does not carry the cycle length; 60 s is thermoctl's default.
STALLED_AFTER = 3 * timedelta(seconds=60)

# Section 8 "fault open" (longer than) and "battery low" (weakest cell under).
FAULT_OPEN_THRESHOLD = timedelta(hours=2)
BATTERY_LOW_PERCENT = 20

# Section 8 "disk full" (under) and "clock drift" (more than).
DISK_FULL_BELOW_PERCENT = 10
CLOCK_DRIFT_LIMIT_S = 60

# Section 8 "signal quality dropping": worst value under 30, "over several
# days" -- three days, each with at least one reading and none at or above.
SIGNAL_WEAK_BELOW = 30
SIGNAL_WEAK_DAYS = 3

# Section 8 "version gap": more than two versions behind.
VERSION_GAP_LIMIT = 2


class AlarmKind(StrEnum):
    """Closed enum, section 8's alarm-rule table: one value per rule.

    `UI_ACCOUNT_LOCKED` is the one deliberate exception to "section 8's
    table only" (P3.0 round 3, project owner decision 2026-09-25): it is
    not one of section 8's nine apartment alarm rules at all -- there is no
    apartment involved -- but "when an account gets locked, raise a
    notification through the existing P2.2 notifier channels" is exactly
    the same job this enum and `load_notifiers_from_env` already do, so a
    second, parallel notification system was not built just to keep this
    enum's membership literally restricted to section 8. See
    `notify_ui_account_locked` below for the (much smaller, apartment-free)
    payload this kind actually carries.
    """

    NOT_REPORTING = "not_reporting"
    THERMOCTL_UNREACHABLE = "thermoctl_unreachable"
    CONTROL_STALLED = "control_stalled"
    FAULT_OPEN = "fault_open"
    BATTERY_LOW = "battery_low"
    DISK_FULL = "disk_full"
    CLOCK_DRIFT = "clock_drift"
    SIGNAL_WEAK = "signal_weak"
    VERSION_GAP = "version_gap"
    UI_ACCOUNT_LOCKED = "ui_account_locked"


class Urgency(StrEnum):
    """Section 8's urgency column. `NOT_REPORTING` is always `HIGH` here --
    the specification's "high, during the heating season" is not
    implementable as written (the heating season is undefined anywhere in
    the document, see the module docstring), so no season gating exists."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


CONTROL_STALLED_NEXT_STEP = (
    "Die Heizung wird gerade nicht mehr geregelt. Bitte prüfen, ob sie in der Wohnung "
    "warm wird, und die Basisstation einmal kurz vom Strom trennen."
)

@dataclass(frozen=True)
class AlarmText:
    """The German wording of one apartment alarm kind -- the only place it is
    written down. Pages, the activity feed and mails all read it."""

    title: str
    cleared_title: str
    next_step: str
    # Mails say "Wohnung ..." where pages are already about one apartment.
    mail_title: str | None = None
    mail_cleared_title: str | None = None
    # Pages word the next step differently where the mail points to the page itself.
    page_next_step: str | None = None

    @property
    def on_page(self) -> str:
        return self.page_next_step or self.next_step


ALARM_TEXTS: dict[AlarmKind, AlarmText] = {
    AlarmKind.NOT_REPORTING: AlarmText(
        "Meldet sich nicht",
        "Meldet sich wieder",
        "Bitte vor Ort Strom und Netzwerk der Basisstation prüfen.",
        mail_title="Wohnung meldet sich nicht",
        mail_cleared_title="Wohnung meldet sich wieder",
    ),
    AlarmKind.THERMOCTL_UNREACHABLE: AlarmText(
        "Heizungssteuerung nicht erreichbar",
        "Heizungssteuerung wieder erreichbar",
        "Die Basisstation meldet sich, erreicht aber die Heizungssteuerung nicht. "
        "Bei einer neuen Basisstation bitte zuerst die Heizungssteuerung einrichten (ersten "
        "Benutzer anlegen), sonst prüfen, ob die Heizungssteuerung auf der Basisstation läuft.",
    ),
    AlarmKind.CONTROL_STALLED: AlarmText(
        "Regelung steht", "Regelung läuft wieder", CONTROL_STALLED_NEXT_STEP
    ),
    AlarmKind.FAULT_OPEN: AlarmText(
        "Störung seit über 2 Stunden offen",
        "Keine lange offene Störung mehr",
        "Bitte auf der Seite der Wohnung nachsehen, welche Störung offen ist, "
        "und sie vor Ort beheben.",
        page_next_step="Die offene Störung steht unter „Störungen“. Bitte vor Ort beheben.",
    ),
    AlarmKind.BATTERY_LOW: AlarmText(
        "Batterie fast leer",
        "Batterie wieder in Ordnung",
        "Bitte bei der nächsten Batterierunde in der Wohnung die Batterie tauschen.",
    ),
    AlarmKind.DISK_FULL: AlarmText(
        "Speicher der Basisstation fast voll",
        "Wieder genug Speicher frei",
        "Auf der Basisstation sind weniger als 10 % Speicher frei. Bitte bald die Person "
        "informieren, die sich um die Technik kümmert.",
    ),
    AlarmKind.CLOCK_DRIFT: AlarmText(
        "Uhr der Basisstation geht falsch",
        "Uhr der Basisstation geht wieder richtig",
        "Die Heizzeiten laufen dadurch zur falschen Zeit. Bitte das Netzwerk prüfen und "
        "die Basisstation einmal kurz vom Strom trennen.",
    ),
    AlarmKind.SIGNAL_WEAK: AlarmText(
        "Funkempfang seit Tagen schwach",
        "Funkempfang wieder in Ordnung",
        "Bitte beim nächsten Besuch prüfen, ob ein Gerät weit von der Basisstation "
        "entfernt ist und ein Gerät mit Netzstecker dazwischen helfen würde.",
    ),
    AlarmKind.VERSION_GAP: AlarmText(
        "Software veraltet",
        "Software wieder aktuell genug",
        "Diese Wohnung liegt mehr als zwei Versionen hinter anderen Wohnungen. Bitte die "
        "Person informieren, die sich um die Technik kümmert.",
    ),
}

_URGENCY_TEXTS = {"high": "hoch", "medium": "mittel", "low": "niedrig"}


def control_stalled(heartbeat: Heartbeat) -> bool | None:
    """Whether the last control decision in this heartbeat is too old, `None`
    if the heartbeat cannot tell. Both times are the base station's own
    clock, so a clock drift against the fleet does not matter. Right after a
    boot the last decision predates the outage and says nothing yet."""

    decision = heartbeat.control.last_decision if heartbeat.control else None
    if not heartbeat.thermoctl.reachable or decision is None:
        return None
    uptime = heartbeat.system.uptime_s
    if uptime is not None and timedelta(seconds=uptime) <= STALLED_AFTER:
        return None
    return aware_utc(heartbeat.sent_at) - aware_utc(decision) > STALLED_AFTER


def fault_open(heartbeat: Heartbeat) -> bool | None:
    """Whether a fault has been open too long, `None` if the heartbeat cannot
    tell (no fault list without thermoctl). Age on the base station's clock."""

    if not heartbeat.thermoctl.reachable:
        return None
    sent_at = aware_utc(heartbeat.sent_at)
    return any(
        sent_at - aware_utc(fault.since) > FAULT_OPEN_THRESHOLD for fault in heartbeat.open_faults
    )


def battery_low(heartbeat: Heartbeat) -> bool | None:
    """Whether the weakest battery is low, `None` if no device reports one."""

    weakest = heartbeat.devices.weakest_battery_percent if heartbeat.devices else None
    return None if weakest is None else weakest < BATTERY_LOW_PERCENT


def disk_full(heartbeat: Heartbeat) -> bool | None:
    """Whether less than a tenth of the disk is free, `None` if unreported. The
    data partition counts where there is one: a read-only system partition is
    always full (the apartment page hides it for the same reason)."""

    free = heartbeat.storage.data_free_percent if heartbeat.storage else None
    if free is None:
        free = heartbeat.system.disk_free_percent
    return None if free is None else free < DISK_FULL_BELOW_PERCENT


def clock_drift(heartbeat: Heartbeat) -> bool | None:
    drift = heartbeat.system.clock_drift_s
    return None if drift is None else abs(drift) > CLOCK_DRIFT_LIMIT_S


def signal_weak(
    storage: Storage,
    apartment_id: str,
    heartbeat: Heartbeat,
    received_at: datetime,
    is_open: bool,
) -> bool | None:
    """`False` as soon as the newest reading is good; `True` only after
    `SIGNAL_WEAK_DAYS` days of weak readings, `None` while that is not proven."""

    worst = heartbeat.devices.worst_signal_quality if heartbeat.devices else None
    if worst is None:
        return None
    if worst >= SIGNAL_WEAK_BELOW:
        return False
    if is_open:  # already proven, spare reading three days of heartbeats again
        return True
    days_with_a_reading: set[int] = set()
    # One day further back: proof needs a weak reading at least that old.
    since = received_at - timedelta(days=SIGNAL_WEAK_DAYS + 1)
    for at, value in storage.iter_signal_readings(apartment_id, since):
        if value >= SIGNAL_WEAK_BELOW:
            return None
        day = (received_at - at) // timedelta(days=1)
        if day >= SIGNAL_WEAK_DAYS:
            return True if len(days_with_a_reading) == SIGNAL_WEAK_DAYS else None
        days_with_a_reading.add(day)
    return None


_VERSION = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")


def _version_parts(version: str | None) -> tuple[int, int, int] | None:
    match = _VERSION.match(version or "")
    if match is None:
        return None
    major, minor, patch = (int(part or 0) for part in match.groups())
    return major, minor, patch


def version_distance(own: str | None, newest: str | None) -> int | None:
    """How many versions `own` is behind `newest`, counted at the first part of
    the version number that differs; `None` if either cannot be read."""

    mine, latest = _version_parts(own), _version_parts(newest)
    if mine is None or latest is None:
        return None
    if latest <= mine:
        return 0
    return next(b - a for a, b in zip(mine, latest, strict=True) if a != b)


@dataclass(frozen=True)
class NewestVersions:
    """The newest versions any apartment in operation reports. The fleet has no
    release list of its own, so this is what "behind" is measured against."""

    agent: str | None = None
    thermoctl: str | None = None


def newest_versions(heartbeats: Sequence[Heartbeat]) -> NewestVersions:
    def newest(versions: Sequence[str | None]) -> str | None:
        readable = [v for v in versions if _version_parts(v) is not None]
        return max(readable, key=lambda v: _version_parts(v) or (0, 0, 0), default=None)

    return NewestVersions(
        newest([h.agent for h in heartbeats]),
        newest([h.thermoctl.version for h in heartbeats]),
    )


def version_gap(heartbeat: Heartbeat, newest: NewestVersions) -> bool | None:
    distances = (
        version_distance(heartbeat.agent, newest.agent),
        version_distance(heartbeat.thermoctl.version, newest.thermoctl),
    )
    if any(d is not None and d > VERSION_GAP_LIMIT for d in distances):
        return True
    return None if None in distances else False


# Every other kind is urgency high.
_URGENCIES = {
    AlarmKind.FAULT_OPEN: Urgency.MEDIUM,
    AlarmKind.BATTERY_LOW: Urgency.LOW,
    AlarmKind.DISK_FULL: Urgency.MEDIUM,
    AlarmKind.CLOCK_DRIFT: Urgency.MEDIUM,
    AlarmKind.SIGNAL_WEAK: Urgency.LOW,
    AlarmKind.VERSION_GAP: Urgency.LOW,
}


def urgency_of(kind: AlarmKind) -> Urgency:
    """Section 8's urgency column; the three rules without an entry are high."""

    return _URGENCIES.get(kind, Urgency.HIGH)


def most_urgent(kinds: Collection[str]) -> AlarmKind | None:
    """The open alarm a page names first: highest urgency, then table order."""

    rank = list(Urgency)
    known = [kind for kind in AlarmKind if kind.value in kinds]
    return min(known, key=lambda kind: rank.index(urgency_of(kind)), default=None)


@dataclass(frozen=True)
class AlarmNotification:
    """What a `Notifier` is told -- deliberately nothing beyond apartment
    id and name, alarm kind, urgency, and times (see the module docstring).
    `place` is only for mail readers; the webhook keeps the id."""

    apartment_id: str
    kind: AlarmKind
    urgency: Urgency
    event: Literal["raised", "cleared"]
    raised_at: datetime
    cleared_at: datetime | None = None
    place: str | None = None


class Notifier(Protocol):
    def notify(self, notification: AlarmNotification) -> None: ...  # pragma: no cover

    # Sends an arbitrary `subject`/`payload` pair through the same
    # transport as `notify`, without going through `AlarmNotification`'s
    # apartment-shaped fields (P3.0 round 3: the UI-account-lock
    # notification has no apartment, no urgency, no raise/clear event --
    # forcing it into `AlarmNotification`'s shape would mean inventing
    # meaningless values for fields that do not apply, which is worse than
    # a second, smaller entry point on the same three notifier
    # implementations). `subject` is the email subject line for
    # `SmtpNotifier`; `WebhookNotifier` and `LogNotifier` accept but do not
    # use it as a header of any kind (a webhook POST body simply *is* the
    # payload, and a log line has no separate subject/body split).
    def notify_raw(self, subject: str, payload: Mapping[str, str]) -> None: ...  # pragma: no cover


def _payload_dict(notification: AlarmNotification) -> dict[str, str | None]:
    """The exact, minimal payload shape both `WebhookNotifier` and
    `SmtpNotifier`'s body are built from -- kept in one place so a test can
    assert its key set once and trust both notifiers use it."""

    return {
        "apartment": notification.apartment_id,
        "alarm_kind": notification.kind.value,
        "urgency": notification.urgency.value,
        "event": notification.event,
        "raised_at": aware_utc(notification.raised_at).isoformat(),
        "cleared_at": (
            aware_utc(notification.cleared_at).isoformat()
            if notification.cleared_at is not None
            else None
        ),
    }


# -- webhook notifier -------------------------------------------------------------


class WebhookDeliveryError(RuntimeError):
    """One or more configured webhook URLs failed to deliver a
    notification. **Deliberately never carries a configured URL in its
    message** -- a webhook URL commonly embeds an authentication token in
    its path or query string (e.g. a Slack/Mattermost incoming-webhook
    URL), and `httpx`'s own exceptions (`HTTPStatusError`, `ConnectError`,
    ...) put the full request URL in *their* message by default. Letting
    one of those propagate as-is (or chaining it as this error's `__cause__`
    /`__context__`, which `logging.exception` would still print in full)
    would put that token in the fleet service's own logs -- cross-review
    caught this. Only the URL's position among the configured list and its
    host (never path or query) are ever included here."""


class WebhookNotifier:
    """Generic HTTP POST of the JSON payload to every configured URL. TLS
    verification is never disabled -- there is no `verify` parameter here
    to turn it off with, `httpx`'s default (`verify=True`) is the only
    behaviour this class offers.

    **Tries every URL, does not stop at the first failure** (cross-review):
    each configured URL is meant to reach a different recipient, so one
    failing must not silently skip the rest. Failures are collected and
    raised together, once, as a single `WebhookDeliveryError` after every
    URL has been attempted -- `fleet.alarms._try_notify` treats any
    exception from `notify` as "this channel failed" either way, so
    aggregating costs nothing there and gains "every reachable recipient
    still got the POST" here.
    """

    def __init__(self, urls: Sequence[str], *, timeout_s: float = 10.0) -> None:
        self._urls = list(urls)
        self._timeout_s = timeout_s

    def notify(self, notification: AlarmNotification) -> None:
        self._post(_payload_dict(notification))

    def notify_raw(self, subject: str, payload: Mapping[str, str]) -> None:
        # No header in a JSON POST body for a "subject" to go into -- a
        # webhook recipient reads `alarm_kind` (or whatever else the
        # payload carries) to tell notifications apart, the same way it
        # already does for `notify`'s apartment-alarm payloads.
        del subject
        self._post(dict(payload))

    def _post(self, payload: dict[str, str | None]) -> None:
        failures: list[str] = []
        with httpx.Client(timeout=self._timeout_s) as client:
            for index, url in enumerate(self._urls):
                # `.host` only -- never the full URL, see
                # `WebhookDeliveryError`'s docstring on why.
                host = httpx.URL(url).host
                try:
                    response = client.post(url, json=payload)
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    failures.append(
                        f"webhook #{index} ({host}): HTTP {exc.response.status_code}"
                    )
                except httpx.HTTPError as exc:
                    failures.append(f"webhook #{index} ({host}): {type(exc).__name__}")
        if failures:
            # Raised with no active exception context at this point (every
            # `httpx` exception above was already fully handled inside its
            # own `except` block, not left to propagate) -- nothing for
            # Python to implicitly chain as `__context__` here, so this is
            # the only exception `_try_notify`'s `logger.exception` will
            # ever see or log for a webhook failure.
            raise WebhookDeliveryError(
                f"{len(failures)} of {len(self._urls)} webhook(s) failed: "
                + "; ".join(failures)
            )


# -- SMTP notifier ------------------------------------------------------------


class SmtpTlsMode(StrEnum):
    STARTTLS = "starttls"
    IMPLICIT = "implicit"
    PLAINTEXT = "plaintext"


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    from_addr: str
    to_addrs: tuple[str, ...]
    user: str | None = None
    # Cross-review: a plain `dataclass` field is included in the
    # auto-generated `__repr__` by default -- `repr(config)` (e.g. from an
    # uncaught exception's traceback, or a stray `logger.debug("%r", cfg)`
    # someone adds later) would otherwise print the SMTP password in full.
    # `field(repr=False)` removes it from that repr without changing
    # anything else about the field.
    password: str | None = field(default=None, repr=False)
    tls_mode: SmtpTlsMode = SmtpTlsMode.STARTTLS
    timeout_s: float = 10.0
    # The landlord's address of this service; without it mails carry no link.
    public_url: str | None = None


class SmtpNotifier:
    """SMTP via stdlib `smtplib`. TLS is required by default -- `STARTTLS`
    or implicit TLS (`SMTP_SSL`) -- and always uses `ssl.create_default_context()`
    (certificate verification on, never disabled). Plaintext is only ever
    used if `SmtpConfig.tls_mode` is explicitly `PLAINTEXT`, which
    `load_notifiers_from_env` only ever produces behind an explicit opt-in
    (see there) -- this class itself does not gate plaintext a second time,
    the config is the single place that decision is made."""

    def __init__(self, config: SmtpConfig) -> None:
        self._config = config

    def notify(self, notification: AlarmNotification) -> None:
        texts = ALARM_TEXTS[notification.kind]
        raised = texts.mail_title or texts.title
        cleared = texts.mail_cleared_title or texts.cleared_title
        next_step = texts.next_step
        is_raise = notification.event == "raised"
        event_text, headline = ("Alarm", raised) if is_raise else ("Entwarnung", cleared)
        lines = [
            f"{headline}.",
            "",
            f"Wohnung: {notification.place or notification.apartment_id}",
            f"Gemeldet: {format_local_datetime(notification.raised_at)}",
        ]
        if is_raise:
            lines.insert(3, f"Dringlichkeit: {_URGENCY_TEXTS[notification.urgency.value]}")
        if notification.cleared_at is not None:
            lines.append(f"Beendet: {format_local_datetime(notification.cleared_at)}")
        if is_raise:
            lines += ["", next_step]
        if self._config.public_url:
            apartment = quote(notification.apartment_id, safe="")
            base = self._config.public_url.rstrip("/")
            lines += ["", f"Zur Wohnung: {base}/ui/apartments/{apartment}"]
        message = self._build_message(
            f"{event_text}: {headline} – {notification.place or notification.apartment_id}", {}
        )
        message.set_content("\n".join(lines))
        self._send(message)

    def notify_raw(self, subject: str, payload: Mapping[str, str]) -> None:
        refused = self._send(self._build_message(subject, payload))
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)

    def _send(self, message: EmailMessage) -> dict[str, tuple[int, bytes]]:
        """Returns the recipients the server refused while accepting others."""
        cfg = self._config
        context = ssl.create_default_context()
        if cfg.tls_mode is SmtpTlsMode.IMPLICIT:
            with smtplib.SMTP_SSL(
                cfg.host, cfg.port, context=context, timeout=cfg.timeout_s
            ) as smtp:
                return self._login_and_send(smtp, message)
        elif cfg.tls_mode is SmtpTlsMode.STARTTLS:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout_s) as smtp:
                smtp.starttls(context=context)
                return self._login_and_send(smtp, message)
        else:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout_s) as smtp:
                return self._login_and_send(smtp, message)

    def _login_and_send(
        self, smtp: smtplib.SMTP, message: EmailMessage
    ) -> dict[str, tuple[int, bytes]]:
        if self._config.user:
            smtp.login(self._config.user, self._config.password or "")
        return smtp.send_message(message)

    def _build_message(self, subject: str, payload: Mapping[str, str | None]) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self._config.from_addr
        message["To"] = ", ".join(self._config.to_addrs)
        message["Subject"] = subject
        body = "\n".join(f"{key}: {value}" for key, value in payload.items())
        message.set_content(body)
        return message


# -- log-only fallback --------------------------------------------------------


class LogNotifier:
    """The log-only fallback used when no real channel is configured
    (project owner decision, see the module docstring) -- an alarm is still
    recorded (`Storage.raise_alarm`/`clear_alarm`) regardless of this, this
    class only makes sure it is not also silently lost from the logs."""

    def notify(self, notification: AlarmNotification) -> None:
        logger.warning(
            "Alarm %s for apartment %s: kind=%s urgency=%s raised_at=%s cleared_at=%s",
            notification.event,
            notification.apartment_id,
            notification.kind.value,
            notification.urgency.value,
            aware_utc(notification.raised_at).isoformat(),
            aware_utc(notification.cleared_at).isoformat() if notification.cleared_at else None,
        )

    def notify_raw(self, subject: str, payload: Mapping[str, str]) -> None:
        logger.warning("%s: %s", subject, dict(payload))


# -- configuration from the environment ----------------------------------------

PUBLIC_URL_ENV = "FLEET_PUBLIC_URL"
WEBHOOK_URLS_ENV = "FLEET_ALERT_WEBHOOK_URLS"
SMTP_HOST_ENV = "FLEET_ALERT_SMTP_HOST"
SMTP_PORT_ENV = "FLEET_ALERT_SMTP_PORT"
SMTP_USER_ENV = "FLEET_ALERT_SMTP_USER"
SMTP_PASSWORD_ENV = "FLEET_ALERT_SMTP_PASSWORD"  # noqa: S105 -- env var name, not a password
SMTP_FROM_ENV = "FLEET_ALERT_SMTP_FROM"
SMTP_TO_ENV = "FLEET_ALERT_SMTP_TO"
SMTP_TLS_MODE_ENV = "FLEET_ALERT_SMTP_TLS_MODE"
SMTP_ALLOW_PLAINTEXT_ENV = "FLEET_ALERT_SMTP_ALLOW_PLAINTEXT"

_DEFAULT_STARTTLS_PORT = 587
_DEFAULT_IMPLICIT_PORT = 465


class NotifierConfigError(ValueError):
    """A missing or contradictory notifier configuration -- e.g. an SMTP
    host without a `from`/`to`, or plaintext without the explicit opt-in."""


def _parse_webhook_notifier(env: Mapping[str, str]) -> WebhookNotifier | None:
    raw = env.get(WEBHOOK_URLS_ENV)
    if not raw:
        return None
    urls = [url.strip() for url in raw.split(",") if url.strip()]
    if not urls:
        return None
    return WebhookNotifier(urls)


def _parse_smtp_notifier(env: Mapping[str, str]) -> SmtpNotifier | None:
    host = env.get(SMTP_HOST_ENV)
    if not host:
        return None

    from_addr = env.get(SMTP_FROM_ENV)
    to_raw = env.get(SMTP_TO_ENV)
    if not from_addr or not to_raw:
        raise NotifierConfigError(
            f"{SMTP_HOST_ENV} is set but {SMTP_FROM_ENV}/{SMTP_TO_ENV} is missing -- "
            "both are required to send SMTP alarm notifications."
        )
    to_addrs = tuple(addr.strip() for addr in to_raw.split(",") if addr.strip())
    if not to_addrs:
        raise NotifierConfigError(f"{SMTP_TO_ENV} must name at least one recipient.")

    mode_raw = env.get(SMTP_TLS_MODE_ENV, SmtpTlsMode.STARTTLS.value)
    try:
        tls_mode = SmtpTlsMode(mode_raw)
    except ValueError as exc:
        allowed = ", ".join(mode.value for mode in SmtpTlsMode)
        raise NotifierConfigError(
            f"{SMTP_TLS_MODE_ENV}={mode_raw!r} is not one of: {allowed}."
        ) from exc

    allow_plaintext = env.get(SMTP_ALLOW_PLAINTEXT_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if tls_mode is SmtpTlsMode.PLAINTEXT and not allow_plaintext:
        raise NotifierConfigError(
            f"{SMTP_TLS_MODE_ENV}=plaintext requires explicit opt-in via "
            f"{SMTP_ALLOW_PLAINTEXT_ENV}=true -- plaintext SMTP is refused "
            "otherwise (TLS is required by default)."
        )

    port_raw = env.get(SMTP_PORT_ENV)
    if port_raw:
        port = int(port_raw)
    else:
        port = (
            _DEFAULT_IMPLICIT_PORT if tls_mode is SmtpTlsMode.IMPLICIT else _DEFAULT_STARTTLS_PORT
        )

    return SmtpNotifier(
        SmtpConfig(
            host=host,
            port=port,
            from_addr=from_addr,
            to_addrs=to_addrs,
            user=env.get(SMTP_USER_ENV) or None,
            password=env.get(SMTP_PASSWORD_ENV) or None,
            tls_mode=tls_mode,
            public_url=env.get(PUBLIC_URL_ENV) or None,
        )
    )


def load_notifiers_from_env(
    env: Mapping[str, str], *, warn_if_empty: bool = True
) -> list[Notifier]:
    """Builds the active notifier list from environment variables (project
    owner decision, 2026-09-24): `FLEET_ALERT_WEBHOOK_URLS` (comma
    separated) and/or `FLEET_ALERT_SMTP_*`. Both, either, or neither may be
    configured. With neither configured, alarms are still recorded and
    logged -- a warning is logged once, here, and a `LogNotifier` is
    returned so `check_absence_alarms` always has at least one channel to
    call, never an empty list by omission."""

    notifiers: list[Notifier] = []
    webhook = _parse_webhook_notifier(env)
    if webhook is not None:
        notifiers.append(webhook)
    smtp = _parse_smtp_notifier(env)
    if smtp is not None:
        notifiers.append(smtp)

    if notifiers:
        return notifiers

    if warn_if_empty:
        logger.warning(
            "No alert channel configured (%s / %s) -- alarms will only be "
            "recorded and logged, not sent anywhere.",
            WEBHOOK_URLS_ENV,
            SMTP_HOST_ENV,
        )
    return [LogNotifier()]


# -- test message -----------------------------------------------------------------


class DeliveryProblem(StrEnum):
    UNREACHABLE = "unreachable"
    LOGIN = "login"
    ENCRYPTION = "encryption"
    SENDER = "sender"
    RECIPIENT = "recipient"
    REJECTED = "rejected"
    WEBHOOK = "webhook"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ChannelResult:
    channel: Literal["email", "webhook"]
    problem: DeliveryProblem | None = None


def _delivery_problem(error: Exception) -> DeliveryProblem:
    # Order matters: `SMTPException` and `ssl.SSLError` are `OSError`s.
    match error:
        case WebhookDeliveryError():
            return DeliveryProblem.WEBHOOK
        case smtplib.SMTPAuthenticationError():
            return DeliveryProblem.LOGIN
        case smtplib.SMTPNotSupportedError() | ssl.SSLError():
            return DeliveryProblem.ENCRYPTION
        case smtplib.SMTPSenderRefused():
            return DeliveryProblem.SENDER
        case smtplib.SMTPRecipientsRefused():
            return DeliveryProblem.RECIPIENT
        case smtplib.SMTPServerDisconnected() | smtplib.SMTPConnectError():
            return DeliveryProblem.UNREACHABLE
        case smtplib.SMTPException():
            return DeliveryProblem.REJECTED
        case OSError():
            return DeliveryProblem.UNREACHABLE
        case _:
            return DeliveryProblem.UNKNOWN


def send_test_notification(notifiers: Sequence[Notifier], now: datetime) -> list[ChannelResult]:
    """Sends one test message through every real channel (the log-only
    fallback is not a channel) and reports the outcome per channel."""

    payload = {
        "alarm_kind": "test",
        "message": "Dies ist eine Testnachricht von thermoctl-fleet. Alarme kommen hier an.",
        "sent_at": aware_utc(now).isoformat(),
    }
    results: list[ChannelResult] = []
    for notifier in notifiers:
        if isinstance(notifier, LogNotifier):
            continue
        channel: Literal["email", "webhook"] = (
            "webhook" if isinstance(notifier, WebhookNotifier) else "email"
        )
        try:
            notifier.notify_raw("[thermoctl-fleet] Testnachricht", payload)
        except Exception as error:
            logger.exception("Test notification failed (%s)", channel)
            results.append(ChannelResult(channel, _delivery_problem(error)))
        else:
            results.append(ChannelResult(channel))
    return results


# -- the check itself -----------------------------------------------------------


def _try_notify(
    notifiers: Sequence[Notifier],
    notification: AlarmNotification,
    mark_sent: Callable[[], None],
) -> None:
    """Calls every notifier, catching and logging a failure per notifier so
    one channel's exception cannot stop another from being tried, and never
    escapes to crash the check itself. Only marks the notification as sent
    if *every* configured channel succeeded -- see the module docstring for
    why a partial success does not count as sent."""

    all_succeeded = True
    for notifier in notifiers:
        try:
            notifier.notify(notification)
        except Exception:
            all_succeeded = False
            logger.exception(
                "Notifier %r failed for apartment %s, alarm %s (%s)",
                notifier,
                notification.apartment_id,
                notification.kind.value,
                notification.event,
            )
    if all_succeeded:
        mark_sent()


# -- UI account lock notification (P3.0 round 3) -------------------------------


def notify_ui_account_locked(
    notifiers: Sequence[Notifier], username: str, locked_at: datetime
) -> None:
    """Notifies every configured channel that a fleet UI account was just
    locked (P3.0 round 3, project owner decision 2026-09-25: "when an
    account gets locked, raise a notification through the existing P2.2
    notifier channels"). **Called at most once per lock**, by construction
    of the caller: `fleet.ui_auth.authenticate` only calls this when
    `Storage.record_ui_login_failure` reports that *this specific call* was
    the one that atomically transitioned the account from unlocked to
    locked (see that method's docstring) -- concurrent callers that lost
    that race never call this function at all, so there is no
    "all_succeeded, mark it sent, retry later" bookkeeping to do here the
    way `_try_notify`/`AlarmRecord.raise_notified` do for apartment alarms:
    a failed send is only ever logged, once, not retried on a later login
    attempt (there is no natural "later check run" for an account lock the
    way there is for an absent apartment).

    **Payload is deliberately minimal** (round 3 decision, stated
    explicitly: "payload = alarm kind, username, time -- no IP list, no
    password material"): `notify_raw`'s `payload` carries exactly
    `alarm_kind`, `username`, and `locked_at`, nothing about which IP
    addresses were involved (those live only in `ui_login_throttle`, a
    completely separate table this function never reads) and nothing
    password- or TOTP-related.
    """

    subject = f"[thermoctl-fleet] UI account locked: {username}"
    payload = {
        "alarm_kind": AlarmKind.UI_ACCOUNT_LOCKED.value,
        "username": username,
        "locked_at": aware_utc(locked_at).isoformat(),
    }
    for notifier in notifiers:
        try:
            notifier.notify_raw(subject, payload)
        except Exception:
            logger.exception(
                "Notifier %r failed for UI account lock (%s)", notifier, username
            )


def check_absence_alarms(
    storage: Storage, now: datetime, notifiers: Sequence[Notifier]
) -> None:
    """Section 8, "apartment not reporting": raises exactly one alarm per
    outage, clears it with exactly one all-clear once a heartbeat arrives
    again, and bundles repeated check runs while nothing changed.

    `now` is injected deliberately -- callers (both the background loop in
    `fleet/app.py` and every test in `tests/test_alarms.py`) pass the
    current time explicitly so this function never calls `datetime.now()`
    itself and a test never has to wait in real time for an outage to age
    past the six-minute threshold (section 8's own number, `ABSENCE_THRESHOLD`
    above).

    An apartment out of operation (retired, or no device assigned) raises
    nothing and has its open alarms ended (card BB17D150).

    An apartment with no heartbeat row at all (`Storage
    .get_latest_heartbeat_received_at` returns `None`) is skipped, not alarmed --
    section 8 does not say what should happen for one, and this project
    does not invent alarm rules the specification is silent on (see the
    module docstring and `docs/STATUS.md`).

    **Clock going backwards cannot manufacture a false all-clear**
    (cross-review reproduced `cleared_at < raised_at` before this guard: a
    backward clock jump can make `now - latest_received_at` drop back
    under the threshold without any new heartbeat ever having arrived).
    `_handle_present` therefore never clears an open alarm on "not
    currently absent by the threshold" alone -- it additionally requires
    that the *latest heartbeat's own receipt time* is strictly after the
    alarm's `raised_at`, i.e. a heartbeat genuinely arrived *after* the
    alarm fired, not merely that the clock now measures a smaller gap to
    the same stale heartbeat that caused the alarm in the first place.
    """

    now_naive = naive_utc(now)
    inactive = storage.get_inactive_apartments()
    apartment_ids = storage.list_apartment_ids()
    newest = newest_versions(
        [
            latest.heartbeat
            for apartment_id in apartment_ids
            if apartment_id not in inactive
            and (latest := storage.get_latest_heartbeat(apartment_id)) is not None
        ]
    )

    for apartment_id in apartment_ids:
        if apartment_id in inactive:
            _end_alarms(storage, notifiers, apartment_id, now_naive)
            continue

        # Raw receipt time of the newest row: absence must not depend on
        # whether the payload still validates (an unreadable row still means
        # the apartment reported at that time).
        newest_received_at = storage.get_latest_heartbeat_received_at(apartment_id)
        if newest_received_at is None:
            continue

        received_at = naive_utc(newest_received_at)
        # A newly assigned gateway gets the same grace time first: the
        # previous one's last heartbeat says nothing about it.
        assignment = storage.get_current_assignment(apartment_id)
        assigned_at = assignment.started_at if assignment is not None else received_at
        is_absent = (now_naive - max(received_at, assigned_at)) > ABSENCE_THRESHOLD

        latest_alarm = storage.get_latest_alarm(apartment_id, AlarmKind.NOT_REPORTING.value)
        is_open = latest_alarm is not None and latest_alarm.cleared_at is None

        if is_absent:
            _handle_absent(
                storage, notifiers, apartment_id, AlarmKind.NOT_REPORTING,
                latest_alarm, is_open, now_naive,
            )
        else:
            _handle_present(storage, notifiers, latest_alarm, is_open, received_at, now_naive)
            if received_at >= assigned_at:
                _check_latest_heartbeat(
                    storage, notifiers, apartment_id, received_at, now_naive, newest
                )


def _end_alarms(
    storage: Storage,
    notifiers: Sequence[Notifier],
    apartment_id: str,
    now_naive: datetime,
) -> None:
    """Ends the open alarms of an apartment that is out of operation, with the
    all-clear section 8 asks for (retried like any other all-clear)."""

    for kind in ALARM_TEXTS:  # an account lock is never stored as an apartment alarm
        alarm = storage.get_latest_alarm(apartment_id, kind.value)
        if alarm is None:
            continue
        if alarm.cleared_at is None:
            cleared_at = max(now_naive, alarm.raised_at)
            storage.clear_alarm(alarm.id, cleared_at)
            _notify_clear(storage, notifiers, alarm, cleared_at)
        elif not alarm.clear_notified:
            _notify_clear(storage, notifiers, alarm, alarm.cleared_at)


def _check_latest_heartbeat(
    storage: Storage,
    notifiers: Sequence[Notifier],
    apartment_id: str,
    received_at: datetime,
    now_naive: datetime,
    newest: NewestVersions,
) -> None:
    """Section 8's rules that are read from the newest heartbeat, and only
    while the apartment reports -- a silent one says nothing new, so an open alarm stays."""

    latest = storage.get_latest_heartbeat(apartment_id)
    if latest is None:  # newest row no longer validates: nothing to judge
        return
    checks = (
        (AlarmKind.THERMOCTL_UNREACHABLE, not latest.heartbeat.thermoctl.reachable),
        (AlarmKind.CONTROL_STALLED, control_stalled(latest.heartbeat)),
        (AlarmKind.FAULT_OPEN, fault_open(latest.heartbeat)),
        (AlarmKind.BATTERY_LOW, battery_low(latest.heartbeat)),
        (AlarmKind.DISK_FULL, disk_full(latest.heartbeat)),
        (AlarmKind.CLOCK_DRIFT, clock_drift(latest.heartbeat)),
        (AlarmKind.VERSION_GAP, version_gap(latest.heartbeat, newest)),
    )
    signal_alarm = storage.get_latest_alarm(apartment_id, AlarmKind.SIGNAL_WEAK.value)
    signal = signal_weak(
        storage,
        apartment_id,
        latest.heartbeat,
        naive_utc(latest.received_at),
        signal_alarm is not None and signal_alarm.cleared_at is None,
    )
    for kind, is_bad in (*checks, (AlarmKind.SIGNAL_WEAK, signal)):
        alarm = storage.get_latest_alarm(apartment_id, kind.value)
        is_open = alarm is not None and alarm.cleared_at is None
        if is_bad is None:  # cannot tell: neither alarm nor all-clear
            # A failed all-clear is still owed.
            if alarm is not None and not is_open:
                _handle_present(storage, notifiers, alarm, is_open, received_at, now_naive)
            continue
        if is_bad:
            _handle_absent(storage, notifiers, apartment_id, kind, alarm, is_open, now_naive)
        else:
            _handle_present(storage, notifiers, alarm, is_open, received_at, now_naive)


def _handle_absent(
    storage: Storage,
    notifiers: Sequence[Notifier],
    apartment_id: str,
    kind: AlarmKind,
    latest_alarm: AlarmRecord | None,
    is_open: bool,
    now_naive: datetime,
) -> None:
    if not is_open:
        alarm = storage.raise_alarm(
            apartment_id, kind.value, _URGENCIES.get(kind, Urgency.HIGH).value, now_naive
        )
        if alarm is None:
            # Lost a concurrent race to `Storage.raise_alarm`'s partial
            # unique index (`ux_alarms_apartment_id_kind_open`) -- another
            # check run (this process or another one, see `docs/STATUS.md`
            # on multi-process safety) already opened this alarm. Only the
            # run that actually created the row may notify; this run does
            # nothing further, the normal `raise_notified` retry path on a
            # later run covers the case where that other run's own
            # notification attempt failed.
            return
        _notify_raise(storage, notifiers, alarm)
        return

    assert latest_alarm is not None  # `is_open` implies this
    if latest_alarm.raise_notified:
        return  # already notified, later runs while still absent are bundled
    _notify_raise(storage, notifiers, latest_alarm)


def _handle_present(
    storage: Storage,
    notifiers: Sequence[Notifier],
    latest_alarm: AlarmRecord | None,
    is_open: bool,
    received_at: datetime,
    now_naive: datetime,
) -> None:
    if latest_alarm is None:
        return

    if is_open:
        if received_at <= latest_alarm.raised_at or now_naive < latest_alarm.raised_at:
            # No heartbeat has actually arrived since the alarm was raised
            # (`received_at <= raised_at`) -- "not currently absent by the
            # threshold" here is an artifact of a clock that moved
            # backwards, not a real recovery. The second condition is the
            # same guard from the other direction: even if a heartbeat's
            # `received_at` genuinely is after `raised_at`, `now_naive`
            # itself must not be before `raised_at` either, or the
            # all-clear this would write (`cleared_at = now_naive`) would
            # still violate `cleared_at >= raised_at`. Either way: leave
            # the alarm open, manufacture no all-clear, and do not
            # re-raise (it already is raised) -- the next run with an
            # honest clock resolves this correctly.
            return
        storage.clear_alarm(latest_alarm.id, now_naive)
        _notify_clear(storage, notifiers, latest_alarm, now_naive)
    elif latest_alarm.cleared_at is not None and not latest_alarm.clear_notified:
        # A previous all-clear notification failed -- retry it, still
        # without raising a new alarm (the apartment is not absent).
        _notify_clear(storage, notifiers, latest_alarm, latest_alarm.cleared_at)


def _notify_raise(storage: Storage, notifiers: Sequence[Notifier], alarm: AlarmRecord) -> None:
    notification = AlarmNotification(
        apartment_id=alarm.apartment_id,
        kind=AlarmKind(alarm.kind),
        urgency=Urgency(alarm.urgency),
        event="raised",
        raised_at=alarm.raised_at,
        place=storage.get_apartment_place(alarm.apartment_id),
    )
    _try_notify(notifiers, notification, lambda: storage.mark_alarm_raise_notified(alarm.id))


def _notify_clear(
    storage: Storage, notifiers: Sequence[Notifier], alarm: AlarmRecord, cleared_at: datetime
) -> None:
    notification = AlarmNotification(
        apartment_id=alarm.apartment_id,
        kind=AlarmKind(alarm.kind),
        urgency=Urgency(alarm.urgency),
        event="cleared",
        raised_at=alarm.raised_at,
        cleared_at=cleared_at,
        place=storage.get_apartment_place(alarm.apartment_id),
    )
    _try_notify(notifiers, notification, lambda: storage.mark_alarm_clear_notified(alarm.id))
