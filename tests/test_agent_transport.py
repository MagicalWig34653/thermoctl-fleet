"""Tests for `agent/transport.py` (P5.0, docs/specification.md section 4): the
always-verifying HTTPS client.

Every TLS-facing test here uses a **real** TLS socket (`tests.tls_support
.run_recording_tls_server`) with throwaway certificates generated fresh by
`cryptography` -- nothing about TLS itself is mocked.
"""

from __future__ import annotations

import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from agent.transport import InvalidFleetAddress, build_client, verified_transport
from tests.tls_support import run_recording_tls_server
from tools.test_tls import TlsBundle, generate_ca_and_leaf


def _post(base_url: str, ca_file: str) -> httpx.Response:
    with build_client(base_url, ca_file=ca_file, timeout=5.0) as client:
        return client.post(
            "/v1/heartbeat", json={"x": 1}, headers={"Authorization": "Bearer sekret-token"}
        )


def test_valid_certificate_is_accepted(tmp_path: Path) -> None:
    with run_recording_tls_server(tmp_path) as (base_url, ca_file, received):
        assert _post(base_url, ca_file).status_code == 204
    assert [row["Authorization"] for row in received] == ["Bearer sekret-token"]


def test_renewed_certificate_with_a_new_key_is_accepted(tmp_path: Path) -> None:
    """The reason pinning went away: same address, same issuer, new key."""

    first = generate_ca_and_leaf(["127.0.0.1"])
    renewed = generate_ca_and_leaf(["127.0.0.1"], issuer=first)
    assert renewed.key_pem != first.key_pem
    with run_recording_tls_server(tmp_path, bundle=first) as (base_url, ca_file, _):
        port = httpx.URL(base_url).port
        # One client for both, as in a running agent.
        client = build_client(base_url, ca_file=ca_file, timeout=5.0)
        assert client.get("/").status_code == 204
    assert port is not None
    with run_recording_tls_server(tmp_path, bundle=renewed, port=port) as (_, _, received):
        assert client.get("/").status_code == 204
        assert len(received) == 1
    client.close()


def _expired(issuer: TlsBundle) -> TlsBundle:
    now = datetime.now(UTC)
    return generate_ca_and_leaf(
        ["127.0.0.1"],
        issuer=issuer,
        not_before=now - timedelta(days=90),
        not_after=now - timedelta(minutes=1),
    )


def _not_yet_valid(issuer: TlsBundle) -> TlsBundle:
    """Also what a good certificate looks like to a device whose clock is behind."""
    now = datetime.now(UTC)
    return generate_ca_and_leaf(
        ["127.0.0.1"],
        issuer=issuer,
        not_before=now + timedelta(days=1),
        not_after=now + timedelta(days=90),
    )


def _wrong_name(issuer: TlsBundle) -> TlsBundle:
    return generate_ca_and_leaf(["other.example"], issuer=issuer)


def _unknown_issuer(_issuer: TlsBundle) -> TlsBundle:
    return generate_ca_and_leaf(["127.0.0.1"])


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (_expired, "certificate has expired"),
        (_not_yet_valid, "certificate is not yet valid"),
        (_wrong_name, "IP address mismatch"),
        (_unknown_issuer, "certificate verify failed"),
    ],
)
def test_bad_certificate_is_refused_and_the_token_never_sent(
    tmp_path: Path, make: object, reason: str
) -> None:
    trusted = generate_ca_and_leaf(["127.0.0.1"])
    trusted_ca = tmp_path / "trusted-ca.pem"
    trusted_ca.write_bytes(trusted.ca_pem)
    presented = make(trusted)  # type: ignore[operator]
    with run_recording_tls_server(tmp_path, bundle=presented) as (base_url, _ca, received):
        with pytest.raises(httpx.ConnectError, match=reason):
            _post(base_url, str(trusted_ca))
    assert received == []


def test_system_trust_store_is_used_without_ca_file(tmp_path: Path) -> None:
    with run_recording_tls_server(tmp_path) as (base_url, _ca_file, received):
        with build_client(base_url, timeout=5.0) as client:
            with pytest.raises(httpx.ConnectError, match="certificate verify failed"):
                client.get("/")
    assert received == []


def test_verification_is_on_and_has_no_switch() -> None:
    context = verified_transport()._pool._ssl_context
    assert context is not None
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize("address", ["http://example.invalid", "ftp://example.invalid", ""])
def test_other_schemes_are_refused_before_any_connection(address: str) -> None:
    with pytest.raises(InvalidFleetAddress):
        build_client(address)
