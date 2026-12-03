"""Texte rund um die Zigbee-Netzkarte nach der Abnahme (Karte 1E9E3185, Runde 3):
Leerzustände nennen Grund und nächsten Schritt, Formulierungen sind neutral und ohne
Fachjargon, und jedes Symbol der Seitenleiste existiert in der Svelte-Navigation.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_nav import nav_links
from protocol.zigbee_topology import ZigbeeTopology
from tests.conftest import ensure_admin_role

NOW = datetime(2026, 12, 2, 15, 7, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def _topology(at: datetime = NOW, *, extra: int = 0) -> ZigbeeTopology:
    """Coordinator, router (gut), Endgerät (LQI 40), Endgerät (gut), Endgerät ohne Pfad."""

    nodes: list[dict[str, Any]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 180},
        {"role": "end_device", "depth": 2, "lqi": 40},
        {"role": "end_device", "depth": 2, "lqi": 150},
        {"role": "end_device", "depth": None, "lqi": None},
    ]
    links = [
        {"source": 0, "target": 1, "lqi": 180},
        {"source": 1, "target": 2, "lqi": 40},
        {"source": 1, "target": 3, "lqi": 150},
    ]
    for i in range(len(nodes), len(nodes) + extra):
        nodes.append({"role": "end_device", "depth": 2, "lqi": 140})
        links.append({"source": 1, "target": i, "lqi": 140})
    return ZigbeeTopology.model_validate(
        {"taken_at": at.isoformat(), "nodes": nodes, "links": links}
    )


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    url = f"sqlite:///{tmp_path}/zigbee-view.db"
    upgrade(url)
    storage = create_storage(url)
    try:
        yield storage
    finally:
        storage.engine.dispose()


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _gateway(storage: Storage, apartment: str, report: ZigbeeTopology | None = None) -> None:
    storage.set_apartment_token(apartment, secrets.token_urlsafe(32))
    if report is not None:
        storage.save_zigbee_topology(apartment, report)


def _chart(html: str) -> str:
    match = re.search(r'<svg class="zigbee-topology".*?</svg>', html, re.S)
    assert match, "Netzdiagramm fehlt"
    return match.group(0)


# -- Punkt 3: Leerzustände nennen Grund und nächsten Schritt --------------------------


def test_overview_explains_missing_values(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    section = html[html.index("signal-unknown-heading"):]

    assert "nicht eingeschaltet" in section
    assert "stündliche" in section
    assert "Nächster Schritt" in section
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section


def test_apartment_page_explains_the_missing_map(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    section = client.get("/ui/apartments/w-never").text.split('id="zigbee-netz"')[1]

    assert "noch keine Netzkarte geschickt" in section
    assert "Nächster Schritt" in section
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section
    assert "/var/lib/thermoctl" in section


def test_gateway_handbook_names_the_same_step() -> None:
    readme = (ROOT / "image/common/README.md").read_text()
    section = readme[readme.index("Zigbee-Netzkarte"):]

    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section
    assert "Keine Angabe" in section
    assert "noch keine Netzkarte geschickt" in section
    assert "up to an hour" in section


# -- Punkt 8: neutrale, verständliche Begriffe ----------------------------------------


def test_texts_are_neutral_and_free_of_jargon(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    _gateway(storage, "w-b")
    login_as(role_id=ensure_admin_role(storage))

    pages = [client.get(path).text for path in (
        "/ui/apartments/w-a", "/ui/apartments/w-b", "/ui/funk", "/ui/",
    )]
    templates = "".join(
        (ROOT / "fleet/templates/ui" / name).read_text()
        for name in ("apartment.html", "signal.html", "_zigbee_topology.html")
    )
    for text in (*pages, templates):
        assert "Prüfe " not in text
        assert "Heartbeats" not in text
        assert "Altwert" not in text


# -- Punkt 5: Symbol der Seitenleiste -----------------------------------------------


def test_every_sidebar_icon_exists_in_the_svelte_navigation() -> None:
    """The Svelte navigation replaces the server-rendered links; an icon name it
    does not know renders no symbol and shifts the label out of line."""

    source = (ROOT / "frontend/src/Navigation.svelte").read_text()
    known = set(re.findall(r"\['([a-z]+)',\s*[A-Z]\w*\]", source))
    from fleet.permissions import Permission

    names = {link.icon for link in nav_links(frozenset(Permission), None)}
    assert names <= known, names - known
