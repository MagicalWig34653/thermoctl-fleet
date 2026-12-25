"""deploy/compose/update.sh against a real Docker engine (card D47F8528).

Two small images with different labels, pushed to a throwaway local registry; the
shipped script and compose file, only the image repository, the port and the
project name are replaced. Opt-in (needs Docker): THERMOCTL_COMPOSE_UPDATE_E2E=1.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.changes_support import BASH, CHANGES_LABEL, REVISION_LABEL, ROOT, typical_history

pytestmark = pytest.mark.skipif(
    os.environ.get("THERMOCTL_COMPOSE_UPDATE_E2E") != "1",
    reason="needs Docker; set THERMOCTL_COMPOSE_UPDATE_E2E=1",
)

# What update.sh needs from the fleet image: `sh`, `fleet.storage.upgrade`, /healthz.
DOCKERFILE = """\
FROM python:3.13-alpine
RUN mkdir -p /app/fleet /app/www /data && touch /app/fleet/__init__.py /app/www/healthz
COPY storage.py /app/fleet/storage.py
ENV PYTHONPATH=/app
CMD ["python", "-m", "http.server", "8000", "--directory", "/app/www"]
"""
STORAGE = """\
import os


def upgrade(url):
    if os.environ.get("E2E_FAIL_MIGRATION"):
        raise SystemExit("migration failed on purpose")
"""


def _run(
    *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument lists
        args, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=600
    )


def _docker(*args: str) -> str:
    done = _run("docker", *args)
    assert done.returncode == 0, f"docker {args}: {done.stderr}"
    return done.stdout.strip()


class Setup:
    def __init__(self, root: Path, env: dict[str, str], repo: str) -> None:
        self.root, self.env, self.repo = root, env, repo

    def dotenv(self, tag: str, *extra: str) -> None:
        lines = [f"FLEET_IMAGE_TAG={tag}", "FLEET_DATABASE_URL=sqlite:////data/x", *extra]
        (self.root / ".env").write_text("\n".join(lines) + "\n")

    def update(self) -> subprocess.CompletedProcess[str]:
        done = _run(BASH, "deploy/compose/update.sh", cwd=self.root, env=self.env)
        print(f"$ update.sh -> {done.returncode}\n{done.stdout}{done.stderr}")
        return done

    def compose(self, *args: str) -> str:
        done = _run(
            "docker", "compose", "--env-file", ".env", "-f", "deploy/compose/compose.yaml", *args,
            cwd=self.root, env=self.env,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    name = f"fleet-e2e-{uuid.uuid4().hex[:8]}"
    history, running = typical_history(tmp_path / "history")
    _docker("run", "-d", "--name", name, "-p", "127.0.0.1::5000", "registry:2")
    repo = ""
    stack: Setup | None = None
    try:
        port = _docker("port", name, "5000/tcp").splitlines()[0].rsplit(":", 1)[1]
        repo = f"localhost:{port}/{name}"
        context = tmp_path / "context"
        context.mkdir()
        (context / "Dockerfile").write_text(DOCKERFILE)
        (context / "storage.py").write_text(STORAGE)
        for tag, revision, label in (("v1", running, ""), ("v2", history.head(), history.label())):
            _docker(
                "build", "-q", "-t", f"{repo}:{tag}",
                "--label", f"{REVISION_LABEL}={revision}",
                "--label", f"{CHANGES_LABEL}={label}",
                str(context),
            )  # fmt: skip
            _docker("push", "-q", f"{repo}:{tag}")
            _docker("image", "rm", f"{repo}:{tag}")

        root = tmp_path / "srv"
        for part in ("deploy", "scripts"):
            shutil.copytree(ROOT / part, root / part)
        compose_file = root / "deploy" / "compose" / "compose.yaml"
        text = compose_file.read_text()
        for old, new in (
            ("name: thermoctl-fleet", f"name: {name}"),
            ("ghcr.io/magicalwig34653/thermoctl-fleet", repo),
            ("127.0.0.1:8100:8000", "127.0.0.1::8000"),
            ("interval: 30s", "interval: 1s"),
        ):
            assert old in text
            text = text.replace(old, new)
        compose_file.write_text(text)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "COMPOSE_"))}
        stack = Setup(root, env, repo)
        stack.dotenv("v1")
        yield stack
    finally:
        if stack is not None:
            # No assert here: the registry below must go in any case.
            _run(
                "docker", "compose", "--env-file", ".env", "-f", "deploy/compose/compose.yaml",
                "down", "-v", "--remove-orphans", cwd=stack.root, env=stack.env,
            )  # fmt: skip
        _run("docker", "rm", "-f", "-v", name)
        if repo:
            _run("docker", "image", "rm", "-f", f"{repo}:v1", f"{repo}:v2")


def test_update_to_a_new_tag_shows_what_is_new(setup: Setup) -> None:
    fresh = setup.update()
    assert fresh.returncode == 0, fresh.stderr
    assert "Was ist neu" not in fresh.stdout  # no container yet

    # The documented way: change the tag, run update.sh. v2 is not local.
    assert _run("docker", "image", "inspect", f"{setup.repo}:v2").returncode != 0
    setup.dotenv("v2", "E2E_FAIL_MIGRATION=1")
    # An aborted update: the new image is local now, the old container is stopped.
    aborted = setup.update()
    assert aborted.returncode != 0
    assert "- Export als CSV im Projektmenü" in aborted.stdout

    # A leftover `compose run` container of the new image is not "what runs".
    setup.compose("run", "-d", "--no-deps", "fleet", "true")

    setup.dotenv("v2")
    second = setup.update()
    assert second.returncode == 0, second.stderr
    assert "- Export als CSV im Projektmenü" in second.stdout
    assert "- Fix the date parser for leap years" in second.stdout
    assert "unbekannt" not in second.stdout
    assert "steht nicht in der Liste" not in second.stdout
    assert second.stdout.index("Was ist neu") < second.stdout.index("Fleet passed /healthz")

    again = setup.update()
    assert again.returncode == 0, again.stderr
    assert "Was ist neu" not in again.stdout

    # Back to v1: the output names a rollback, not news.
    setup.dotenv("v1")
    back = setup.update()
    assert back.returncode == 0, back.stderr
    assert "Was ist neu" not in back.stdout
    assert "Zurück auf eine ältere Version" in back.stdout
    assert "- Export als CSV im Projektmenü" in back.stdout
    setup.dotenv("v2")
    assert setup.update().returncode == 0

    # Only a leftover `compose run` container (old image), no service container:
    # that is a fresh install, not "v1 is running".
    setup.compose("rm", "-sf", "fleet")
    setup.dotenv("v1")
    setup.compose("run", "-d", "--no-deps", "fleet", "true")
    setup.dotenv("v2")
    leftover_only = setup.update()
    assert leftover_only.returncode == 0, leftover_only.stderr
    assert "Was ist neu" not in leftover_only.stdout
