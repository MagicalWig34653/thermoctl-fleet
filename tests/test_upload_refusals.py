# ruff: noqa: F811 -- fixtures are imported from the upload tests of each path
"""Card A242AA8F: the three upload paths share one set of checks. Status code and
message of every refusal stay what each path answered before, and a refused upload
leaves no file behind."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from tests import test_external_backups_e2e as external
from tests import test_fleet_backups as backups
from tests import test_fleet_diagnostic_bundle as bundles

PLAIN = b"not encrypted at all"
HEADER = "b'age-encryption.org/v1'"
HASH_APARTMENT = "content_hash must be 64 lowercase hex characters (SHA-256)."
HASH_EXTERNAL = "content_hash must be 64 hex characters (SHA-256)."
MISMATCH = "content_hash does not match the received body."


def _refusals(
    post: Callable[[bytes, str], object],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    what: str,
    hash_detail: str,
    content_detail: str,
) -> None:
    def answer(body: bytes, content_hash: str | None = None) -> tuple[int, str]:
        response = post(body, content_hash or hashlib.sha256(body).hexdigest())
        return response.status_code, response.json()["detail"]  # type: ignore[attr-defined]

    assert answer(PLAIN, "xyz") == (400, hash_detail)
    assert answer(b"") == (400, f"{what} is empty.")
    assert answer(PLAIN, "0" * 64) == (400, MISMATCH)
    assert answer(PLAIN) == (422, content_detail)
    monkeypatch.setattr(limit, 4)
    assert answer(PLAIN) == (413, f"{what} exceeds 4 bytes.")


def _no_files(root: Path) -> None:
    assert [path for path in root.rglob("*") if path.is_file()] == []


storage = backups.storage
token = backups.token


@pytest.mark.parametrize(
    ("kind", "content_detail"),
    [
        (
            "operational_data",
            f"operational_data upload is not a valid age file (missing the {HEADER} header "
            "and a recipient stanza) -- refusing to store plaintext tenant data (CLAUDE.md "
            "security principle 4).",
        ),
        ("device_config", "device_config upload is not valid JSON."),
    ],
)
def test_backup_refusals(
    storage: Storage,
    token: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    content_detail: str,
) -> None:
    blobs = backups.BackupBlobStorage(tmp_path / "blobs")
    client_of = backups.client.__wrapped__(storage, blobs)  # type: ignore[attr-defined]
    client: TestClient = next(client_of)
    _refusals(
        lambda body, digest: client.post(
            "/v1/backups",
            params={"kind": kind, "content_hash": digest},
            content=body,
            headers=backups._bearer(token),
        ),
        monkeypatch,
        "fleet.app.MAX_BACKUP_UPLOAD_BYTES",
        "Backup upload",
        HASH_APARTMENT,
        content_detail,
    )
    _no_files(blobs.root)
    client_of.close()


def test_diagnostic_bundle_refusals(
    storage: Storage, token: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobs = bundles.DiagnosticBundleBlobStorage(tmp_path / "bundles")
    client_of = bundles.client.__wrapped__(storage, blobs)  # type: ignore[attr-defined]
    client: TestClient = next(client_of)
    command_id = bundles._create_bundle_command(storage)
    _refusals(
        lambda body, digest: client.post(
            f"/v1/commands/{command_id}/bundle",
            params={"content_hash": digest},
            content=body,
            headers=bundles._bearer(token),
        ),
        monkeypatch,
        "fleet.app.MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES",
        "Diagnostic bundle upload",
        HASH_APARTMENT,
        "diagnostic_bundle upload is not a valid age file (missing the "
        f"{HEADER} header and a recipient stanza) -- refusing to store plaintext content "
        "(CLAUDE.md security principle 4).",
    )
    _no_files(blobs.root)
    client_of.close()


password = external.password
totp_secret = external.totp_secret
user_id = external.user_id
blob_storage = external.blob_storage
client = external.client
logged_in = external.logged_in
instance_client = external.instance_client


def test_external_backup_refusals(
    logged_in: TestClient,
    instance_client: TestClient,
    blob_storage: external.BackupBlobStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, token = external._register(logged_in, instance_client)
    _refusals(
        lambda body, digest: external._upload(instance_client, token, body, content_hash=digest),
        monkeypatch,
        "fleet.external_api.MAX_BACKUP_UPLOAD_BYTES",
        "Backup upload",
        HASH_EXTERNAL,
        f"Backup is not an age file (missing the {HEADER} header and a recipient stanza) "
        "-- refusing to store unencrypted data.",
    )
    _no_files(blob_storage.root)


