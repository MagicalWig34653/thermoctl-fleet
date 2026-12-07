"""Rendert die Konzept-Mockups (Karte 6ADE9278) als PNG, hell und dunkel, 1280 und 390 px.

Fleet-Mockups (Kommentar `<!-- fleet: ... -->` in der ersten Zeile) werden in die echte
Fleet-Hülle `_fleet-shell.html` gesetzt (gespeicherte Demo-Seite /ui/external aus
tools/docs_screenshots.py, nur erfundene Daten). thermoctl-Mockups (`<!-- tc: ... -->`)
bekommen eine schlichte thermoctl-Hülle. Beide laden die echten Stylesheets aus
fleet/static/ui über einen lokalen http.server.

Aufruf aus dem Repo-Wurzelverzeichnis (Playwright mit Chromium muss installiert sein):

    ~/Development/orchestrator/tools/sparsam python docs/konzepte/externe-instanz/mockups/render.py
"""

from __future__ import annotations

import functools
import http.server
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
OUT = HERE.parent / "bilder"
WIDTHS = (1280, 390)
SCHEMES = ("light", "dark")

TC_HEAD = """<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>thermoctl</title>
<link rel="stylesheet" href="/ui/static/thermoctl-ui.css">
<link rel="stylesheet" href="/ui/static/fleet-theme.css">
<link rel="stylesheet" href="/ui/static/fleet-ui.css">
<link rel="stylesheet" href="/mockup.css"></head>
<body class="mk-tc"><header class="mk-tc-top"><span class="logo">t</span>
<div><strong>Heizungssteuerung</strong><small>thermoctl</small></div></header>
<main class="mk-tc-main">"""
TC_FOOT = "</main></body></html>"


def compose(fragment: str, shell: str) -> str:
    kind = re.match(r"<!--\s*(\w+):", fragment)
    if kind and kind.group(1) == "tc":
        return TC_HEAD + fragment + TC_FOOT
    # Die gespeicherte Seite enthält schon alles, was thermoctl-ui.js einfügt (Navigation,
    # Theme-Knopf). Ein zweiter Lauf würde den Theme-Knopf doppelt einsetzen.
    shell = re.sub(r'<script type="module" src="/ui/static/thermoctl-ui.js"></script>', "", shell)
    crumb = re.search(r"crumb=([^;]+?)\s*;", fragment)
    if crumb:
        shell = shell.replace("<b>Externe Instanzen</b>", f"<b>{crumb.group(1)}</b>", 1)
        nav = re.search(r"nav=(/ui/[a-z]+)", fragment)
        if nav:
            shell = shell.replace(
                '<a class="nav-link active" aria-current="page" href="/ui/external">',
                '<a class="nav-link" href="/ui/external">',
            ).replace(
                f'<a class="nav-link" href="{nav.group(1)}">',
                f'<a class="nav-link active" aria-current="page" href="{nav.group(1)}">',
            )
    page = re.sub(
        r"(<main[^>]*>)(.*?)(</main>)",
        lambda m: m.group(1) + fragment + m.group(3),
        shell,
        count=1,
        flags=re.S,
    )
    return page.replace("</head>", '<link rel="stylesheet" href="/mockup.css"></head>', 1)


def sizes(fragment: str) -> set[tuple[int, str]]:
    """`sizes=390-light,1280-dark` in der ersten Zeile begrenzt die Aufnahmen, sonst alle vier."""

    m = re.search(r"sizes=([0-9a-z,-]+)", fragment.splitlines()[0] if fragment else "")
    if not m:
        return {(w, s) for w in WIDTHS for s in SCHEMES}
    out = set()
    for item in m.group(1).split(","):
        width, scheme = item.split("-")
        out.add((int(width), scheme))
    return out


def build_site(root: Path) -> dict[str, set[tuple[int, str]]]:
    (root / "ui").mkdir()
    # Kopie der echten Stylesheets, damit die Mockups wie die Oberfläche aussehen.
    shutil.copytree(REPO / "fleet" / "static" / "ui", root / "ui" / "static")
    shutil.copy(HERE / "mockup.css", root / "mockup.css")
    shell = (HERE / "_fleet-shell.html").read_text(encoding="utf-8")
    names = {}
    for src in sorted(HERE.glob("m*.html")):
        fragment = src.read_text(encoding="utf-8")
        (root / src.name).write_text(compose(fragment, shell), encoding="utf-8")
        names[src.stem] = sizes(fragment)
    return names


def main() -> int:  # pragma: no cover -- braucht Browser und Server
    from playwright.sync_api import sync_playwright

    only = set(sys.argv[1:])
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        names = build_site(root)
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                for scheme in SCHEMES:
                    for width in WIDTHS:
                        ctx = browser.new_context(
                            viewport={"width": width, "height": 900},
                            color_scheme=scheme,
                            device_scale_factor=2,
                        )
                        page = ctx.new_page()
                        for name, wanted in names.items():
                            if (only and name not in only) or (width, scheme) not in wanted:
                                continue
                            page.goto(f"{base}/{name}.html", wait_until="networkidle")
                            height = page.evaluate("document.documentElement.scrollHeight")
                            page.set_viewport_size(
                                {"width": width, "height": max(int(height), 600)}
                            )
                            page.screenshot(path=str(OUT / f"{name}-{width}-{scheme}.png"))
                            page.set_viewport_size({"width": width, "height": 900})
                        ctx.close()
                browser.close()
        finally:
            server.shutdown()
    print(f"Bilder in {OUT}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
