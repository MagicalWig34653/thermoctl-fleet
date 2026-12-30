"""Card DAAB0A00: the small findings from the walkthrough list.

Real database, real app, real login -- the fixtures of
`tests/test_ui_device_registration.py`.
"""

# ruff: noqa: F811 -- imported fixtures are used as parameters
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from fleet.ui_inventory import apartment_phrase
from tests.conftest import assign_device
from tests.test_ui_desired_state import _valid_form
from tests.test_ui_device_registration import (  # noqa: F401, F811 -- fixtures
    _extract_hidden_field,
    _login_and_get_csrf,
    _prepare_and_report,
    _register_device,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)
from tests.test_ui_overview import _make_heartbeat
from tests.test_ui_rollout import _desired_state

APARTMENT = "wohnung-3b"
LABEL = "3. OG links"
HTML = {"Accept": "text/html"}


def _apartment(storage: Storage) -> None:
    property_ = storage.create_property("Lindenhaus", "Lindenstraße 4")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label=LABEL,
        floor="3. OG",
        orientation="links",
        heating_circuits=2,
        state="occupied",
        pilot_mode=False,
    )


def _sign_in(client: TestClient, password: str, totp_secret: str) -> str:
    return _login_and_get_csrf(client, password, totp_secret)


def _confirm(client: TestClient, csrf: str, code: str):
    return client.post(
        "/ui/inventory/devices/sn-1/confirm",
        data={
            "csrf_token": csrf,
            "apartment_id": APARTMENT,
            "verification_code": code,
            "reason": "Erstinstallation",
        },
    )


def test_success_after_assigning_names_the_apartment(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage)
    _apartment(storage)
    _prepare_and_report(storage)
    response = _confirm(client, _sign_in(client, password, totp_secret), "verif-abc")

    line = f"Basisstation sn-1 ist jetzt der Wohnung {LABEL} (Lindenhaus) zugeordnet."
    assert line in response.text


def test_wrong_confirmation_code_is_shown_as_an_error(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage)
    _apartment(storage)
    _prepare_and_report(storage)
    response = _confirm(client, _sign_in(client, password, totp_secret), "wrong")

    assert response.status_code == 400
    assert 'class="error" role="alert"' in response.text  # its look: see the browser test
    assert "Falscher Bestätigungscode." in response.text


def _rollout(storage: Storage) -> str:
    storage.create_desired_state_revision(
        APARTMENT, _desired_state(), ui_username="tester", reason="initial", now=datetime.now(UTC)
    )
    rollout = storage.create_rollout(
        service="thermoctl",
        version="1.1",
        digest="sha256:" + "a" * 64,
        apartment_ids=[APARTMENT],
        stagger_hours=48.0,
        timeout_hours=2.0,
        ui_username="tester",
        reason="test",
        test_apartment_id=APARTMENT,
        now=datetime.now(UTC),
    )
    return rollout.id


def test_rollout_page_names_apartments_also_in_the_stop_reason(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    rollout_id = _rollout(storage)
    storage.mark_rollout_apartment_timed_out(rollout_id, APARTMENT, datetime.now(UTC))
    _sign_in(client, password, totp_secret)

    for path in (f"/ui/rollouts/{rollout_id}", "/ui/rollouts"):
        page = client.get(path).text
        assert f"Wohnung {LABEL}: Zeitüberschreitung." in page, path
        assert f"&#39;{APARTMENT}&#39;" not in page, path
    detail = client.get(f"/ui/rollouts/{rollout_id}").text
    assert f"<strong>{LABEL}</strong></a><small>Lindenhaus · {APARTMENT}</small>" in detail


def test_unknown_rollout_is_not_found(
    client, storage, password, totp_secret, user_id
) -> None:
    _sign_in(client, password, totp_secret)
    response = client.get("/ui/rollouts/does-not-exist", headers=HTML)

    assert response.status_code == 404
    assert "Diese Seite gibt es nicht." in response.text
    assert "0 Wohnungen" not in response.text
    assert 'href="/ui/rollouts"' in response.text  # still inside the app frame


def test_stock_list_leaves_out_decommissioned_devices(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage, "sn-shelf")
    _register_device(storage, "sn-scrapped")
    storage.change_device_state(
        "sn-scrapped",
        target_state="decommissioned",
        ui_username="tester",
        reason="scrapped",
        now=datetime.now(UTC),
    )
    _sign_in(client, password, totp_secret)

    stock = client.get("/ui/inventory?bereich=basisstationen").text
    assert "<strong>sn-shelf</strong>" in stock
    assert "<strong>sn-scrapped</strong>" not in stock

    scrapped = client.get("/ui/inventory?bereich=basisstationen&filter=decommissioned").text
    assert "<strong>sn-scrapped</strong>" in scrapped
    assert "<strong>sn-shelf</strong>" not in scrapped
    assert ">Außer Dienst</h2>" in scrapped


def test_removing_a_device_says_that_it_worked(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    _register_device(storage)
    assign_device(storage, "sn-1", APARTMENT)
    csrf = _sign_in(client, password, totp_secret)
    path = f"/ui/inventory/apartments/{APARTMENT}/replace-device"
    form = client.get(path).text

    response = client.post(
        path,
        data={
            "csrf_token": csrf,
            "expected_assignment_id": _extract_hidden_field(form, "expected_assignment_id"),
            "target_state": "in_storage",
            "reason": "Umzug",
        },
    )

    assert response.status_code == 200
    assert f"Basisstation sn-1 ist aus der Wohnung {LABEL} (Lindenhaus) ausgebaut." in response.text
    assert "Sie steht jetzt auf „Im Lager“." in response.text


def test_saving_an_apartment_says_that_it_worked(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    csrf = _sign_in(client, password, totp_secret)

    response = client.post(
        f"/ui/inventory/apartments/{APARTMENT}/edit",
        data={
            "csrf_token": csrf,
            "label": "3. OG rechts",
            "heating_circuits": "2",
            "state": "occupied",
            "reason": "Tippfehler",
        },
    )

    assert response.status_code == 200
    assert "Änderungen an der Wohnung 3. OG rechts (Lindenhaus) gespeichert." in response.text


def test_no_success_line_for_made_up_addresses(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    _register_device(storage)
    assign_device(storage, "sn-1", APARTMENT)
    _sign_in(client, password, totp_secret)

    for query in (
        "saved=nope",
        "removed=nope&removed_from=wohnung-3b",
        "removed=sn-1&removed_from=wohnung-3b",  # still installed
        "assigned=nope",
    ):
        assert 'class="notice success"' not in client.get(f"/ui/inventory?{query}").text, query


def test_a_station_that_is_back_is_no_longer_shown_as_silent(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    _register_device(storage)
    assign_device(storage, "sn-1", APARTMENT)
    now = datetime.now(UTC)
    storage.raise_alarm(APARTMENT, "not_reporting", "high", now - timedelta(minutes=5))
    _sign_in(client, password, totp_secret)
    badge = "Meldet sich nicht</span>"
    assert badge in client.get("/ui/apartments").text

    # Back again, but the alarm loop has not run yet.
    storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=now), now)

    for path in ("/ui/apartments", f"/ui/apartments/{APARTMENT}"):
        assert badge not in client.get(path).text, path
    assert storage.get_house_overview()[0].open_alarm is None


@pytest.mark.parametrize(
    ("label", "phrase"),
    [("3. OG links", "Wohnung 3. OG links"), ("Wohnung 06", "Wohnung 06")],
)
def test_the_word_wohnung_is_not_doubled(label: str, phrase: str) -> None:
    assert apartment_phrase(label) == phrase


def test_a_rejected_confirmation_keeps_what_was_chosen(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage)
    _apartment(storage)
    _prepare_and_report(storage)
    csrf = _sign_in(client, password, totp_secret)
    fresh = client.get("/ui/inventory/devices/confirm").text
    assert '<option value="" selected disabled>Bitte wählen</option>' in fresh

    page = _confirm(client, csrf, "wrong").text

    assert f'<option value="{APARTMENT}" selected>' in page
    assert 'name="reason" required value="Erstinstallation"' in page


def test_the_apartment_choice_and_the_removal_page_name_the_apartment_first(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage)
    _apartment(storage)
    _prepare_and_report(storage)
    _register_device(storage, "sn-2")
    _sign_in(client, password, totp_secret)

    choice = client.get("/ui/inventory/devices/confirm").text
    assert f">{LABEL} (Lindenhaus) · {APARTMENT}</option>" in choice

    assign_device(storage, "sn-2", APARTMENT)
    removal = client.get(f"/ui/inventory/apartments/{APARTMENT}/replace-device").text
    assert f"Basisstation ausbauen/austauschen: Wohnung {LABEL} (Lindenhaus)</h2>" in removal
    assert "Verifizierungscode" not in removal

    edit = client.get(f"/ui/inventory/apartments/{APARTMENT}/edit").text
    assert f"Wohnung {LABEL} (Lindenhaus) bearbeiten</h2>" in edit


@pytest.mark.parametrize(
    ("device_filter", "heading"),
    [
        (None, "Basisstationen im Bestand"),
        ("in_storage", "Im Lager"),
        ("faulty", "Defekt"),
        ("decommissioned", "Außer Dienst"),
    ],
)
def test_each_stock_filter_has_its_own_heading_and_is_marked(
    client, storage, password, totp_secret, user_id, device_filter: str | None, heading: str
) -> None:
    _sign_in(client, password, totp_secret)
    query = f"&filter={device_filter}" if device_filter else ""
    page = client.get(f"/ui/inventory?bereich=basisstationen{query}").text

    assert f'<h2 id="inventory-devices-heading">{heading}</h2>' in page
    nav = page.split('class="inventory-filters"')[1].split("</nav>")[0]
    assert nav.count('aria-current="page"') == 1
    assert ">Alle</a>" not in nav


def test_not_found_shows_no_status_code(
    client, storage, password, totp_secret, user_id
) -> None:
    _sign_in(client, password, totp_secret)
    page = client.get("/ui/rollouts/does-not-exist", headers=HTML).text

    assert "404" not in page.split("<main")[1].split("</main>")[0]


def test_rollout_table_names_the_building(
    client, storage, password, totp_secret, user_id
) -> None:
    _apartment(storage)
    rollout_id = _rollout(storage)
    _sign_in(client, password, totp_secret)

    detail = client.get(f"/ui/rollouts/{rollout_id}").text

    assert f"<small>Lindenhaus · {APARTMENT}</small>" in detail


def test_a_choice_that_is_no_longer_offered_falls_back_to_please_choose(
    client, storage, password, totp_secret, user_id
) -> None:
    _register_device(storage)
    _apartment(storage)
    _prepare_and_report(storage)
    csrf = _sign_in(client, password, totp_secret)
    storage.update_apartment(
        APARTMENT,
        label=LABEL,
        floor="3. OG",
        orientation="links",
        heating_circuits=2,
        state="retired",
        pilot_mode=False,
        ui_username="tester",
        reason="retired meanwhile",
    )

    page = _confirm(client, csrf, "verif-abc").text

    assert '<option value="" selected disabled>Bitte wählen</option>' in page


@pytest.mark.parametrize("label", ["Wohnung 02", LABEL])
def test_confirmation_pages_say_wohnung_exactly_once(
    client, storage, password, totp_secret, user_id, label
) -> None:
    property_ = storage.create_property("Lindenhaus", "Lindenstraße 4")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label=label,
        floor=None,
        orientation=None,
        heating_circuits=1,
        state="occupied",
        pilot_mode=False,
    )
    csrf = _sign_in(client, password, totp_secret)
    base = f"/ui/apartments/{APARTMENT}"
    pages = {
        "command": client.get(f"{base}/commands/fetch_logs/confirm"),
        "tenant change": client.get(f"{base}/tenant-change/confirm"),
        "desired state edit": client.get(f"{base}/desired-state/edit"),
        "desired state confirm": client.post(
            f"{base}/desired-state/edit", data={**_valid_form(), "csrf_token": csrf}
        ),
    }

    for name, response in pages.items():
        assert response.status_code == 200, name
        # Markup stripped: "Wohnung <strong>Wohnung 02</strong>" reads doubled too.
        text = " ".join(re.sub(r"<[^>]+>", " ", response.text).split())
        # The one allowed neighbourhood: back link "zur Wohnung" next to "Wohnung übergeben".
        assert not re.search(r"Wohnung Wohnung(?! übergeben)", text), name
        assert f"{apartment_phrase(label)} ({APARTMENT})" in text, name
