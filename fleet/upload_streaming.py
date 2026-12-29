"""The one way an uploaded file enters the fleet (`receive_upload`): apartment
backups, diagnostic bundles and external instance backups all go through the
same checks -- hash format, size, emptiness, matching SHA-256 and the content
check (age file, or JSON for a device configuration).

The property this module exists to guarantee besides that: **the
request body is never buffered in full before the size cap is enforced**
(P5.5a cross-review finding -- `fleet.app.upload_backup` originally used
`await request.body()`, which buffers the whole declared body before any
size check runs at all, letting a caller who ignores the documented limit
exhaust memory regardless of what the eventual `413` said).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from fastapi import HTTPException, Request

from fleet.backup_storage import PendingBackupUpload
from protocol.backups import AGE_HEADER_MAGIC

CONTENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class WritablePendingUpload(Protocol):
    """The one method `stream_upload_body` needs from whatever it streams
    into -- both `fleet.backup_storage.PendingBackupUpload` and
    `fleet.bundle_storage`'s own reuse of that same class already satisfy
    this without any change, so no shared base class was introduced purely
    to name this contract."""

    def write(self, chunk: bytes) -> None: ...


async def stream_upload_body(
    body_stream: AsyncIterator[bytes],
    pending: WritablePendingUpload,
    max_bytes: int,
    *,
    what: str = "Upload",
) -> tuple[int, str]:
    """Reads `body_stream` chunk by chunk into `pending`, hashing
    incrementally -- never accumulating the body as one in-memory `bytes`
    object, and never reading a single chunk beyond the one that pushes the
    running total over `max_bytes`.

    **The one property this function exists to guarantee, pinned by a
    direct unit test** (`tests/test_fleet_backups.py::
    test_stream_backup_body_stops_reading_as_soon_as_the_cap_is_exceeded`,
    which this module's move from `fleet.app` does not change the behaviour
    of): once the running total exceeds `max_bytes`, this function raises
    `HTTPException(413)` immediately, without ever calling `anext()` on
    `body_stream` again.

    `what` names the resource in the `413` detail message (`"Backup
    upload"`/`"Diagnostic bundle upload"`).
    """

    digest = hashlib.sha256()
    total_bytes = 0
    async for chunk in body_stream:
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"{what} exceeds {max_bytes} bytes.",
            )
        digest.update(chunk)
        pending.write(chunk)
    return total_bytes, digest.hexdigest()


# A generous margin above a real stanza line's own typical length (an
# X25519 recipient stanza's base64 payload is short) -- how much of the
# uploaded file's own prefix `looks_like_an_age_file` reads back to check
# the header line and the first stanza line, **not** how much of the file
# is ever held in memory at once during the streaming upload itself (that
# guarantee is `stream_upload_body`'s, above).
AGE_PLAUSIBILITY_PREFIX_BYTES = 4096


def looks_like_an_age_file(prefix: bytes) -> bool:
    """`True` iff `prefix` starts with the real age format's own header
    line, **followed by at least one recipient stanza line** (`-> ...`,
    the age format's own `Stanza` syntax -- every real age file has at
    least one, naming the algorithm and its arguments for one recipient).

    **Not a decrypt attempt** -- the fleet holds no private key to decrypt
    with in the first place (CLAUDE.md security principle 3) -- but
    checking the header line alone was found (P5.5a cross-review) to let
    `b"age-encryption.org/v1\\n" + b"plaintext tenant data..."` through: a
    buggy or malicious agent only had to prepend one fixed, public string
    to otherwise-arbitrary plaintext to defeat a header-only check.
    Requiring a syntactically plausible stanza line immediately after means
    the uploaded bytes have to actually look like the beginning of a real
    age file's *structure*, not merely start with a string anyone could
    copy. `receive_upload` applies it to every upload except the plain-JSON
    `device_config` backup."""

    if not prefix.startswith(AGE_HEADER_MAGIC):
        return False
    rest = prefix[len(AGE_HEADER_MAGIC) :]
    if not rest.startswith(b"\n"):
        return False
    next_line, _, _ = rest[1:].partition(b"\n")
    return next_line.startswith(b"-> ")


@dataclass(frozen=True)
class ReceivedUpload:
    """A checked upload, already at its final place in the blob storage. The
    caller records it, and deletes the blob if recording fails."""

    storage_path: str
    size_bytes: int
    content_hash: str


async def receive_upload(
    request: Request,
    content_hash: str,
    begin_upload: Callable[[], PendingBackupUpload],
    *,
    max_bytes: int,
    what: str,
    content_refusal: str,
    expects_json: bool = False,
    hash_format_refusal: str = "content_hash must be 64 lowercase hex characters (SHA-256).",
) -> ReceivedUpload:
    """Streams the request body to disk and checks it, in this order:

    1. `content_hash` is a SHA-256 in hex (`400`, `hash_format_refusal`).
    2. A declared `Content-Length` above `max_bytes` is refused (`413`) before a
       byte is read; the running total is capped again while streaming, since
       the header can be missing or wrong (security principle 5).
    3. The body is not empty (`400`).
    4. Its SHA-256 matches the claim (`400`), so a truncated upload is caught
       now and not at restore time.
    5. It **looks like an age file** (`looks_like_an_age_file` on a bounded
       prefix; security principle 4, no tenant data in plain text in the
       cloud), or with `expects_json` (device configuration only) parses as
       JSON (`422`, `content_refusal`).

    A refused or broken upload leaves no file behind. `what` names the upload in
    the size and emptiness messages."""

    normalized_hash = content_hash.lower()
    if not CONTENT_HASH_PATTERN.fullmatch(normalized_hash):
        raise HTTPException(status_code=400, detail=hash_format_refusal)

    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            too_large = int(declared_length) > max_bytes
        except ValueError:
            too_large = False  # the streaming cap below is the real check
        if too_large:
            raise HTTPException(status_code=413, detail=f"{what} exceeds {max_bytes} bytes.")

    pending = begin_upload()
    try:
        total_bytes, actual_hash = await stream_upload_body(
            request.stream(), pending, max_bytes, what=what
        )
        if total_bytes == 0:
            raise HTTPException(status_code=400, detail=f"{what} is empty.")
        if not hmac.compare_digest(actual_hash, normalized_hash):
            raise HTTPException(
                status_code=400, detail="content_hash does not match the received body."
            )
        with pending.temp_path.open("rb") as handle:
            if expects_json:
                try:
                    json.loads(handle.read())
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=content_refusal) from error
            elif not looks_like_an_age_file(handle.read(AGE_PLAUSIBILITY_PREFIX_BYTES)):
                raise HTTPException(status_code=422, detail=content_refusal)
    except BaseException:
        pending.abort()
        raise
    return ReceivedUpload(pending.finalize(), total_bytes, actual_hash)
