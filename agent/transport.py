"""Always-verifying HTTPS client (P5.0, docs/specification.md section 4).

Section 4: "TLS with certificate checking, never disabled, not even for tests."
Every connection to the fleet service checks what a browser checks: the chain up to a
trusted certificate authority, the host name, and the validity period. There is no
parameter anywhere in this module that can turn verification off. A test that needs the
connection to succeed points `ca_file` at a throwaway CA it generated and trusts; that
does not relax what "trusted" means.

**No certificate pinning (project owner, 2026-12-23, card CC44B661).** The agent used to
compare the leaf certificate with a fingerprint from `agent-registration.json` as well.
Every renewal changes that fingerprint, so every renewal would have cut off every
gateway. A renewed certificate (new key, same address) is now accepted like any other
valid one; an expired one, a wrong name or an unknown issuer is refused.

**A wrong device clock** makes a good certificate look expired or not yet valid. The
request then fails like any other connection failure and the callers retry, which works
as soon as the time sync has set the clock. The check is never skipped for that.
"""

from __future__ import annotations

import ssl
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class InvalidFleetAddress(ValueError):
    """Raised by `build_client` for anything other than an `https://` URL
    (section 3, 4) -- checked before any connection is attempted."""


def verified_transport(ca_file: Path | str | None = None) -> httpx.HTTPTransport:
    """The one transport for calls to the fleet: verification always on. `ca_file`
    is for tests only (a throwaway CA instead of the system trust store)."""

    context = ssl.create_default_context(cafile=None if ca_file is None else str(ca_file))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return httpx.HTTPTransport(verify=context)


def build_client(
    fleet_address: str,
    *,
    ca_file: Path | str | None = None,
    timeout: float = 10.0,
) -> httpx.Client:
    """Builds the `httpx.Client` used for every call to the fleet service
    (registration, heartbeats, command channel). `fleet_address` must be `https://...`
    (`InvalidFleetAddress` otherwise, checked before any connection attempt)."""

    if urlsplit(fleet_address).scheme != "https":
        raise InvalidFleetAddress(
            f"fleet_address must be an https:// URL, got {fleet_address!r} -- see "
            "docs/specification.md sections 3 and 4."
        )
    return httpx.Client(
        base_url=fleet_address, transport=verified_transport(ca_file), timeout=timeout
    )
