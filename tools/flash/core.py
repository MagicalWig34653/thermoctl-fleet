"""Platform-neutral image streaming, validation and boot-file writes."""

from __future__ import annotations

import hashlib
import lzma
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from protocol.registration import AgentRegistrationFile

CHUNK_SIZE = 4 * 1024 * 1024
REGISTRATION_FILE_NAME = "agent-registration.json"
BACKUP_RECIPIENTS_RELATIVE_PATH = "thermoctl/backup-recipients.txt"
WIFI_CONFIG_RELATIVE_PATH = "thermoctl/wifi.env"
EMERGENCY_KEY_RELATIVE_PATH = "thermoctl/emergency-key.sha512"
# 24 symbols from 31 letters and digits without 0/o/1/l/i (read off a sheet
# and typed on a serial console): log2(31) * 24 = about 119 bits.
EMERGENCY_KEY_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
EMERGENCY_KEY_PATTERN = re.compile(r"[2-9a-hjkmnp-z]{4}(?:-[2-9a-hjkmnp-z]{4}){5}")
# Rounds of the on-device hash. The key's entropy carries the security; the
# rounds only add margin without slowing a console login noticeably.
EMERGENCY_KEY_ROUNDS = 100_000
_CRYPT_ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Byte order of the SHA-512-crypt output encoding (Drepper, "Unix crypt using
# SHA-256 and SHA-512", step 22e).
_SHA512_CRYPT_ORDER = (
    (0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26),
    (6, 27, 48), (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32),
    (12, 33, 54), (34, 55, 13), (56, 14, 35), (15, 36, 57), (37, 58, 16), (59, 17, 38),
    (18, 39, 60), (40, 61, 19), (62, 20, 41),
)  # fmt: skip


class FlashError(Exception):
    """A disk-facing step refused to continue -- never raised for a plain
    "this looks wrong" input error, which argparse/ValueError cover
    instead."""


@dataclass(frozen=True)
class RemovableDisk:
    """One externally attached physical whole disk. `device` identifies the
    target; `raw_device` is the platform-specific write/read node."""

    device: str
    raw_device: str
    name: str
    size_bytes: int
    stable_id: str = ""
    volumes: tuple[tuple[str, int], ...] = ()

    @property
    def size_human(self) -> str:
        size = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} TB"  # pragma: no cover -- unreachable, loop above always returns


def confirm_disk(
    disk: RemovableDisk,
    *,
    type_to_confirm: str,
    input_func: Callable[[str], str] = input,
) -> bool:
    """Shows `disk`'s size and name and requires the operator to type the
    disk's own device path (`type_to_confirm`, normally `disk.device`)
    back -- not merely "y"/"yes", which is too easy to type on the wrong
    prompt in a terminal full of other output. Returns `True` only on an
    exact match (after `.strip()`, nothing else normalized -- a
    half-typed or mis-cased answer must not count as confirmation).
    `input_func` is injectable so tests never block on real stdin."""

    print(f"About to overwrite {disk.device} ({disk.name}, {disk.size_human}).")  # noqa: T201
    for name, size in disk.volumes:
        print(f"  Volume: {name} ({size} bytes)")  # noqa: T201
    print(f"Type '{type_to_confirm}' to continue, anything else to abort:")  # noqa: T201
    typed = input_func(f"{type_to_confirm}> ")
    return typed.strip() == type_to_confirm


def write_registration_file(
    boot_mount_point: Path,
    *,
    fleet_address: str,
    certificate_fingerprint: str,
    registration_code: str,
    fallback_fleet_address: str = "",
    fallback_certificate_fingerprint: str = "",
) -> Path:
    """Writes `agent-registration.json` at the boot partition's root --
    the fields `protocol.registration.AgentRegistrationFile` validates
    (validated here too, before writing, so a malformed value
    never reaches the device at all). The optional second address
    (`fallback_*`, card B307C101) is written only when given -- without one the
    file keeps exactly its three original fields. Overwrites
    `image/common/agent-registration.empty.json`'s placeholder, which
    `image/common/install.sh` ships there but never overwrites once a real
    file already exists -- see that script's own comment."""

    registration = AgentRegistrationFile(
        fleet_address=fleet_address,
        certificate_fingerprint=certificate_fingerprint,
        registration_code=registration_code,
        fallback_fleet_address=fallback_fleet_address or None,
        fallback_certificate_fingerprint=fallback_certificate_fingerprint or None,
    )
    path = boot_mount_point / REGISTRATION_FILE_NAME
    content = registration.model_dump_json(indent=2, exclude_none=True)
    path.write_text(content + "\n", encoding="utf-8")
    return path


def write_backup_recipients(boot_mount_point: Path, recipients: list[str]) -> Path:
    """Writes the landlord's own age recipients (image/common/README.md's
    "Backups" section) -- never generated or chosen by this tool, only
    written verbatim, one per line, exactly as the landlord already holds
    them. Raises `ValueError` for an empty list or any entry that does not
    look like an `age1...` recipient (the same shape check
    `protocol.registration.RegistrationRequest`'s own `age_recipient`
    field validator applies, repeated here rather than imported, since
    that field validates a *device's* recipient and this writes the
    *landlord's* two -- different model, same shape, deliberately not
    sharing a dependency between them for that reason).
    """

    if not recipients:
        raise ValueError("recipients must not be empty.")
    for recipient in recipients:
        if "AGE-SECRET-KEY-" in recipient:
            raise ValueError("recipients must not contain an age PRIVATE key.")
        if not recipient.startswith("age1"):
            raise ValueError(f"not an age1... recipient: {recipient!r}")

    path = boot_mount_point / BACKUP_RECIPIENTS_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(recipients) + "\n", encoding="utf-8")
    return path


def validate_wifi_credentials(ssid: str, password: str) -> None:
    """The same rules `image/common/firstboot-wifi.sh` enforces on the
    device -- checked here at write time, because a file the device rejects
    is erased on first boot and leaves a Wi-Fi-only base station offline.
    SSID: 1-32 bytes, no control characters. Password: 8-63 printable
    ASCII characters, or a 64-digit hex PSK."""

    if not 1 <= len(ssid.encode("utf-8")) <= 32 or any(ord(c) < 32 or ord(c) == 127 for c in ssid):
        raise ValueError("ssid must be 1-32 bytes without control characters.")
    printable = all(32 <= ord(c) <= 126 for c in password)
    hex_psk = len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password)
    if not (hex_psk or (8 <= len(password) <= 63 and printable)):
        raise ValueError(
            "password must be 8-63 printable ASCII characters or a 64-digit hex key (WPA2)."
        )


def write_wifi_config(boot_mount_point: Path, *, ssid: str, password: str) -> Path:
    """Writes the Wi-Fi credentials section 15.4 recommends providing at
    image-write time (the "no radio window, no UI" path -- the other two
    the specification lists, an open or password-protected setup access
    point, are device-side features this tool has no part in). Format:
    plain `KEY=VALUE`, see this module's own `WIFI_CONFIG_RELATIVE_PATH`
    docstring for why not a `wpa_supplicant.conf`."""

    validate_wifi_credentials(ssid, password)
    path = boot_mount_point / WIFI_CONFIG_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"SSID={ssid}\nPASSWORD={password}\n", encoding="utf-8")
    return path


def generate_emergency_key() -> str:
    """A fresh per-device emergency key (board question EA358503: one key
    per device, sealed in the enclosure, usable only on USB-C/console).
    Six groups of four, e.g. `k7m2-9xqd-...`; the dashes are part of it."""

    symbols = "".join(secrets.choice(EMERGENCY_KEY_ALPHABET) for _ in range(24))
    return "-".join(symbols[i : i + 4] for i in range(0, 24, 4))


def sha512_crypt(password: str, salt: str, *, rounds: int = 5000) -> str:
    """SHA-512-crypt (`$6$`), the format `/etc/shadow` and `usermod -p`
    take. Pure Python because `crypt` left the standard library in 3.13 and
    the flash tool also runs on macOS and Windows."""

    pw = password.encode("utf-8")
    salt_bytes = salt.encode("ascii")[:16]
    rounds = min(max(rounds, 1000), 999_999_999)

    alternate = hashlib.sha512(pw + salt_bytes + pw).digest()
    first = hashlib.sha512(pw + salt_bytes)
    remaining = len(pw)
    while remaining > 64:
        first.update(alternate)
        remaining -= 64
    first.update(alternate[:remaining])
    length = len(pw)
    while length:
        first.update(alternate if length & 1 else pw)
        length >>= 1
    digest = first.digest()

    p_digest = hashlib.sha512(pw * len(pw)).digest()
    p_bytes = (p_digest * (len(pw) // 64 + 1))[: len(pw)]
    s_bytes = hashlib.sha512(salt_bytes * (16 + digest[0])).digest()[: len(salt_bytes)]

    for i in range(rounds):
        step = hashlib.sha512(p_bytes if i & 1 else digest)
        if i % 3:
            step.update(s_bytes)
        if i % 7:
            step.update(p_bytes)
        step.update(digest if i & 1 else p_bytes)
        digest = step.digest()

    def encode(value: int, count: int) -> str:
        chars = []
        for _ in range(count):
            chars.append(_CRYPT_ALPHABET[value & 0x3F])
            value >>= 6
        return "".join(chars)

    encoded = "".join(
        encode((digest[a] << 16) | (digest[b] << 8) | digest[c], 4)
        for a, b, c in _SHA512_CRYPT_ORDER
    ) + encode(digest[63], 2)
    rounds_part = "" if rounds == 5000 else f"rounds={rounds}$"
    return f"$6${rounds_part}{salt_bytes.decode('ascii')}${encoded}"


def write_emergency_key(boot_mount_point: Path, key: str) -> Path:
    """Writes only the salted SHA-512-crypt hash of `key`; the plain key
    goes onto the sealed sheet, never onto the disk.
    `image/common/technician/thermoctl-firstboot-emergency-key.sh` makes
    it the `techniker` password on first boot and erases the file."""

    if not EMERGENCY_KEY_PATTERN.fullmatch(key):
        raise ValueError("emergency key has the wrong format.")
    salt = "".join(secrets.choice(_CRYPT_ALPHABET) for _ in range(16))
    path = boot_mount_point / EMERGENCY_KEY_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sha512_crypt(key, salt, rounds=EMERGENCY_KEY_ROUNDS) + "\n", encoding="utf-8")
    return path


_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}")


def validate_settings(
    fleet_address: str,
    certificate_fingerprint: str,
    registration_code: str,
    backup_recipients: list[str],
    wifi_ssid: str,
    wifi_password: str,
    fallback_fleet_address: str = "",
    fallback_certificate_fingerprint: str = "",
) -> None:
    """Validate all boot values before any disk operation."""
    if bool(fallback_fleet_address) != bool(fallback_certificate_fingerprint):
        raise ValueError("Ersatzweg: Adresse und Fingerabdruck müssen gemeinsam angegeben werden")
    try:
        AgentRegistrationFile(
            fleet_address=fleet_address,
            certificate_fingerprint=certificate_fingerprint,
            registration_code=registration_code,
            fallback_fleet_address=fallback_fleet_address or None,
            fallback_certificate_fingerprint=fallback_certificate_fingerprint or None,
        )
    except ValidationError as error:
        # Only the second address can fail the cross-checks (https, another
        # host, same path prefix); name it in German without echoing input.
        if any(item["loc"] == () for item in error.errors(include_input=False)):
            raise ValueError(
                "Ersatzweg: https-Adresse auf einem anderen Host mit gleichem Pfad nötig"
            ) from None
        raise
    # `protocol/` only checks "not empty"; the agent enforces the real format
    # when it pins the certificate (agent.transport.parse_certificate_
    # fingerprint) -- on the device, after flashing. Checked here as well so
    # a typo fails before the card is written, not at the apartment.
    if not _FINGERPRINT.fullmatch(certificate_fingerprint):
        raise ValueError("Zertifikats-Fingerabdruck muss sha256:<64 Hex-Zeichen, klein> sein")
    if fallback_certificate_fingerprint and not _FINGERPRINT.fullmatch(
        fallback_certificate_fingerprint
    ):
        raise ValueError("Ersatzweg: Fingerabdruck muss sha256:<64 Hex-Zeichen, klein> sein")
    address = urlsplit(fleet_address)
    if address.scheme != "https" or not address.hostname:
        raise ValueError("Fleet-Adresse muss eine https://-Adresse sein")
    for recipient in backup_recipients:
        if "AGE-SECRET-KEY-" in recipient or not recipient.startswith("age1"):
            raise ValueError("backup recipient must be a public age1... key")
    if bool(wifi_ssid) != bool(wifi_password):
        raise ValueError("WLAN SSID und Passwort müssen gemeinsam angegeben werden")
    if wifi_ssid:
        validate_wifi_credentials(wifi_ssid, wifi_password)


def stream_image(
    image_path: Path, target: Any, *, progress: Callable[[int], None] | None = None
) -> str:
    """Stream decompressed bytes to a pre-opened target and hash what was written."""
    digest = hashlib.sha256()
    written = 0
    with lzma.open(image_path, "rb") as source:
        while chunk := source.read(CHUNK_SIZE):
            target.write(chunk)
            digest.update(chunk)
            written += len(chunk)
            if progress:
                progress(written)
    target.flush()
    return digest.hexdigest()


def stream_verify(
    source: Any, expected: str, byte_count: int, *, progress: Callable[[int], None] | None = None
) -> bool:
    """Hash exactly the written byte count from a pre-opened raw target."""
    digest = hashlib.sha256()
    remaining = byte_count
    while remaining:
        chunk = source.read(min(CHUNK_SIZE, remaining))
        if not chunk:
            raise FlashError(f"readback short by {remaining} bytes")
        digest.update(chunk)
        remaining -= len(chunk)
        if progress:
            progress(byte_count - remaining)
    return digest.hexdigest() == expected


def image_size(image_path: Path) -> int:
    """Count decompressed image bytes in a bounded stream."""
    size = 0
    with lzma.open(image_path, "rb") as source:
        while chunk := source.read(CHUNK_SIZE):
            size += len(chunk)
    return size


def checksum_status(image_path: Path) -> str:
    """Compare compressed image digest with adjacent SHA256SUMS, if present."""
    sums = image_path.parent / "SHA256SUMS"
    if not sums.is_file():
        return "Keine SHA256SUMS-Datei"
    entries = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            entries[parts[1].lstrip("*")] = parts[0].lower()
    expected = entries.get(image_path.name)
    if expected is None:
        return "Datei fehlt in SHA256SUMS"
    digest = hashlib.sha256()
    with image_path.open("rb") as source:
        while chunk := source.read(CHUNK_SIZE):
            digest.update(chunk)
    return "SHA256SUMS stimmt" if digest.hexdigest() == expected else "SHA256SUMS FEHLER"


def execute_flash(
    backend: Any,
    image_path: Path,
    disk: RemovableDisk,
    *,
    fleet_address: str,
    certificate_fingerprint: str,
    registration_code: str,
    backup_recipients: list[str],
    wifi_ssid: str = "",
    wifi_password: str = "",
    emergency_key: str = "",
    fallback_fleet_address: str = "",
    fallback_certificate_fingerprint: str = "",
    allow_large_disk: bool = False,
    boot_mount_point: Path | None = None,
    dry_run: bool = False,
    progress: Callable[[str, int, int], None] | None = None,
) -> Path | None:
    """Execute the same fail-closed sequence for every platform and UI."""
    validate_settings(
        fleet_address,
        certificate_fingerprint,
        registration_code,
        backup_recipients,
        wifi_ssid,
        wifi_password,
        fallback_fleet_address,
        fallback_certificate_fingerprint,
    )
    if not image_path.is_file() or not image_path.name.endswith(".img.xz"):
        raise FlashError("image must be an existing .img.xz file")
    if disk.size_bytes > 256_000_000_000 and not allow_large_disk:
        raise FlashError("disk exceeds 256 GB")
    if disk not in backend.list_removable_disks():
        raise FlashError("disk is no longer eligible")
    checksum = checksum_status(image_path)
    if checksum == "SHA256SUMS FEHLER":
        raise FlashError("SHA256SUMS mismatch")
    total = image_size(image_path)
    if total > disk.size_bytes:
        raise FlashError("image is larger than target disk")
    if dry_run:
        return None
    backend.require_write_access()
    backend.validate_disk_identity(disk)
    backend.unmount_disk(disk)
    backend.validate_disk_identity(disk)

    def written(count: int) -> None:
        if progress:
            progress("Schreiben", count, total)

    def verified(count: int) -> None:
        if progress:
            progress("Prüfen", count, total)

    digest = backend.flash_image(image_path, disk.raw_device, progress=written)
    backend.validate_disk_identity(disk)
    if not backend.verify_disk(disk.raw_device, digest, total, progress=verified):
        raise FlashError("verification FAILED: disk does not match image")
    if progress:
        progress("Boot-Dateien", total, total)
    boot = boot_mount_point or backend.mount_boot_partition(disk.device)
    write_registration_file(
        boot,
        fleet_address=fleet_address,
        certificate_fingerprint=certificate_fingerprint,
        registration_code=registration_code,
        fallback_fleet_address=fallback_fleet_address,
        fallback_certificate_fingerprint=fallback_certificate_fingerprint,
    )
    if backup_recipients:
        write_backup_recipients(boot, backup_recipients)
    if wifi_ssid:
        write_wifi_config(boot, ssid=wifi_ssid, password=wifi_password)
    if emergency_key:
        write_emergency_key(boot, emergency_key)
    return boot
