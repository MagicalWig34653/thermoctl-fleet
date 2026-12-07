"""Writes a throwaway CA + leaf certificate for the P5.E local end-to-end test
environment (never committed, see `tools/test_tls.py`).

The fleet container must be reachable under several names depending on who asks
(127.0.0.1 from the VM itself, the Docker bridge gateway IP from inside the agent
container, the VM's own LAN address from a host-side smoke check), so every name given
becomes a subjectAltName.

Usage: python -m tools.e2e.gen_test_ca <out_dir> <ip_or_dns> [<ip_or_dns> ...]
Writes <out_dir>/ca.pem, leaf-cert.pem, leaf-key.pem and prints the leaf
certificate's sha256 fingerprint (protocol.registration's
"sha256:<hex>" pin format) on stdout.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tools.test_tls import generate_ca_and_leaf


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    out_dir = Path(sys.argv[1])
    bundle = generate_ca_and_leaf(sys.argv[2:])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "ca.pem").write_bytes(bundle.ca_pem)
    (out_dir / "leaf-cert.pem").write_bytes(bundle.cert_pem)
    (out_dir / "leaf-key.pem").write_bytes(bundle.key_pem)
    print(bundle.fingerprint)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
