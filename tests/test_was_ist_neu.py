"""\"Was ist neu\" in update.sh (card 4B3FA1A8): the change list in the image label.

Covers `scripts/image-changes.sh` (what the CI writes), the Docker workflow step
that writes the label, and `deploy/compose/update.sh` (the Swarm side is in
`test_swarm_scripts.py`, next to its `docker` stub).
"""

from __future__ import annotations

import base64
import gzip
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.changes_support import (
    BASH,
    CHANGES_LABEL,
    REVISION_LABEL,
    ROOT,
    History,
    typical_history,
)

IMAGE = "ghcr.io/magicalwig34653/thermoctl-fleet:1.2.3"


def _unpack(label: str) -> str:
    return gzip.decompress(base64.b64decode(label)).decode()


# ---------------------------------------------------------------------------
# scripts/image-changes.sh
# ---------------------------------------------------------------------------


def test_label_is_one_line_of_gzipped_markdown(tmp_path: Path) -> None:
    history, _ = typical_history(tmp_path / "h")
    label = history.label()
    assert "\n" not in label
    assert _unpack(label).startswith("# Änderungen")


def test_bullets_come_from_neu_lines_else_from_the_subject(tmp_path: Path) -> None:
    history, _ = typical_history(tmp_path / "h")
    text = history.markdown()
    assert "- Export als CSV im Projektmenü" in text
    assert "- Export merkt sich das letzte Format" in text
    assert "- Fix the date parser for leap years" in text
    assert "ABCD1234" not in text


def test_tests_docs_ci_and_merges_are_marked_but_not_listed(tmp_path: Path) -> None:
    history, _ = typical_history(tmp_path / "h")
    history.commit(".github/workflows/x.yml", "Tweak the workflow")
    history.commit("fleet/f.py", "test: more cases")
    text = history.markdown()
    for hidden in ("Cover the export", "docs: status", "Tweak the workflow", "more cases"):
        assert f"- {hidden}" not in text
    assert text.count("<!-- skip ") == 4  # still findable as the running revision


def test_max_limits_the_depth(tmp_path: Path) -> None:
    history, _ = typical_history(tmp_path / "h")
    text = history.markdown("--max", "1")
    assert "Fix the date parser" in text
    assert "Export als CSV" not in text


def test_unknown_option_and_bad_max_fail(tmp_path: Path) -> None:
    history, _ = typical_history(tmp_path / "h")
    script = str(ROOT / "scripts" / "image-changes.sh")
    for args in (["--nope"], ["--max", "0"]):
        done = subprocess.run(  # noqa: S603 -- fixed argument list
            [BASH, script, *args], cwd=history.path, capture_output=True, text=True, check=False
        )
        assert done.returncode == 64, args


# ---------------------------------------------------------------------------
# Docker workflow: the label is written from a deep checkout
# ---------------------------------------------------------------------------


def test_docker_workflow_writes_the_label_from_a_deep_checkout() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
    steps = workflow["jobs"]["build"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    # A shallow checkout would give a list that is too short.
    assert checkout["with"]["fetch-depth"] >= 250
    index = steps.index(checkout)
    writer = next(s for s in steps if "image-changes.sh" in str(s.get("run", "")))
    assert steps.index(writer) > index
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action"))
    assert f"{CHANGES_LABEL}=" in build["with"]["labels"]
    assert "IMAGE_CHANGES" in build["with"]["labels"]


# ---------------------------------------------------------------------------
# deploy/compose/update.sh
# ---------------------------------------------------------------------------

# `docker compose ... <verb>`, `docker inspect` of the existing container and
# `docker image inspect`. The existing container's image is `sha256:running`
# (labels in $STUB/cur.*); the tag from `.env` carries $STUB/new.* and is only
# local once `pull` ran.
COMPOSE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB/calls.log"
args="$*"
if [[ "$1" == inspect ]]; then
  [[ "${*: -1}" == cid ]] && { echo sha256:running; exit 0; }
  exit 1
fi
if [[ "$1" == image && "$2" == inspect ]]; then
  ref=${*: -1}
  [[ "$ref" == sha256:running || -e "$STUB/pulled" ]] || exit 1
  side=new
  [[ "$ref" == sha256:running ]] && side=cur
  case "$args" in
    *RepoDigests*) echo "$STUB_REPO@sha256:$(printf 'b%.0s' {1..64})" ;;
    *Config.Labels*)
      label=${args#*Config.Labels \"}; label=${label%%\"*}
      cat "$STUB/$side.$label" 2>/dev/null || true ;;
  esac
  exit 0
fi
[[ "$1" == compose ]] || { echo "unerwarteter docker-Aufruf: $args" >&2; exit 99; }
case "$args" in
  *" config --images"*) echo "$STUB_IMAGE" ;;
  *" ps -aq fleet"*) [[ "${STUB_NO_CONTAINER:-0}" == 1 ]] || echo cid ;;
  *" pull fleet"*) touch "$STUB/pulled" ;;
esac
exit 0
"""


@pytest.fixture
def compose_checkout(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "srv"
    for part in ("deploy", "scripts"):
        shutil.copytree(ROOT / part, root / part)
    (root / ".env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    state = tmp_path / "cstub"
    bin_dir = tmp_path / "cbin"
    state.mkdir()
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(COMPOSE_DOCKER)
    docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    env |= {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB": str(state),
        "STUB_IMAGE": IMAGE,
        "STUB_REPO": IMAGE.split(":")[0],
    }
    return root, env


def _compose_update(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "deploy/compose/update.sh"],
        cwd=root, env=env, capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip


def _prepare(env: dict[str, str], tmp_path: Path, *, with_list: bool) -> History:
    history, running = typical_history(tmp_path / "history")
    state = Path(env["STUB"])
    (state / f"cur.{REVISION_LABEL}").write_text(running)
    (state / f"new.{REVISION_LABEL}").write_text(history.head())
    if with_list:
        (state / f"new.{CHANGES_LABEL}").write_text(history.label())
    return history


def test_compose_update_shows_what_is_new_before_it_changes_anything(
    compose_checkout: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = compose_checkout
    _prepare(env, tmp_path, with_list=True)
    result = _compose_update(root, env)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "- Export als CSV im Projektmenü" in out
    assert "- Fix the date parser for leap years" in out
    assert "Running image change" not in out
    assert out.index("Was ist neu") < out.index("Fleet passed /healthz")
    calls = (Path(env["STUB"]) / "calls.log").read_text()
    # Nothing is stopped before the list is on the screen: the list needs only
    # the pulled image, so `stop` comes after `pull` and the output above.
    assert calls.index(" pull fleet") < calls.index(" stop fleet")


def test_compose_update_reads_the_running_version_from_the_container(
    compose_checkout: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """Tag changed in `.env`: not local yet, the old container still runs."""
    root, env = compose_checkout
    _prepare(env, tmp_path, with_list=True)
    result = _compose_update(root, env)
    assert result.returncode == 0, result.stderr
    assert "- Export als CSV im Projektmenü" in result.stdout
    assert "steht nicht in der Liste" not in result.stdout
    assert "Laufende Revision unbekannt" not in result.stdout
    calls = (Path(env["STUB"]) / "calls.log").read_text()
    assert calls.index(" ps -aq fleet") < calls.index(" pull fleet")


def test_compose_update_goes_on_with_a_hint_without_a_list(
    compose_checkout: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = compose_checkout
    _prepare(env, tmp_path, with_list=False)
    result = _compose_update(root, env)
    assert result.returncode == 0, result.stderr
    assert "keine Änderungsliste im Image" in result.stdout
    assert "Fleet passed /healthz" in result.stdout


def test_compose_update_shows_nothing_when_the_pull_brings_nothing_new(
    compose_checkout: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = compose_checkout
    history = _prepare(env, tmp_path, with_list=True)
    (Path(env["STUB"]) / f"cur.{REVISION_LABEL}").write_text(history.head())
    result = _compose_update(root, env)
    assert result.returncode == 0, result.stderr
    assert "Was ist neu" not in result.stdout


def test_compose_update_shows_no_list_on_a_fresh_install(
    compose_checkout: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    root, env = compose_checkout
    _prepare(env, tmp_path, with_list=True)
    env["STUB_NO_CONTAINER"] = "1"
    result = _compose_update(root, env)
    assert result.returncode == 0, result.stderr
    assert "Was ist neu" not in result.stdout
    assert "Fleet passed /healthz" in result.stdout
