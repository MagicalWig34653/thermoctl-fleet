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
        "--env", "--list", "--get", "--set", "--unset", "--info", "--generate", "--secret",
        "--check",
    ],
}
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
SECRET_TARGETS = {"fleet_totp_key", "fleet_totp_key_previous", "fleet_alerts", "db_password"}
# Rollout behaviour of the served service, as in the template. `order` is the one deviation
# (one replica with a local volume), reasoned in the file header.
RUNTIME = {
    "healthcheck": {"interval": "5s", "timeout": "5s", "retries": 12, "start_period": "20s"},
    "update_config": {"parallelism": 1, "delay": "5s", "order": "stop-first", "monitor": "60s",
                      "failure_action": "rollback"},
    "rollback_config": {"parallelism": 1, "order": "stop-first"},
    "restart_policy": {"condition": "on-failure", "delay": "5s"},
    "networks": ["internal"],
    "network_definitions": {"internal": {"driver": "overlay", "attachable": True}},
}


# Parts of the template that Fleet deliberately does not have. The rulebook check accepts each only
# with a line "Abweichung RULE[item]: reason" (card 05092D65).
LEFT_OUT = [
    "ADR",
    *(f"VORLAGE-DATEI[deploy/swarm/stack.{n}.yaml]" for n in
      ("anthropic", "github", "mail", "openai", "pinned", "push", "s3", "settings-previous",
       "settings")),
    "VORLAGE-DATEI[docs/GITHUB-APP-EINRICHTUNG.md]",
    *(f"VORLAGE-SECRET[{n}]" for n in
      ("anthropic_key", "github_app_key", "github_app_client_secret", "smtp_password",
       "openai_key", "apns_key", "s3_access_key", "s3_secret_key", "settings_key_previous",
       "settings_key")),
]


def test_every_part_of_the_template_that_is_left_out_has_a_reason() -> None:
    text = "".join((ROOT / p).read_text()
                   for p in ("deploy/swarm/stack.yaml", "docs/entscheidungen.md"))
    found = re.findall(r"Abweichung ([A-Z0-9-]+(?:\[[^\]\n]+\])?):[ \t]*([^\n]*)", text)
    reasons = {key: reason.strip() for key, reason in found}
    assert not [key for key in LEFT_OUT if len(reasons.get(key, "")) < 8]


def runtime_values(stack_yaml: str, name: str) -> dict[str, object]:
    stack = yaml.safe_load(stack_yaml)
    service = stack["services"][name]
    return {
        "healthcheck": {k: v for k, v in service["healthcheck"].items() if k != "test"},
        **{k: service["deploy"][k] for k in ("update_config", "rollback_config", "restart_policy")},
        "networks": service.get("networks"),
        "network_definitions": stack.get("networks"),
    }


@pytest.mark.parametrize("path", FILES)
def test_the_file_is_at_the_template_path_and_names_its_template(path: str) -> None:
    head = (ROOT / path).read_text()[:3000]
    assert "Todolino" in head, f"{path}: no statement about the template"


@pytest.mark.parametrize("path", OPTIONS)
def test_the_script_has_the_options_of_the_template(path: str) -> None:
    text = (ROOT / path).read_text()
    for option in OPTIONS[path]:
        assert re.search(rf"^\s*[^#\n]*{option}[|)=]", text, re.MULTILINE), f"{path}: {option}"


def test_the_env_file_has_the_template_keys() -> None:
    swarm = (ROOT / ".env.example").read_text().split("# --- swarm ---", 1)[1].split("# --- ", 1)[0]
    for key in ENV_KEYS.values():
        # Commented: setup.sh writes it, nobody has to fix it before the first start.
        assert re.search(rf"^(# )?{key}=", swarm, re.MULTILINE), key
    assert not re.search(r"^(FLEET_)?DATABASE_URL=|^FLEET_DATABASE_SECRET=", swarm, re.MULTILINE)


def test_only_passwords_and_keys_are_secrets() -> None:
    stack = yaml.safe_load((ROOT / "deploy/swarm/stack.yaml").read_text())
    for service in stack["services"].values():
        assert {s["target"] for s in service["secrets"]} <= SECRET_TARGETS


def test_the_stack_rolls_out_like_the_template() -> None:
    text = (ROOT / "deploy/swarm/stack.yaml").read_text()
    assert runtime_values(text, "fleet") == RUNTIME
    assert yaml.safe_load(text)["services"]["migrate"]["networks"] == RUNTIME["networks"]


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
        assert offered - set(options) <= {"--help"}, f"{path}: template has more"
    used = show("deploy/swarm/setup.sh") + show("deploy/swarm/stack.yaml")
    for key in ENV_KEYS:
        assert re.search(rf"\b{key}\b", used), key
    template = runtime_values(show("deploy/swarm/stack.yaml"), "backend")
    expected = {**RUNTIME, "update_config": {**RUNTIME["update_config"], "order": "start-first"}}
    assert template == expected
