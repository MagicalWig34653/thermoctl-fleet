"""E2E on the gateway image's own files (card 8ACFE50A): thermoctl runs from the
shipped compose file, the token unit hands the agent a `health.read` token, and
a heartbeat built inside the shipped agent service reports `reachable=true`.

Runs only on a throwaway Linux Docker host, as root (`THERMOCTL_GATEWAY_E2E=1`,
CI job `gateway-e2e`): it writes the gateway's real paths (`/etc/thermoctl-agent`,
`/var/lib/thermoctl*`, `/boot/firmware`) and starts containers with the fixed
names `thermoctl` and `thermoctl-agent`. Needs the images `thermoctl:current`
(a real thermoctl release) and `thermoctl-agent:current` (`docker/Dockerfile.agent`)
present locally, exactly as the image build preloads them.

The fleet side is an `httpx.MockTransport` inside the agent container: what the
fleet does with the heartbeat is `tests/test_agent_heartbeat_run_e2e.py`'s job.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
COMMON = REPO / "image" / "common"
START = COMMON / "thermoctl" / "thermoctl-start.sh"
TOKEN = COMMON / "thermoctl" / "thermoctl-agent-token.sh"

ETC = Path("/etc/thermoctl-agent")
COMPOSE = ETC / "compose.yml"
THERMOCTL_ENV = ETC / "thermoctl.env"
TOKEN_FILE = Path("/var/lib/thermoctl-agent/thermoctl-token")
HOST_DIRS = (
    Path("/var/lib/thermoctl"),
    Path("/var/lib/thermoctl-agent"),
    Path("/var/lib/thermoctl-watchdog"),
    Path("/var/lib/thermoctl-restore-mover"),
    Path("/var/lib/zigbee2mqtt"),
    Path("/run/thermoctl-agent"),
    Path("/run/thermoctl-shell"),
    Path("/boot/firmware/thermoctl"),
)
BOOT = Path("/boot/firmware")
REGISTRATION = BOOT / "agent-registration.json"

# The technician's first setup of thermoctl (normally the setup page). Until it
# has happened there is no user who could own a token.
_SETUP = """
from thermoctl.config import Settings
from thermoctl.db.engine import create_engine_from_settings, session_factory, session_scope
from thermoctl.setup import create_setup_token, run_setup

factory = session_factory(create_engine_from_settings(Settings()))
with session_scope(factory) as session:
    run_setup(
        session, username="admin", display_name="Admin", password="e2e-" + "x" * 20,
        timezone_name="Europe/Berlin", token=create_setup_token(session),
    )
"""

_REVOKE_ALL = """
from sqlalchemy import select
from thermoctl.auth.tokens import revoke_token
from thermoctl.config import Settings
from thermoctl.db.engine import create_engine_from_settings, session_factory, session_scope
from thermoctl.db.models.credential import ApiToken

factory = session_factory(create_engine_from_settings(Settings()))
with session_scope(factory) as session:
    for token in session.scalars(select(ApiToken).where(ApiToken.revoked_at.is_(None))):
        revoke_token(session, token)
"""

# One heartbeat exactly as `python -m agent run` builds it: the URL from the
# service's environment, the token file from the default data directory.
_HEARTBEAT = """
import json, os
from pathlib import Path
import httpx
from agent.heartbeat_reporter import HeartbeatReporter
from agent.registration import DEFAULT_DATA_DIR
from agent.thermoctl_reader import DEFAULT_THERMOCTL_URL, THERMOCTL_TOKEN_FILENAME

sent = []
def fleet(request):
    if request.method == "POST":
        sent.append(json.loads(request.content))
        return httpx.Response(204)
    return httpx.Response(200)

client = httpx.Client(base_url="https://fleet.invalid", transport=httpx.MockTransport(fleet))
HeartbeatReporter(
    client=client, apartment="gateway-e2e", agent_version="e2e",
    thermoctl_url=os.environ.get("THERMOCTL_URL", DEFAULT_THERMOCTL_URL),
    thermoctl_token_file=DEFAULT_DATA_DIR / THERMOCTL_TOKEN_FILENAME,
    buffer_path=Path("/tmp/heartbeat-buffer.json"),
).report()
print("HEARTBEAT=" + json.dumps(sent[-1]))
"""


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    if check:
        assert done.returncode == 0, f"{args}: {done.stdout[-2000:]}\n{done.stderr[-4000:]}"
    return done


def _compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run("docker", "compose", "-f", str(COMPOSE), *args, check=check)


def _container_id(name: str) -> str:
    return _run("docker", "inspect", "-f", "{{.Id}}", name).stdout.strip()


def _docker_gid() -> int:
    return os.stat("/var/run/docker.sock").st_gid


def _as_watchdog(*args: str) -> None:
    # Like thermoctl-watchdog.service: not root, group docker only.
    _run(
        "setpriv", "--reuid=65534", f"--regid={_docker_gid()}", "--clear-groups",
        "env", "HOME=/tmp", *args,
    )


def _wait_for_thermoctl() -> None:
    probe = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if _run("docker", "exec", "thermoctl", "python", "-c", probe, check=False).returncode == 0:
            return
        time.sleep(2)
    logs = _run("docker", "logs", "--tail", "80", "thermoctl", check=False)
    pytest.fail(f"thermoctl did not come up:\n{logs.stdout}\n{logs.stderr}")


@pytest.fixture
def gateway_host() -> Iterator[None]:
    if os.environ.get("THERMOCTL_GATEWAY_E2E") != "1":
        pytest.skip("only on a throwaway Linux Docker host (THERMOCTL_GATEWAY_E2E=1)")
    assert os.geteuid() == 0, "writes the gateway's real paths, run as root"
    for image in ("thermoctl:current", "thermoctl-agent:current"):
        assert _run("docker", "image", "inspect", image, check=False).returncode == 0, (
            f"image {image} missing (the image build preloads it)"
        )
    for name in ("thermoctl", "thermoctl-agent"):
        assert _run("docker", "inspect", name, check=False).returncode != 0, (
            f"a container {name} already exists on this host, not ours to remove"
        )
    created = [p for p in (BOOT, *HOST_DIRS, ETC, REGISTRATION) if not p.exists()]
    for directory in HOST_DIRS:
        directory.mkdir(parents=True, exist_ok=True)
    os.chown("/var/lib/thermoctl-agent", 10002, 10002)
    if not REGISTRATION.exists():
        REGISTRATION.write_text("{}\n", encoding="utf-8")
    ETC.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(COMMON / "agent-compose.yml", COMPOSE)
    (ETC / ".env").write_text(f"DOCKER_GID={_docker_gid()}\n", encoding="utf-8")
    try:
        yield
    finally:
        _compose("down", "--volumes", "--remove-orphans", check=False)
        _run("docker", "rm", "-fv", "thermoctl", check=False)
        for path in reversed(created):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


@pytest.mark.usefixtures("gateway_host")
def test_agent_reads_thermoctl_on_the_gateway_image() -> None:
    _run("bash", str(START))
    info = THERMOCTL_ENV.stat()
    assert stat.S_IMODE(info.st_mode) == 0o640, oct(info.st_mode)
    assert (info.st_uid, info.st_gid) == (0, _docker_gid())
    secret = THERMOCTL_ENV.read_text(encoding="ascii")
    # The watchdog (own uid, group docker) runs `compose ... up agent` from the
    # same file; compose reads thermoctl's env file for that too.
    _as_watchdog("docker", "compose", "-f", str(COMPOSE), "config", "--quiet")
    assert "THERMOCTL_SECRET_KEY=" in secret
    _wait_for_thermoctl()
    first = _container_id("thermoctl")

    # Before thermoctl's own setup there is nobody to own a token: no file, no error.
    _run("bash", str(TOKEN))
    assert not TOKEN_FILE.exists()

    _run("docker", "exec", "-u", "thermoctl", "thermoctl", "python", "-c", _SETUP)
    _assert_published_on_loopback_only()
    _run("bash", str(TOKEN))
    info = TOKEN_FILE.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert (info.st_uid, info.st_gid) == (10002, 10002)
    token = TOKEN_FILE.read_text(encoding="ascii").strip()
    assert token.startswith("tctl_")

    # Repeating both units changes nothing: same token, same container
    # (--no-recreate: a thermoctl the agent swapped to a digest is a different
    # container the next boot must keep, see thermoctl-start.sh).
    _run("bash", str(TOKEN))
    assert TOKEN_FILE.read_text(encoding="ascii").strip() == token
    _run("bash", str(START))
    assert _container_id("thermoctl") == first
    assert THERMOCTL_ENV.read_text(encoding="ascii") == secret

    heartbeat = _heartbeat()
    assert heartbeat["thermoctl"]["reachable"] is True
    assert heartbeat["thermoctl"]["version"]

    # Someone revokes the token in thermoctl's UI: the next run of the unit
    # issues a new one instead of leaving the gateway "nicht erreichbar".
    _run("docker", "exec", "-u", "thermoctl", "thermoctl", "python", "-c", _REVOKE_ALL)
    assert _heartbeat()["thermoctl"]["reachable"] is False
    _run("bash", str(TOKEN))
    assert TOKEN_FILE.read_text(encoding="ascii").strip() != token
    assert _heartbeat()["thermoctl"]["reachable"] is True

    # Why the image leaves secure cookies off: as shipped the sign-in works, with
    # them on a WebKit browser cannot stay signed in over the plain http tunnel.
    for engine in ("chromium", "webkit"):
        assert _sign_in(engine, f"{engine}-as-shipped") == (True, [False, False]), engine
    override = ETC / "secure-cookies.yml"
    override.write_text(
        'services:\n  thermoctl:\n    environment:\n      THERMOCTL_SECURE_COOKIES: "true"\n',
        encoding="utf-8",
    )
    try:
        _compose("-f", str(override), "up", "-d", "--pull", "never", "--force-recreate",
                 "thermoctl")  # fmt: skip
        _wait_for_thermoctl()
        assert _sign_in("webkit", "webkit-secure-cookies-on")[0] is False
    finally:
        override.unlink()


def _assert_published_on_loopback_only() -> None:
    assert _run("docker", "port", "thermoctl").stdout.split() == [
        "8000/tcp", "->", "127.0.0.1:8000",
    ]  # fmt: skip
    socket.create_connection(("127.0.0.1", 8000), timeout=5).close()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # no packet leaves, only picks the route
        address = probe.getsockname()[0]
    assert not address.startswith("127.")
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection((address, 8000), timeout=5)
    # thermoctl cannot see the publish rule and warns; the documentation says so.
    logs = _run("docker", "logs", "thermoctl")
    assert "THERMOCTL_SECURE_COOKIES ist aus" in logs.stdout + logs.stderr


def _sign_in(engine: str, picture: str) -> tuple[bool, list[bool]]:
    """Signs in as the technician does. Returns whether the session survives a new page
    load, and the `secure` flag of every cookie."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = getattr(playwright, engine).launch()
        page = browser.new_page(viewport={"width": 1100, "height": 720})
        page.goto("http://127.0.0.1:8000/app/login")
        page.get_by_label("Benutzername").fill("admin")
        page.get_by_label("Passwort").fill("e2e-" + "x" * 20)
        page.locator("form button[type=submit]").click()
        page.wait_for_timeout(3000)
        page.goto("http://127.0.0.1:8000/app/")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1000)
        signed_in = "login" not in page.url
        flags = [cookie["secure"] for cookie in page.context.cookies()]
        if target := os.environ.get("THERMOCTL_GATEWAY_SHOTS"):
            page.screenshot(path=f"{target}/{picture}.png")
        print(f"SIGN-IN {picture}: signed_in={signed_in} secure={flags} url={page.url}")
        browser.close()
    return signed_in, flags


def _heartbeat() -> dict[str, dict[str, object]]:
    done = _compose(
        "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "agent", "-c", _HEARTBEAT
    )
    heartbeat: dict[str, dict[str, object]] = json.loads(done.stdout.split("HEARTBEAT=", 1)[1])
    return heartbeat
