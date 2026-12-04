"""Trigger rules of the CI workflows (card D837E75D).

A workflow with `push` on every branch plus `pull_request` ran every PR commit twice and
reported every red result twice. Branch pushes therefore start these workflows only on
`main` (plus release tags where a workflow publishes on them); a feature branch gets its
run through its PR. One concurrency group per PR cancels a superseded PR run but never
a run on `main`, so every main commit keeps its own verdict.
"""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
PR_WORKFLOWS = ["ci.yml", "docker.yml", "go.yml", "image.yml"]
RELEASE_WORKFLOWS = {"docker.yml", "image.yml"}
# Outside a PR every run has its own group (run_id): a shared group on main would let
# GitHub drop a waiting main run in favour of a newer one even without cancel-in-progress.
GROUP = "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}"


def _load(name: str) -> dict[object, object]:
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def _triggers(workflow: dict[object, object]) -> dict[str, object]:
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    return triggers


@pytest.mark.parametrize("name", PR_WORKFLOWS)
def test_branch_pushes_run_only_on_main_so_a_pr_commit_runs_once(name: str) -> None:
    triggers = _triggers(_load(name))
    assert "pull_request" in triggers
    push = triggers["push"]
    assert isinstance(push, dict)
    assert push.get("branches") == ["main"], push
    assert "branches-ignore" not in push
    # The release path (image publish, `:latest`) starts on a `v*` tag; the others never.
    assert push.get("tags") == (["v*"] if name in RELEASE_WORKFLOWS else None), push


@pytest.mark.parametrize("name", PR_WORKFLOWS)
def test_a_newer_pr_commit_cancels_the_older_run_but_main_runs_are_kept(name: str) -> None:
    concurrency = _load(name).get("concurrency")
    assert concurrency == {"group": GROUP, "cancel-in-progress": True}


def test_ci_can_still_be_started_by_hand_on_a_branch_without_pr() -> None:
    assert "workflow_dispatch" in _triggers(_load("ci.yml"))


def test_every_workflow_with_a_pr_trigger_is_covered() -> None:
    names = (path.name for path in WORKFLOWS.glob("*.yml"))
    with_pr = sorted(name for name in names if "pull_request" in _triggers(_load(name)))
    assert with_pr == PR_WORKFLOWS


def _image_tag_rules() -> dict[str, str]:
    """`type=...` lines of the metadata step in docker.yml, keyed by type/value."""
    steps = _load("docker.yml")["jobs"]["build"]["steps"]  # type: ignore[index]
    tags = next(s["with"]["tags"] for s in steps if s.get("id") == "tags")
    rules = {}
    for line in tags.splitlines():
        line = line.strip()
        if not line.startswith("type="):
            continue
        # `enable=${{ ... }}` may contain commas, so it is split off first.
        head, _, enable = line.partition(",enable=")
        fields = dict(part.split("=", 1) for part in head.split(","))
        fields["enable"] = enable
        rules[fields["type"] + ":" + fields.get("value", fields.get("prefix", ""))] = fields.get(
            "enable", ""
        )
    return rules


def test_every_main_push_tags_sha_and_latest() -> None:
    # Regelwerk F1 (Lino 4.12., C724B1F9) and the rule "Image-Push nach grünen
    # Smokes" (17.11.): `:sha-<short>` and `:latest` on every push to main.
    rules = _image_tag_rules()
    on_main = "${{ github.ref == 'refs/heads/main' }}"
    assert rules["sha:sha-"] == on_main
    assert rules["raw:latest"] == on_main
