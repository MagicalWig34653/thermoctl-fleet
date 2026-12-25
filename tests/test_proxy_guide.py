"""The proxy templates in `docs/PROXY.md` must let Fleet's largest upload through.

nginx refuses request bodies above 1 MB unless told otherwise, so a template
without `client_max_body_size` silently loses every larger backup.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn

from fleet.app import app
from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.storage import create_storage, get_storage, upgrade
from protocol.backups import MAX_BACKUP_UPLOAD_BYTES
from protocol.diagnostics import MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES
from tests.conftest import set_apartment_token

GUIDE = (Path(__file__).resolve().parents[1] / "docs/PROXY.md").read_text(encoding="utf-8")
NGINX_TEMPLATE = GUIDE.split("```nginx\n")[1].split("```")[0]
NGINX = shutil.which("nginx") or shutil.which("nginx", path="/usr/sbin")


def _limits() -> list[int]:
    units = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
    found = re.findall(r"^\s*client_max_body_size\s+(\d+)([kKmMgG]?);", NGINX_TEMPLATE, re.M)
    return [int(number) * units[unit.lower()] for number, unit in found]


def test_the_nginx_template_lets_the_largest_upload_through() -> None:
    limits = _limits()
    assert limits, "no client_max_body_size: nginx then refuses everything above 1 MB"
    # 0 switches the check off in nginx.
    largest = max(MAX_BACKUP_UPLOAD_BYTES, MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES)
    assert all(limit == 0 or limit >= largest for limit in limits)


def test_the_requirements_for_every_proxy_name_the_body_size() -> None:
    table = GUIDE.split("## Was jeder Proxy tun muss")[1].split("\n## ")[0]
    assert f"{MAX_BACKUP_UPLOAD_BYTES // 1_000_000} MB" in table


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def fleet_behind_nginx(tmp_path: Path) -> Iterator[tuple[str, str]]:
    """The real Fleet app behind a real nginx running the guide's own `server` block."""
    assert NGINX is not None
    url = f"sqlite:///{tmp_path}/proxy.db"
    upgrade(url)
    storage = create_storage(url)
    token = f"agent_house7-a03_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, "house7-a03", token)
    blobs = BackupBlobStorage(tmp_path / "blobs")
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_backup_storage] = lambda: blobs

    upstream, listen = _free_port(), _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=upstream, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Only what differs on a test machine: plain HTTP on loopback, no certificate.
    block = NGINX_TEMPLATE.replace("listen 443 ssl;", f"listen 127.0.0.1:{listen};")
    block = re.sub(r"^\s*ssl_certificate\S*\s.*\n", "", block, flags=re.M)
    block = block.replace("SWARM-KNOTEN:28000", f"127.0.0.1:{upstream}")
    temp = "".join(
        f"{kind}_temp_path {tmp_path}/{kind};\n"
        for kind in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    )
    config = tmp_path / "nginx.conf"
    config.write_text(
        f"daemon off;\npid {tmp_path}/nginx.pid;\nevents {{}}\n"
        f"http {{\naccess_log off;\n{temp}{block}}}\n",
        encoding="utf-8",
    )
    nginx = subprocess.Popen(  # noqa: S603 -- own config, fixed arguments
        [NGINX, "-p", str(tmp_path), "-e", str(tmp_path / "error.log"), "-c", str(config)]
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                httpx.get(f"http://127.0.0.1:{listen}/healthz").raise_for_status()
                break
            except httpx.HTTPError:
                if time.monotonic() > deadline or nginx.poll() is not None:
                    raise
                time.sleep(0.05)
        yield f"http://127.0.0.1:{listen}", token
    finally:
        nginx.terminate()
        nginx.wait(timeout=10)
        server.should_exit = True
        thread.join(timeout=10)
        app.dependency_overrides.pop(get_storage, None)
        app.dependency_overrides.pop(get_backup_storage, None)


@pytest.mark.skipif(NGINX is None, reason="nginx is not installed")
def test_a_backup_above_one_megabyte_passes_the_guides_nginx(
    fleet_behind_nginx: tuple[str, str],
) -> None:
    address, token = fleet_behind_nginx
    body = json.dumps({"filler": "x" * 5_000_000}).encode()
    response = httpx.post(
        f"{address}/v1/backups",
        params={"kind": "device_config", "content_hash": hashlib.sha256(body).hexdigest()},
        content=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    assert response.status_code == 201, response.text
    assert response.json()["size_bytes"] == len(body)
