"""Both servers and a browser for the login and permission tests (slice C).

Cookies are `Secure`, and the test servers speak plain HTTP, so the browser
keeps its own jar instead of httpx's."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cbor2
import httpx
import pyotp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from fleet.permissions import Permission
from fleet.storage import hash_token
from fleet.totp_crypto import encrypt_totp_secret, load_totp_key
from fleet.ui_auth import hash_password
from sqlalchemy import text
from tests.webauthn_fixtures import SoftAuthenticator, SoftAuthenticatorCredential

import harness

TOTP_KEY = base64.urlsafe_b64encode(b"\x11" * 32).decode()
RP_ID = "fleet.test"
ORIGIN = "https://fleet.test"
PASSWORD = "correct horse battery"
ENV = {
    "FLEET_TOTP_KEY": TOTP_KEY,
    "FLEET_WEBAUTHN_RP_ID": RP_ID,
    "FLEET_WEBAUTHN_ORIGIN": ORIGIN,
    # Every test comes with its own forwarded address, so that the address
    # throttle of one test does not stop the next one.
    "FLEET_UI_TRUSTED_PROXIES": "127.0.0.1",
}
_password_hash = hash_password(PASSWORD)


def new_address() -> str:
    number = secrets.randbelow(2**24)
    return f"10.{number >> 16}.{(number >> 8) & 255}.{number & 255}"


class _Signer:
    """A private key under the interface `SoftAuthenticator` signs with."""

    def __init__(self, algorithm: str) -> None:
        self.algorithm = algorithm
        self.key: Any = {
            "ES256": lambda: ec.generate_private_key(ec.SECP256R1()),
            "ES384": lambda: ec.generate_private_key(ec.SECP384R1()),
            "EdDSA": ed25519.Ed25519PrivateKey.generate,
            "RS256": lambda: rsa.generate_private_key(65537, 2048),
        }[algorithm]()

    def sign(self, data: bytes, _: object = None) -> bytes:
        if self.algorithm == "EdDSA":
            return self.key.sign(data)
        if self.algorithm == "RS256":
            return self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        digest = hashes.SHA256() if self.algorithm == "ES256" else hashes.SHA384()
        return self.key.sign(data, ec.ECDSA(digest))

    def cose(self) -> dict[int, Any]:
        public = self.key.public_key()
        if self.algorithm == "EdDSA":
            return {1: 1, 3: -8, -1: 6, -2: public.public_bytes_raw()}
        numbers = public.public_numbers()
        if self.algorithm == "RS256":
            return {1: 3, 3: -257, -1: numbers.n.to_bytes(256, "big"), -2: b"\x01\x00\x01"}
        alg, curve, size = (-7, 1, 32) if self.algorithm == "ES256" else (-35, 2, 48)
        return {1: 2, 3: alg, -1: curve,
                -2: numbers.x.to_bytes(size, "big"), -3: numbers.y.to_bytes(size, "big")}


ALGORITHMS = ("ES256", "ES384", "EdDSA", "RS256")


@dataclass
class KeyAuthenticator(SoftAuthenticator):
    """A `SoftAuthenticator` whose keys use any algorithm the service offers.
    `statement` is the attestation: `none`, `self` (signed by the new key),
    `forged` (the same with a broken signature) or `filled` (`none`, but not
    empty)."""

    algorithm: str = "ES256"
    statement: str = "none"

    def create_credential(
        self, rp_id: str, challenge: bytes, origin: str, credential_id: bytes,
        *, user_verified: bool = True,
    ) -> str:
        payload = json.loads(super().create_credential(
            rp_id, challenge, origin, credential_id, user_verified=user_verified
        ))
        signer = _Signer(self.algorithm)
        self._credentials[credential_id] = SoftAuthenticatorCredential(
            credential_id=credential_id, private_key=signer,  # type: ignore[arg-type]
        )
        attestation = cbor2.loads(b64(payload["response"]["attestationObject"]))
        end = 32 + 1 + 4 + 16 + 2 + len(credential_id)
        attestation["authData"] = attestation["authData"][:end] + cbor2.dumps(signer.cose())
        if self.statement in ("self", "forged"):
            client_data = b64(payload["response"]["clientDataJSON"])
            signature = signer.sign(
                attestation["authData"] + hashlib.sha256(client_data).digest()
            )
            if self.statement == "forged":
                signature = signer.sign(b"something else")
            attestation["fmt"] = "packed"
            attestation["attStmt"] = {"alg": signer.cose()[3], "sig": signature}
        elif self.statement == "filled":
            attestation["attStmt"] = {"sig": b"x"}
        payload["response"]["attestationObject"] = (
            base64.urlsafe_b64encode(cbor2.dumps(attestation)).rstrip(b"=").decode()
        )
        return json.dumps(payload)


@dataclass
class Account:
    id: int
    username: str
    secret: str
    role_id: int
    authenticator: SoftAuthenticator = field(default_factory=SoftAuthenticator)

    def code(self, step: int = 0) -> str:
        # A code of the step before runs out with the current one.
        while step < 0 and time.time() % 30 > 20:
            time.sleep(0.5)
        return pyotp.TOTP(self.secret).at(datetime.now(UTC), counter_offset=step)


@dataclass
class Session:
    token: str
    csrf: str


class Database:
    """Direct access to the database under test."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.storage = harness.fleet_storage.create_storage(url)

    def role(self, name: str, permissions: set[Permission]) -> int:
        return self.storage.create_ui_role(name, permissions).id

    def account(self, username: str, role_id: int) -> Account:
        secret = pyotp.random_base32()
        user = self.storage.create_ui_user(
            username, _password_hash, "", datetime.now(UTC), role_id=role_id
        )
        self.storage.set_ui_user_totp_secret(
            user.id, encrypt_totp_secret(secret, user.id, load_totp_key(TOTP_KEY))
        )
        return Account(user.id, username, secret, role_id)

    def session(self, account: Account, *, age: timedelta = timedelta()) -> Session:
        session = Session(secrets.token_urlsafe(32), secrets.token_urlsafe(32))
        self.storage.create_ui_session(
            account.id, hash_token(session.token), session.csrf,
            datetime.now(UTC) - age, 12 * 3600.0,
        )
        return session

    def execute(self, sql: str, **values: Any) -> None:
        engine = harness.engine(self.url)
        try:
            with engine.begin() as connection:
                connection.execute(text(sql), values)
        finally:
            engine.dispose()

    def remove_despite_references(self, sql: str, **values: Any) -> None:
        """A row other rows still name; SQLite allows it here anyway."""

        off = {
            "mysql": "SET FOREIGN_KEY_CHECKS = 0",
            "postgresql": "SET session_replication_role = replica",
        }.get(harness.server_database.backend())
        engine = harness.engine(self.url)
        try:
            with engine.begin() as connection:
                if off is not None:
                    connection.execute(text(off))
                connection.execute(text(sql), values)
        finally:
            engine.dispose()

    def scalar(self, sql: str, **values: Any) -> Any:
        engine = harness.engine(self.url)
        try:
            with engine.connect() as connection:
                return connection.execute(text(sql), values).scalar()
        finally:
            engine.dispose()

    def session_row(self, session: Session, column: str) -> Any:
        return self.scalar(
            f"SELECT {column} FROM ui_sessions WHERE token_hash = :h",
            h=hash_token(session.token),
        )


class Browser:
    def __init__(self, server: harness.Server, address: str | None = None) -> None:
        self.server = server
        self.cookies: dict[str, str] = {}
        self.address = address or new_address()

    def request(
        self,
        method: str,
        path: str,
        form: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        sent = {"X-Forwarded-For": self.address, "User-Agent": "Mozilla/5.0 Firefox/130"}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        sent.update(headers or {})
        response = httpx.request(
            # Argon2 in two debug-or-loaded servers can take long on a busy machine.
            method, self.server.base + path, data=form, headers=sent, timeout=120
        )
        for line in response.headers.get_list("set-cookie"):
            name, _, value = line.split(";", 1)[0].partition("=")
            if "max-age=0" in line.lower():
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value
        return response

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, form: dict[str, Any] | None = None, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, form or {}, **kwargs)

    def use(self, session: Session) -> Session:
        self.cookies["fleet_ui_session"] = session.token
        return session

    def csrf(self) -> str:
        """The anti-forgery token of the session this browser holds."""

        token = self.cookies["fleet_ui_session"]
        value = Database(self.server.url).scalar(
            "SELECT csrf_token FROM ui_sessions WHERE token_hash = :h", h=hash_token(token)
        )
        assert isinstance(value, str)
        return value

    def act(self, path: str, form: dict[str, Any] | None = None) -> httpx.Response:
        """A form of a logged-in page."""

        return self.post(path, {"csrf_token": self.csrf(), **(form or {})})

    # The Python login page renders the token into the form; here it is set
    # as the cookie and sent back, which is all both servers check.
    def pre_csrf(self) -> str:
        value = secrets.token_urlsafe(32)
        self.cookies["fleet_ui_pre_csrf"] = value
        return value

    def login(self, account: Account, *, password: str = PASSWORD, code: str | None = None,
              step: int = 0) -> httpx.Response:
        return self.post("/ui/login", {
            "username": account.username,
            "password": password,
            "totp_code": account.code(step) if code is None else code,
            "pre_csrf": self.pre_csrf(),
        })

    def logged_in(self) -> bool:
        """Whether a page every account may see lets this browser in."""

        response = self.request("POST", "/ui/account/totp/cancel", {"csrf_token": "x"})
        if response.status_code == 303:
            assert response.headers["location"] == "/ui/login"
            return False
        assert response.status_code == 403, response.text
        return True

    def register_passkey(
        self, account: Account, *, label: str = "Passkey", user_verified: bool = True,
        origin: str = ORIGIN, rp_id: str = RP_ID,
    ) -> tuple[httpx.Response, bytes]:
        begin = self.act(
            "/ui/account/webauthn/register/begin", {"totp_code": account.code()}
        )
        assert begin.status_code == 200, begin.text
        options = begin.json()
        credential = secrets.token_bytes(32)
        payload = account.authenticator.create_credential(
            rp_id, b64(options["challenge"]), origin, credential, user_verified=user_verified
        )
        return self.act("/ui/account/webauthn/register/complete", {
            "challenge_id": options["fleetChallengeId"],
            "credential_json": payload,
            "label": label,
        }), credential

    def passkey_assertion(
        self, account: Account, credential: bytes, *, path: str = "/ui/login/passkey/begin",
        handle: bytes | None = b"", **kwargs: Any,
    ) -> tuple[dict[str, str], str]:
        """Options from the server, signed: the form fields and `pre_csrf`."""

        pre_csrf = self.pre_csrf()
        begin = self.post(path, {"pre_csrf": pre_csrf})
        assert begin.status_code == 200, begin.text
        options = begin.json()
        payload = sign(account, credential, options, handle=handle, **kwargs)
        return {
            "webauthn_assertion": payload,
            "webauthn_challenge_id": str(options["fleetChallengeId"]),
            "pre_csrf": pre_csrf,
        }, pre_csrf

    def passkey_login(
        self, account: Account, credential: bytes, **kwargs: Any
    ) -> httpx.Response:
        form, _ = self.passkey_assertion(account, credential, **kwargs)
        return self.post("/ui/login/passkey", form)


def b64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def sign(
    account: Account, credential: bytes, options: dict[str, Any], *, handle: bytes | None = b"",
    origin: str = ORIGIN, rp_id: str = RP_ID, **kwargs: Any,
) -> str:
    """`handle=b""` sends the account's own user handle, `None` none."""

    payload = json.loads(account.authenticator.get_assertion(
        rp_id, b64(options["challenge"]), origin, credential, **kwargs
    ))
    if handle is None:
        payload["response"].pop("userHandle", None)
    else:
        value = handle or str(account.id).encode()
        payload["response"]["userHandle"] = base64.urlsafe_b64encode(value).rstrip(b"=").decode()
    return json.dumps(payload)


def new_server(kind: str, url: str, directory: Path, env: dict[str, str]) -> harness.Server:
    server = harness.Server(kind, url, directory, {**ENV, **env})
    server.start()
    return server


def cookie_shapes(response: httpx.Response) -> list[str]:
    shapes = []
    for line in response.headers.get_list("set-cookie"):
        line = re.sub(r"expires=[^;]+", "expires=<date>", line)
        line = re.sub(
            r"^(fleet_ui_(session|pre_csrf))=[A-Za-z0-9_\-]{43}", r"\1=<random>", line
        )
        shapes.append(line)
    return shapes


HEADERS = (
    "location", "cache-control", "content-security-policy", "x-frame-options",
    "referrer-policy", "x-content-type-options",
)


def assert_same(python: httpx.Response, rust: httpx.Response, message: str | None = None) -> None:
    """The same answer. A page is compared by status, headers and cookies
    and by the sentence it shows (`message`): the templates come later."""

    assert rust.status_code == python.status_code, (
        f"python {python.status_code} {python.text[:300]!r}\n"
        f"rust {rust.status_code} {rust.text[:300]!r}"
    )
    for name in HEADERS:
        assert rust.headers.get(name) == python.headers.get(name), name
    assert cookie_shapes(rust) == cookie_shapes(python)
    if python.headers.get("content-type", "").startswith("application/json"):
        if python.status_code != 422:
            assert rust.json() == python.json()
    if message is not None:
        for response in (python, rust):
            assert message in html.unescape(response.text), (
                f"{response.url}: {message!r} is missing"
            )
