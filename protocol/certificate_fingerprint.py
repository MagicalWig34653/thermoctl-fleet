"""SHA-256 certificate pin format shared by Fleet and the device agent."""

FINGERPRINT_PREFIX = "sha256"
_FINGERPRINT_HEX_LENGTH = 64  # SHA-256, 32 bytes, 64 hex characters.
_HEX_DIGITS = frozenset("0123456789abcdef")


class InvalidCertificateFingerprint(ValueError):
    """Raised by `parse_certificate_fingerprint` for anything that is not
    exactly `sha256:` followed by 64 lowercase hex characters -- an agent
    that cannot parse its own pin must fail loudly, not silently run
    without one."""


def parse_certificate_fingerprint(value: str) -> str:
    """Parses `sha256:<hex>` (see module docstring) into the bare, lowercase
    64-character hex digest `_PinCheckingStream` compares against. Raises
    `InvalidCertificateFingerprint` for anything else -- wrong prefix, wrong
    length, or a character outside `[0-9a-f]` (uppercase hex is rejected
    rather than silently lowercased, so a copy-paste mistake is caught here
    instead of only working by accident)."""

    prefix, separator, hex_digest = value.partition(":")
    if not separator or prefix != FINGERPRINT_PREFIX:
        raise InvalidCertificateFingerprint(
            f"certificate_fingerprint must start with {FINGERPRINT_PREFIX!r}:, "
            f"got {value!r}."
        )
    if len(hex_digest) != _FINGERPRINT_HEX_LENGTH or not set(hex_digest) <= _HEX_DIGITS:
        raise InvalidCertificateFingerprint(
            f"certificate_fingerprint must be {FINGERPRINT_PREFIX}:<64 lowercase hex "
            f"characters>, got {value!r}."
        )
    return hex_digest
