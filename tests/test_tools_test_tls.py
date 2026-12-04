"""Tests for `tools/test_tls.py` -- the one throwaway CA + leaf generator
behind the pytest suite (`tests/tls_support.py`), the e2e scripts
(`tools/e2e/gen_test_ca.py`), `tools/mac-test-vm` and the VM simulation
(`tools/sim/env/tls.py`). Every check here parses the real generated
certificates; the CLI test runs `python -m tools.e2e.gen_test_ca` as a
real subprocess and completes a real TLS handshake with what it wrote.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from agent.transport import fingerprint_for_certificate
from tools.test_tls import generate_ca_and_leaf

REPO_ROOT = Path(__file__).resolve().parent.parent


def _san(cert: x509.Certificate) -> x509.SubjectAlternativeName:
    return cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value


def test_every_san_is_in_the_leaf_typed_as_ip_or_dns() -> None:
    bundle = generate_ca_and_leaf(["host.lima.internal", "127.0.0.1", "localhost", "::1"])
    leaf = x509.load_pem_x509_certificate(bundle.cert_pem)
    san = _san(leaf)
    assert san.get_values_for_type(x509.DNSName) == ["host.lima.internal", "localhost"]
    assert san.get_values_for_type(x509.IPAddress) == [
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("::1"),
    ]
    common_name = leaf.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    assert common_name == "host.lima.internal"


def test_not_before_in_the_past_is_kept_for_ca_and_leaf() -> None:
    """The VM simulation runs its agent under a virtual clock years behind
    real time: both certificates must already be valid then."""

    start = datetime(2020, 1, 1, tzinfo=UTC)
    end = datetime.now(UTC) + timedelta(days=365 * 12)
    bundle = generate_ca_and_leaf(["host.lima.internal"], not_before=start, not_after=end)
    for pem in (bundle.ca_pem, bundle.cert_pem):
        cert = x509.load_pem_x509_certificate(pem)
        assert cert.not_valid_before_utc == start
        assert cert.not_valid_after_utc == end.replace(microsecond=0)


def test_default_validity_covers_now() -> None:
    before = datetime.now(UTC)
    bundle = generate_ca_and_leaf(["127.0.0.1"])
    leaf = x509.load_pem_x509_certificate(bundle.cert_pem)
    assert leaf.not_valid_before_utc < before
    assert leaf.not_valid_after_utc > before + timedelta(hours=1)


def test_leaf_is_issued_by_the_ca_with_the_key_identifiers_openssl_3_needs() -> None:
    bundle = generate_ca_and_leaf(["127.0.0.1"])
    ca = x509.load_pem_x509_certificate(bundle.ca_pem)
    leaf = x509.load_pem_x509_certificate(bundle.cert_pem)
    leaf.verify_directly_issued_by(ca)
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True
    ski = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    aki = leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    assert aki.key_identifier == ski.digest


def test_fingerprint_and_der_belong_to_the_leaf() -> None:
    bundle = generate_ca_and_leaf(["127.0.0.1"])
    leaf = x509.load_pem_x509_certificate(bundle.cert_pem)
    assert bundle.cert_der == leaf.public_bytes(Encoding.DER)
    assert bundle.fingerprint == fingerprint_for_certificate(bundle.cert_der)


def test_every_call_makes_a_fresh_ca_and_leaf() -> None:
    first = generate_ca_and_leaf(["127.0.0.1"])
    second = generate_ca_and_leaf(["127.0.0.1"])
    assert first.fingerprint != second.fingerprint
    assert first.ca_pem != second.ca_pem


def test_empty_san_list_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one"):
        generate_ca_and_leaf([])


def _handshake(ca_file: Path, cert_file: Path, key_file: Path, server_hostname: str) -> None:
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(str(cert_file), str(key_file))
    client_context = ssl.create_default_context(cafile=str(ca_file))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

        def _serve() -> None:
            conn, _ = listener.accept()
            with server_context.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with client_context.wrap_socket(raw, server_hostname=server_hostname) as tls:
                tls.sendall(b"x")
        thread.join(timeout=5)


def test_gen_test_ca_cli_writes_all_sans_and_prints_the_pin(tmp_path: Path) -> None:
    out_dir = tmp_path / "tls"
    result = subprocess.run(  # noqa: S603 -- fixed argv, our own module
        [sys.executable, "-m", "tools.e2e.gen_test_ca", str(out_dir),
         "127.0.0.1", "172.17.0.1", "fleet.e2e.test"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60, check=True,
    )
    leaf = x509.load_pem_x509_certificate((out_dir / "leaf-cert.pem").read_bytes())
    san = _san(leaf)
    assert san.get_values_for_type(x509.IPAddress) == [
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("172.17.0.1"),
    ]
    assert san.get_values_for_type(x509.DNSName) == ["fleet.e2e.test"]
    assert result.stdout.strip() == fingerprint_for_certificate(leaf.public_bytes(Encoding.DER))
    # What the e2e scripts hand to uvicorn and to the agent really works:
    # a verified handshake against the CA it wrote, by IP and by DNS name.
    files = (out_dir / "ca.pem", out_dir / "leaf-cert.pem", out_dir / "leaf-key.pem")
    _handshake(*files, server_hostname="127.0.0.1")
    _handshake(*files, server_hostname="fleet.e2e.test")


def test_gen_test_ca_cli_without_names_prints_usage(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 -- fixed argv, our own module
        [sys.executable, "-m", "tools.e2e.gen_test_ca", str(tmp_path)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 2
    assert "Usage" in result.stderr
    assert not any(tmp_path.iterdir())
