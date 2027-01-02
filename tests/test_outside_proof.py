"""tools/outside_proof.py: when GitHub may leave out a part that a machine of the owner ran."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tools import outside_proof as proof

NOW = datetime(2027, 1, 2, 12, tzinfo=UTC)
TEXT = "5861 passed, 56 skipped, tests 0123456789abcdef, x86_64, Python 3.13.5"
PASSED = '<testcase classname="tests.a" name="test_{}"/>'


def _status(**change: Any) -> dict[str, Any]:
    status = {
        "context": proof.CONTEXT,
        "state": "success",
        "creator": {"id": 42, "type": "User"},
        "created_at": (NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "description": TEXT,
    }
    return status | change


def _accepted(*statuses: dict[str, Any]) -> str:
    return proof.accepted(list(statuses), "42", NOW)


def test_the_green_status_of_the_owner_counts() -> None:
    assert _accepted(_status(context="other"), _status()) == "0123456789abcdef"
    assert _accepted(_status(description=f"{TEXT}, 12 min")) == "0123456789abcdef"


@pytest.mark.parametrize(
    "change",
    [
        {"state": "failure"},
        {"state": "pending"},
        {"context": "outside / check (3.14)"},
        {"creator": {"id": 41898282, "type": "Bot"}},
        {"creator": {"id": 42, "type": "Bot"}},
        {"creator": {"id": 7, "type": "User"}},
        {"creator": None},
        {"created_at": "2027-01-01T11:59:59Z"},
        {"description": None},
        {"description": "all green"},
        {"description": TEXT.replace("5861", "0")},
        {"description": TEXT.replace("x86_64", "aarch64")},
        {"description": TEXT.replace("3.13.5", "3.14.1")},
        {"description": f"{TEXT} and more"},
    ],
)
def test_any_other_status_lets_github_run_the_part(change: dict[str, Any]) -> None:
    assert _accepted(_status(**change)) == ""


def test_only_the_newest_status_counts() -> None:
    assert _accepted() == ""
    assert _accepted(_status(state="failure"), _status()) == ""


def _repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_moved: bool) -> str:
    """A pull request branch and, checked out, its merge with main as GitHub makes it."""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*arguments: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.org")
        return subprocess.run(  # noqa: S603
            ["git", *identity, *arguments],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(name: str) -> None:
        Path(name).write_text(name, encoding="utf-8")
        git("add", name)
        git("commit", "-qm", name)

    git("init", "-qb", "main")
    commit("base")
    git("checkout", "-qb", "branch")
    commit("change")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    if main_moved:
        commit("other")
    git("merge", "-q", "--no-ff", "-m", "merge", "branch")
    return head


def _pull_request(head: str, repository: str = "o/r") -> dict[str, Any]:
    return {"head": {"sha": head, "repo": {"full_name": repository}}}


def test_the_merge_must_be_exactly_the_commit_that_was_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _repository(tmp_path, monkeypatch, main_moved=False)
    assert proof.tested_commit(_pull_request(head), "o/r") == head
    assert proof.tested_commit(_pull_request("0" * 40), "o/r") == ""
    assert proof.tested_commit(_pull_request(head, "fork/r"), "o/r") == ""
    assert proof.tested_commit({"head": {"sha": head, "repo": None}}, "o/r") == ""


def test_a_branch_behind_main_was_not_tested_as_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _repository(tmp_path, monkeypatch, main_moved=True)
    assert proof.tested_commit(_pull_request(head), "o/r") == ""


def test_accept_reads_the_statuses_of_the_head_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _repository(tmp_path, monkeypatch, main_moved=False)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": _pull_request(head)}), encoding="utf-8")
    for name, value in {
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_REPOSITORY_OWNER_ID": "42",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }.items():
        monkeypatch.setenv(name, value)
    asked = []

    def github(path: str) -> Any:
        asked.append(path)
        return [_status(created_at=datetime.now(UTC).isoformat())]

    monkeypatch.setattr(proof, "github", github)
    proof.main(["accept"])
    assert asked == [f"/repos/o/r/commits/{head}/statuses?per_page=100"]

    def broken(path: str) -> Any:
        raise OSError("GitHub answered 500")

    monkeypatch.setattr(proof, "github", broken)
    proof.main(["accept"])
    written = (tmp_path / "output").read_text(encoding="utf-8")
    assert written == "tests=0123456789abcdef\ntests=\n"
    assert "500" in capsys.readouterr().out


def _report(path: Path, *cases: str) -> Path:
    path.write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>")
    return path


def test_both_machines_have_to_pass_the_same_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    skipped = '<testcase classname="tests.a" name="test_s"><skipped/></testcase>'
    there = _report(tmp_path / "there.xml", PASSED.format(1), PASSED.format(2), skipped)
    here = _report(tmp_path / "here.xml", PASSED.format(2), skipped, PASSED.format(1))
    other = _report(tmp_path / "other.xml", PASSED.format(1), skipped, skipped)
    passed, left_out, digest = proof.tests(there)
    assert (passed, left_out) == (2, 1)
    monkeypatch.setattr(proof.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(proof.platform, "python_version", lambda: "3.13.5")
    proof.main(["summary", str(there)])
    text = capsys.readouterr().out.strip().removeprefix("outside-proof: ")
    assert _accepted(_status(description=text)) == digest

    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    proof.main(["compare", digest, str(here)])
    proof.main(["compare", digest, str(other)])
    assert (tmp_path / "output").read_text(encoding="utf-8") == "same=true\nsame=false\n"


@pytest.mark.parametrize("problem", ["failure", "error"])
def test_a_red_report_gives_no_summary(tmp_path: Path, problem: str) -> None:
    case = f'<testcase classname="tests.a" name="test_x"><{problem}/></testcase>'
    with pytest.raises(SystemExit, match="test_x"):
        proof.summary(_report(tmp_path / "red.xml", PASSED.format(1), case))


def test_unknown_arguments_explain_themselves() -> None:
    with pytest.raises(SystemExit, match="Lets a pull request run"):
        proof.main([])
