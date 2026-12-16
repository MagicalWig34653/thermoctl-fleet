"""TOTP-secret-at-rest encryption (P6.2, `docs/specification.md` section 12
"Decided afterward": "TOTP secrets are stored encrypted with a key from the
environment, never in the database").

**Why AES-256-GCM, not a hand-rolled scheme (CLAUDE.md: "no invented
functionality" applies doubly hard to cryptography):** AEAD via
`cryptography.hazmat.primitives.ciphers.aead.AESGCM`, already a transitive
capability of the `cryptography` dependency this package already has (P4.2b,
P5.5a) -- no new cryptographic primitive is added, only a new use of one
already vetted and present. A 96-bit random nonce is generated fresh for
every encryption (`os.urandom(12)`, the size GCM is defined for) and stored
alongside the ciphertext -- GCM's security depends entirely on a nonce never
repeating under the same key, which a fresh random 96-bit value gives with
overwhelming probability for the number of TOTP secrets this service will
ever hold.

**Associated data binds ciphertext to the user id (task requirement):** the
user's database id (ASCII decimal, UTF-8 encoded) is passed as GCM's
associated data on both encryption and decryption. This does not add
confidentiality (AD is not encrypted) but it does add integrity-with-context:
swapping two users' encrypted secrets in the database (same key, same
format, different row) now fails decryption instead of silently handing user
A's code-verification path user B's secret -- `AESGCM.decrypt` raises
`InvalidTag` whenever the AD does not match what was supplied at encryption
time, exactly the "secret swapped between users refused" property the task
calls for.

**Wire format:** `nonce(12 bytes) || ciphertext_with_tag`, base64-encoded
(urlsafe, no padding stripped -- `base64.urlsafe_b64encode` keeps the `=`
padding, which is fine, this is a stored value, not a URL path segment) for
storage in `ui_users.totp_secret` (`Text`, see
`fleet/migrations/versions/0019_totp_encryption_and_webauthn.py`, which also
widens the column -- a base64 nonce+ciphertext blob is longer than the
raw base32 secret the column used to hold).

**Key format (`FLEET_TOTP_KEY`, documented for operators):** 32 raw bytes,
base64-encoded (`base64.urlsafe_b64encode(os.urandom(32)).decode()` is how to
generate one). Checked for exact length at every use -- a short, long, or
non-base64 value raises `TotpKeyError` rather than silently truncating or
padding into something that looks like it works. **Fails loudly at service
startup** (`fleet.app.lifespan`, not here) if any `ui_users` row exists and
this key is missing or malformed -- a service that cannot decrypt its own
TOTP secrets must refuse to start, not quietly reject every login later.

**Key rotation procedure (documented here, the task's "re-encrypt command"
lives in `fleet.admin rotate-totp-key`):** generate a new key, run
`python -m fleet.admin rotate-totp-key` with `FLEET_TOTP_KEY` set to the
*old* key and `FLEET_TOTP_KEY_NEW` set to the new one -- the command decrypts
every row with the old key and re-encrypts with the new one inside one
transaction per row (see that command's own docstring), then the operator
switches the deployment's `FLEET_TOTP_KEY` environment variable to the new
value and restarts.

**Changing the key without an outage** (card 32781EA5, the guided way on
Swarm is `deploy/swarm/settings.sh --rotate FLEET_TOTP_KEY`): for the time of
the change the service also gets `FLEET_TOTP_KEY_PREVIOUS`, the old key.
`FLEET_TOTP_KEY` is then the new one and the only key anything is encrypted
with; the previous key is only tried when reading. So every row is readable
before, while and after it is re-encrypted, and `rotate-totp-key` takes the
pair from these two variables. Unset it once the change is finished.
"""

from __future__ import annotations

import base64
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOTP_KEY_ENV = "FLEET_TOTP_KEY"
# Read only, set only while the key is being changed (module docstring).
TOTP_KEY_PREVIOUS_ENV = "FLEET_TOTP_KEY_PREVIOUS"
_KEY_LENGTH_BYTES = 32
_NONCE_LENGTH_BYTES = 12


class TotpKeyError(ValueError):
    """`FLEET_TOTP_KEY` (or an explicitly passed key) is missing or has the
    wrong shape. Raised instead of silently accepting a bad key, per
    CLAUDE.md's "startup fails loudly" requirement for this package."""


class TotpDecryptionError(ValueError):
    """Decryption failed: wrong key, tampered ciphertext, or associated
    data (user id) mismatch -- `cryptography`'s `InvalidTag` deliberately
    does not distinguish between these (that is the whole point of an AEAD
    tag), so neither does this exception."""


def load_totp_key(raw: str | None, name: str = TOTP_KEY_ENV) -> bytes:
    """Decodes and length-checks a `FLEET_TOTP_KEY`-shaped value. `raw=None`
    (the environment variable unset) is a `TotpKeyError`, not a silent
    "no encryption" fallback -- there is no plaintext mode in this package."""

    if not raw:
        raise TotpKeyError(
            f"{name} is not set. Generate one with: "
            "python -c \"import base64, os; "
            "print(base64.urlsafe_b64encode(os.urandom(32)).decode())\""
        )
    try:
        key = base64.urlsafe_b64decode(_pad_b64(raw))
    except ValueError as exc:  # binascii.Error subclasses ValueError
        raise TotpKeyError(f"{name} is not valid base64.") from exc
    if len(key) != _KEY_LENGTH_BYTES:
        raise TotpKeyError(
            f"{name} must decode to exactly {_KEY_LENGTH_BYTES} bytes "
            f"(got {len(key)})."
        )
    return key


def previous_totp_key() -> bytes | None:
    """The old key while the key is being changed, else `None`."""

    raw = os.environ.get(TOTP_KEY_PREVIOUS_ENV)
    return load_totp_key(raw, TOTP_KEY_PREVIOUS_ENV) if raw else None


def _pad_b64(value: str) -> str:
    # Accepts a value with or without trailing "=" padding -- operators
    # copying a generated key around (shell variables, .env files) commonly
    # strip trailing "=" by hand; urlsafe_b64decode requires exact padding.
    missing = (-len(value)) % 4
    return value + ("=" * missing)


def encrypt_totp_secret(secret: str, user_id: int, key: bytes) -> str:
    """Encrypts `secret` (a base32 TOTP secret) for storage, bound to
    `user_id` as associated data. Returns a base64 string safe to store in
    `ui_users.totp_secret`."""

    return encrypt_secret(secret, _associated_data(user_id), key)


def encrypt_secret(secret: str, context: bytes, key: bytes) -> str:
    nonce = os.urandom(_NONCE_LENGTH_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), context)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_totp_secret(blob: str, user_id: int, key: bytes) -> str:
    """Decrypts a TOTP secret only in the context of its original user id."""

    return decrypt_secret(blob, _associated_data(user_id), key)


def decrypt_secret(blob: str, context: bytes, key: bytes) -> str:
    try:
        raw = base64.urlsafe_b64decode(_pad_b64(blob))
    except ValueError as exc:
        raise TotpDecryptionError("TOTP ciphertext is not valid base64.") from exc
    if len(raw) <= _NONCE_LENGTH_BYTES:
        raise TotpDecryptionError("TOTP ciphertext is too short to contain a nonce.")
    nonce, ciphertext = raw[:_NONCE_LENGTH_BYTES], raw[_NONCE_LENGTH_BYTES:]
    for candidate in (key, previous_totp_key()):
        if candidate is None:
            continue
        try:
            return AESGCM(candidate).decrypt(nonce, ciphertext, context).decode("utf-8")
        except InvalidTag:
            pass
    raise TotpDecryptionError(
        "TOTP ciphertext could not be decrypted (wrong key, tampered "
        "ciphertext, or associated data mismatch)."
    )


def _associated_data(user_id: int) -> bytes:
    return str(user_id).encode("ascii")


def same_totp_secret(stored: str, seen: str, user_id: int) -> bool:
    """Whether two stored values hold the same TOTP secret. `rotate-totp-key` changes the
    ciphertext while the service runs, not the secret: whoever compares what it read earlier
    must not take that for a new secret."""

    if stored == seen:
        return True
    try:
        key = load_totp_key(os.environ.get(TOTP_KEY_ENV))
        return decrypt_totp_secret(stored, user_id, key) == decrypt_totp_secret(seen, user_id, key)
    except (TotpKeyError, TotpDecryptionError):
        return False


__all__ = [
    "same_totp_secret",
    "TOTP_KEY_ENV",
    "TOTP_KEY_PREVIOUS_ENV",
    "TotpDecryptionError",
    "TotpKeyError",
    "decrypt_secret",
    "decrypt_totp_secret",
    "encrypt_secret",
    "encrypt_totp_secret",
    "load_totp_key",
    "previous_totp_key",
]
