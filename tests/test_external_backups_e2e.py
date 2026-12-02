# ruff: noqa: F811 -- fixtures are imported from tests/test_ui_desired_state.py
"""Card 6ADE9278, step 2: encrypted backups of an external thermoctl instance.

End to end through the real app. The instance (a separate, cookie-less client,
like the Home Assistant add-on) encrypts its own export with an age key that only
the owner holds and uploads it over the outgoing `/v1/external/backups` API; the
landlord sees the list, can ask for a fresh backup ("Knopfdruck") and downloads the
ciphertext. The **restore test** decrypts that download with the owner's key and
compares it with the original export: this is the proof that a backup can be played
back, and that the fleet's copy is useless without the owner's key.

The fleet cannot decrypt (security principle 3/4) and never sends anything to the
instance except one boolean ("a backup was asked for"), which the instance is free
to ignore.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyrage
import pytest
from fastapi.testclient import TestClient
from pyrage import x25519
from sqlalchemy import update

from fleet.backup_retention import run_external_backup_retention
from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.storage import ExternalBackupRecord, Storage, UiUserRecord, get_storage, hash_token
from protocol.backups import BackupKind
from tests.test_ui_desired_state import (  # noqa: F401 -- fixtures
    _extract_hidden_field,
    _login,
    password,
    storage,
    totp_secret,
    user_id,
)

# What a real thermoctl export would hold: rooms and schedules are tenant data
# (specification section 6) -- exactly why the fleet must only ever see ciphertext.
EXPORT = {
    "format": "thermoctl-export/1",
    "rooms": [
        {"name": "Schlafzimmer Familie Muster", "target_c": 18.5},
        {"name": "Wohnzimmer", "target_c": 21.0},
    ],
    "schedules": [{"room": "Wohnzimmer", "weekday": 1, "from": "06:00", "to": "22:00"}],
    "zigbee2mqtt": {"devices": ["0x00158d0001"], "coordinator": "ember"},
}
PLAINTEXT_MARKER = b"Schlafzimmer Familie Muster"
_CODE_RE = re.compile(r'id="pairing-code" value="([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})"')


@pytest.fixture
def blob_storage(tmp_path: Path) -> BackupBlobStorage:
    return BackupBlobStorage(tmp_path / "blobs")


@pytest.fixture
def client(storage: Storage, blob_storage: BackupBlobStorage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_backup_storage] = lambda: blob_storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)
        app.dependency_overrides.pop(get_backup_storage, None)


@pytest.fixture
def logged_in(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> TestClient:
    _login(client, password, totp_secret)
    return client


@pytest.fixture
def instance_client(client: TestClient) -> TestClient:
    return TestClient(client.app, base_url="https://testserver")


@pytest.fixture
def identity() -> x25519.Identity:
    """The owner's age key. It never leaves the owner: no fixture hands it to the
    fleet, only its public recipient is used to encrypt."""

    return x25519.Identity.generate()


def _register(ui: TestClient, instance: TestClient, name: str = "HA Zuhause") -> tuple[int, str]:
    csrf = _extract_hidden_field(ui.get("/ui/external").text, "csrf_token")
    created = ui.post("/ui/external", data={"name": name, "csrf_token": csrf})
    code = _CODE_RE.search(created.text)
    assert code
    instance_id = int(re.search(r'data-instance="(\d+)"', created.text).group(1))  # type: ignore[union-attr]
    paired = instance.post(
        "/v1/external/pair",
        json={
            "pairing_code": code.group(1),
            "thermoctl_version": "2.4.1",
            "platform": "home_assistant",
        },
    )
    assert paired.status_code == 201
    return instance_id, paired.json()["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _encrypt(identity: x25519.Identity, document: object = EXPORT) -> bytes:
    return bytes(pyrage.encrypt(json.dumps(document).encode(), [identity.to_public()]))


def _upload(
    instance: TestClient, token: str, body: bytes, *, content_hash: str | None = None
) -> object:
    digest = content_hash or hashlib.sha256(body).hexdigest()
    return instance.post(
        f"/v1/external/backups?content_hash={digest}",
        content=body,
        headers={**_auth(token), "Content-Type": "application/octet-stream"},
    )


def _backup_ids(ui: TestClient, instance_id: int) -> list[str]:
    page = ui.get(f"/ui/external/{instance_id}/backups")
    assert page.status_code == 200
    return re.findall(rf"/ui/external/{instance_id}/backups/([0-9a-f]{{32}})/download", page.text)


# -- upload ---------------------------------------------------------------------


def test_upload_stores_ciphertext_only_and_lists_it(
    logged_in: TestClient,
    instance_client: TestClient,
    blob_storage: BackupBlobStorage,
    identity: x25519.Identity,
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)

    response = _upload(instance_client, token, ciphertext)
    assert response.status_code == 201, response.text  # type: ignore[attr-defined]
    assert response.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]
    accepted = response.json()  # type: ignore[attr-defined]
    assert accepted["size_bytes"] == len(ciphertext)
    assert accepted["content_hash"] == hashlib.sha256(ciphertext).hexdigest()

    # What the fleet keeps on disk is the age file, never the export in plain text.
    blobs = [p for p in blob_storage.root.rglob("*.bin") if p.is_file()]
    assert len(blobs) == 1
    assert blobs[0].read_bytes() == ciphertext
    assert PLAINTEXT_MARKER not in blobs[0].read_bytes()

    page = logged_in.get(f"/ui/external/{instance_id}/backups").text
    assert accepted["content_hash"][:12] in page
    assert accepted["id"] in page
    assert "Schlafzimmer" not in page


def test_plaintext_upload_is_refused_and_nothing_is_stored(
    logged_in: TestClient, instance_client: TestClient, blob_storage: BackupBlobStorage
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    plain = json.dumps(EXPORT).encode()
    assert _upload(instance_client, token, plain).status_code == 422  # type: ignore[attr-defined]
    # A fixed public header in front of plaintext is not an age file either.
    sneaky = b"age-encryption.org/v1\n" + plain
    assert _upload(instance_client, token, sneaky).status_code == 422  # type: ignore[attr-defined]
    assert not list(blob_storage.root.rglob("*.bin")) if blob_storage.root.exists() else True
    assert not list(blob_storage.root.rglob("*.tmp")) if blob_storage.root.exists() else True
    assert _backup_ids(logged_in, instance_id) == []


def test_upload_checks_hash_emptiness_and_size_cap(
    logged_in: TestClient,
    instance_client: TestClient,
    blob_storage: BackupBlobStorage,
    identity: x25519.Identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)

    wrong = _upload(instance_client, token, ciphertext, content_hash="0" * 64)
    assert wrong.status_code == 400  # type: ignore[attr-defined]
    malformed = _upload(instance_client, token, ciphertext, content_hash="xyz")
    assert malformed.status_code == 400  # type: ignore[attr-defined]
    assert _upload(instance_client, token, b"").status_code == 400  # type: ignore[attr-defined]

    monkeypatch.setattr("fleet.external_api.MAX_BACKUP_UPLOAD_BYTES", 64)
    assert _upload(instance_client, token, ciphertext).status_code == 413  # type: ignore[attr-defined]

    assert _backup_ids(logged_in, instance_id) == []
    assert not list(blob_storage.root.rglob("*.bin")) if blob_storage.root.exists() else True
    assert not list(blob_storage.root.rglob("*.tmp")) if blob_storage.root.exists() else True


def test_chunked_upload_without_length_is_capped_while_streaming(
    logged_in: TestClient,
    instance_client: TestClient,
    blob_storage: BackupBlobStorage,
    identity: x25519.Identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No `Content-Length` to refuse early: the running total must stop it."""

    instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)
    monkeypatch.setattr("fleet.external_api.MAX_BACKUP_UPLOAD_BYTES", 64)

    def chunks() -> Iterator[bytes]:
        for start in range(0, len(ciphertext), 32):
            yield ciphertext[start : start + 32]

    digest = hashlib.sha256(ciphertext).hexdigest()
    response = instance_client.post(
        f"/v1/external/backups?content_hash={digest}", content=chunks(), headers=_auth(token)
    )
    assert response.status_code == 413
    assert _backup_ids(logged_in, instance_id) == []
    assert not list(blob_storage.root.rglob("*.tmp"))
    assert not list(blob_storage.root.rglob("*.bin"))


def test_malformed_content_length_does_not_bypass_the_streaming_cap(
    logged_in: TestClient,
    instance_client: TestClient,
    identity: x25519.Identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)
    monkeypatch.setattr("fleet.external_api.MAX_BACKUP_UPLOAD_BYTES", 64)
    response = instance_client.post(
        f"/v1/external/backups?content_hash={hashlib.sha256(ciphertext).hexdigest()}",
        content=ciphertext,
        headers={**_auth(token), "Content-Length": "not-a-number"},
    )
    assert response.status_code == 413


def test_connection_ended_during_upload_stores_nothing(
    logged_in: TestClient,
    instance_client: TestClient,
    storage: Storage,
    blob_storage: BackupBlobStorage,
    identity: x25519.Identity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    original = storage.create_external_backup_record

    def ended_first(*args: object, **kwargs: object) -> object:
        storage.end_external_instance(instance_id, ended_by="landlord", now=datetime.now(UTC))
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(storage, "create_external_backup_record", ended_first)
    assert _upload(instance_client, token, _encrypt(identity)).status_code == 403  # type: ignore[attr-defined]
    assert not list(blob_storage.root.rglob("*.bin"))


def test_upload_needs_the_instance_token_not_an_apartment_token(
    logged_in: TestClient, instance_client: TestClient, identity: x25519.Identity
) -> None:
    _instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)
    digest = hashlib.sha256(ciphertext).hexdigest()
    url = f"/v1/external/backups?content_hash={digest}"
    assert instance_client.post(url, content=ciphertext).status_code == 401  # no header
    bad = instance_client.post(url, content=ciphertext, headers=_auth("not-a-token"))
    assert bad.status_code == 403
    # An external token is not an apartment token either (separate namespaces).
    apartment_upload = instance_client.post(
        f"/v1/backups?kind=operational_data&content_hash={digest}",
        content=ciphertext,
        headers=_auth(token),
    )
    assert apartment_upload.status_code in (401, 403)


# -- Knopfdruck -----------------------------------------------------------------


def test_landlord_can_ask_for_a_backup_and_the_upload_clears_the_request(
    logged_in: TestClient, instance_client: TestClient, identity: x25519.Identity
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    ask = "/v1/external/backups/request"

    assert instance_client.get(ask).status_code == 401  # token required
    idle = instance_client.get(ask, headers=_auth(token))
    assert idle.status_code == 200 and idle.json() == {"requested": False}
    assert idle.headers["cache-control"] == "no-store"

    csrf = _extract_hidden_field(
        logged_in.get(f"/ui/external/{instance_id}/backups").text, "csrf_token"
    )
    pressed = logged_in.post(
        f"/ui/external/{instance_id}/backups/request",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert pressed.status_code == 303
    assert pressed.headers["location"] == f"/ui/external/{instance_id}/backups"
    assert "Backup angefordert" in logged_in.get(f"/ui/external/{instance_id}/backups").text

    # Stays requested until the instance has delivered (a missed poll is harmless).
    assert instance_client.get(ask, headers=_auth(token)).json() == {"requested": True}
    assert instance_client.get(ask, headers=_auth(token)).json() == {"requested": True}

    assert _upload(instance_client, token, _encrypt(identity)).status_code == 201  # type: ignore[attr-defined]
    assert instance_client.get(ask, headers=_auth(token)).json() == {"requested": False}
    assert "Backup angefordert" not in logged_in.get(f"/ui/external/{instance_id}/backups").text


def test_ask_for_a_backup_validates_csrf_state_and_existence(
    logged_in: TestClient, instance_client: TestClient, storage: Storage
) -> None:
    csrf = _extract_hidden_field(logged_in.get("/ui/external").text, "csrf_token")
    assert (
        logged_in.post("/ui/external/1/backups/request", data={"csrf_token": "bad"}).status_code
        == 403
    )
    assert (
        logged_in.post("/ui/external/999/backups/request", data={"csrf_token": csrf}).status_code
        == 404
    )
    # Not paired yet: nobody could ever answer, so refuse instead of pretending.
    waiting = storage.create_external_instance(
        name="Wartet",
        pairing_code_hash="a" * 64,
        created_by=None,
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    refused = logged_in.post(
        f"/ui/external/{waiting.id}/backups/request", data={"csrf_token": csrf}
    )
    assert refused.status_code == 409

    instance_id, token = _register(logged_in, instance_client)
    logged_in.post(f"/ui/external/{instance_id}/revoke", data={"csrf_token": csrf})
    ended = logged_in.post(f"/ui/external/{instance_id}/backups/request", data={"csrf_token": csrf})
    assert ended.status_code == 409
    assert (
        instance_client.get("/v1/external/backups/request", headers=_auth(token)).status_code == 403
    )


# -- the restore test -----------------------------------------------------------


def test_restore_download_decrypts_to_the_original_and_is_useless_without_the_key(
    logged_in: TestClient, instance_client: TestClient, identity: x25519.Identity
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    ciphertext = _encrypt(identity)
    accepted = _upload(instance_client, token, ciphertext).json()  # type: ignore[attr-defined]

    ids = _backup_ids(logged_in, instance_id)
    assert ids == [accepted["id"]]
    download = logged_in.get(f"/ui/external/{instance_id}/backups/{ids[0]}/download")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["cache-control"] == "no-store"
    assert (
        f'filename="external-{instance_id}-{ids[0]}.age"' in download.headers["content-disposition"]
    )

    # Played back with the owner's key: byte for byte the original export.
    restored = json.loads(bytes(pyrage.decrypt(download.content, [identity])))
    assert restored == EXPORT
    assert hashlib.sha256(download.content).hexdigest() == accepted["content_hash"]

    # Rooms, schedule and Zigbee device table survive the round trip (the contents
    # a gateway import needs, step 3).
    assert [room["name"] for room in restored["rooms"]] == [
        "Schlafzimmer Familie Muster",
        "Wohnzimmer",
    ]
    assert restored["schedules"][0]["room"] == "Wohnzimmer"
    assert restored["zigbee2mqtt"]["devices"] == ["0x00158d0001"]

    # Without the owner's key the fleet's copy is worthless -- also for the fleet.
    with pytest.raises(pyrage.DecryptError):
        pyrage.decrypt(download.content, [x25519.Identity.generate()])
    assert PLAINTEXT_MARKER not in download.content


def test_download_is_scoped_to_the_instance(
    logged_in: TestClient, instance_client: TestClient, identity: x25519.Identity
) -> None:
    first_id, first_token = _register(logged_in, instance_client, "Eins")
    second_id, _second_token = _register(logged_in, TestClient(logged_in.app), "Zwei")
    backup_id = _upload(instance_client, first_token, _encrypt(identity)).json()["id"]  # type: ignore[attr-defined]

    assert logged_in.get(f"/ui/external/{first_id}/backups/{backup_id}/download").status_code == 200
    # Another instance's id in the path never reaches a foreign backup.
    foreign = logged_in.get(f"/ui/external/{second_id}/backups/{backup_id}/download")
    assert foreign.status_code == 404
    unknown = logged_in.get(f"/ui/external/{first_id}/backups/{'0' * 32}/download")
    assert unknown.status_code == 404
    assert logged_in.get(f"/ui/external/999/backups/{backup_id}/download").status_code == 404
    assert logged_in.get("/ui/external/999/backups").status_code == 404


def test_viewer_sees_metadata_but_can_neither_download_nor_ask(
    client: TestClient,
    storage: Storage,
    instance_client: TestClient,
    identity: x25519.Identity,
    login_as: Callable[..., UiUserRecord],
) -> None:
    instance_id, token = _paired_instance(storage, "1")
    backup_id = _upload(instance_client, token, _encrypt(identity)).json()["id"]  # type: ignore[attr-defined]

    login_as(role_id=storage.create_ui_role("Leser", set()).id)
    page = client.get(f"/ui/external/{instance_id}/backups")
    assert page.status_code == 200 and backup_id in page.text
    assert f"/backups/{backup_id}/download" not in page.text  # no link without the right
    assert client.get(f"/ui/external/{instance_id}/backups/{backup_id}/download").status_code == 403
    csrf = _extract_hidden_field(page.text, "csrf_token")
    asked = client.post(f"/ui/external/{instance_id}/backups/request", data={"csrf_token": csrf})
    assert asked.status_code == 403


def test_unauthenticated_backup_pages_redirect_to_login(client: TestClient) -> None:
    for url in ("/ui/external/1/backups", f"/ui/external/1/backups/{'a' * 32}/download"):
        response = client.get(url, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/ui/login")


# -- retention and ending -------------------------------------------------------


def test_retention_keeps_fourteen_daily_plus_weekly_per_instance_and_removes_blobs(
    storage: Storage, blob_storage: BackupBlobStorage, tmp_path: Path
) -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    first, _ = _paired_instance(storage, "1")
    second, _ = _paired_instance(storage, "2")
    created: dict[str, datetime] = {}
    for days_back in range(60):
        stamp = now - timedelta(days=days_back, hours=1)
        path = blob_storage.store(f"external-{first}", BackupKind.OPERATIONAL_DATA, b"x" * 10)
        summary = storage.create_external_backup_record(
            first, size_bytes=10, content_hash="a" * 64, storage_path=path, now=stamp
        )
        created[summary.backup_id] = stamp
    other_path = blob_storage.store(f"external-{second}", BackupKind.OPERATIONAL_DATA, b"y" * 10)
    other = storage.create_external_backup_record(
        second,
        size_bytes=10,
        content_hash="b" * 64,
        storage_path=other_path,
        now=now - timedelta(days=90),
    )

    deleted = run_external_backup_retention(storage, blob_storage, now)

    remaining = storage.list_external_backups(first)
    assert 14 < len(remaining) < 60 and deleted == 60 - len(remaining)
    newest_fourteen = sorted(created, key=lambda b: created[b], reverse=True)[:14]
    assert set(newest_fourteen) <= {b.backup_id for b in remaining}
    # Rows and blobs stay in step, and the other instance is untouched.
    on_disk = {p.name for p in (blob_storage.root / f"external-{first}").rglob("*.bin")}
    assert len(on_disk) == len(remaining)
    assert [b.backup_id for b in storage.list_external_backups(second)] == [other.backup_id]
    assert (blob_storage.root / other_path).exists()
    assert run_external_backup_retention(storage, blob_storage, now) == 0  # idempotent


@pytest.mark.parametrize("who", ["landlord", "owner"])
def test_ending_the_connection_removes_the_backups(
    logged_in: TestClient,
    instance_client: TestClient,
    blob_storage: BackupBlobStorage,
    identity: x25519.Identity,
    who: str,
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    assert _upload(instance_client, token, _encrypt(identity)).status_code == 201  # type: ignore[attr-defined]
    backup_id = _backup_ids(logged_in, instance_id)[0]
    assert list(blob_storage.root.rglob("*.bin"))

    if who == "landlord":
        csrf = _extract_hidden_field(logged_in.get("/ui/external").text, "csrf_token")
        logged_in.post(f"/ui/external/{instance_id}/revoke", data={"csrf_token": csrf})
    else:
        assert instance_client.post("/v1/external/unpair", headers=_auth(token)).status_code == 204

    assert not list(blob_storage.root.rglob("*.bin"))
    assert _backup_ids(logged_in, instance_id) == []
    gone = logged_in.get(f"/ui/external/{instance_id}/backups/{backup_id}/download")
    assert gone.status_code == 404


# -- what the list shows --------------------------------------------------------


def test_list_shows_last_backup_and_flags_missing_and_overdue(
    logged_in: TestClient,
    instance_client: TestClient,
    storage: Storage,
    identity: x25519.Identity,
) -> None:
    instance_id, token = _register(logged_in, instance_client)
    assert "Noch kein Backup" in logged_in.get("/ui/external").text

    assert _upload(instance_client, token, _encrypt(identity)).status_code == 201  # type: ignore[attr-defined]
    fresh = logged_in.get("/ui/external").text
    assert "Noch kein Backup" not in fresh and "Backup überfällig" not in fresh
    assert f'href="/ui/external/{instance_id}/backups"' in fresh

    # Two days without a new backup is overdue at the default 36 hours.
    with storage.session() as session:
        session.execute(
            update(ExternalBackupRecord).values(
                created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
            )
        )
    assert "Backup überfällig" in logged_in.get("/ui/external").text


def _paired_instance(storage: Storage, suffix: str) -> tuple[int, str]:
    """A paired instance made straight in storage: `(id, raw token)`."""

    now = datetime(2026, 12, 2, tzinfo=UTC)
    token = f"token-{suffix}-" + "t" * 40
    instance = storage.create_external_instance(
        name=f"HA {suffix}",
        pairing_code_hash=suffix * 64,
        created_by=None,
        created_at=now,
        expires_at=now + timedelta(days=3650),
    )
    paired = storage.pair_external_instance(
        suffix * 64,
        hash_token(token),
        thermoctl_version="2.4.1",
        platform="standalone",
        now=now,
    )
    assert paired is not None and paired.id == instance.id
    return instance.id, token
