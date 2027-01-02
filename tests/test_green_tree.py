"""When a main run may rely on the pull request run of the same files (tools/green_tree.py)."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tools import green_tree

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
RUN = {
    "id": 7,
    "html_url": "https://github.com/o/r/actions/runs/7",
    "head_sha": "head",
    "head_commit": {"tree_id": "tree"},
    "head_repository": {"full_name": "o/r"},
    "updated_at": "2027-01-02T11:00:00Z",
}
ANSWERS: dict[str, Any] = {
    "runs": {"workflow_runs": [RUN]},
    "compare": {"status": "ahead", "files": [{"filename": "fleet/app.py"}]},
    "jobs": {
        "total_count": 3,
        "jobs": [
            {"name": "check", "conclusion": "success"},
            {"name": "browser", "conclusion": "success"},
            {"name": "reuse", "conclusion": "skipped"},
        ],
    },
}


def _find(answers: dict[str, Any]) -> str:
    def get(path: str) -> Any:
        if path.startswith("/repos/o/r/actions/workflows/ci.yml/runs?event=pull_request&status="):
            return answers["runs"]
        if path == "/repos/o/r/compare/before...head":
            return answers["compare"]
        assert path == "/repos/o/r/actions/runs/7/jobs?per_page=100"
        return answers["jobs"]

    return green_tree.find(get, "o/r", "ci.yml", "before", "tree", NOW, {"reuse"}, {"Cargo.lock"})


def test_the_green_run_of_the_same_files_is_found() -> None:
    assert _find(ANSWERS) == RUN["html_url"]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("runs", "workflow_runs"), []),
        (("runs", "workflow_runs", 0, "head_commit", "tree_id"), "other files"),
        (("runs", "workflow_runs", 0, "head_repository", "full_name"), "fork/r"),
        (("runs", "workflow_runs", 0, "updated_at"), "2027-01-01T11:59:00Z"),
        # The branch did not contain main: its run tested a merge, not these files.
        (("compare", "status"), "diverged"),
        (("compare", "files", 0, "filename"), "Cargo.lock"),
        (("compare", "files"), [{"filename": str(number)} for number in range(300)]),
        (("jobs", "jobs", 1, "conclusion"), "skipped"),
        (("jobs", "jobs", 1, "conclusion"), "failure"),
        (("jobs", "total_count"), 101),
        (("jobs",), {"total_count": 1, "jobs": [{"name": "reuse", "conclusion": "success"}]}),
    ],
)
def test_anything_else_gets_a_full_run(path: tuple[Any, ...], value: Any) -> None:
    answers = copy.deepcopy(ANSWERS)
    place: Any = answers
    for key in path[:-1]:
        place = place[key]
    place[path[-1]] = value
    assert _find(answers) == ""


@pytest.mark.parametrize("works", [True, False])
def test_the_output_is_written_and_stays_empty_when_github_does_not_answer(
    works: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def get(path: str) -> Any:
        if not works:
            raise OSError("GitHub answered 403")
        if "/compare/" in path:
            return ANSWERS["compare"]
        return ANSWERS["jobs"] if path.endswith("jobs?per_page=100") else ANSWERS["runs"]

    run = copy.deepcopy(RUN)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"before": "before"}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "o/r/.github/workflows/ci.yml@refs/heads/main")
    monkeypatch.setenv("GITHUB_JOB", "reuse")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setattr(green_tree, "github", get)
    monkeypatch.setattr(green_tree, "MAX_AGE", datetime.now(UTC) - NOW + green_tree.MAX_AGE)

    class Git:
        stdout = "tree\n"

    monkeypatch.setattr(green_tree.subprocess, "run", lambda *_, **__: Git())
    green_tree.main([])
    expected = run["html_url"] if works else ""
    assert (tmp_path / "output").read_text(encoding="utf-8") == f"run={expected}\n"
    assert (tmp_path / "summary").read_text(encoding="utf-8")
