"""E2E-SYSTEMPROTOKOLLE (server rulebook; template vorlagen/e2e-python/conftest.py).

A browser test never fires mailto:, tel: or sms: (or another system protocol) at the OS.
The autouse fixture `systemprotokolle` catches such a navigation (click, form, window.open,
location, Navigation API, plus the request itself as a second line) in every context a
test creates. The tests start Playwright themselves, so `Browser.new_context`/`new_page`
are wrapped instead of relying on pytest-playwright's `context` fixture. The test fails
afterwards unless it took the addresses from the fixture's list and cleared it.
Imported by `tests/conftest.py`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

SYSTEM_PROTOCOLS = re.compile(
    r"^(mailto|tel|sms|mms|callto|facetime|facetime-audio|skype|whatsapp|tg|maps|geo|webcal"
    r"|itms-apps|message|file|x-apple[\w.-]*):",
    re.I,
)

INTERCEPT_SCRIPT = r"""
(pattern) => {
  const re = new RegExp(pattern, 'i');
  const report = (url) => { try { window.__systemprotocolCaught(String(url)); } catch (e) {} };
  const check = (url) => {
    try {
      const u = new URL(String(url), location.href).href;
      if (re.test(u)) { report(u); return true; }
    } catch (e) {}
    return false;
  };
  const stop = (e) => { e.preventDefault(); e.stopImmediatePropagation(); };
  document.addEventListener('click', (e) => {
    const a = e.target && e.target.closest && e.target.closest('a[href], area[href]');
    if (a && check(a.href)) stop(e);
  }, true);
  document.addEventListener('submit', (e) => {
    if (e.target && e.target.action && check(e.target.action)) stop(e);
  }, true);
  const open = window.open;
  window.open = function (url, ...rest) {
    return check(url) ? null : open.call(window, url, ...rest);
  };
  for (const name of ['assign', 'replace']) {
    const orig = Location.prototype[name];
    Location.prototype[name] = function (url) { if (!check(url)) return orig.call(this, url); };
  }
  if (window.navigation) {
    window.navigation.addEventListener('navigate', (e) => {
      if (check(e.destination.url)) e.preventDefault();
    });
  }
}
"""


@pytest.fixture(autouse=True)
def systemprotokolle(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Addresses of caught system-protocol navigations; the test must inspect and clear them."""
    caught: list[str] = []
    slipped: list[str] = []
    try:
        from playwright.sync_api import Browser, BrowserContext
    except ImportError:  # Playwright is optional (docs extra); without it no browser test exists.
        yield caught
        return

    def note_slipped(url: str) -> None:
        if SYSTEM_PROTOCOLS.match(url):
            slipped.append(url)

    def guard(context: BrowserContext) -> BrowserContext:
        context.expose_binding("__systemprotocolCaught", lambda _source, url: caught.append(url))
        context.add_init_script(f"({INTERCEPT_SCRIPT})({SYSTEM_PROTOCOLS.pattern!r})")
        context.on("request", lambda request: note_slipped(request.url))
        return context

    new_context = Browser.new_context

    def guarded_new_context(self: Browser, *args: Any, **kwargs: Any) -> BrowserContext:
        return guard(new_context(self, *args, **kwargs))

    def guarded_new_page(self: Browser, *args: Any, **kwargs: Any) -> Any:
        return guarded_new_context(self, *args, **kwargs).new_page()

    monkeypatch.setattr(Browser, "new_context", guarded_new_context)
    monkeypatch.setattr(Browser, "new_page", guarded_new_page)
    yield caught
    leftover = caught + sorted({url for url in slipped if url not in caught})
    assert leftover == [], (
        "Browser test fired a system protocol (rule E2E-SYSTEMPROTOKOLLE); "
        f"check the address from the `systemprotokolle` fixture instead of executing it: {leftover}"
    )
