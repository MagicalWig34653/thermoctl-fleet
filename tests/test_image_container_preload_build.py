"""The image build ships both containers (card E66885D2): digests are settled
up front, `save-images.sh` writes the archives, the pi-gen stage copies them.
The scripts run for real against a stand-in `docker`."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agent.sources import ALLOWED_SOURCES

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON = REPO_ROOT / "image" / "common"
BASH = shutil.which("bash") or "/bin/bash"
AGENT = "sha256:" + "ab12" * 16
THERMOCTL = "sha256:" + "cd34" * 16


def _docker_stub(tmp_path: Path, body: str) -> dict[str, str]:
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >>"{tmp_path}/calls"\n{body}\n')
    docker.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}


def _resolve(tmp_path: Path, given: str, answer: str) -> subprocess.CompletedProcess[str]:
    env = _docker_stub(tmp_path, f"echo '{answer}'")
    env["THERMOCTL_DIGEST"] = given
    return subprocess.run(  # noqa: S603
        [BASH, str(COMMON / "resolve-thermoctl-digest.sh")],
        env=env, capture_output=True, text=True, check=False,
    )


def test_thermoctl_digest_is_the_latest_releases(tmp_path: Path) -> None:
    result = _resolve(tmp_path, "", THERMOCTL)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{THERMOCTL}\n"
    # thermoctl's `latest` is pushed by release tags only; the image pins it.
    assert f"{ALLOWED_SOURCES['thermoctl']}:latest " in (tmp_path / "calls").read_text()


@pytest.mark.parametrize(("given", "answer"), [("latest", THERMOCTL), ("", "latest"), ("", "")])
def test_thermoctl_digest_is_never_guessed(tmp_path: Path, given: str, answer: str) -> None:
    result = _resolve(tmp_path, given, answer)
    assert result.returncode == 2
    assert result.stdout == ""


def _save(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # `docker exec <c> docker save <ref>` writes the archive to stdout.
    env = _docker_stub(tmp_path, 'case "$*" in *" save "*) echo "archive of $*";; esac')
    return subprocess.run(  # noqa: S603
        [BASH, str(COMMON / "save-images.sh"), *args],
        env=env, capture_output=True, text=True, check=False,
    )


def test_save_images_pulls_by_digest_and_writes_both_archives(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = _save(tmp_path, str(out), "linux/arm64", AGENT, THERMOCTL)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    for name, service, digest in (
        ("thermoctl-agent", "agent", AGENT),
        ("thermoctl", "thermoctl", THERMOCTL),
    ):
        repo = ALLOWED_SOURCES[service]
        assert f"pull --quiet --platform linux/arm64 {repo}@{digest}" in calls
        assert f"tag {repo}@{digest} {repo}:preload" in calls
        assert (out / f"{name}.tar").read_text().startswith("archive of")
    # Pinned helper image, and it is removed again with its volume.
    assert "docker:29-dind@sha256:" in calls
    assert "rm -fv" in calls


@pytest.mark.parametrize("digest", ["latest", "sha256:abc", ""])
def test_save_images_refuses_anything_but_a_digest(tmp_path: Path, digest: str) -> None:
    result = _save(tmp_path, str(tmp_path / "out"), "linux/arm64", AGENT, digest)
    assert result.returncode == 2
    assert not (tmp_path / "calls").exists()


def test_pi_job_saves_both_containers_into_the_stage() -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows/image.yml").read_text())["jobs"]
    resolver = jobs["agent-digest"]
    assert "resolve-thermoctl-digest.sh" in " ".join(s.get("run", "") for s in resolver["steps"])
    (step,) = [
        s for s in jobs["build-pi-image"]["steps"] if "save-images.sh" in s.get("run", "")
    ]
    assert step["env"] == {
        "THERMOCTL_AGENT_DIGEST": "${{ needs.agent-digest.outputs.digest }}",
        "THERMOCTL_DIGEST": "${{ needs.agent-digest.outputs.thermoctl }}",
    }
    assert "pi-gen/stage-thermoctl/01-thermoctl/files/images linux/arm64" in step["run"]


def test_save_images_saves_every_platform_so_the_index_digest_survives(tmp_path: Path) -> None:
    # Measured in CI: `save --platform` drops the index digest, and saving after
    # pulling one platform only fails with "content digest ... not found".
    result = _save(tmp_path, str(tmp_path / "out"), "linux/arm64", AGENT, THERMOCTL)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    for service, digest in (("agent", AGENT), ("thermoctl", THERMOCTL)):
        repo = ALLOWED_SOURCES[service]
        for platform in ("linux/amd64", "linux/arm64"):
            assert f"pull --quiet --platform {platform} {repo}@{digest}" in calls
        assert f"docker save {repo}:preload" in calls
        # the device's own platform really is in the loaded archive
        assert f"create --platform linux/arm64 {repo}@{digest}" in calls


def test_save_images_fails_when_the_digest_does_not_survive_a_load(tmp_path: Path) -> None:
    env = _docker_stub(tmp_path, 'case "$*" in *" inspect "*) exit 1;; esac')
    result = subprocess.run(  # noqa: S603
        [BASH, str(COMMON / "save-images.sh"), str(tmp_path / "out"), "linux/arm64",
         AGENT, THERMOCTL],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.returncode != 0
    assert "digest" in result.stderr
