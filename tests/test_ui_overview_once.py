"""Cards 39D6CA43 and D2FDE3E7: the sidebar reuses the page's own overview,
and there is one length check for typed text."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring tests
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from fleet import ui_nav, ui_overview, ui_routes
from fleet.storage import Storage
from tests.test_ui_overview import (  # noqa: F401
    APARTMENT_A,
    _login,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)


@pytest.mark.parametrize(
    "path",
    [
        "/ui/",
        "/ui/?ansicht=liste",
        "/ui/tasks",
        "/ui/apartments",
        f"/ui/apartments/{quote(APARTMENT_A, safe='')}",
        "/ui/apartments/unknown",
        "/ui/funk",
        "/ui/inventory",
        "/ui/rollouts",
    ],
)
def test_each_page_builds_the_overview_once(
    client: TestClient,
    storage: Storage,
    password: str,
    totp_secret: str,
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    property_id = storage.create_property("Haus", "Weg 1", None).id
    storage.create_apartment(
        APARTMENT_A,
        property_id=property_id,
        label="Wohnung 01",
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )
    _login(client, password, totp_secret)
    calls: list[None] = []
    build = ui_overview.build_overview

    def counting(*args: Any) -> ui_overview.OverviewData:
        calls.append(None)
        return build(*args)

    monkeypatch.setattr(ui_routes, "build_overview", counting)
    monkeypatch.setattr(ui_nav, "build_overview", counting)

    response = client.get(path)

    assert response.status_code == (404 if path.endswith("unknown") else 200)
    assert len(calls) == 1


def test_there_is_one_length_check() -> None:
    sources = Path(ui_routes.__file__).parent
    hits = [
        path.name
        for path in (sources / "ui_routes.py", sources / "ui_inventory.py")
        for line in path.read_text().splitlines()
        if "höchstens" in line and "Zeichen lang sein" in line
    ]

    assert hits == ["ui_inventory.py"]
