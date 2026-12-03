"""The maintenance signer: signs maintenance grants with a key the fleet web
service never holds (specification section 7, "Maintenance access").

It runs as **its own process** (`python -m fleet.maintenance_signer serve`), with
its own private key file and its own append-only audit file, reachable only from
the fleet web service (bind it to a private address). The web service asks it to
sign one grant at a time and holds only the result. The signer enforces the rules
again on its own -- one gateway, at most 24 hours, starting now, only the "see"
and "check" classes -- so a web service that has been taken over still cannot get
a week-long grant signed, and every signature it did get is in the signer's own
log. A web service and signer taken over together could sign anything the closed
tool list allows, and nothing beyond it: the list contains no setpoints, plans,
overrides, arming or factory reset.

This is the only module under `fleet/` that touches an Ed25519 *private* key
(checked by `tests/test_fleet_maintenance.py`).
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Protocol

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Header, HTTPException

from protocol.maintenance import (
    MaintenanceGrant,
    SignedGrant,
    encode_signature,
    grant_signing_message,
)

# How far `not_before` may lie from the signer's own clock.
_START_TOLERANCE = timedelta(minutes=5)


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


def create_signer_app(private_key: Ed25519PrivateKey, token: str, audit_log: Path) -> FastAPI:
    app = FastAPI(title="thermoctl-fleet maintenance signer", docs_url=None, redoc_url=None)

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
        create_signer_app(_load_private_key(args.key), token, args.audit_log),
        host=args.host,
        port=args.port,
    )
    return 0  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
