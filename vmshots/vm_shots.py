import base64, os, secrets, subprocess, sys, time
from pathlib import Path
from urllib.parse import quote
import pyotp
from playwright.sync_api import sync_playwright

tmp = Path(sys.argv[1]); head = Path(sys.argv[2]); sys.path.insert(0, str(tmp / "before"))
os.environ["FLEET_TOTP_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
from tools import docs_screenshots as demo
db = f"sqlite:///{tmp}/demo.db"; demo.seed(db)
user, pw = "demo", "demo-password-not-real-123"
secret = demo.create_ui_user(db, os.environ["FLEET_TOTP_KEY"], user, pw)
from fleet.storage import create_storage
apartment = demo._build_apartments()[0]
aid = getattr(apartment, "apartment_id", None) or getattr(apartment, "id")
pages = {"liste": "/ui/apartments", "wohnung": f"/ui/apartments/{quote(aid, safe='')}"}
trees = {"before": tmp / "before", "after": tmp / "after", "head": head}
out = tmp / "shots"; out.mkdir(exist_ok=True)
state = None
with sync_playwright() as p:
    browser = p.chromium.launch()
    for label, tree in trees.items():
        port = demo._free_port()
        log = (tmp / f"{label}.log").open("w")
        env = dict(os.environ, PYTHONPATH=str(tree), FLEET_DATABASE_URL=db,
                   FLEET_WEBAUTHN_RP_ID="localhost", FLEET_WEBAUTHN_ORIGIN=f"http://localhost:{port}",
                   PYTHONDONTWRITEBYTECODE="1")
        server = subprocess.Popen([sys.executable, str(tmp / "count_server.py"), str(port)],
                                  cwd=tree, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            base = f"http://localhost:{port}"
            demo._wait_for_server(f"{base}/healthz")
            if state is None:
                c = browser.new_context(); page = c.new_page()
                page.goto(base + "/ui/login"); page.fill("#username", user); page.fill("#password", pw)
                page.click("#step-next"); page.locator("#totp_code").press_sequentially(pyotp.TOTP(secret).now())
                page.wait_for_url("**/ui/"); state = c.storage_state(); c.close()
            for scheme in ("light", "dark"):
                for width in (1440, 390):
                    c = browser.new_context(storage_state=state, color_scheme=scheme, viewport={"width": width, "height": 900})
                    page = c.new_page()
                    for name, path in pages.items():
                        response = page.goto(base + path, wait_until="networkidle")
                        assert response.status == 200 and "/ui/login" not in page.url, (label, path, page.url)
                        demo._shoot_full_page(page, out / f"{label}-{name}-{width}-{scheme}.png", width)
                        page.set_viewport_size({"width": width, "height": 900})
                    c.close()
        finally:
            server.terminate(); server.wait(timeout=10); log.close()
for label in trees:
    counts, current = {}, None
    for line in (tmp / f"{label}.log").read_text().splitlines():
        if line.startswith("REQUEST "):
            current = line[8:] if line[8:].startswith("/ui/apartments") else None
            if current: counts.setdefault(current, []).append(0)
        elif line == "BUILD" and current:
            counts[current][-1] += 1
    print(label, {k: sorted(set(v)) for k, v in counts.items()})
