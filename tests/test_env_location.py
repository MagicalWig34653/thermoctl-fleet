"""`.env` in the project folder like Todolino/Timetrack (card 42E0A609).

Server rulebook (orchestrator `docs/regelwerk-server-projekte.md`, F5):
ENV-WURZEL -- `.env.example` in the repository root, `.env` in the root of
the deploy checkout; ENV-ORT -- no env templates in subfolders and no script
that reads `stack.env` as its settings; COMPOSE (F4) -- Compose reads the
same root `.env`. The one-release fallback to the old files (section 11) has
expired (card A02FDB10): they are not read any more, and a script that finds
only the old file stops and names the `mv` command.

The scripts run from a copy of `deploy/` and `scripts/` in a temporary
directory, so the root `.env` of the test is the copy's root, never the
real checkout's.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_swarm_scripts import DOCKER_STUB

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash") or "/bin/bash"
SWARM_MOVE = "mv deploy/swarm/stack.env .env"
COMPOSE_MOVE = "mv deploy/compose/.env .env"

# Same patterns as the rulebook checker (`tools/regelwerk_pruefen.py`, ENV-ORT).
ENV_FILE_PATTERN = re.compile(r"(^|/)(\.env(\.[\w-]+)?|[\w.-]+\.env(\.example)?)$")
READS_STACK_ENV = re.compile(r"(?m)^[^#\n]*(ENV_?FILE|env_file)\S*=\S*stack\.env")


def _tracked() -> list[str]:
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [shutil.which("git") or "git", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def _block(name: str) -> list[str]:
    """Uncommented `KEY=value` lines of one block of the root template."""
    text = (ROOT / ".env.example").read_text()
    match = re.search(rf"^# --- {name} ---\n(.*?)(?=^# --- |\Z)", text, re.M | re.S)
    assert match, f"block {name} missing in .env.example"
    return [line for line in match[1].splitlines() if line and not line.startswith("#")]


# ---------------------------------------------------------------------------
# Static checks: where the template lives, what the scripts are called
# ---------------------------------------------------------------------------


def test_env_example_lives_in_the_repository_root() -> None:
    assert (ROOT / ".env.example").is_file()
    assert ".env.example" in _tracked()


def test_no_env_template_in_a_subfolder() -> None:
    misplaced = [
        name
        for name in _tracked()
        if "/" in name
        and ENV_FILE_PATTERN.search(name)
        and not name.startswith(("tests/", "e2e/", "test/"))
    ]
    assert misplaced == []


def test_no_deploy_script_reads_stack_env_as_its_settings() -> None:
    scripts = [*ROOT.glob("deploy/**/*.sh"), *ROOT.glob("scripts/*.sh")]
    assert scripts
    assert [path.name for path in scripts if READS_STACK_ENV.search(path.read_text())] == []


def test_script_names_match_todolino_and_timetrack() -> None:
    for name in ("setup.sh", "settings.sh", "update.sh", "healthcheck.sh"):
        assert (ROOT / "deploy/swarm" / name).is_file(), name
    for name in ("setup.sh", "settings.sh", "update.sh"):
        assert (ROOT / "deploy/compose" / name).is_file(), name


def test_swarm_block_contains_only_keys_the_swarm_scripts_accept() -> None:
    table = (ROOT / "deploy/swarm/config-extra.tsv").read_text()
    accepted = {line.split("\t", 1)[0] for line in table.splitlines() if not line.startswith("#")}
    keys = {line.split("=", 1)[0] for line in _block("swarm")}
    assert {"FLEET_IMAGE_TAG", "FLEET_STACK", "PUBLISHED_PORT"} <= keys <= accepted


def test_compose_block_feeds_the_container() -> None:
    """Only the start value is an active line; setup.sh fills the commented ones."""
    active = {line.split("=", 1)[0] for line in _block("compose")}
    assert active == {"FLEET_IMAGE_TAG"}
    text = (ROOT / ".env.example").read_text().split("# --- compose ---", 1)[1]
    text = text.split("# --- test ---", 1)[0]
    for key in ("FLEET_DATABASE_URL", "FLEET_TOTP_KEY"):
        assert f"\n# {key}=" in text
    assert "FLEET_STACK=" not in text


def test_compose_file_reads_the_root_env() -> None:
    import yaml

    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    assert compose["services"]["fleet"]["env_file"] == "../../.env"


# ---------------------------------------------------------------------------
# Swarm scripts in a copied checkout
# ---------------------------------------------------------------------------


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "srv"
    for part in ("deploy", "scripts"):
        shutil.copytree(ROOT / part, root / part)
    shutil.copy2(ROOT / ".env.example", root / ".env.example")
    return root


@pytest.fixture
def swarm_env(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "stub"
    bin_dir = tmp_path / "bin"
    state.mkdir()
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(DOCKER_STUB)
    docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    return env | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB": str(state),
        "STUB_OLD_REVISION": "old",
        "FLEET_SWARM_LOCAL_IMAGES": "1",
        "SETUP_DB_HOST": "",
    }


SWARM_SETTINGS = (
    "FLEET_IMAGE_REF=fleet-new:1\nFLEET_STACK=t\nFLEET_NODE_ID=NODE1\n"
    "FLEET_TOTP_SECRET=totp\nFLEET_ALERTS_SECRET=alerts\n"
    "FLEET_PUBLIC_URL=https://fleet.test\nFLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n"
)


def _swarm(
    root: Path, env: dict[str, str], script: str, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(root / "deploy/swarm" / script), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_swarm_setup_writes_the_root_env(checkout: Path, swarm_env: dict[str, str]) -> None:
    swarm_env["STUB_NO_SERVICE"] = "1"
    result = _swarm(checkout, swarm_env, "setup.sh", "fleet-new:1", "t")
    assert result.returncode == 0, result.stderr
    env = checkout / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    text = env.read_text()
    assert "FLEET_STACK=t\n" in text
    assert "FLEET_DATABASE_URL" not in text  # only the swarm block
    assert not (checkout / "deploy/swarm/stack.env").exists()
    assert str(env) in result.stdout


def test_swarm_scripts_read_the_root_env(checkout: Path, swarm_env: dict[str, str]) -> None:
    (checkout / ".env").write_text(SWARM_SETTINGS)
    result = _swarm(checkout, swarm_env, "settings.sh", "--check")
    assert result.returncode == 0, result.stderr
    assert "stack.env" not in result.stderr


@pytest.mark.parametrize(
    "call",
    [("settings.sh", "--check"), ("update.sh", "--yes"), ("healthcheck.sh",)],
    ids=lambda call: call[0],
)
def test_swarm_stops_with_the_move_command_when_only_the_old_stack_env_exists(
    checkout: Path, swarm_env: dict[str, str], call: tuple[str, ...]
) -> None:
    old = checkout / "deploy/swarm/stack.env"
    old.write_text(SWARM_SETTINGS)
    result = _swarm(checkout, swarm_env, *call)
    assert result.returncode != 0
    assert SWARM_MOVE in result.stderr
    assert not (checkout / ".env").exists()
    assert old.read_text() == SWARM_SETTINGS


def test_swarm_stops_on_a_dangling_old_stack_env_link(
    checkout: Path, swarm_env: dict[str, str]
) -> None:
    (checkout / "deploy/swarm/stack.env").symlink_to(checkout / "not-mounted")
    swarm_env["STUB_NO_SERVICE"] = "1"
    result = _swarm(checkout, swarm_env, "setup.sh", "fleet-new:1", "t")
    assert result.returncode != 0
    assert SWARM_MOVE in result.stderr
    assert not (checkout / ".env").exists()


def test_swarm_stops_when_both_files_exist(checkout: Path, swarm_env: dict[str, str]) -> None:
    (checkout / ".env").write_text(SWARM_SETTINGS)
    (checkout / "deploy/swarm/stack.env").write_text(SWARM_SETTINGS)
    result = _swarm(checkout, swarm_env, "settings.sh", "--check")
    assert result.returncode != 0
    assert "deploy/swarm/stack.env" in result.stderr
    assert ".env" in result.stderr


def test_swarm_setup_keeps_an_old_stack_env(checkout: Path, swarm_env: dict[str, str]) -> None:
    (checkout / "deploy/swarm/stack.env").write_text(SWARM_SETTINGS)
    result = _swarm(checkout, swarm_env, "setup.sh", "fleet-new:1", "t")
    assert result.returncode != 0
    assert not (checkout / ".env").exists()
    assert SWARM_MOVE in result.stderr


# ---------------------------------------------------------------------------
# Compose scripts in a copied checkout
# ---------------------------------------------------------------------------

# Records the env file Compose is given.
COMPOSE_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$3" >> "$STUB/compose.log"
"""


@pytest.fixture
def compose_env(tmp_path: Path) -> dict[str, str]:
    state = tmp_path / "cstub"
    bin_dir = tmp_path / "cbin"
    state.mkdir()
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(COMPOSE_STUB)
    docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    return env | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB": str(state)}


def _compose_call(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "-c", "source scripts/db-common.sh && compose config"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_compose_setup_writes_the_root_env(checkout: Path, compose_env: dict[str, str]) -> None:
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "deploy/compose/setup.sh", "1.2.3"],
        cwd=checkout,
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    text = (checkout / ".env").read_text()
    assert "FLEET_IMAGE_TAG=1.2.3\n" in text
    assert "\nFLEET_DATABASE_URL=sqlite:////data/fleet.sqlite3\n" in text
    assert "\nFLEET_TOTP_KEY=" in text
    assert "FLEET_STACK" not in text  # only the compose block
    assert not (checkout / "deploy/compose/.env").exists()


def test_compose_reads_the_root_env(checkout: Path, compose_env: dict[str, str]) -> None:
    (checkout / ".env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    result = _compose_call(checkout, compose_env)
    assert result.returncode == 0, result.stderr
    env = str((checkout / ".env").resolve())
    assert (Path(compose_env["STUB"]) / "compose.log").read_text() == f"{env}\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    "command",
    [
        "source scripts/db-common.sh && compose config",
        "bash deploy/compose/update.sh",
        "bash deploy/compose/settings.sh --check",
    ],
    ids=["db-common", "update", "settings"],
)
def test_compose_stops_with_the_move_command_when_only_the_old_env_exists(
    checkout: Path, compose_env: dict[str, str], command: str
) -> None:
    old = checkout / "deploy/compose/.env"
    old.write_text("FLEET_IMAGE_TAG=1.2.3\n")
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "-c", command],
        cwd=checkout,
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    assert COMPOSE_MOVE in result.stderr
    assert not (checkout / ".env").exists()
    assert old.read_text() == "FLEET_IMAGE_TAG=1.2.3\n"
    assert not (Path(compose_env["STUB"]) / "compose.log").exists()


def test_compose_stops_when_both_files_exist(checkout: Path, compose_env: dict[str, str]) -> None:
    (checkout / ".env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    (checkout / "deploy/compose/.env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    result = _compose_call(checkout, compose_env)
    assert result.returncode != 0
    assert "deploy/compose/.env" in result.stderr
    assert not (Path(compose_env["STUB"]) / "compose.log").exists()


def test_compose_setup_keeps_an_old_env(checkout: Path, compose_env: dict[str, str]) -> None:
    (checkout / "deploy/compose/.env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "deploy/compose/setup.sh", "1.2.4"],
        cwd=checkout,
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (checkout / ".env").exists()
    assert COMPOSE_MOVE in result.stderr


def test_rulebook_compose_command_renders_from_the_project_folder(
    checkout: Path,
) -> None:
    """`docker compose --env-file .env -f deploy/compose/compose.yaml` (rulebook F4)."""
    if not shutil.which("docker"):
        pytest.skip("Docker CLI unavailable")
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    if subprocess.run(  # noqa: S603 -- fixed argument list
        [shutil.which("docker") or "docker", "compose", "version"],
        capture_output=True,
        check=False,
    ).returncode:
        pytest.skip("Docker Compose unavailable")
    subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "deploy/compose/setup.sh", "1.2.3"], cwd=checkout, env=env, check=True
    )
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [
            shutil.which("docker") or "docker",
            "compose",
            "--env-file",
            ".env",
            "-f",
            "deploy/compose/compose.yaml",
            "config",
            "--format",
            "json",
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert '"FLEET_IMAGE_TAG": "1.2.3"' in result.stdout


def test_swarm_admin_ignores_compose_files(checkout: Path, compose_env: dict[str, str]) -> None:
    """Sourcing db-common.sh alone (as deploy/swarm/admin.sh does) resolves nothing."""
    (checkout / ".env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    (checkout / "deploy/compose/.env").write_text("FLEET_IMAGE_TAG=1.2.3\n")
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "-c", "set -e; source scripts/db-common.sh; echo sourced"],
        cwd=checkout,
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "sourced\n"
    assert result.stderr == ""


# ---------------------------------------------------------------------------
# Next free secret name (card A02FDB10): one implementation, sec_next_name
# ---------------------------------------------------------------------------


def test_the_next_free_secret_name_is_computed_in_one_place() -> None:
    scripts = [*ROOT.glob("deploy/**/*.sh"), *ROOT.glob("scripts/*.sh")]
    numbering = re.compile(r"(?m)^[^#\n]*_v\$")
    assert [p.name for p in scripts if numbering.search(p.read_text())] == ["secrets.sh"]
    assert [p.name for p in scripts if "free_secret_name" in p.read_text()] == []


@pytest.mark.parametrize(
    ("taken", "name"),
    [
        ([], "thermoctl_fleet_db_password"),
        (["thermoctl_fleet_db_password"], "thermoctl_fleet_db_password_v2"),
        (
            ["thermoctl_fleet_db_password", "thermoctl_fleet_db_password_v2"],
            "thermoctl_fleet_db_password_v3",
        ),
        (["thermoctl_fleet_db_password_v2"], "thermoctl_fleet_db_password"),
    ],
    ids=["free", "taken", "v2-taken", "only-v2-taken"],
)
def test_free_db_secret_name(tmp_path: Path, taken: list[str], name: str) -> None:
    # `docker secret inspect NAME` succeeds for the taken names only.
    docker = tmp_path / "docker"
    docker.write_text('#!/usr/bin/env bash\ngrep -qxF -- "$3" "$TAKEN"\n')
    docker.chmod(0o755)
    (tmp_path / "taken").write_text("".join(f"{entry}\n" for entry in taken))
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, "-c", "source deploy/swarm/lib.sh && free_db_secret_name"],
        cwd=ROOT,
        env=os.environ
        | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "TAKEN": str(tmp_path / "taken"),
            "FLEET_STACK": "fleet",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == name
