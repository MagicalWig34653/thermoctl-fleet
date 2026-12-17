"""CSRF and `Cache-Control: no-store` are enforced for the whole `/ui` (59E27F04).

Both route lists come from the running app, so a new route is covered without
touching this file: a new logged-in POST route that skips the token check, or a
new page the browser may cache, fails here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.app import app
from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from tests.conftest import ensure_admin_role

# POSTs before a session exists. They carry their own pre-session token pair.
PRE_SESSION_POSTS = {
    "/ui/login",
    "/ui/login/webauthn/begin",
    "/ui/login/passkey",
    "/ui/login/passkey/begin",
    "/ui/invite/1",
}


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/csrf.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture(autouse=True)
def _blob_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLEET_BACKUP_STORAGE_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR", str(tmp_path / "bundles"))


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        # A crashing route must show up in the list below, not abort the loop.
        yield TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _ui_paths(method: str) -> list[str]:
    """Every `/ui` route of the app for `method`, path parameters filled in."""

    paths = {
        re.sub(r"\{[^}]+\}", "1", path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/ui") and method.lower() in operations
    }
    assert len(paths) > 20, f"route list from the app looks wrong: {sorted(paths)}"
    return sorted(paths)


def test_every_logged_in_post_route_refuses_a_missing_or_wrong_token(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    login_as(ensure_admin_role(storage))
    paths = [path for path in _ui_paths("POST") if path not in PRE_SESSION_POSTS]
    wrong: list[str] = []
    for path in paths:
        for data in ({}, {"csrf_token": "wrong"}, {"csrf_token": "falsch-ü"}):
            response = client.post(path, data=data, follow_redirects=False)
            if response.status_code != 403 or response.json() != {
                "detail": "Invalid or missing CSRF token."
            }:
                wrong.append(f"{path} {data}: {response.status_code} {response.text[:80]}")
    assert not wrong, "\n".join(wrong)


def test_the_pre_session_list_names_only_existing_routes() -> None:
    assert PRE_SESSION_POSTS <= set(_ui_paths("POST"))


@pytest.mark.parametrize("logged_in", [False, True])
def test_no_ui_page_may_be_cached(
    client: TestClient,
    storage: Storage,
    login_as: Callable[..., UiUserRecord],
    logged_in: bool,
) -> None:
    if logged_in:
        login_as(ensure_admin_role(storage))
    cacheable = [
        f"{path}: {response.status_code} {response.headers.get('cache-control')}"
        for path in _ui_paths("GET")
        if (response := client.get(path, follow_redirects=False)).headers.get("cache-control")
        != "no-store"
    ]
    assert not cacheable, "\n".join(cacheable)


def test_static_files_stay_cacheable(client: TestClient) -> None:
    response = client.get("/ui/static/webauthn.js")
    assert response.status_code == 200
    assert "no-store" not in response.headers.get("cache-control", "")
