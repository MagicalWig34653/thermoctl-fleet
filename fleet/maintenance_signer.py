"""The maintenance signer: signs maintenance grants with a key the fleet web
service never holds (specification section 7, "Maintenance access").

It runs as **its own process** (`python -m fleet.maintenance_signer serve`), with
its own private key file and its own append-only audit file, reachable only from
the fleet web service (bind it to a private address). The web service asks it to
sign one grant at a time and holds only the result. The signer enforces the rules
again on its own -- one gateway, at most 24 hours, starting now, only the classes
of the closed list; the restricted shell (class `shell`) only alone and for at
most one hour -- so a web service that has been taken over still cannot get a
week-long grant signed, and every signature it did get is in the signer's own
log.

**What the signer does not stop:** the web service holds the signer's bearer
token, so a web service that has been taken over can ask for any grant within
these rules -- including shell grants. The signer therefore also keeps a
fleet-wide **budget for shell grants** (`--max-shell-grants-per-hour`, default
4, counted from its own audit log): such a web service can open the shell on a
handful of gateways per hour, each one in the signer's log, not on all of them
at once. What a shell can do on a gateway is bounded by the account and the
sandbox there (`image/common/shell/`), not by the signer. The same holds for
grants with class `fix` (the control probe, card E5305D78): at most one hour, and
a budget of their own (`--max-fix-grants-per-hour`, default 4), so such a web
service cannot switch an output on every gateway at once. A web service and
signer taken over together could sign anything the closed tool list allows, and
nothing beyond it: the list contains no setpoints, plans, overrides, arming or
factory reset.

This is the only module under `fleet/` that touches an Ed25519 *private* key
(checked by `tests/test_fleet_maintenance.py`).
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Protocol

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Header, HTTPException

from fleet.hardening import BodyLimitMiddleware
from protocol.maintenance import (
    MaintenanceGrant,
    SignedGrant,
    ToolClass,
    encode_signature,
    grant_signing_message,
)

# How far `not_before` may lie from the signer's own clock.
_START_TOLERANCE = timedelta(minutes=5)
DEFAULT_MAX_SHELL_GRANTS_PER_HOUR = 4
DEFAULT_MAX_FIX_GRANTS_PER_HOUR = 4
_SHELL_BUDGET_WINDOW = timedelta(hours=1)


def sign_grant(private_key: Ed25519PrivateKey, grant: MaintenanceGrant) -> SignedGrant:
    payload = grant.model_dump_json()
    signature = private_key.sign(grant_signing_message(payload))
    return SignedGrant(payload=payload, signature=encode_signature(signature))


def public_key_text(private_key: Ed25519PrivateKey) -> str:
    """What goes onto the gateway as `--maintenance-public-key` file content."""

    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return encode_signature(raw)


def _grants_signed_since(audit_log: Path, since: datetime, tool_class: ToolClass) -> int:
    """Counts grants with `tool_class` in the signer's own log. A line that cannot
    be read raises -- the caller then refuses (fail closed) instead of guessing."""

    if not audit_log.exists():
        return 0
    count = 0
    for line in audit_log.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        signed_at = datetime.fromisoformat(entry["signed_at"])
        if tool_class.value in entry["classes"] and signed_at > since:
            count += 1
    return count


def create_signer_app(
    private_key: Ed25519PrivateKey,
    token: str,
    audit_log: Path,
    max_shell_grants_per_hour: int = DEFAULT_MAX_SHELL_GRANTS_PER_HOUR,
    max_fix_grants_per_hour: int = DEFAULT_MAX_FIX_GRANTS_PER_HOUR,
) -> FastAPI:
    app = FastAPI(title="thermoctl-fleet maintenance signer", docs_url=None, redoc_url=None)
    app.add_middleware(BodyLimitMiddleware)
    # Count, sign and append as one step, so parallel requests cannot overrun the budget.
    lock = threading.Lock()

    @app.post("/v1/sign")
    def sign(
        grant: MaintenanceGrant, authorization: Annotated[str | None, Header()] = None
    ) -> SignedGrant:
        presented = (authorization or "").removeprefix("Bearer ")
        if not hmac.compare_digest(presented.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="Not authorized.")
        now = datetime.now(UTC)
        if abs(grant.not_before - now) > _START_TOLERANCE:
            raise HTTPException(status_code=422, detail="A grant starts now.")
        with lock:
            for tool_class, budget in (
                (ToolClass.SHELL, max_shell_grants_per_hour),
                (ToolClass.FIX, max_fix_grants_per_hour),
            ):
                if tool_class not in grant.classes:
                    continue
                try:
                    signed_recently = _grants_signed_since(
                        audit_log, now - _SHELL_BUDGET_WINDOW, tool_class
                    )
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise HTTPException(
                        status_code=503, detail="Signer audit log unreadable."
                    ) from error
                if signed_recently >= budget:
                    raise HTTPException(
                        status_code=429,
                        detail=f"{tool_class.value} grant budget for this hour used up.",
                    )
            return _sign_and_log(grant, now)

    def _sign_and_log(grant: MaintenanceGrant, now: datetime) -> SignedGrant:
        signed = sign_grant(private_key, grant)
        entry = {
            "signed_at": now.isoformat(),
            "grant_id": grant.grant_id,
            "apartment_id": grant.apartment_id,
            "person": grant.person,
            "classes": [str(c) for c in grant.classes],
            "expires_at": grant.expires_at.isoformat(),
        }
        with audit_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        return signed

    @app.get("/v1/public-key")
    def public_key() -> dict[str, str]:
        return {"public_key": public_key_text(private_key)}

    return app


class GrantSigner(Protocol):
    def sign(self, grant: MaintenanceGrant) -> SignedGrant: ...


class SignerRefused(Exception):
    """The signer answered and said no (shell or probe grant budget used up)."""


class SignerUnavailable(Exception):
    pass


class HttpGrantSigner:
    """The fleet web service's client for the signer."""

    def __init__(self, client: httpx.Client, token: str) -> None:
        self._client = client
        self._token = token

    def sign(self, grant: MaintenanceGrant) -> SignedGrant:
        try:
            response = self._client.post(
                "/v1/sign",
                content=grant.model_dump_json(),
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
                timeout=10.0,
            )
            if response.status_code == 429:
                raise SignerRefused(response.text)
            response.raise_for_status()
            return SignedGrant.model_validate_json(response.content)
        except (httpx.HTTPError, ValueError) as error:
            raise SignerUnavailable(str(error)) from error


def _load_private_key(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"{path} is not an Ed25519 private key.")
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fleet.maintenance_signer")
    commands = parser.add_subparsers(dest="command", required=True)
    keygen = commands.add_parser("keygen", help="Create the signing key (PEM, 0600).")
    keygen.add_argument("--out", type=Path, required=True)
    serve = commands.add_parser("serve", help="Run the signer.")
    serve.add_argument("--key", type=Path, required=True)
    serve.add_argument("--audit-log", type=Path, required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8790)
    serve.add_argument(
        "--max-shell-grants-per-hour",
        type=int,
        default=DEFAULT_MAX_SHELL_GRANTS_PER_HOUR,
        help="Fleet-wide budget of restricted-shell grants per rolling hour.",
    )
    serve.add_argument(
        "--max-fix-grants-per-hour",
        type=int,
        default=DEFAULT_MAX_FIX_GRANTS_PER_HOUR,
        help="Fleet-wide budget of control-probe (class fix) grants per rolling hour.",
    )
    args = parser.parse_args(argv)

    if args.command == "keygen":
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem)
        print(public_key_text(key))
        return 0

    token = os.environ.get("FLEET_MAINTENANCE_SIGNER_TOKEN", "")
    if len(token) < 24:
        print(
            "FLEET_MAINTENANCE_SIGNER_TOKEN (at least 24 characters) is required.", file=sys.stderr
        )
        return 2
    import uvicorn  # pragma: no cover - process entry point

    uvicorn.run(  # pragma: no cover
        create_signer_app(
            _load_private_key(args.key),
            token,
            args.audit_log,
            max_shell_grants_per_hour=args.max_shell_grants_per_hour,
            max_fix_grants_per_hour=args.max_fix_grants_per_hour,
        ),
        host=args.host,
        port=args.port,
    )
    return 0  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
