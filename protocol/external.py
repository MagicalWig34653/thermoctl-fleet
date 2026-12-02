"""External thermoctl instances (card 6ADE9278, step 1): pairing and status report.

An *external instance* is a thermoctl that does not run on a fleet base station,
for example the Home Assistant add-on. It registers with the fleet by an
**outgoing** connection only (works behind NAT) and then reports a very small
status. Nothing flows back: there is no command channel for external instances,
so the instance stays with its owner and the fleet can only look.

**Pairing** (landlord and owner agree on a one-time code):

1. The landlord creates the instance in the fleet UI and gets a pairing code
   (`XXXX-XXXX-XXXX`, shown once, valid 24 hours, stored only as a hash).
2. The owner enters the code in the add-on. The add-on calls
   `POST /v1/external/pair` (`ExternalPairRequest`) and receives a long random
   token (`ExternalPairAccepted`) that it stores itself. The fleet stores only
   the token's hash.
3. From then on the add-on sends `ExternalStatusReport` with that token.
   `POST /v1/external/unpair` lets the owner end the connection from the
   instance side.

**What the status report may contain (specification section 6).** Version,
platform, a coarse health value and the *number* of rooms. Room names,
temperatures, setpoints, schedules, absence periods and tenant data are not part
of it, and `extra="forbid"` makes a sender that adds one of them fail loudly
instead of the field being dropped silently. The same goes for key material: no
field on any model here carries a private key (CLAUDE.md principle 3).

`protocol/` stays pydantic + stdlib only.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

# No 0, 1, I, O: read aloud and typed by hand without mix-ups. 32 symbols, 12
# positions = 60 bits.
PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_CODE_LENGTH = 12
PAIRING_CODE_GROUP = 4

MAX_VERSION_LENGTH = 64
MAX_ROOM_COUNT = 500

_ALPHABET_RE = re.compile(f"^[{PAIRING_CODE_ALPHABET}]{{{PAIRING_CODE_LENGTH}}}$")


def normalize_pairing_code(raw: str) -> str | None:
    """The canonical form (upper case, no separators) of a typed pairing code,
    or `None` if it cannot be a code. Both sides use this one function, so
    `abcd-efgh-jk23`, `ABCD EFGH JK23` and `ABCDEFGHJK23` are the same code."""

    compact = re.sub(r"[\s-]+", "", raw).upper()
    return compact if _ALPHABET_RE.match(compact) else None


def format_pairing_code(canonical: str) -> str:
    """`ABCDEFGHJK23` -> `ABCD-EFGH-JK23` (display form)."""

    groups = [
        canonical[i : i + PAIRING_CODE_GROUP] for i in range(0, len(canonical), PAIRING_CODE_GROUP)
    ]
    return "-".join(groups)


class ExternalPlatform(StrEnum):
    HOME_ASSISTANT = "home_assistant"
    STANDALONE = "standalone"


class ExternalHealth(StrEnum):
    """Coarse on purpose: the details stay on the instance."""

    OK = "ok"
    DEGRADED = "degraded"
    FAULT = "fault"


class ExternalPairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairing_code: str
    thermoctl_version: str = Field(min_length=1, max_length=MAX_VERSION_LENGTH)
    platform: ExternalPlatform

    @field_validator("pairing_code")
    @classmethod
    def _canonical_code(cls, value: str) -> str:
        code = normalize_pairing_code(value)
        if code is None:
            raise ValueError("not a pairing code")
        return code


class ExternalPairAccepted(BaseModel):
    """The instance id (public, for display) and the token. The token is a
    secret and deliberately has no example or default (see
    `protocol.registration.TokenIssued`)."""

    model_config = ConfigDict(extra="forbid")

    instance_id: int
    token: str


class ExternalStatusReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thermoctl_version: str = Field(min_length=1, max_length=MAX_VERSION_LENGTH)
    platform: ExternalPlatform
    health: ExternalHealth
    room_count: int = Field(ge=0, le=MAX_ROOM_COUNT)


class ExternalBackupRequestState(BaseModel):
    """Answer of `GET /v1/external/backups/request` (step 2): did the landlord
    press "Backup jetzt"? One boolean and nothing else -- no command, no
    parameter, no address. The instance is free to ignore it (the owner decides,
    typically with a switch in the add-on); it is cleared by the next upload."""

    model_config = ConfigDict(extra="forbid")

    requested: bool


class ExternalBackupAccepted(BaseModel):
    """Answer of `POST /v1/external/backups`. The bytes travel as the raw request
    body (an age file, encrypted on the instance with a key only the owner holds);
    this is only the receipt."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    received_at: datetime
    size_bytes: int = Field(ge=1)
    content_hash: str = Field(min_length=64, max_length=64)


__all__ = [
    "MAX_ROOM_COUNT",
    "MAX_VERSION_LENGTH",
    "PAIRING_CODE_ALPHABET",
    "PAIRING_CODE_LENGTH",
    "ExternalBackupAccepted",
    "ExternalBackupRequestState",
    "ExternalHealth",
    "ExternalPairAccepted",
    "ExternalPairRequest",
    "ExternalPlatform",
    "ExternalStatusReport",
    "format_pairing_code",
    "normalize_pairing_code",
]
