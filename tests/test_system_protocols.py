"""E2E-SYSTEMPROTOKOLLE (server rulebook): a browser test never fires mailto:, tel: or sms:.

The autouse fixture `systemprotokolle` in `tests/conftest.py` catches such a navigation in every
Playwright context the tests create themselves and hands the addresses over for inspection.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

LINKS = {
    "mailto": "mailto:someone@example.invalid?subject=t",
    "tel": "tel:+000",
    "sms": "sms:+000",
}


def _page(href: str) -> str:
    return f'<a id="x" href="{href}">go</a>'


@pytest.mark.parametrize("scheme", sorted(LINKS))
def test_a_system_protocol_link_is_caught_and_reported(
    scheme: str, systemprotokolle: list[str]
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.route(
                "http://page.invalid/",
                lambda r: r.fulfill(content_type="text/html", body=_page(LINKS[scheme])),
            )
            page.goto("http://page.invalid/")
            page.click("#x")
            page.evaluate(f"location.assign({LINKS[scheme]!r})")
        finally:
            browser.close()
    assert systemprotokolle == [LINKS[scheme]] * 2
    systemprotokolle.clear()  # inspected on purpose: the fixture's final check passes


def test_a_system_protocol_that_nobody_inspects_fails_the_test(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        (Path(__file__).parent / "browser_fixture.py").read_text()
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_inner.py").write_text(
        "from playwright.sync_api import sync_playwright\n"
        "def test_inner():\n"
        "    with sync_playwright() as p:\n"
        "        b = p.chromium.launch()\n"
        "        page = b.new_page()\n"
        "        page.route('http://page.invalid/', lambda r: r.fulfill(\n"
        "            content_type='text/html', body='<a id=x href=\"tel:+000\">go</a>'))\n"
        "        page.goto('http://page.invalid/')\n"
        "        page.click('#x')\n"
        "        b.close()\n"
    )
    result = subprocess.run(  # noqa: S603 -- our own interpreter and a temp dir
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-cov", str(tmp_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "E2E-SYSTEMPROTOKOLLE" in result.stdout
    assert "tel:+000" in result.stdout
