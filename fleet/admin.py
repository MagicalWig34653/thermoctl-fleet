"""Fleet UI account management CLI (P3.0, extended by P6.2).

`python -m fleet.admin <command> ...` -- the first-account and emergency
path for UI accounts. (Project owner decision 2026-09-24 was "accounts only
via this CLI, never via the web"; the owner overrode it on 2026-10-16: further
accounts are created by invitation link in the web UI, F11. There is still no
open `POST /ui/register`.) `create-user --role NAME` picks the role (default
Administrator); `delete-user` refuses the last `users.manage` holder. Passkey
(WebAuthn) credentials are added differently: a logged-in user registers
one through the UI itself (`fleet/ui_routes.py`, re-authenticating with
their current second factor first) -- there is no CLI command for that,
since it needs a real browser/authenticator ceremony a terminal cannot
perform.

Uses `FLEET_DATABASE_URL`, exactly like the rest of the fleet service
(`fleet/storage.py::get_storage`) -- no separate configuration for this
tool. `create-user`/`reset-totp`/`rotate-totp-key` additionally require
`FLEET_TOTP_KEY` (P6.2, `fleet/totp_crypto.py`) to encrypt the TOTP secret
they generate/store.

The password is **always** read interactively via `getpass.getpass`, typed
twice, never accepted from `sys.argv` or an environment variable: a
command-line argument ends up in shell history and `ps` output, an
environment variable ends up in the process's environment listing and in
container orchestrator logs -- neither is where a landlord's own password
belongs.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from fleet.permissions import ADMIN_ROLE_NAME, ALL_PERMISSIONS
from fleet.server_settings import rotate_setting_secrets
from fleet.storage import AdminOutcome, create_storage
from fleet.totp_crypto import (
    TOTP_KEY_ENV,
    TOTP_KEY_PREVIOUS_ENV,
    TotpDecryptionError,
    TotpKeyError,
    decrypt_totp_secret,
    encrypt_totp_secret,
    load_totp_key,
)
from fleet.ui_auth import (
    MIN_PASSWORD_LENGTH,
    generate_totp_secret,
    hash_password,
    normalize_username,
    totp_provisioning_uri,
)

_DATABASE_URL_ENV = "FLEET_DATABASE_URL"
_TOTP_KEY_NEW_ENV = "FLEET_TOTP_KEY_NEW"


def _require_totp_key(env_var: str) -> bytes:
    try:
        return load_totp_key(os.environ.get(env_var), env_var)
    except TotpKeyError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None


def _require_database_url() -> str:
    url = os.environ.get(_DATABASE_URL_ENV)
    if not url:
        print(f"{_DATABASE_URL_ENV} ist nicht gesetzt.", file=sys.stderr)
        raise SystemExit(2)
    return url


def _read_new_password() -> str:
    """Prompts twice, rejects a mismatch or a too-short password -- never
    prints or logs the value itself, only ever a length-blind confirmation
    message.

    **Minimum length `MIN_PASSWORD_LENGTH` (main-session decision,
    cross-review round 2):** the only account class this CLI creates is the
    landlord's own; enforcing a floor here, not in `fleet.ui_auth`'s
    verification path (which must accept whatever was set at creation time
    regardless of policy changes since), is the only place a length policy
    can be enforced at all -- there is no web-facing registration endpoint
    for a floor to guard there instead.
    """

    first = getpass.getpass("Passwort: ")
    second = getpass.getpass("Passwort wiederholen: ")
    if first != second:
        print("Die beiden Passwörter sind nicht gleich.", file=sys.stderr)
        raise SystemExit(1)
    if len(first) < MIN_PASSWORD_LENGTH:
        print(f"Das Passwort braucht mindestens {MIN_PASSWORD_LENGTH} Zeichen.", file=sys.stderr)
        raise SystemExit(1)
    return first


def create_user(username: str, role_name: str | None = None) -> int:
    """`create-user` -- checked, then created. The check-then-create
    sequence is inherently racy (two concurrent `create-user` invocations
    for the same username could both pass the "not exists" check before
    either has inserted its row -- unlikely for a single-landlord CLI run
    by hand, but not impossible, e.g. two terminals or a re-run after a
    hung first attempt) -- `ui_users.username`'s unique index
    (`fleet/migrations/versions/0005_ui_accounts.py`) is the real,
    database-level guarantee against ending up with two rows for the same
    username; this function's own `IntegrityError` handling around the
    insert only turns *that* guarantee's failure mode into the same clean
    "already exists" message the earlier read-only check gives for the
    non-racy case, instead of a raw traceback (round 3, cross-review
    cosmetic item)."""

    normalized_username = normalize_username(username)
    storage = create_storage(_require_database_url())
    if storage.get_ui_user_by_username(normalized_username) is not None:
        print(f"Das Konto {username!r} gibt es schon.", file=sys.stderr)
        return 1

    # F11: the role is resolved before anything is prompted. Default (and
    # `--role Administrator`): the Administrator role, recreated with all
    # permissions if an operator deleted it. Any other name must exist --
    # roles are created in the web UI, not here.
    wanted_role = (role_name or ADMIN_ROLE_NAME).strip()
    role = storage.get_ui_role_by_name(wanted_role)
    if role is None and wanted_role == ADMIN_ROLE_NAME:
        role = storage.create_ui_role(ADMIN_ROLE_NAME, ALL_PERMISSIONS)
    if role is None:
        print(
            f"Role {wanted_role!r} does not exist. Create it in the web UI "
            "(Nutzer und Rollen) first, or omit --role to create an Administrator.",
            file=sys.stderr,
        )
        return 1

    # Fetched before any Argon2/password prompting, per CLAUDE.md "startup
    # fails loudly": there is no point asking the operator to type a
    # password twice only to then discover the TOTP secret cannot be
    # encrypted (P6.2).
    key = _require_totp_key(TOTP_KEY_ENV)

    password = _read_new_password()
    totp_secret = generate_totp_secret()
    try:
        record = storage.create_ui_user(
            username=normalized_username,
            # A placeholder -- the real, user-id-bound ciphertext is written
            # right after, once the row (and therefore its id, the
            # associated data) exists. See the `set_ui_user_totp_secret`
            # call below.
            password_hash=hash_password(password),
            totp_secret="",
            created_at=datetime.now(UTC),
            role_id=role.id,
        )
    except IntegrityError:
        print(f"Das Konto {username!r} gibt es schon.", file=sys.stderr)
        return 1
    storage.set_ui_user_totp_secret(record.id, encrypt_totp_secret(totp_secret, record.id, key))
    # Printed exactly once, here, and never stored anywhere else -- the
    # operator scans this into an authenticator app now or it is gone; only
    # the encrypted form is ever persisted (P6.2).
    print(f"Konto {username!r} angelegt.")
    print("In die Authenticator-App eintragen (wird nur jetzt angezeigt):")
    print(totp_provisioning_uri(normalized_username, totp_secret))
    print(f"Schlüssel zum Abtippen: {totp_secret}")
    return 0


def count_users() -> int:
    """`count-users` -- how many UI accounts exist. `deploy/swarm/setup.sh`
    asks this before it offers to create the first one."""

    print(create_storage(_require_database_url()).count_ui_users())
    return 0


def reset_totp(username: str) -> int:
    storage = create_storage(_require_database_url())
    user = storage.get_ui_user_by_username(normalize_username(username))
    if user is None:
        print(f"User {username!r} not found.", file=sys.stderr)
        return 1

    key = _require_totp_key(TOTP_KEY_ENV)
    totp_secret = generate_totp_secret()
    storage.set_ui_user_totp_secret(user.id, encrypt_totp_secret(totp_secret, user.id, key))
    print(f"TOTP secret for {username!r} reset.")
    print("In die Authenticator-App eintragen (wird nur jetzt angezeigt):")
    print(totp_provisioning_uri(user.username, totp_secret))
    return 0


def rotate_totp_key() -> int:
    """`rotate-totp-key` (P6.2 key rotation procedure, see
    `fleet/totp_crypto.py`'s module docstring): decrypts every `ui_users`
    row with `FLEET_TOTP_KEY` (the *old* key) and re-encrypts it with
    `FLEET_TOTP_KEY_NEW` (the new one), one row at a time.

    **Resumable under the unchanged pair of environment variables.** Each
    row's re-encryption is written immediately (not batched into one
    implicit transaction across *all* rows), so a failure partway through
    (crash, killed process, a row this process cannot reach) leaves some
    rows already re-encrypted under `FLEET_TOTP_KEY_NEW` and the rest still
    on `FLEET_TOTP_KEY` -- a genuinely mixed state. Re-running the
    command with **the exact same, unchanged** `FLEET_TOTP_KEY`/
    `FLEET_TOTP_KEY_NEW` pair must therefore work on either kind of row:
    for each one, this tries the old key first; if that fails, it tries
    the new key -- if the *new* key decrypts it, the row was already
    rotated by an earlier, interrupted run, and is left untouched (counted
    separately, not re-encrypted again, though doing so would also be
    harmless since the plaintext is unchanged). Only when **neither** key
    decrypts a row does this stop and report exactly which username, the
    same loud failure as before. This is the opposite of the one-time
    migration (`0019_totp_encryption_and_webauthn.py`), which is
    all-or-one-transaction because it is not operator-re-runnable the way
    this maintenance command is.
    """

    # During a change on a running service (`totp_crypto` module docstring)
    # FLEET_TOTP_KEY is already the new key.
    running = not os.environ.get(_TOTP_KEY_NEW_ENV) and os.environ.get(TOTP_KEY_PREVIOUS_ENV)
    old_env, new_env = (
        (TOTP_KEY_PREVIOUS_ENV, TOTP_KEY_ENV) if running else (TOTP_KEY_ENV, _TOTP_KEY_NEW_ENV)
    )
    old_key = _require_totp_key(old_env)
    new_key = _require_totp_key(new_env)
    storage = create_storage(_require_database_url())
    rotated = 0
    already_rotated = 0
    for user in storage.list_ui_users():
        try:
            plaintext = decrypt_totp_secret(user.totp_secret, user.id, old_key)
        except TotpDecryptionError:
            # Not decryptable with the old key -- either this row was
            # already rotated by an earlier, interrupted run (the new key
            # decrypts it) or neither key works at all (a genuine failure).
            try:
                decrypt_totp_secret(user.totp_secret, user.id, new_key)
            except TotpDecryptionError as exc:
                print(
                    f"Could not decrypt TOTP secret for user {user.username!r} with "
                    f"either {old_env} or {new_env}: {exc} Rotated "
                    f"{rotated} user(s) before this failure ({already_rotated} more "
                    "were already on the new key) -- fix the key(s) and re-run with "
                    "the same, unchanged pair to resume from here.",
                    file=sys.stderr,
                )
                return 1
            already_rotated += 1
            continue
        # Not replaced: the running service rewrote the row, with the new key.
        if storage.replace_ui_user_totp_ciphertext(
            user.id, user.totp_secret, encrypt_totp_secret(plaintext, user.id, new_key)
        ):
            rotated += 1
    try:
        rotate_setting_secrets(storage, old_key, new_key)
    except TotpDecryptionError:
        print(
            "Could not decrypt saved notification credentials with either key. "
            "Fix the key pair and repeat before switching the deployment key.",
            file=sys.stderr,
        )
        return 1
    print(
        f"Rotated {rotated} user(s) to the new TOTP key"
        + (f" ({already_rotated} already on it, skipped)." if already_rotated else ".")
    )
    if not running:
        print(
            f"Now set {TOTP_KEY_ENV} to the value of {_TOTP_KEY_NEW_ENV} and restart the service."
        )
    return 0


def unlock(username: str) -> int:
    storage = create_storage(_require_database_url())
    user = storage.get_ui_user_by_username(normalize_username(username))
    if user is None:
        print(f"User {username!r} not found.", file=sys.stderr)
        return 1
    storage.unlock_ui_user(user.id)
    print(f"User {username!r} unlocked.")
    return 0


def delete_user(username: str) -> int:
    storage = create_storage(_require_database_url())
    user = storage.get_ui_user_by_username(normalize_username(username))
    if user is None:
        print(f"User {username!r} not found.", file=sys.stderr)
        return 1
    # Transactional: refused when this is the last usable `users.manage`
    # holder, so the CLI cannot lock everyone out of "Nutzer und Rollen".
    outcome = storage.remove_ui_user(user.id, datetime.now(UTC))
    if outcome is AdminOutcome.LAST_MANAGER:
        print(
            f"User {username!r} is the last account that may manage users and roles "
            "and was not deleted. Create another such account first.",
            file=sys.stderr,
        )
        return 1
    print(f"User {username!r} deleted.")
    return 0


def rotate_epoch() -> int:
    """`rotate-epoch` (P5.1c, `docs/specification.md` sections 3, 7).

    **`fleet.app.lifespan` already rotates the epoch automatically on
    every fleet service start** (cross-review addition, on top of this
    manual command), which alone already covers a restore -- restoring a
    backup file always involves stopping and restarting the fleet service
    process around the swap, since there is no way to replace the database
    file under a running one. **This manual command is for the one
    remaining case the automatic path does not cover**: restoring a backup
    file into a database whose fleet service process is deliberately kept
    running throughout the restore (e.g. a warm standby instance this
    process is not itself) -- run it once, by hand, right after that kind
    of restore.

    A restored backup brings back whatever epoch id was stored in it at
    backup time, which can still match an agent's own already-persisted
    `Last-Event-ID` even though the restore just made the underlying
    sequence numbers reusable again -- exactly the condition this whole
    package exists to prevent. Rotating replaces the stored epoch with a
    fresh, random one (`Storage.rotate_epoch`) that cannot possibly match
    anything any agent has already persisted, so every agent's next
    reconnect transparently falls back to `Last-Event-ID` `0` and simply
    sees its still-pending commands again -- harmless redelivery, never a
    silent skip (`Storage.pending_commands`'s own idempotent-redelivery
    reasoning, unchanged by this package).
    """

    storage = create_storage(_require_database_url())
    new_epoch = storage.rotate_epoch(datetime.now(UTC))
    print(f"Epoch rotated: {new_epoch}")
    print(
        "Every agent's persisted Last-Event-ID will stop matching and resume "
        "from 0 on its next reconnect (safe: redelivery of still-pending "
        "commands only, never a skip)."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fleet.admin", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create-user", help="Create a new UI account.")
    create_parser.add_argument("username")
    create_parser.add_argument(
        "--role",
        default=None,
        help="Role of the new account (default: Administrator, created if missing).",
    )

    subparsers.add_parser("count-users", help="Print how many UI accounts exist.")

    reset_totp_parser = subparsers.add_parser(
        "reset-totp", help="Generate a new TOTP secret for an existing account."
    )
    reset_totp_parser.add_argument("username")

    unlock_parser = subparsers.add_parser(
        "unlock", help="Clear a lockout for an existing account."
    )
    unlock_parser.add_argument("username")

    delete_parser = subparsers.add_parser("delete-user", help="Delete a UI account.")
    delete_parser.add_argument("username")

    subparsers.add_parser(
        "rotate-epoch",
        help=(
            "Rotate the fleet database's SSE resume epoch -- run once, by hand, "
            "right after restoring an older backup (P5.1c)."
        ),
    )

    subparsers.add_parser(
        "rotate-totp-key",
        help=(
            "Re-encrypt every account's TOTP secret from FLEET_TOTP_KEY (old) to "
            "FLEET_TOTP_KEY_NEW (new) -- P6.2 key rotation. Set both environment "
            "variables before running; FLEET_TOTP_KEY must then be updated to the "
            "new value and the service restarted."
        ),
    )

    args = parser.parse_args(argv)

    if args.command == "create-user":
        return create_user(args.username, args.role)
    if args.command == "count-users":
        return count_users()
    if args.command == "reset-totp":
        return reset_totp(args.username)
    if args.command == "unlock":
        return unlock(args.username)
    if args.command == "delete-user":
        return delete_user(args.username)
    if args.command == "rotate-epoch":
        return rotate_epoch()
    if args.command == "rotate-totp-key":
        return rotate_totp_key()
    raise AssertionError(f"unreachable: unknown command {args.command!r}")  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
