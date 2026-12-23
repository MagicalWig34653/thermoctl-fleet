"""The Rust port of `protocol/` is tested against fixtures generated from the
pydantic models; this turns a Python change that drifts from them red."""

from pathlib import Path

from tools import rust_protocol_fixtures as fixtures


def test_committed_fixtures_match_the_python_models() -> None:
    assert fixtures.main(["--check"]) == 0


def test_check_reports_changed_missing_and_extra_files(tmp_path: Path) -> None:
    fixtures.write(tmp_path)
    assert fixtures.stale_files(tmp_path) == []

    (tmp_path / "version.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "backups.json").unlink()
    (tmp_path / "gone.json").write_text("{}\n", encoding="utf-8")

    assert fixtures.stale_files(tmp_path) == ["backups.json", "gone.json", "version.json"]


def test_source_digest_ignores_comments_and_docstrings_only(tmp_path: Path) -> None:
    def digest(source: str) -> str:
        path = tmp_path / "module.py"
        path.write_text(source, encoding="utf-8")
        return fixtures.source_digest(path)

    original = digest('"""a"""\nLIMIT = 1\ndef f():\n    """b"""\n    return "x"\n')

    assert digest('# c\n"""z"""\nLIMIT = 1\n\ndef f():\n    return "x"  # d\n') == original
    assert digest('LIMIT = 2\ndef f():\n    return "x"\n') != original
    assert digest('LIMIT = 1\ndef f():\n    return "y"\n') != original


def test_source_digest_is_the_same_on_every_python_version(tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    source = '"""a"""\nLIMIT = 1\ndef f(n):\n    """b"""\n    return f"x{n}"\n'
    path.write_text(source, encoding="utf-8")

    assert fixtures.source_digest(path) == (
        "5ea35bd7a1b68aeb1b8d5406c35c32158e3755d07883e0f20c4508cdb54e4d1d"
    )
