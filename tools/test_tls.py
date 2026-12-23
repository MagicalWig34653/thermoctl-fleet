"""The one throwaway CA + leaf certificate generator for tests and developer tools.

Used by the pytest suite (`tests/tls_support.py`), the e2e scripts
(`tools/e2e/gen_test_ca.py`), `tools/mac-test-vm` (`tools/mac_test_vm/fleet_local.py`)
and the VM simulation (`tools/sim/env/tls.py`). They differ only in the SAN list and the
validity window, so those are the parameters. `tests` may import `tools`, never the
other way round. Not imported by `fleet/`, `agent/` or `protocol/`.

Generated fresh on every call, never committed (CLAUDE.md: no secrets in the repo, not
even as a real-looking example value).

**A real CA, not a bare self-signed leaf:** `agent.transport.build_client` keeps
ordinary certificate verification on (section 4). The CA's
`SubjectKeyIdentifier` and the leaf's `AuthorityKeyIdentifier` are set because OpenSSL 3
refuses the chain without them ("Missing Authority Key Identifier"), found by
registering a real agent end to end, not by inspection.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

CA_COMMON_NAME = "thermoctl-fleet test CA"


@dataclass(frozen=True)
class TlsBundle:
    ca_pem: bytes
    cert_pem: bytes
    key_pem: bytes
    ca_key: rsa.RSAPrivateKey = field(repr=False)  # issues the next leaf, see `issuer`


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _general_name(value: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def generate_ca_and_leaf(
    sans: Sequence[str],
    *,
    not_before: datetime | None = None,
    not_after: datetime | None = None,
    issuer: TlsBundle | None = None,
) -> TlsBundle:
    """A fresh CA and a leaf it issued for `sans` (IP addresses as IP entries, everything
    else as DNS names; the first one is also the leaf's CN). Valid from `not_before`
    (default: five minutes ago) to `not_after` (default: one day from now). `issuer`: take
    that bundle's CA instead of a fresh one (a renewal: new key, same authority)."""

    if not sans:
        raise ValueError("the leaf needs at least one subjectAltName")
    now = datetime.now(UTC)
    start = not_before or now - timedelta(minutes=5)
    end = not_after or now + timedelta(days=1)

    if issuer is not None:
        ca_key = issuer.ca_key
        ca_cert = x509.load_pem_x509_certificate(issuer.ca_pem)
    else:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(_name(CA_COMMON_NAME))
            .issuer_name(_name(CA_COMMON_NAME))
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(_name(sans[0]))
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(
            x509.SubjectAlternativeName([_general_name(san) for san in sans]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    return TlsBundle(
        ca_pem=ca_cert.public_bytes(serialization.Encoding.PEM),
        cert_pem=leaf_cert.public_bytes(serialization.Encoding.PEM),
        key_pem=leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
        ca_key=ca_key,
    )
