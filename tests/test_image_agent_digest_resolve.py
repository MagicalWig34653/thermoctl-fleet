"""A hand start or tag build of image.yml without an `agent_digest` input and
without the repository variable must still get a digest (run 47920684943:
both image jobs failed after half an hour of building). The workflow resolves
it up front from the agent image docker.yml built for the same commit."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agent.sources import ALLOWED_SOURCES

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "image" / "common" / "resolve-agent-digest.sh"
BASH = shutil.which("bash") or "/bin/bash"
COMMIT = "65646c61bad7bcee78621199287e153e82f34d89"
GOOD = "sha256:" + "ab12" * 16
OTHER = "sha256:" + "cd34" * 16


def _resolve(
    tmp_path: Path, given: str = "", registry_answer: str | None = GOOD
) -> subprocess.CompletedProcess[str]:
    """Run the real script with a stand-in `docker` that records its arguments."""
    docker = tmp_path / "docker"
    answer = "exit 1" if registry_answer is None else f"echo '{registry_answer}'"
    docker.write_text(f'#!/bin/sh\necho "$@" >>"{tmp_path}/calls"\n{answer}\n')
    docker.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "THERMOCTL_AGENT_DIGEST": given,
        "GITHUB_SHA": COMMIT,
    }
    return subprocess.run(  # noqa: S603 -- fixed argument list, no untrusted input
        [BASH, str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def test_without_input_and_variable_the_commits_agent_image_is_used(tmp_path: Path) -> None:
    result = _resolve(tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{GOOD}\n"
    # Same hard-coded source as the agent, and the commit's own tag, never `latest`.
    assert f"{ALLOWED_SOURCES['agent']}:sha-{COMMIT[:7]} " in (tmp_path / "calls").read_text()


def test_a_given_digest_wins_and_the_registry_is_not_asked(tmp_path: Path) -> None:
    result = _resolve(tmp_path, given=OTHER)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{OTHER}\n"
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("given", ["latest", "sha256:abc", GOOD + "\nx=y"])
def test_a_malformed_given_digest_fails(tmp_path: Path, given: str) -> None:
    result = _resolve(tmp_path, given=given)
    assert result.returncode == 2
    assert result.stdout == ""


@pytest.mark.parametrize("answer", [None, "", "latest"])
def test_a_missing_image_fails_instead_of_guessing(tmp_path: Path, answer: str | None) -> None:
    result = _resolve(tmp_path, registry_answer=answer)
    assert result.returncode == 2
    assert result.stdout == ""
    assert f"sha-{COMMIT[:7]}" in result.stderr


@pytest.mark.parametrize("job_name", ["build-pi-image", "build-x86-image"])
def test_image_jobs_take_the_resolved_digest(job_name: str) -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows/image.yml").read_text())["jobs"]
    job = jobs[job_name]
    assert "agent-digest" in job["needs"]
    used = [
        step["env"]["THERMOCTL_AGENT_DIGEST"]
        for step in job["steps"]
        if "THERMOCTL_AGENT_DIGEST" in step.get("env", {})
    ]
    assert used and set(used) == {"${{ needs.agent-digest.outputs.digest }}"}
    resolver = jobs["agent-digest"]
    assert resolver["if"] == job["if"]
    assert resolver["permissions"] == {"contents": "read", "packages": "read"}
    runs = " ".join(step.get("run", "") for step in resolver["steps"])
    assert "image/common/resolve-agent-digest.sh" in runs
