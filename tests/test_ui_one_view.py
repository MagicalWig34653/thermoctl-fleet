"""Navigation, portfolio numbers and the apartment list are rendered once, on the server
(card 64AEE63E). These tests keep the deleted Svelte copy and its JSON read paths out."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_permissions
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage
from tests.conftest import ensure_admin_role, login_with_role
from tests.test_ui_permissions import real_client, storage  # noqa: F401 -- fixtures

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("path", ["/ui/api/v1/shell", "/ui/api/v1/apartments"])
def test_json_read_paths_are_gone(real_client: TestClient, storage: Storage, path: str) -> None:
    login_with_role(real_client, storage, ensure_admin_role(storage))

    assert real_client.get(path).status_code == 404


def test_only_the_appearance_switch_is_left_in_svelte() -> None:
    sources = {path.name for path in (ROOT / "frontend/src").glob("*.svelte")}

    assert sources == {"Appearance.svelte"}


def test_templates_hand_no_view_data_to_a_script(
    real_client: TestClient, storage: Storage
) -> None:
    login_with_role(real_client, storage, ensure_admin_role(storage))

    for path in ("/ui/", "/ui/apartments"):
        page = real_client.get(path)
        assert page.status_code == 200
        assert "data-ui-view" not in page.text, path
