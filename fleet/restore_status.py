"""The last restore of an apartment as the landlord and the MCP tool see it.

Only the outcome is kept (`Storage.get_restore_status`): no key, no tenant
data, and no free text from the device, just one of the reason codes below.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from fleet.storage import BERLIN, RESTORE_NO_REPORT_AFTER, RestoreState, RestoreStatus
from fleet.ui_format import format_local_datetime

# The exact texts of `agent.restore` and of the restore mover (`details.go`).
STAGED_DETAIL = "staged, awaiting apply"
APPLIED_DETAIL = "applied"

_REASON_BY_DETAIL = {
    "operational data store is not empty": "store_not_empty",
    "live operational data store is not empty": "store_not_empty",
    "a staged restore already exists, awaiting the mover": "leftover",
    "key block or operational data could not be decrypted": "wrong_key",
    "decrypted archive is missing expected files": "damaged",
    "staged manifest is malformed": "damaged",
    "staged manifest exceeds the maximum allowed size": "damaged",
    "staging directory contains an entry not listed in the manifest": "damaged",
    "manifest names a file outside the known set": "damaged",
    "manifest path is unsafe (absolute, escapes staging, or not clean)": "damaged",
    "a file named in the manifest is missing from staging": "damaged",
    "a file named in the manifest is not a regular file": "damaged",
    "a file named in the manifest has more than one hard link": "damaged",
    "a staged file exceeds the maximum allowed size": "damaged",
    "staged file size does not match the manifest": "damaged",
    "staged file sha256 does not match the manifest": "damaged",
    "staged files could not be written": "write_failed",
    "destination could not be written (full or read-only)": "write_failed",
    "could not persist the pre-rename journal": "write_failed",
    "move failed partway; remaining files left staged": "partial",
}

_CHECK_APARTMENT = "Prüfen Sie die Wohnung, bevor Sie es erneut versuchen."

# reason code -> (what happened, what helps)
_REASON_TEXTS = {
    "store_not_empty": (
        "Auf der Basisstation sind schon Betriebsdaten vorhanden. Es wurde nichts überschrieben.",
        "Wiederherstellen geht nur auf einer leeren, neu eingerichteten Basisstation.",
    ),
    "leftover": (
        "Auf der Basisstation liegt noch eine frühere, nicht abgeschlossene Wiederherstellung.",
        "Wiederherstellen geht nur auf einer leeren, neu eingerichteten Basisstation.",
    ),
    "wrong_key": (
        "Der Schlüssel passt nicht zu dieser Sicherung, oder die Sicherung ist beschädigt.",
        "Prüfen Sie den Schlüssel und stoßen Sie die Wiederherstellung erneut an.",
    ),
    "damaged": (
        "Die Sicherung ist beschädigt oder unvollständig.",
        "Wählen Sie eine andere Sicherung und stoßen Sie die Wiederherstellung erneut an.",
    ),
    "write_failed": (
        "Die Basisstation konnte nicht speichern (Speicher voll oder schreibgeschützt).",
        _CHECK_APARTMENT,
    ),
    "partial": ("Die Sicherung wurde nur teilweise eingespielt.", _CHECK_APARTMENT),
    "backup_gone": (
        "Die gewählte Sicherung gibt es nicht mehr. Es wurde nichts verändert.",
        "Wählen Sie eine andere Sicherung und stoßen Sie die Wiederherstellung erneut an.",
    ),
    "other": ("Die Basisstation konnte die Sicherung nicht einspielen.", _CHECK_APARTMENT),
}


def reason_code(detail: str) -> str:
    return _REASON_BY_DETAIL.get(detail, "other")


@dataclass(frozen=True)
class RestoreView:
    state: str
    label: str
    # Badge class of the apartment page: "" (green), "gray", "warn" or "error".
    tone: str
    message: str
    hint: str | None
    backup_text: str
    # No second request while one is waiting or running.
    blocks_new_restore: bool


def describe_restore(status: RestoreStatus, now: datetime) -> RestoreView:
    hint: str | None = None
    blocks = False
    if status.state == RestoreState.WAITING and now < status.expires_at:
        state, label, tone, blocks = "waiting", "wartet", "gray", True
        message = "Die Basisstation hat die Sicherung noch nicht abgeholt."
        hint = f"Abholbar bis {status.expires_at.astimezone(BERLIN):%H:%M} Uhr."
    elif status.state == RestoreState.WAITING:
        state, label, tone = "not_collected", "nicht abgeholt", "error"
        minutes = round((status.expires_at - status.requested_at) / timedelta(minutes=1))
        message = (
            f"Die Basisstation hat die Sicherung nicht innerhalb von {minutes} Minuten "
            "abgeholt. Es wurde nichts verändert."
        )
        hint = (
            "Prüfen Sie, ob die Basisstation Strom und Internet hat, und stoßen Sie die "
            "Wiederherstellung erneut an."
        )
    elif status.state == RestoreState.RUNNING and now < status.changed_at + RESTORE_NO_REPORT_AFTER:
        state, label, tone, blocks = "running", "läuft", "warn", True
        message = "Die Basisstation hat die Sicherung abgeholt und spielt sie ein."
    elif status.state == RestoreState.RUNNING:
        state, label, tone = "no_report", "keine Rückmeldung", "warn"
        minutes = round(RESTORE_NO_REPORT_AFTER / timedelta(minutes=1))
        message = (
            f"Die Basisstation hat die Sicherung abgeholt, aber seit {minutes} Minuten "
            "nicht gemeldet, wie es ausging."
        )
        hint = f"Ob die Daten eingespielt sind, ist offen. {_CHECK_APARTMENT}"
    elif status.state == RestoreState.SUCCESS:
        state, label, tone = "success", "erfolgreich", ""
        message = f"Am {format_local_datetime(status.changed_at)} eingespielt."
    else:
        state, label, tone = "failed", "fehlgeschlagen", "error"
        message, hint = _REASON_TEXTS.get(status.reason or "", _REASON_TEXTS["other"])
    return RestoreView(
        state=state,
        label=label,
        tone=tone,
        message=message,
        hint=hint,
        backup_text=f"Sicherung vom {format_local_datetime(status.backup_created_at)}",
        blocks_new_restore=blocks,
    )
