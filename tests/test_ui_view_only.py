"""Card 513F9CD2 (HIG finding 4): an account that may only look is offered
nothing that ends in a refusal. Walks every page reachable from the overview."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from html import unescape
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fleet.hardening import install_error_handlers
from fleet.permissions import Permission
from fleet.storage import Storage, create_storage, get_storage, upgrade
from fleet.ui_routes import router as ui_router
from tests.conftest import login_with_role
from tools import docs_screenshots as demo

# Forms anybody may send for their own account.
_OWN_FORMS = re.compile(r"/ui/(logout|account(/.*)?)$")


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/view_only.db"
    demo.seed(url)
    storage = create_storage(url)
    # A stopped rollout, so "waiting for a decision" is on the task page.
    rollout = storage.list_rollouts()[0]
    waiting = [a for a in storage.rollout_apartments(rollout.id) if a.status != "converged"]
    storage.mark_rollout_apartment_failed(
        rollout.id, waiting[0].apartment_id, reason="Test", now=datetime.now(UTC)
    )
    return storage


def _client(storage: Storage, permissions: set[Permission]) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(ui_router)
    app.dependency_overrides[get_storage] = lambda: storage
    client = TestClient(app, base_url="https://testserver")
    role = storage.create_ui_role("Probe", permissions)
    login_with_role(client, storage, role.id)
    return client


def _walk(client: TestClient) -> Iterator[tuple[str, str]]:
    """Every page linked from the overview, with its HTML."""

    todo, seen = ["/ui/"], {"/ui/"}
    while todo:
        path = todo.pop()
        response = client.get(path)
        assert response.status_code != 403, f"{path} ends in a refusal"
        if "text/html" not in response.headers["content-type"]:
            continue
        yield path, response.text
        for href in re.findall(r'href="(/ui[^"#]*)', response.text):
            href = unescape(href)
            if href not in seen and not href.startswith("/ui/static/"):
                seen.add(href)
                todo.append(href)


def test_view_only_account_is_offered_nothing_it_may_not_do(storage: Storage) -> None:
    client = _client(storage, {Permission.VIEW})
    pages = dict(_walk(client))

    assert len(pages) > 20  # the walk really reached the apartments
    for path, page in pages.items():
        assert "Wohnung einrichten" not in page, path
        assert "quittieren</" not in page.lower(), path
        assert "entscheiden</" not in page.lower(), path
        forms = [
            action
            for action in re.findall(r'<form[^>]*method="post"[^>]*action="([^"#?]*)', page)
            if not _OWN_FORMS.match(action)
        ]
        assert not forms, (path, forms)


def test_allowed_accounts_keep_the_buttons(storage: Storage) -> None:
    client = _client(
        storage,
        {
            Permission.VIEW,
            Permission.INVENTORY_MANAGE,
            Permission.FAULTS_ACKNOWLEDGE,
            Permission.ROLLOUTS_MANAGE,
        },
    )

    for path in ("/ui/", "/ui/apartments"):
        assert "Wohnung einrichten" in client.get(path).text, path
    tasks = client.get("/ui/tasks").text
    assert "Ansehen und quittieren" in tasks
    assert "Ansehen und entscheiden" in tasks
    assert 'href="/ui/inventory"' in tasks  # the menu entry "Einrichtung"
    assert "Neuer Rollout" in client.get("/ui/rollouts").text


def test_each_right_shows_only_its_own_controls(storage: Storage) -> None:
    client = _client(
        storage, {Permission.VIEW, Permission.FAULTS_ACKNOWLEDGE, Permission.COMMANDS_SEND}
    )

    tasks = client.get("/ui/tasks").text
    assert "Ansehen und quittieren" in tasks
    assert "Ansehen und entscheiden" not in tasks
    assert 'href="/ui/inventory"' not in tasks
    assert "Neuer Rollout" not in client.get("/ui/rollouts").text


def _empty_storage(tmp_path: Path, name: str) -> Storage:
    url = f"sqlite:///{tmp_path}/{name}.db"
    upgrade(url)
    return create_storage(url)


def test_texts_ask_a_view_only_account_for_nothing(storage: Storage, tmp_path: Path) -> None:
    updates = _client(storage, {Permission.VIEW}).get("/ui/rollouts").text
    assert "dafür ist die Administration zuständig" in updates  # not their menu

    page = _client(_empty_storage(tmp_path, "empty"), {Permission.VIEW}).get("/ui/rollouts").text
    assert "Noch keine Rollouts angelegt." in page
    assert "Wählen Sie" not in page

    managing = {Permission.VIEW, Permission.ROLLOUTS_MANAGE}
    allowed = _client(_empty_storage(tmp_path, "empty_allowed"), managing)
    assert "Wählen Sie" in allowed.get("/ui/rollouts").text
