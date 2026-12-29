"""Navigation chrome data for every authenticated `/ui` page (UI rebuild,
phase 1): the count badges of the sidebar ("Aufgaben", "Updates") and the
"Letzter Stand" line of its footer.

**One helper, used by the base template for every page.** The templates call
the lazy `nav_counts()` provided by `nav_context` (a Jinja2 context
processor registered on `fleet.ui_routes.templates`), so no individual route
has to remember to pass it. The numbers come from the same derivations the
pages themselves use -- `fleet.ui_overview.build_overview` for "Aufgaben"
(the length of the action inbox), the rollout table for "Updates" -- never
from a second set of rules.

A page that has already built an `OverviewData` (the Übersicht) calls
`remember_overview` so the badge does not trigger a second derivation within
the same request.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Request

from fleet.permissions import Permission
from fleet.storage import Storage, get_storage
from fleet.ui_format import format_stand
from fleet.ui_overview import OverviewData, build_overview

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NavCounts:
    tasks: int
    updates: int
    properties: int
    stand: str
    weak_signals: int = 0


@dataclass(frozen=True)
class NavLink:
    area: str
    href: str
    icon: str
    label: str
    count: int = 0


def nav_links(permissions: frozenset[Permission], counts: NavCounts | None) -> list[NavLink]:
    links = [
        NavLink("uebersicht", "/ui/", "grid", "Übersicht"),
        NavLink("wohnungen", "/ui/apartments", "home", "Wohnungen"),
        NavLink("aufgaben", "/ui/tasks", "tasks", "Aufgaben", counts.tasks if counts else 0),
        NavLink("funk", "/ui/funk", "network", "Zigbee-Netz", counts.weak_signals if counts else 0),
        NavLink("extern", "/ui/external", "wifi", "Externe Instanzen"),
        NavLink("updates", "/ui/rollouts", "update", "Updates", counts.updates if counts else 0),
    ]
    # The setup pages refuse everybody else, so nobody else is led there.
    if Permission.INVENTORY_MANAGE in permissions:
        links.insert(4, NavLink("einrichtung", "/ui/inventory", "box", "Einrichtung"))
    if Permission.MAINTENANCE_MCP in permissions:
        links.append(NavLink("wartung", "/ui/maintenance", "key", "Wartungszugang"))
    return links + account_links(permissions)


def account_links(permissions: frozenset[Permission]) -> list[NavLink]:
    links = []
    if Permission.USERS_MANAGE in permissions:
        links.append(NavLink("nutzer", "/ui/users", "users", "Benutzer und Rollen"))
    if Permission.SETTINGS_MANAGE in permissions:
        links.append(NavLink("einstellungen", "/ui/settings", "settings", "Einstellungen"))
    return links


def build_nav_counts(storage: Storage, now: datetime) -> NavCounts:
    overview = build_overview(storage, now)
    return nav_counts_from_overview(overview, now)


def nav_counts_from_overview(overview: OverviewData, now: datetime) -> NavCounts:
    return NavCounts(
        tasks=len(overview.inbox),
        updates=overview.active_rollouts,
        weak_signals=overview.kind_counts.get("weak_signal", 0),
        properties=overview.property_count,
        stand=format_stand(now),
    )


def remember_overview(request: Request, overview: OverviewData, now: datetime) -> None:
    """Caches the nav counts for this request from an already-built overview."""

    request.state.nav_counts = nav_counts_from_overview(overview, now)


def _storage_for(request: Request) -> Storage:
    # Same resolution FastAPI applies to `Depends(get_storage)`, including a
    # test's `app.dependency_overrides` -- the context processor runs outside
    # dependency injection.
    provider = request.app.dependency_overrides.get(get_storage, get_storage)
    storage: Storage = provider()
    return storage


def _resolve(request: Request) -> NavCounts | None:
    cached: NavCounts | None = getattr(request.state, "nav_counts", None)
    if cached is not None:
        return cached
    try:
        counts = build_nav_counts(_storage_for(request), datetime.now(UTC))
    except Exception:
        # A failing badge query must never take the page down with it.
        logger.exception("Could not build the navigation badge counts.")
        return None
    request.state.nav_counts = counts
    return counts


def nav_context(request: Request) -> dict[str, Callable[..., object]]:
    """Jinja2 context processor: `nav_counts` is a callable so the work is
    only done for pages that actually render the sidebar (a logged-in
    session) -- the login page never calls it."""

    return {
        "nav_counts": lambda: _resolve(request),
        "nav_links": nav_links,
        "account_links": account_links,
    }


__all__ = [
    "NavCounts",
    "build_nav_counts",
    "nav_context",
    "nav_counts_from_overview",
    "remember_overview",
]
