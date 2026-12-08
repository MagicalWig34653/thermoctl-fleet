"""The Swarm files against Todolino's deploy template (card CE966788).

CI cannot read the template repository, so what has to match is written down here. With
`TODOLINO_DIR=<checkout>` the list itself is compared with its `origin/deploy` branch.
Only names, image, port and project variables may differ; each deviation is reasoned in the file.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

FILES = [
    *(f"deploy/swarm/{n}.sh" for n in
      ("setup", "settings", "update", "changes", "lock", "healthcheck")),
    "deploy/swarm/stack.yaml",
    "scripts/swarm-deploy.sh",
]
OPTIONS = {
    "deploy/swarm/setup.sh": [
        "--env-file", "--answers-file", "--non-interactive", "--reconfigure", "--stack", "--tag",
        "--swarm-init", "--skip-checks", "--no-deploy", "--dry-run", "--yes",
    ],
    "deploy/swarm/update.sh": [
        "--env-file", "--tag", "--stack", "--dry-run", "--force", "--yes",
    ],
    "deploy/swarm/settings.sh": [
        "--env", "--list", "--get", "--set", "--unset", "--info", "--secret-file", "--check",
    ],
}
# Template options left out, each only with its reason in the file header.
LEFT_OUT = {"deploy/swarm/settings.sh": {"--generate": "kein --generate"}}
# Template name -> ours (stack and image tag carry the project name).
ENV_KEYS = {
    "TODO_STACK": "FLEET_STACK",
    "TODO_IMAGE_TAG": "FLEET_IMAGE_TAG",
    "BACKEND_PORT": "PUBLISHED_PORT",  # the name existing installations already have
    "DB_HOST": "DB_HOST",
    "DB_PORT": "DB_PORT",
    "DB_NAME": "DB_NAME",
    "DB_USER": "DB_USER",
    "DB_PASSWORD_SECRET": "DB_PASSWORD_SECRET",
}
# Only passwords and keys are secrets: never an address or a database URL.
SECRET_TARGETS = {"fleet_totp_key", "fleet_alerts", "db_password"}


@pytest.mark.parametrize("path", FILES)
def test_the_file_is_at_the_template_path_and_names_its_template(path: str) -> None:
    head = (ROOT / path).read_text()[:3000]
    assert "Todolino" in head, f"{path}: no statement about the template"


@pytest.mark.parametrize("path", OPTIONS)
def test_the_script_has_the_options_of_the_template(path: str) -> None:
    text = (ROOT / path).read_text()
    for option in OPTIONS[path]:
        assert re.search(rf"^\s*[^#\n]*{option}[|)=]", text, re.MULTILINE), f"{path}: {option}"


@pytest.mark.parametrize("path", LEFT_OUT)
def test_a_left_out_option_has_its_reason_in_the_file(path: str) -> None:
    text = (ROOT / path).read_text()
    for reason in LEFT_OUT[path].values():
        assert reason in text


def test_the_env_file_has_the_template_keys() -> None:
    swarm = (ROOT / ".env.example").read_text().split("# --- swarm ---", 1)[1].split("# --- ", 1)[0]
    for key in ENV_KEYS.values():
        assert re.search(rf"^{key}=", swarm, re.MULTILINE), key
    assert not re.search(r"^(FLEET_)?DATABASE_URL=|^FLEET_DATABASE_SECRET=", swarm, re.MULTILINE)


def test_only_passwords_and_keys_are_secrets() -> None:
    stack = yaml.safe_load((ROOT / "deploy/swarm/stack.yaml").read_text())
    for service in stack["services"].values():
        assert {s["target"] for s in service["secrets"]} <= SECRET_TARGETS


@pytest.mark.skipif(not os.environ.get("TODOLINO_DIR"), reason="needs a Todolino checkout")
def test_the_list_above_matches_the_real_template() -> None:
    def show(path: str) -> str:
        return subprocess.run(  # noqa: S603 -- fixed argument list
            ["git", "-C", os.environ["TODOLINO_DIR"], "show", f"origin/deploy:{path}"],  # noqa: S607
            capture_output=True, text=True, check=True,
        ).stdout

    for path in FILES:
        assert show(path), path
    for path, options in OPTIONS.items():
        usage = show(path).split("set -", 1)[0]
        offered = set(re.findall(r"^#\s+(--[a-z-]+)", usage, re.MULTILINE))
        left_out = set(LEFT_OUT.get(path, {}))
        assert offered - set(options) - left_out <= {"--help"}, f"{path}: template has more"
    used = show("deploy/swarm/setup.sh") + show("deploy/swarm/stack.yaml")
    for key in ENV_KEYS:
        assert re.search(rf"\b{key}\b", used), key
