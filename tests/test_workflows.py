"""Trigger rules of the CI workflows (card D837E75D).

A workflow with `push` on every branch plus `pull_request` ran every PR commit twice and
reported every red result twice. Branch pushes therefore start these workflows only on
`main` (plus release tags where a workflow publishes on them); a feature branch gets its
run through its PR. One concurrency group per PR cancels a superseded PR run. On `main` a
run that started always finishes and only the newest commit waits (card DCDF05FC); the
workflows that publish keep a run of their own for every commit.
"""

import fnmatch
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
PR_WORKFLOWS = ["ci.yml", "docker.yml", "go.yml", "image.yml", "rust.yml"]
RELEASE_WORKFLOWS = {"docker.yml", "image.yml"}
# A shared group lets GitHub replace a waiting run by a newer one even without
# cancel-in-progress. Wanted for the tests on main, not where each commit gets its image.
PR_NUMBER = "github.event.pull_request.number"
NEWEST_ON_MAIN = {
    "group": f"${{{{ github.workflow }}}}-${{{{ {PR_NUMBER} || "
    "github.event_name == 'push' && github.ref || github.run_id }}",
    "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
}
EVERY_COMMIT = {
    "group": f"${{{{ github.workflow }}}}-${{{{ {PR_NUMBER} || github.run_id }}}}",
    "cancel-in-progress": True,
}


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
def test_a_newer_pr_commit_cancels_the_older_run_but_no_started_main_run(name: str) -> None:
    expected = EVERY_COMMIT if name in RELEASE_WORKFLOWS else NEWEST_ON_MAIN
    assert _load(name).get("concurrency") == expected


def test_no_workflow_outside_the_release_ones_can_publish() -> None:
    writers = {
        path.name
        for path in WORKFLOWS.glob("*.yml")
        if re.search(r"(packages|contents): write", path.read_text(encoding="utf-8"))
    }
    assert "docker.yml" in writers
    assert not writers & (set(PR_WORKFLOWS) - RELEASE_WORKFLOWS)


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


# Draft PRs get no CI (card 94D12E76): every job a PR can start skips while the PR is a
# draft, and "Ready for review" starts the run. Jobs that only run on tags or by hand
# never run on a PR anyway.
DRAFT_GUARD = "github.event.pull_request.draft != true"
RELEASE_ONLY = "startsWith(github.ref, 'refs/tags/v')"
# The job that looks for the green PR run of the same files (tools/green_tree.py).
MAIN_ONLY = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
REUSING = ["ci.yml", "go.yml", "rust.yml"]
# Runs on main every time: the result also depends on the newest release tag.
NOT_REUSED = {"n-minus-1"}
# What a machine of the owner may run instead of GitHub (tools/outside_proof.py).
OUTSIDE = {"outside", "check", "check-again"}


@pytest.mark.parametrize("name", PR_WORKFLOWS)
def test_a_draft_pr_starts_no_job_and_ready_for_review_starts_them(name: str) -> None:
    workflow = _load(name)
    pull_request = _triggers(workflow)["pull_request"]
    assert isinstance(pull_request, dict)
    assert "ready_for_review" in pull_request.get("types", []), pull_request
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    for job_name, job in jobs.items():
        condition = str(job.get("if", ""))
        if job_name == "reuse":
            assert condition == MAIN_ONLY, name
            continue
        assert DRAFT_GUARD in condition or RELEASE_ONLY in condition, (name, job_name)


@pytest.mark.parametrize("name", PR_WORKFLOWS)
def test_only_a_named_green_run_keeps_the_jobs_of_a_main_run_from_starting(name: str) -> None:
    jobs = _load(name)["jobs"]
    assert isinstance(jobs, dict)
    # Images are published from main: those workflows always run in full.
    assert ("reuse" in jobs) == (name in REUSING)
    if name not in REUSING:
        return
    find = jobs["reuse"]["steps"][-1]
    assert find["run"].startswith("python3 tools/green_tree.py")
    assert jobs["reuse"]["outputs"] == {"run": "${{ steps.find.outputs.run }}"}
    assert find["id"] == "find"
    for job_name, job in jobs.items():
        if job_name == "reuse":
            continue
        if name == "ci.yml" and job_name in OUTSIDE:
            continue
        if job_name in NOT_REUSED:
            assert "needs" not in job and job["if"] == DRAFT_GUARD, (name, job_name)
            continue
        # `!cancelled()`: a skipped (PR) or failed `reuse` must not skip the tests with it.
        start, end = "${{ !cancelled() && needs.", f" && {DRAFT_GUARD} }}}}"
        if job["needs"] == "reuse":
            assert job["if"] == f"{start}reuse.outputs.run == ''{end}", (name, job_name)
        else:
            assert job["needs"] == ["reuse", "check"], (name, job_name)
            assert job["if"] == f"{start}check.result == 'success'{end}", (name, job_name)


def test_github_leaves_out_one_python_version_only_with_a_valid_commit_status() -> None:
    jobs = _load("ci.yml")["jobs"]
    assert isinstance(jobs, dict)
    outside, check, again = jobs["outside"], jobs["check"], jobs["check-again"]
    assert outside["if"] == f"github.event_name == 'pull_request' && {DRAFT_GUARD}"
    # The merge commit and the head of the branch, which have to be the same files.
    assert outside["steps"][0]["with"] == {"fetch-depth": 2}
    assert outside["steps"][1]["run"] == "python3 tools/outside_proof.py accept"
    assert outside["outputs"] == {"tests": "${{ steps.accept.outputs.tests }}"}
    # A skipped (main) or failed `outside` names no tests, so both versions run here.
    assert check["needs"] == ["reuse", "outside"]
    assert check["if"] == (
        "${{ !cancelled() && needs.reuse.outputs.run == '' && " + DRAFT_GUARD + " }}"
    )
    assert check["strategy"]["matrix"]["python-version"] == (
        "${{ fromJSON(needs.outside.outputs.tests != '' && '[\"3.14\"]' || "
        '\'["3.13", "3.14"]\') }}'
    )
    compare = check["steps"][-1]
    assert compare["if"] == "needs.outside.outputs.tests != ''"
    assert compare["run"].startswith("python tools/outside_proof.py compare ")
    # Other tests over there: the part runs here after all, with the very same steps.
    assert check["outputs"] == {"same": "${{ steps.compare.outputs.same }}"}
    assert "needs.check.outputs.same == 'false'" in again["if"]
    assert again["strategy"]["matrix"]["python-version"] == ["3.13"]
    assert again["steps"] == check["steps"]
    # Whoever looks for a green run of the same files must not stumble over the job that never ran.
    assert "--unused outside check-again " in jobs["reuse"]["steps"][-1]["run"]


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_no_schedule_and_no_macos_runner(path: Path) -> None:
    workflow = _load(path.name)
    assert "schedule" not in _triggers(workflow)
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    assert "macos" not in yaml.safe_dump(jobs), path.name


def test_image_build_jobs_run_on_a_pinned_runner_image() -> None:
    # `ubuntu-latest` moved to 26.04 on 2026-12: there `qemu-user-static` has no install
    # candidate and `systemd-repart` is split out, so both image builds went red (card 55B19ABA).
    # The builds need exact apt packages, so the runner image is pinned, not floating.
    jobs = _load("image.yml")["jobs"]
    assert isinstance(jobs, dict)
    for job in ("build-pi-image", "build-x86-image"):
        assert jobs[job]["runs-on"] == "ubuntu-24.04", job


def _steps_using(action: str) -> list[tuple[str, str, dict[str, Any]]]:
    """(workflow, job, step) for every step that uses `action@...`."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = _load(path.name)["jobs"]
        assert isinstance(jobs, dict)
        for job_name, job in jobs.items():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith(action + "@"):
                    found.append((path.name, job_name, step))
    return found


def test_the_uploads_are_found_at_all() -> None:
    # Guards the two artifact tests below against passing on an empty list. `go.yml` uploads
    # nothing: no job downloads those binaries (image.yml builds its own).
    uploads = _steps_using("actions/upload-artifact")
    assert {name for name, _, _ in uploads} == {"image.yml"}


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    _steps_using("actions/upload-artifact"),
    ids=lambda v: v if isinstance(v, str) else v["with"]["name"],
)
def test_every_artifact_is_kept_one_to_three_days(
    workflow: str, job: str, step: dict[str, Any]
) -> None:
    # Actions storage hit 100 % (care round 2026-12-13): nothing is kept for the 90-day default.
    days = step["with"].get("retention-days")
    assert isinstance(days, int), (workflow, job, step["with"]["name"])
    assert 1 <= days <= 3, (workflow, job, step["with"]["name"])


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    _steps_using("actions/upload-artifact"),
    ids=lambda v: v if isinstance(v, str) else v["with"]["name"],
)
def test_an_artifact_is_uploaded_only_on_red_or_when_a_later_job_downloads_it(
    workflow: str, job: str, step: dict[str, Any]
) -> None:
    uploaded = str(step["with"]["name"])
    downloaded = {
        str(other["with"].get("name") or other["with"].get("pattern"))
        for name, _, other in _steps_using("actions/download-artifact")
        if name == workflow
    }
    on_red = "failure()" in str(step.get("if", "")) or step.get("continue-on-error") is True
    # `${{ matrix.arch }}` in a name stands for a value the download names literally.
    pattern = re.sub(r"\$\{\{.*?\}\}", "*", uploaded)
    taken = any(
        fnmatch.fnmatchcase(pattern, d) or fnmatch.fnmatchcase(d, pattern) for d in downloaded
    )
    assert on_red or taken, (workflow, job, uploaded)
