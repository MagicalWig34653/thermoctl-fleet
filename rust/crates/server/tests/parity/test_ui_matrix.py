"""Every role, for resources of two properties, against every `/ui` action:
what each server lets through, compared completely.

The actions are read from the Python application itself, so a new route
there fails here until the Rust table has it. Python's permissions are not
limited to a property; the second property is there to show that neither
server treats it differently."""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from fleet.app import app
from fleet.permissions import Permission

import harness
import ui_support as ui

# Remote access has its own series and review.
EXCLUDED_PREFIXES = ("/ui/maintenance", "/ui/static")


def python_routes() -> list[tuple[str, str]]:
    def walk(routes: Any) -> Any:
        for route in routes:
            if hasattr(route, "dependant"):
                yield route
            elif hasattr(route, "original_router"):
                yield from walk(route.original_router.routes)

    return [
        (method, route.path)
        for route in walk(app.routes)
        if route.path.startswith("/ui") and not route.path.startswith(EXCLUDED_PREFIXES)
        for method in sorted(route.methods)
    ]


def outcome(response: httpx.Response) -> str:
    if response.status_code == 303 and response.headers.get("location") == "/ui/login":
        if response.headers.get("content-type", "").startswith("application/json"):
            return "login"
    if response.status_code == 403:
        for detail, name in (
            ("Missing permission.", "permission"), ("Invalid or missing CSRF token.", "csrf"),
        ):
            if response.headers.get("content-type", "").startswith("application/json"):
                if response.json().get("detail") == detail:
                    return name
    return "passed"


def fill(path: str, resources: dict[str, str]) -> str:
    for name, value in resources.items():
        path = path.replace("{" + name + ":path}", value).replace("{" + name + "}", value)
    assert "{" not in path, path
    return path


def seed(url: str) -> dict[str, Any]:
    database = ui.Database(url)
    storage = database.storage
    roles = {"nothing": set[Permission](), "everything": set(Permission)}
    roles.update({permission.value: {permission} for permission in Permission})
    accounts = {
        name: database.account(f"user-{number}", database.role(name, permissions))
        for number, (name, permissions) in enumerate(roles.items())
    }
    # A permission name this version does not know must grant nothing.
    unknown = database.role("unknown", set())
    database.execute(
        "INSERT INTO ui_role_permissions (role_id, permission) VALUES (:r, :p)",
        r=unknown, p="everything.ever",
    )
    accounts["unknown"] = database.account("user-unknown", unknown)

    resources = []
    for number in (1, 2):
        property_id = storage.create_property(f"Haus {number}", f"Weg {number}").id
        apartment = f"house{number}-a01"
        storage.create_apartment(
            apartment, property_id=property_id, label=f"Wohnung {number}", floor=None,
            orientation=None, state="occupied", heating_circuits=2, pilot_mode=False,
        )
        device = f"gateway-{number}"
        storage.register_device(
            device, model="rpi5", acquisition_date=date(2026, 1, 2),
            image_version="1.0.0", watchdog_version="1.0.0",
        )
        # Targets of the user management routes that may be changed freely.
        target_role = database.role(f"target-{number}", set())
        target = database.account(f"target-{number}", target_role)
        resources.append({
            "apartment_id": apartment, "property_id": str(property_id), "device_id": device,
            "command": "restart_agent", "command_id": "0" * 32, "backup_id": "0" * 32,
            "rollout_id": "0" * 32, "instance_id": str(number), "invitation_id": str(number),
            "user_id": str(target.id), "role_id": str(target_role), "token": "t" * 43,
        })

    sessions = {
        (role, number, method, path): database.session(account)
        for role, account in accounts.items()
        for number in range(2)
        for method, path in python_routes()
    }
    return {"sessions": sessions, "resources": resources, "roles": list(accounts)}


@pytest.fixture(scope="module")
def servers(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("matrix")
    url = harness.new_database(root / "seed.db")
    seeded = seed(url)
    running = []
    try:
        for kind in ("python", "rust"):
            copy = harness.clone(root / "seed.db", root / f"{kind}.db")
            running.append(ui.new_server(kind, copy, root / kind, {}))
        yield running, seeded
    finally:
        for server in running:
            server.stop()


def run_matrix(server: harness.Server, seeded: dict[str, Any], *, csrf: bool) -> dict[tuple, str]:
    result = {}
    for (role, number, method, path), session in seeded["sessions"].items():
        if not csrf and method == "GET":
            continue
        browser = ui.Browser(server)
        browser.use(session)
        url = fill(path, seeded["resources"][number])
        if method == "GET":
            response = browser.get(url)
        else:
            response = browser.post(url, {"csrf_token": session.csrf if csrf else "wrong"})
        result[(role, number, method, path)] = outcome(response)
    return result


def compare(servers, *, csrf: bool) -> Counter:
    (python, rust), seeded = servers
    # The requests without the token first: they must not change anything.
    expected = run_matrix(python, seeded, csrf=csrf)
    actual = run_matrix(rust, seeded, csrf=csrf)
    differing = {
        key: (value, actual[key]) for key, value in expected.items() if actual[key] != value
    }
    first = list(differing.items())[:10]
    assert not differing, f"{len(differing)} of {len(expected)} differ: {first}"
    return Counter(expected.values())


def test_every_post_without_the_token(servers) -> None:
    counts = compare(servers, csrf=False)
    print("without token:", dict(counts))
    assert counts["csrf"] and counts["passed"]  # the pages before the login


def test_the_whole_matrix(servers) -> None:
    counts = compare(servers, csrf=True)
    _, seeded = servers
    print("matrix:", sum(counts.values()), "cases,", len(seeded["roles"]), "roles,", dict(counts))
    assert counts["permission"] and counts["passed"]


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/ui/nowhere"), ("DELETE", "/ui/users"), ("GET", "/ui/logout"),
    ("POST", "/ui/users/1/nothing"), ("GET", "/ui/maintenance"),
    ("POST", "/ui/maintenance/grants"), ("HEAD", "/ui/users"),
])
def test_what_is_not_in_the_table_is_refused(servers, method: str, path: str) -> None:
    (_, rust), seeded = servers
    session = seeded["sessions"][("everything", 0, "POST", "/ui/logout")]
    browser = ui.Browser(rust)
    browser.use(ui.Session(session.token, session.csrf))
    response = browser.request(method, path, {"csrf_token": session.csrf})
    assert response.status_code in (303, 404, 405), response.text
