"""Deployment checks that run without a registry, server or Docker daemon."""

import ast
import base64
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = Path(".github/workflows/deploy-branch.yml")
COMPOSE = Path("deploy/compose")
CHECKER = Path("scripts/check-deploy.py")
TEMPLATE = Path(".env.example")
BRANCH_FILES = {"deploy/branch/README.md": "README.md", "deploy/branch/.gitignore": ".gitignore"}


def run(*args, cwd=ROOT, env=None, **kwargs):
    # The test controls the commands and arguments, including the temporary Git origin.
    return subprocess.run(  # noqa: S603
        args, cwd=cwd, env=env, check=True, capture_output=True, text=True, **kwargs
    )


def yaml_file(path):
    return yaml.safe_load(path.read_text())


def export_python():
    step = yaml_file(ROOT / WORKFLOW)["jobs"]["export"]["steps"][-1]["run"]
    return step.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


def export_mapping():
    tree = ast.parse(export_python())
    return next(
        ast.literal_eval(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "files"
    )


def operation_files():
    return {
        "LICENSE",
        str(TEMPLATE),
        "docs/BETRIEB.md",
        "docs/SWARM.md",
        "docs/EINRICHTUNG.md",
        "docs/PROXY.md",
        "scripts/swarm-deploy.sh",
        "scripts/backup-db.sh",
        "scripts/restore-db.sh",
        "scripts/db-common.sh",
        "deploy/swarm/changes.sh",
        "scripts/image-changes.sh",
        str(CHECKER),
        *(str(path.relative_to(ROOT)) for path in (ROOT / "deploy").rglob("*") if path.is_file()),
    }


def test_workflow_triggers_and_permissions():
    workflow = yaml_file(ROOT / WORKFLOW)
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["push"]["branches"] == ["main"]
    assert {
        "deploy/**",
        "scripts/**",
        "LICENSE",
        str(TEMPLATE),
        "docs/BETRIEB.md",
        "docs/SWARM.md",
        str(WORKFLOW),
    } <= set(triggers["push"]["paths"])
    assert "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "write"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert workflow["jobs"]["export"]["if"] == "github.ref == 'refs/heads/main'"
    script = workflow["jobs"]["export"]["steps"][-1]["run"]
    assert "python3 scripts/check-deploy.py" in script
    assert "--force" not in script
    assert "push origin HEAD:refs/heads/deploy" in script


def test_checker_passes_on_this_checkout():
    # The workflow runs exactly this first. The other tests build their own file
    # list, so a new script missing from the allowlist only turned main red.
    run(sys.executable, str(CHECKER))


def test_every_export_source_is_in_the_push_paths():
    """A change to a shipped file that is missing in `paths` never reaches `deploy`."""
    triggers = yaml_file(ROOT / WORKFLOW)
    paths = triggers.get("on", triggers.get(True))["push"]["paths"]
    uncovered = [
        source
        for source in export_mapping()
        if not any(
            source == pattern or (pattern.endswith("/**") and source.startswith(pattern[:-2]))
            for pattern in paths
        )
    ]
    assert uncovered == []


@pytest.mark.parametrize("pattern", ["docs/EINRICHTUNG.md", "docs/PROXY.md", "deploy/**"])
def test_checker_rejects_an_export_source_outside_the_push_paths(tmp_path, pattern):
    for part in ("deploy", "scripts", "fleet", "docs", ".github"):
        shutil.copytree(ROOT / part, tmp_path / part)
    for name in ("LICENSE", str(TEMPLATE)):
        shutil.copy2(ROOT / name, tmp_path / name)
    workflow = tmp_path / WORKFLOW
    text = workflow.read_text()
    assert f"      - {pattern}\n" in text
    workflow.write_text(text.replace(f"      - {pattern}\n", ""))
    with pytest.raises(subprocess.CalledProcessError) as failure:
        run(sys.executable, str(CHECKER), cwd=tmp_path)
    assert "Missing from workflow paths: " in failure.value.stderr


def test_checker_rejects_an_exclusion_in_the_push_paths(tmp_path):
    for part in ("deploy", "scripts", "fleet", "docs", ".github"):
        shutil.copytree(ROOT / part, tmp_path / part)
    for name in ("LICENSE", str(TEMPLATE)):
        shutil.copy2(ROOT / name, tmp_path / name)
    workflow = tmp_path / WORKFLOW
    excluded = "      - deploy/**\n      - '!deploy/branch/**'\n"
    workflow.write_text(workflow.read_text().replace("      - deploy/**\n", excluded))
    with pytest.raises(subprocess.CalledProcessError):
        run(sys.executable, str(CHECKER), cwd=tmp_path)


def test_compose_smoke_runs_on_both_architectures_before_publishing():
    jobs = yaml_file(ROOT / ".github/workflows/docker.yml")["jobs"]
    matrix = jobs["compose"]["strategy"]["matrix"]["include"]
    assert {(entry["arch"], entry["runner"]) for entry in matrix} == {
        ("amd64", "ubuntu-24.04"),
        ("arm64", "ubuntu-24.04-arm"),
    }
    assert any(
        step.get("run") == "tools/compose-check.sh ${{ matrix.arch }}"
        for step in jobs["compose"]["steps"]
    )
    assert "compose" in jobs["build"]["needs"]


def test_export_contents_in_temporary_git_repo(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    files = operation_files()
    for name in files:
        dest = source / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, dest)
    for name in [
        "fleet/app.py",
        "agent/app.py",
        ".env",
        "deploy/compose/.env",
        "backups/snapshot.sqlite3",
    ]:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    run("git", "init", "-q", cwd=source)
    run("git", "init", "-q", "-b", "deploy", cwd=target)
    run(
        sys.executable,
        "-c",
        export_python(),
        cwd=source,
        env=os.environ
        | {
            "EXPORT_DIR": str(target),
        },
    )
    run("git", "add", ".", cwd=target)
    run(
        "git",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@invalid",
        "commit",
        "-qm",
        "Export",
        cwd=target,
    )
    tree = run("git", "ls-tree", "-r", "--name-only", "deploy", cwd=target)
    names = set(tree.stdout.splitlines())
    assert names == {BRANCH_FILES.get(name, name) for name in files}
    readme = (target / "README.md").read_text()
    assert readme == (ROOT / "deploy/branch/README.md").read_text()
    env_example = (target / TEMPLATE).read_text()
    variables = set(re.findall(r"^#?\s*(FLEET_[A-Z0-9_]+)=", env_example, re.M))
    assert set(re.findall(r"\bFLEET_[A-Z0-9_]+\b", readme)) <= variables

    links = set(re.findall(r"\[[^\]\n]+\]\(([^)\s]+)\)", readme))
    assert links <= names
    paths = {path.rstrip(".") for path in re.findall(r"(?:deploy|scripts|docs)/[\w./-]+", readme)}
    # Old settings files, named only in the migration hint (card 42E0A609).
    generated = {str(COMPOSE / ".env"), "deploy/swarm/stack.env"}
    directories = {str(parent) for name in names for parent in Path(name).parents}
    assert paths - generated <= names | directories

    sections = set(re.findall(r"^## (.+)$", readme, re.M))
    assert {
        "Voraussetzungen",
        "Betriebsdateien beziehen",
        "Konfiguration",
        "TLS-Reverse-Proxy",
        "Start und erster UI-Account",
        "Update",
        "Rollback",
        "Sicherung und Wiederherstellung",
    } <= sections
    swarm = Path("deploy/swarm")
    assert str(swarm / "stack.yaml") in names
    # docs/SWARM.md tells operators to copy it (card 5F4E8E9A).
    assert str(swarm / "override.example.yaml") in names
    swarm_scripts = ("setup", "settings", "update", "admin", "healthcheck")
    for path in (
        COMPOSE / "setup.sh",
        Path("scripts/backup-db.sh"),
        *(swarm / f"{script}.sh" for script in swarm_scripts),
    ):
        assert (target / path).stat().st_mode & stat.S_IXUSR


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def export_shell():
    return yaml_file(ROOT / WORKFLOW)["jobs"]["export"]["steps"][-1]["run"]


class ExportRepos:
    """A source checkout with a local bare repository as `origin`, running the workflow's step."""

    def __init__(self, base):
        self.source = base / "source"
        self.origin = base / "origin.git"
        self.env = os.environ | GIT_ENV
        for name in operation_files() | {str(WORKFLOW)}:
            dest = self.source / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, dest)
        shutil.copytree(
            ROOT / "fleet", self.source / "fleet", ignore=shutil.ignore_patterns("__pycache__")
        )
        run("git", "init", "-q", "--bare", "-b", "deploy", str(self.origin), env=self.env)
        run("git", "init", "-q", "-b", "main", cwd=self.source, env=self.env)
        run("git", "remote", "add", "origin", str(self.origin), cwd=self.source, env=self.env)
        self.commit("Source")

    def commit(self, message):
        run("git", "add", "--all", cwd=self.source, env=self.env)
        run("git", "commit", "-qm", message, cwd=self.source, env=self.env)

    def export(self):
        return run("bash", "-c", export_shell(), cwd=self.source, env=self.env)

    def deploy(self, *args):
        return run("git", "-C", str(self.origin), *args, env=self.env).stdout.strip()

    def deploy_commits(self):
        return self.deploy("rev-list", "deploy").splitlines()

    def deploy_files(self):
        return set(self.deploy("ls-tree", "-r", "--name-only", "deploy").splitlines())


@pytest.fixture
def export_repos(tmp_path):
    return ExportRepos(tmp_path)


def test_export_creates_orphan_deploy_branch(export_repos):
    with pytest.raises(subprocess.CalledProcessError):
        export_repos.deploy("rev-parse", "--verify", "deploy")
    export_repos.export()
    commits = export_repos.deploy_commits()
    assert len(commits) == 1
    assert export_repos.deploy("rev-list", "--parents", "-n1", "deploy").split() == commits
    assert export_repos.deploy_files() == {
        BRANCH_FILES.get(name, name) for name in operation_files()
    }
    source_sha = run("git", "rev-parse", "HEAD", cwd=export_repos.source, env=export_repos.env)
    assert export_repos.deploy("log", "-1", "--format=%s", "deploy") == (
        f"Deploy files from main ({source_sha.stdout.strip()[:12]})"
    )
    # The temporary worktree is gone, only the checkout itself remains.
    worktrees = run("git", "worktree", "list", cwd=export_repos.source, env=export_repos.env)
    assert len(worktrees.stdout.splitlines()) == 1


def test_export_without_changes_adds_no_commit(export_repos):
    export_repos.export()
    tip = export_repos.deploy("rev-parse", "deploy")
    export_repos.export()
    assert export_repos.deploy("rev-parse", "deploy") == tip
    # A new source commit outside the exported allowlist leaves the deploy branch untouched.
    (export_repos.source / "fleet/unrelated.txt").write_text("not exported\n")
    export_repos.commit("Unrelated")
    export_repos.export()
    assert export_repos.deploy_commits() == [tip]


def test_export_appends_one_commit_for_a_changed_file(export_repos):
    export_repos.export()
    first = export_repos.deploy("rev-parse", "deploy")
    with (export_repos.source / "docs/BETRIEB.md").open("a") as doc:
        doc.write("\nEin neuer Absatz.\n")
    export_repos.commit("Doc change")
    export_repos.export()
    commits = export_repos.deploy_commits()
    assert len(commits) == 2
    assert export_repos.deploy("rev-parse", "deploy^") == first
    assert export_repos.deploy("diff", "--name-status", first, "deploy") == "M\tdocs/BETRIEB.md"
    assert "Ein neuer Absatz." in export_repos.deploy("show", "deploy:docs/BETRIEB.md")


def test_export_removes_files_no_longer_in_the_allowlist(export_repos):
    export_repos.export()
    # Someone put a file on the deploy branch by hand; the next export must not carry it along.
    clone = export_repos.source.parent / "clone"
    run("git", "clone", "-q", "-b", "deploy", str(export_repos.origin), str(clone))
    (clone / "stale.txt").write_text("stale\n")
    (clone / "deploy/stale-dir").mkdir()
    (clone / "deploy/stale-dir/old.sh").write_text("old\n")
    run("git", "add", "--all", cwd=clone, env=export_repos.env)
    run("git", "commit", "-qm", "Manual", cwd=clone, env=export_repos.env)
    run("git", "push", "-q", "origin", "deploy", cwd=clone, env=export_repos.env)
    assert {"stale.txt", "deploy/stale-dir/old.sh"} <= export_repos.deploy_files()
    manual = export_repos.deploy("rev-parse", "deploy")

    export_repos.export()
    assert export_repos.deploy_files() == {
        BRANCH_FILES.get(name, name) for name in operation_files()
    }
    assert export_repos.deploy("rev-parse", "deploy^") == manual
    deleted = export_repos.deploy("diff", "--name-status", manual, "deploy")
    assert deleted.splitlines() == ["D\tdeploy/stale-dir/old.sh", "D\tstale.txt"]


def test_export_does_not_push_when_validation_fails(export_repos):
    # Copying would succeed; only scripts/check-deploy.py notices the secret.
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    with (export_repos.source / "docs/BETRIEB.md").open("a") as doc:
        doc.write(f"\nFLEET_TOTP_KEY={key}\n")
    export_repos.commit("Broken export")
    with pytest.raises(subprocess.CalledProcessError) as failure:
        export_repos.export()
    assert failure.value.stderr
    with pytest.raises(subprocess.CalledProcessError):
        export_repos.deploy("rev-parse", "--verify", "deploy")


def test_env_example_covers_fleet_variables_and_contains_only_secret_placeholders():
    template = (ROOT / TEMPLATE).read_text()
    names = set(re.findall(r"^#?\s*(\w+)=", template, re.M))
    code = "\n".join(path.read_text() for path in (ROOT / "fleet").rglob("*.py"))
    assert set(re.findall(r"""["'](FLEET_[A-Z0-9_]+)["']""", code)) <= names
    for name in (
        "FLEET_TOTP_KEY",
        "FLEET_TOTP_KEY_NEW",
        "FLEET_ALERT_SMTP_PASSWORD",
        "FLEET_ALERT_WEBHOOK_URLS",
    ):
        value = re.search(rf"^#?\s*{name}=(.*)$", template, re.M)[1]
        assert value == "" or re.fullmatch(r"<[A-Z_]+>", value)


def test_compose_structure():
    compose = yaml_file(ROOT / COMPOSE / "compose.yaml")
    assert set(compose["services"]) == {"fleet"}
    fleet = compose["services"]["fleet"]
    assert re.fullmatch(
        r"ghcr\.io/[^/]+/thermoctl-fleet:\$\{FLEET_IMAGE_TAG:\?[^}]+}", fleet["image"]
    )
    assert fleet["ports"] == ["127.0.0.1:8100:8000"]
    assert "/healthz" in " ".join(fleet["healthcheck"]["test"])
    assert fleet["volumes"] == ["fleet-data:/data"]
    assert "fleet-data" in compose["volumes"]


def test_shell_scripts():
    scripts = sorted(path for path in operation_files() if path.endswith(".sh"))
    assert len(scripts) >= 5
    for script in scripts:
        run("bash", "-n", script)
    if shutil.which("shellcheck"):
        run("shellcheck", "-x", *scripts)


@pytest.fixture
def configured_compose(tmp_path):
    for part in ("deploy", "scripts"):
        shutil.copytree(ROOT / part, tmp_path / part)
    shutil.copy2(ROOT / TEMPLATE, tmp_path / TEMPLATE)
    env = {key: value for key, value in os.environ.items() if not key.startswith("FLEET_")}
    run("bash", str(COMPOSE / "setup.sh"), "1.2.3", cwd=tmp_path, env=env)
    return tmp_path, env


def test_setup_generates_valid_key_and_preserves_existing_file(configured_compose):
    directory, env = configured_compose
    path = directory / ".env"
    contents = path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    entries = dict(
        line.split("=", 1)
        for line in contents.splitlines()
        if not line.startswith("#") and "=" in line
    )
    assert entries["FLEET_IMAGE_TAG"] == "1.2.3"
    assert len(base64.b64decode(entries["FLEET_TOTP_KEY"], altchars=b"-_", validate=True)) == 32
    assert all("<" not in value for value in entries.values())
    with pytest.raises(subprocess.CalledProcessError):
        run("bash", str(COMPOSE / "setup.sh"), "1.2.4", cwd=directory, env=env)
    assert contents == path.read_text()


def test_docker_compose_config(configured_compose):
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    try:
        run("docker", "compose", "version")
    except subprocess.CalledProcessError:
        pytest.skip("Docker Compose unavailable")
    directory, env = configured_compose
    # Rulebook command (COMPOSE, F4): from the project folder with the root .env.
    run(
        "docker",
        "compose",
        "--env-file",
        ".env",
        "-f",
        str(COMPOSE / "compose.yaml"),
        "config",
        "--quiet",
        cwd=directory,
        env=env,
    )


@pytest.mark.parametrize(
    "violation", ["missing", "extra", "env", "new-reader", "secret", "symlink"]
)
def test_checker_rejects_invalid_export(tmp_path, violation):
    for name in operation_files() | {str(WORKFLOW)}:
        dest = tmp_path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, dest)
    shutil.copytree(ROOT / "fleet", tmp_path / "fleet")
    run(sys.executable, str(CHECKER), cwd=tmp_path)
    template = tmp_path / TEMPLATE
    if violation == "missing":
        (tmp_path / "docs/BETRIEB.md").unlink()
    elif violation == "extra":
        (tmp_path / COMPOSE / "extra.yaml").touch()
    elif violation == "env":
        template.write_text(
            re.sub(r"^#?\s*FLEET_TOTP_KEY=.*\n", "", template.read_text(), flags=re.M)
        )
    elif violation == "new-reader":
        (tmp_path / "fleet/new_reader.py").write_text('import os\nos.getenv("NEW_SETTING")\n')
    elif violation == "secret":
        key = base64.urlsafe_b64encode(os.urandom(32)).decode()
        with (tmp_path / "docs/BETRIEB.md").open("a") as doc:
            doc.write(f"\nFLEET_TOTP_KEY={key}\n")
    else:
        template.unlink()
        template.symlink_to(tmp_path / "LICENSE")
    with pytest.raises(subprocess.CalledProcessError) as failure:
        run(sys.executable, str(CHECKER), cwd=tmp_path)
    assert failure.value.returncode == 1
    assert failure.value.stderr


def test_settings_checks_without_opening_editor(configured_compose):
    directory, env = configured_compose
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    try:
        run("docker", "compose", "version")
    except subprocess.CalledProcessError:
        pytest.skip("Docker Compose unavailable")
    output = run(
        "bash",
        str(COMPOSE / "settings.sh"),
        "--check",
        cwd=directory,
        env=env | {"EDITOR": "false"},
    )
    assert "Compose configuration is valid." in output.stdout


@pytest.fixture
def local_deployment(tmp_path):
    """Run the actual script payloads with SQLite and a stub for Docker orchestration."""
    for name in operation_files():
        dest = tmp_path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, dest)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [[ $1 == image ]]; then
  echo 'test-image@sha256:test-digest'
  exit 0
fi
shift 5 # compose, --env-file PATH, -f PATH
printf '%s\n' "$1" >> "$TEST_DOCKER_LOG"
[[ ${TEST_FAIL_ON:-} == "$1" ]] && exit 1
case "$1" in
  config) echo test-image ;;
  pull|stop|ps) ;;
  up) exit "${TEST_UP_EXIT:-0}" ;;
  run)
    shift 5 # run, --rm, -T, --no-deps, --pull never handled below
    shift
    if [[ $1 == fleet && $# == 5 ]]; then
      # Real snapshot Python using the temporary database from the test.
      shift 2
      exec "$TEST_PYTHON" "$@"
    fi
    ;;
  *) exit 99 ;;
esac
"""
    )
    docker.chmod(0o700)
    db = tmp_path / "fleet.sqlite3"
    log = tmp_path / "docker.log"
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TEST_DOCKER_LOG": str(log),
        "FLEET_DATABASE_URL": f"sqlite:///{db}",
        "TEST_PYTHON": sys.executable,
    }
    run("bash", str(COMPOSE / "setup.sh"), "1.2.3", cwd=tmp_path, env=env)
    return tmp_path, db, log, env


def test_sqlite_backup_and_restore(local_deployment):
    directory, db, log, env = local_deployment
    snapshot = directory / "snapshot.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE alembic_version(version_num TEXT)")
        conn.execute("INSERT INTO alembic_version VALUES ('test-revision')")
        conn.execute("CREATE TABLE observed(value TEXT)")
        conn.execute("INSERT INTO observed VALUES ('original')")
        conn.commit()

        run("bash", "scripts/backup-db.sh", str(snapshot), cwd=directory, env=env)
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
        with closing(sqlite3.connect(snapshot)) as saved:
            assert saved.execute("SELECT value FROM observed").fetchone() == ("original",)
        with pytest.raises(subprocess.CalledProcessError):
            run("bash", "scripts/backup-db.sh", str(snapshot), cwd=directory, env=env)

        conn.execute("UPDATE observed SET value = 'changed'")
        conn.commit()
        bad_snapshot = directory / "corrupt.sqlite3"
        bad_snapshot.write_bytes(b"invalid snapshot")
        with pytest.raises(subprocess.CalledProcessError):
            run(
                "bash",
                "scripts/restore-db.sh",
                "--replace",
                str(bad_snapshot),
                cwd=directory,
                env=env,
            )
        assert conn.execute("SELECT value FROM observed").fetchone() == ("changed",)

    run("bash", "scripts/restore-db.sh", "--replace", str(snapshot), cwd=directory, env=env)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT value FROM observed").fetchone() == ("original",)
    assert log.read_text().splitlines()[-4:] == ["pull", "stop", "run", "run"]


@pytest.mark.parametrize("revision_table", ["missing", "empty"])
def test_restore_rejects_snapshot_without_alembic_revision(local_deployment, revision_table):
    directory, db, log, env = local_deployment
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE alembic_version(version_num TEXT)")
        conn.execute("INSERT INTO alembic_version VALUES ('test-revision')")
        conn.execute("CREATE TABLE observed(value TEXT)")
        conn.execute("INSERT INTO observed VALUES ('live')")
        conn.commit()
    snapshot = directory / "no-revision.sqlite3"
    with closing(sqlite3.connect(snapshot)) as other:
        other.execute("CREATE TABLE observed(value TEXT)")
        other.execute("INSERT INTO observed VALUES ('foreign')")
        if revision_table == "empty":
            other.execute("CREATE TABLE alembic_version(version_num TEXT)")
        other.commit()
    with pytest.raises(subprocess.CalledProcessError) as failure:
        run("bash", "scripts/restore-db.sh", "--replace", str(snapshot), cwd=directory, env=env)
    assert failure.value.returncode != 0
    assert "SQLite snapshot has no Fleet migration revision." in failure.value.stderr
    assert "Traceback" not in failure.value.stderr
    assert "Restore failed. Fleet remains stopped." in failure.value.stderr
    assert "Database restored" not in failure.value.stdout
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT value FROM observed").fetchall() == [("live",)]
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("test-revision",)
        ]
    # Fleet was stopped before the snapshot was read and is not started again.
    assert log.read_text().splitlines()[-4:] == ["pull", "stop", "run", "run"]


@pytest.mark.parametrize("exit_status", ["0", "1"])
def test_update_reports_health_result(local_deployment, exit_status):
    directory, _, log, env = local_deployment
    command = ("bash", str(COMPOSE / "update.sh"))
    env = env | {"TEST_UP_EXIT": exit_status}
    if exit_status == "0":
        result = run(*command, cwd=directory, env=env)
        assert "test-image@sha256:test-digest" in result.stdout
        assert "Fleet passed /healthz." in result.stdout
    else:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            run(*command, cwd=directory, env=env)
        assert "Fleet failed to start or pass /healthz" in failure.value.stderr
    steps = ["config", "pull", "stop", "run", "run", "up"]
    assert log.read_text().splitlines() == steps + (["ps"] if exit_status == "1" else [])


@pytest.mark.parametrize("failing_step", ["pull", "stop"])
def test_update_failure_inside_compose_function_reports_error_trap(local_deployment, failing_step):
    # The ERR trap must also fire for failures inside functions such as `compose`.
    directory, _, log, env = local_deployment
    with pytest.raises(subprocess.CalledProcessError) as failure:
        run(
            "bash",
            str(COMPOSE / "update.sh"),
            cwd=directory,
            env=env | {"TEST_FAIL_ON": failing_step},
        )
    assert failure.value.stderr.count("Fleet update failed. Check docker compose ps") == 1
    assert log.read_text().splitlines()[-1] == failing_step


def test_every_document_the_deploy_branch_points_to_is_shipped():
    """The operator clones `deploy`: a `docs/X.md` named by a shipped file must be there."""
    exported = {target: source for source, target in export_mapping().items()}
    missing = []
    for target, source in exported.items():
        if source.startswith("scripts/check-deploy"):
            continue
        text = (ROOT / source).read_text()
        named = set(re.findall(r"docs/[A-Za-z0-9_-]+\.md", text))
        if target.startswith("docs/"):
            named |= {f"docs/{name}" for name in re.findall(r"\]\(([A-Za-z0-9_-]+\.md)", text)}
        missing += [f"{target} -> {name}" for name in sorted(named - exported.keys())]
    assert missing == []


def _secret_line(contents: str) -> int | None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_deploy", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no __pycache__ in scripts/
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    result: int | None = module.secret_line(contents)
    return result


def test_a_stack_reference_to_an_external_secret_is_no_secret_but_a_value_is() -> None:
    reference = 'secrets:\n  db_password: { external: true, name: "${DB_PASSWORD_SECRET}" }\n'
    assert _secret_line(reference) is None
    assert _secret_line("secrets:\n  db_password: hunter2hunter2\n") == 2
