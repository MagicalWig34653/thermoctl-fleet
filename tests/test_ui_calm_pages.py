"""Card 93E655F3: the overview and the apartment page show what needs doing,
once -- no doubled figure, no doubled fault box, no big card for "nothing"."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from protocol.heartbeat import StorageMedium, StorageReport
from tests import test_ui_overview as overview_tests
from tests.conftest import set_apartment_token
from tests.test_ui_overview import APARTMENT_A, _login, _make_heartbeat

# The fixtures of the overview tests: one database, one logged-in landlord.
client, password, storage, totp_secret, user_id = (
    overview_tests.client,
    overview_tests.password,
    overview_tests.storage,
    overview_tests.totp_secret,
    overview_tests.user_id,
)

FULL_DATA_PARTITION = StorageReport(
    medium=StorageMedium.EMMC,
    life_time_a=1,
    life_time_b=1,
    pre_eol=1,
    data_free_percent=4,
)


def _report(storage: Storage, **kwargs: object) -> None:
    now = datetime.now(UTC)
    set_apartment_token(storage, APARTMENT_A, "token-" + APARTMENT_A)
    heartbeat = _make_heartbeat(APARTMENT_A, now, **kwargs)  # type: ignore[arg-type]
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)


def _page(client: TestClient, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200
    return unescape(response.text)


def test_overview_has_no_attention_metric_and_three_figures(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _report(storage)
    _login(client, password, totp_secret)

    page = _page(client, "/ui/")

    assert "Handlungsbedarf" not in page
    assert page.count('class="metric-number"') == 3
    assert "Hier braucht es Sie" in page


def test_overview_card_leaves_the_details_to_the_task_page(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    now = datetime.now(UTC)
    set_apartment_token(storage, APARTMENT_A, "token-" + APARTMENT_A)
    heartbeat = _make_heartbeat(APARTMENT_A, now).model_copy(
        update={"storage": FULL_DATA_PARTITION}
    )
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)
    _login(client, password, totp_secret)

    card = re.compile(r'<a class="issue".*?</a>', re.S)
    [overview] = card.findall(_page(client, "/ui/"))
    [tasks] = card.findall(_page(client, "/ui/tasks"))

    assert APARTMENT_A in overview
    assert "4 % frei" not in overview
    assert "4 % frei" in tasks


def test_apartment_with_an_open_fault_has_no_second_fault_box(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _report(storage, open_faults=[{"kind": "sensor_fault", "zone": "bad",
                                   "since": datetime.now(UTC).isoformat()}])
    _login(client, password, totp_secret)

    page = _page(client, f"/ui/apartments/{APARTMENT_A}")

    assert 'class="notice error"' not in page
    assert "Störung ansehen und, falls erledigt, quittieren." not in page
    # The fault itself, the advice and the action stay, once.
    assert page.count("<b>Was tun?</b>") == 1
    assert "Quittieren</button>" in page
    assert "has-open-faults" in page


@pytest.mark.parametrize("path", ["", "?ansicht=ueberblick&days=14"])
def test_no_alarms_is_one_line(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int,
    path: str,
) -> None:
    _report(storage)
    _login(client, password, totp_secret)

    page = _page(client, f"/ui/apartments/{APARTMENT_A}{path}")
    pattern = r'<section[^>]*aria-labelledby="alarms-heading">(.*?)</section>'
    section = re.search(pattern, page, re.S)

    assert section is not None
    assert "Keine Alarme" in section.group(1)
    assert "empty-state" not in section.group(1)
    assert "<p>" not in section.group(1)
    assert "has-open-faults" not in page


def test_missing_alarm_mail_is_said_in_one_short_box(
    client: TestClient, password: str, totp_secret: str, user_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("FLEET_ALERT_WEBHOOK_URLS", "FLEET_ALERT_SMTP_HOST"):
        monkeypatch.delenv(name, raising=False)
    _login(client, password, totp_secret)

    page = _page(client, "/ui/")

    assert "Keine Alarm-Mail eingerichtet." in page
    assert "Störungen sehen Sie nur hier." in page
    assert '<a href="/ui/settings#settings-3">Benachrichtigungen einrichten</a>' in page
