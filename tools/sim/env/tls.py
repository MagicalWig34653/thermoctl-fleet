"""TLS material for the VM base stations: a throw-away CA plus leaf, kept under `<state>/tls/`.

The real agent only talks https with a pinned fingerprint and ordinary certificate
verification (`agent.transport`). The fleet of the simulation speaks plain http on loopback,
so a small TLS terminator (`tls_proxy`) stands in front of it for the two VMs.

Built by `tools.test_tls.generate_ca_and_leaf`, with ONE difference from the other users:
the validity starts years in the past. Inside a VM the sim agent runs under the virtual clock
(libfaketime, 2026-01-05 onwards), which is earlier than the real "now" a freshly made
certificate starts at, so a certificate valid only from the real date would be "not yet
valid" for it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tools.test_tls import generate_ca_and_leaf

TLS_DIRNAME = "tls"
COMMON_NAME = "host.lima.internal"  # the name the VMs reach the Mac under
VALID_FROM = datetime(2020, 1, 1, tzinfo=UTC)
VALID_YEARS = 12  # the virtual clock runs 2-3 years from 2026-01; real time is 2026


@dataclass(frozen=True)
class TlsMaterial:
    cert_file: Path
    key_file: Path
    ca_file: Path
    fingerprint: str


def _write_private(path: Path, data: bytes) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def ensure_tls(state_dir: Path) -> TlsMaterial:
    """Create `<state>/tls/{cert,key,ca}.pem` (key 0600) once; later calls reuse them, so
    the fingerprint written into the registration files stays valid."""
    directory = state_dir / TLS_DIRNAME
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    material = TlsMaterial(
        cert_file=directory / "cert.pem",
        key_file=directory / "key.pem",
        ca_file=directory / "ca.pem",
        fingerprint="",
    )
    fingerprint_file = directory / "cert.fingerprint"
    if not all(p.is_file() for p in (material.cert_file, material.key_file, material.ca_file)) or (
        not fingerprint_file.is_file()
    ):
        bundle = generate_ca_and_leaf(
            [COMMON_NAME],
            not_before=VALID_FROM,
            not_after=datetime.now(UTC) + timedelta(days=365 * VALID_YEARS),
        )
        _write_private(material.key_file, bundle.key_pem)
        material.cert_file.write_bytes(bundle.cert_pem)
        material.ca_file.write_bytes(bundle.ca_pem)
        fingerprint_file.write_text(bundle.fingerprint + "\n", encoding="ascii")
    return TlsMaterial(
        cert_file=material.cert_file,
        key_file=material.key_file,
        ca_file=material.ca_file,
        fingerprint=fingerprint_file.read_text(encoding="ascii").strip(),
    )
