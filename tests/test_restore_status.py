"""The last restore next to the button and over MCP (card 7B6FBD53)."""

# The fixtures of the restore page tests are reused as they are.
# ruff: noqa: F811

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from fleet.backup_storage import BackupBlobStorage
from fleet.inventory_mcp import call_tool, tool_schemas
from fleet.restore_status import describe_restore, reason_code
from fleet.storage import (
    BackupRecord,
    RestoreState,
    RestoreStatus,
    RestoreStatusRecord,
    Storage,
)
from tests.conftest import pending_restore
from tests.restore_helpers import make_confirmed_device
from tests.test_ui_restore import (  # noqa: F401 -- pytest fixtures
    APARTMENT,
    DEVICE,
    USERNAME,
    _confirmed_device_with_recipient,
    _create_operational_backup,
    _login,
    blob_storage,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

TOKEN = "agent_house7-a03_restore_status"
NOW = datetime.now(UTC)


def _request(storage: Storage, blob_storage: BackupBlobStorage, now: datetime) -> str:
    backup_id = _create_operational_backup(storage, blob_storage, now)
    storage.create_pending_restore(
        APARTMENT, backup_id, b"cipher", ui_username=USERNAME, now=now, ttl_s=900
    )
    return backup_id


@pytest.fixture
def device(storage: Storage) -> None:
    make_confirmed_device(
        storage,
        apartment_id=APARTMENT,
        device_id=DEVICE,
        verification_code="verif-abc",
        now=NOW,
        token=TOKEN,
    )


def _report(client: TestClient, success: bool, detail: str) -> None:
    response = client.post(
        "/v1/restore/result",
        json={"success": success, "detail": detail},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 204


def _state(storage: Storage) -> tuple[RestoreState, str | None] | None:
    status = storage.get_restore_status(APARTMENT)
    return None if status is None else (status.state, status.reason)


def _fetch(client: TestClient) -> int:
    return client.get("/v1/restore", headers={"Authorization": f"Bearer {TOKEN}"}).status_code


def test_request_fetch_and_mover_report_lead_to_success(
    client: TestClient, storage: Storage, blob_storage: BackupBlobStorage, device: None
) -> None:
    _request(storage, blob_storage, datetime.now(UTC))
    assert _state(storage) == (RestoreState.WAITING, None)
    # A report without a fetch belongs to an earlier restore.
    _report(client, True, "applied")
    assert _state(storage) == (RestoreState.WAITING, None)

    assert _fetch(client) == 200
    assert _state(storage) == (RestoreState.RUNNING, None)
    assert pending_restore(storage, APARTMENT) is None  # the key is gone at fetch
    _report(client, True, "staged, awaiting apply")
    assert _state(storage) == (RestoreState.RUNNING, None)
    _report(client, True, "applied")
    assert _state(storage) == (RestoreState.SUCCESS, None)
    # Finished stays finished.
    _report(client, False, "move failed partway; remaining files left staged")
    assert _state(storage) == (RestoreState.SUCCESS, None)


def test_a_failure_keeps_a_reason_code_and_never_the_device_text(
    client: TestClient, storage: Storage, blob_storage: BackupBlobStorage, device: None
) -> None:
    _request(storage, blob_storage, datetime.now(UTC))
    _fetch(client)
    _report(client, False, "tenant Erika Mustermann, key AGE-SECRET-KEY-1XYZ")
    assert _state(storage) == (RestoreState.FAILED, "other")
    with storage.session() as session:
        row = session.scalar(select(RestoreStatusRecord))
        assert row is not None
        stored = " ".join(str(value) for value in vars(row).values())
    assert "Mustermann" not in stored and "SECRET" not in stored and "cipher" not in stored


def test_a_running_restore_takes_no_second_request_until_it_goes_silent(
    storage: Storage, blob_storage: BackupBlobStorage, device: None
) -> None:
    now = datetime.now(UTC)
    _request(storage, blob_storage, now)
    assert storage.fetch_and_delete_pending_restore(APARTMENT, DEVICE, now) is not None
    with pytest.raises(ValueError, match="läuft noch"):
        _request(storage, blob_storage, now + timedelta(minutes=29))
    _request(storage, blob_storage, now + timedelta(minutes=30))
    assert _state(storage) == (RestoreState.WAITING, None)


@pytest.mark.parametrize("change", ["tenant_change", "remove_device"])
@pytest.mark.parametrize("fetched", [False, True])
def test_tenant_change_and_base_station_removal_forget_the_restore(
    storage: Storage,
    blob_storage: BackupBlobStorage,
    device: None,
    change: str,
    fetched: bool,
) -> None:
    now = datetime.now(UTC)
    _request(storage, blob_storage, now)
    if fetched:
        storage.fetch_and_delete_pending_restore(APARTMENT, DEVICE, now)
    if change == "tenant_change":
        assert storage.rotate_apartment_token_for_tenant_change(
            APARTMENT, ui_username=USERNAME, reason="new tenant", now=now
        ).ok
    else:
        assignment = storage.get_current_assignment(APARTMENT)
        assert assignment is not None
        storage.remove_device(
            APARTMENT,
            expected_assignment_id=assignment.id,
            target_state="faulty",
            reason="swap",
            ui_username=USERNAME,
            now=now,
        )
    assert _state(storage) is None
    assert pending_restore(storage, APARTMENT) is None


def test_a_replacement_base_station_starts_without_the_old_outcome(
    storage: Storage, blob_storage: BackupBlobStorage, device: None
) -> None:
    now = datetime.now(UTC)
    _request(storage, blob_storage, now)
    assignment = storage.get_current_assignment(APARTMENT)
    assert assignment is not None
    # Another device confirmed for the same apartment replaces the old one.
    make_confirmed_device(
        storage,
        apartment_id=APARTMENT,
        device_id="sn-2",
        verification_code="verif-def",
        now=now,
        token="agent_house7-a03_next",
        replace=True,
    )
    assert _state(storage) is None


def _status(state: RestoreState, *, age: timedelta, reason: str | None = None) -> RestoreStatus:
    then = datetime(2026, 12, 31, 15, 28, tzinfo=UTC)
    return RestoreStatus(
        backup_id="b",
        backup_created_at=then,
        requested_at=NOW - age,
        expires_at=NOW - age + timedelta(minutes=15),
        state=state,
        reason=reason,
        changed_at=NOW - age,
    )


@pytest.mark.parametrize(
    ("state", "age_minutes", "label", "blocks"),
    [
        (RestoreState.WAITING, 1, "wartet", True),
        (RestoreState.WAITING, 16, "nicht abgeholt", False),
        (RestoreState.RUNNING, 1, "läuft", True),
        (RestoreState.RUNNING, 31, "keine Rückmeldung", False),
        (RestoreState.SUCCESS, 9000, "erfolgreich", False),
        (RestoreState.FAILED, 9000, "fehlgeschlagen", False),
    ],
)
def test_every_state_has_its_wording(
    state: RestoreState, age_minutes: int, label: str, blocks: bool
) -> None:
    view = describe_restore(_status(state, age=timedelta(minutes=age_minutes)), NOW)
    assert (view.label, view.blocks_new_restore) == (label, blocks)
    assert view.backup_text == "Sicherung vom 31.12.2026, 16:28 Uhr"


def test_reasons_are_plain_words() -> None:
    view = describe_restore(
        _status(RestoreState.FAILED, age=timedelta(0), reason=reason_code(
            "key block or operational data could not be decrypted"
        )),
        NOW,
    )
    assert view.message.startswith("Der Schlüssel passt nicht zu dieser Sicherung")


def test_page_shows_the_outcome_in_the_restore_box_and_mcp_says_the_same(
    client: TestClient,
    storage: Storage,
    blob_storage: BackupBlobStorage,
    password: str,
    totp_secret: str,
    user_id: int,
) -> None:
    _confirmed_device_with_recipient(storage, NOW)
    _login(client, password, totp_secret)
    url = f"/ui/apartments/{APARTMENT}?ansicht=wartung"
    assert "Letzte Wiederherstellung" not in client.get(url).text

    _request(storage, blob_storage, datetime.now(UTC))
    page = client.get(url).text
    assert "Letzte Wiederherstellung" in page and "noch nicht abgeholt" in page
    assert 'id="restore-form"' not in page

    storage.fetch_and_delete_pending_restore(APARTMENT, DEVICE, datetime.now(UTC))
    storage.finish_restore(APARTMENT, RestoreState.FAILED, "store_not_empty", datetime.now(UTC))
    page = client.get(url).text
    assert "fehlgeschlagen" in page and "schon Betriebsdaten vorhanden" in page
    assert 'id="restore-form"' in page  # a new try stays possible

    user = storage.get_ui_user_by_id(user_id)
    assert user is not None
    assert "restore_status" in [tool["name"] for tool in tool_schemas(storage, user)]
    answer = call_tool(storage, user, "restore_status", {"apartment": APARTMENT})
    restore = answer["structuredContent"]["restore"]
    assert restore["label"] == "fehlgeschlagen"
    assert restore["message"] in page
    assert call_tool(storage, user, "restore_status", {"apartment": "nope"})["isError"]

    other = SimpleNamespace(role_id=999_999, username="reader")
    assert tool_schemas(storage, other) == []  # type: ignore[arg-type]
    assert call_tool(storage, other, "restore_status", {"apartment": APARTMENT})["isError"]  # type: ignore[arg-type]


def test_a_backup_removed_before_the_fetch_ends_the_restore(
    client: TestClient, storage: Storage, blob_storage: BackupBlobStorage, device: None
) -> None:
    backup_id = _request(storage, blob_storage, datetime.now(UTC))
    with storage.session() as session:
        session.execute(delete(BackupRecord).where(BackupRecord.backup_id == backup_id))
    assert _fetch(client) == 204
    assert _state(storage) == (RestoreState.FAILED, "backup_gone")
