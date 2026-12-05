"""Menu of `deploy/swarm/settings.sh` and `setup.sh` (card CA7EB431).

Both run the real scripts against the `docker` stand-in of
`test_swarm_scripts`: once with piped input (line prompts, no terminal) and
once on a pseudo terminal with a scripted `whiptail`.
"""

from __future__ import annotations

import os
import pty
import re
import select
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_swarm_scripts import BASH, NEW_IMAGE, SWARM, _append_env, _calls, stub

__all__ = ["stub"]

SECRET = "s3cret-Pass_word"
URL = "FLEET_PUBLIC_URL=https://fleet.test\n"
PROXIES = "FLEET_UI_TRUSTED_PROXIES=10.0.0.0/24\n"


def _menu(
    script: str, env: dict[str, str], lines: list[str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(SWARM / script)],
        env=env,
        input="".join(f"{line}\n" for line in lines),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _env_file(env: dict[str, str]) -> Path:
    return Path(env["FLEET_SWARM_ENV"])


def _configured(env: dict[str, str]) -> str:
    env["STUB_FRESH_SECRETS"] = "1"
    _append_env(env, "# bleibt stehen\n" + URL + PROXIES)
    return _env_file(env).read_text()


def _deployed(env: dict[str, str]) -> bool:
    log = Path(env["STUB"]) / "calls.log"
    return log.exists() and any(c.startswith("docker stack deploy") for c in _calls(env))


def _fresh(env: dict[str, str]) -> None:
    _env_file(env).unlink()
    env["STUB_NO_SERVICE"] = "1"
    env["STUB_NO_VOLUME"] = "1"
    env["STUB_FRESH_SECRETS"] = "1"


def test_settings_menu_shows_all_values_diff_and_saves_without_update(
    stub: dict[str, str],
) -> None:
    before = _configured(stub)
    result = _menu("settings.sh", stub, ["PUBLISHED_PORT", "28001", "s", "j", "n"])
    assert result.returncode == 0, result.stderr
    for name in ("Fleet-Image", "Stack-Name", "SMTP-Verschlüsselung"):
        assert name in result.stdout
    assert "https://fleet.test" in result.stdout
    assert "Veröffentlichter Port: (leer) → 28001" in result.stdout
    assert "@@" not in result.stdout
    assert "neues Docker-Secret" not in result.stdout
    assert _env_file(stub).read_text() == before + "PUBLISHED_PORT=28001\n"
    assert stat.S_IMODE(_env_file(stub).stat().st_mode) == 0o600
    assert not _deployed(stub)


def test_settings_menu_runs_update_only_after_confirmation(stub: dict[str, str]) -> None:
    _configured(stub)
    result = _menu("settings.sh", stub, ["PUBLISHED_PORT", "28001", "s", "j", "j"])
    assert result.returncode == 0, result.stderr
    assert _deployed(stub)


@pytest.mark.parametrize(
    "answers",
    [
        ["PUBLISHED_PORT", "28001", "q", "j"],
        ["PUBLISHED_PORT", "28001", "s", "n", "q", "j"],
        ["PUBLISHED_PORT", "28001"],  # input ends early
    ],
)
def test_settings_menu_writes_nothing_without_confirmation(
    stub: dict[str, str], answers: list[str]
) -> None:
    before = _configured(stub)
    _menu("settings.sh", stub, answers)
    assert _env_file(stub).read_text() == before
    assert not _deployed(stub)


def test_settings_menu_asks_again_for_an_invalid_value_and_clears_with_dash(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    _append_env(stub, "FLEET_ALERT_SMTP_HOST=smtp.test\n")
    result = _menu(
        "settings.sh",
        stub,
        ["PUBLISHED_PORT", "70000", "28002", "FLEET_ALERT_SMTP_HOST", "-", "s", "j", "n"],
    )
    assert result.returncode == 0, result.stderr
    assert "1 bis 65535" in result.stderr
    text = _env_file(stub).read_text()
    assert "PUBLISHED_PORT=28002\n" in text
    assert "FLEET_ALERT_SMTP_HOST=\n" in text


def test_settings_menu_refuses_to_save_without_required_values(stub: dict[str, str]) -> None:
    before = _env_file(stub).read_text()
    result = _menu("settings.sh", stub, ["s", "q"])
    assert "Öffentliche Adresse: Pflichtwert fehlt" in result.stdout
    assert _env_file(stub).read_text() == before


def test_settings_menu_stores_hidden_values_in_a_new_docker_secret(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    url = f"mysql+pymysql://fleet:{SECRET}@db.test:3306/fleet"
    result = _menu(
        "settings.sh",
        stub,
        ["DATABASE_URL", url, "ALERTS", "mailer", SECRET, "", "s", "j", "n"],
    )
    assert result.returncode == 0, result.stderr
    state = Path(stub["STUB"])
    assert (state / "secret_t_database_v1").read_text() == url
    assert (state / "secret_t_alerts_v1").read_text() == (
        f"FLEET_ALERT_SMTP_USER=mailer\nFLEET_ALERT_SMTP_PASSWORD={SECRET}\n"
    )
    text = _env_file(stub).read_text()
    assert "FLEET_DATABASE_SECRET=t_database_v1\n" in text
    assert "FLEET_ALERTS_SECRET=t_alerts_v1\n" in text
    assert "Secret Benachrichtigungen: totp" not in result.stdout
    assert "→ t_alerts_v1" in result.stdout
    assert "→ t_database_v1" in result.stdout
    assert "neues Docker-Secret" in result.stdout
    for output in (result.stdout, result.stderr, text, "\n".join(_calls(stub))):
        assert SECRET not in output


def test_settings_menu_creates_no_secret_when_cancelled(stub: dict[str, str]) -> None:
    _configured(stub)
    _menu("settings.sh", stub, ["ALERTS", "mailer", SECRET, "", "q", "j"])
    assert not list(Path(stub["STUB"]).glob("secret_*"))


def test_setup_menu_installs_the_chosen_values(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", NEW_IMAGE, "FLEET_STACK", "t"),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *("i", "j", "n"),
        ],
    )
    assert result.returncode == 0, result.stderr
    text = _env_file(stub).read_text()
    for line in (
        f"FLEET_IMAGE_REF={NEW_IMAGE}",
        "FLEET_STACK=t",
        "FLEET_NODE_ID=NODE1",
        "FLEET_TOTP_SECRET=t_totp_v1",
        "FLEET_ALERTS_SECRET=t_alerts_v1",
        URL.strip(),
        PROXIES.strip(),
    ):
        assert f"{line}\n" in text
    assert stat.S_IMODE(_env_file(stub).stat().st_mode) == 0o600
    assert any(c.startswith("docker volume create t_data") for c in _calls(stub))
    assert not _deployed(stub)


def test_setup_menu_installs_nothing_while_required_values_are_missing(
    stub: dict[str, str],
) -> None:
    _fresh(stub)
    result = _menu("setup.sh", stub, ["i", "q"])
    assert "Fleet-Image: Pflichtfeld" in result.stdout
    assert not _env_file(stub).exists()
    assert not any(" create " in c for c in _calls(stub))


# A scripted whiptail: each call takes the next answer from $STUB/answers
# ("rc|output") and logs its arguments.
WHIPTAIL_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB/dialogs.log"
IFS= read -r answer < "$STUB/answers" || exit 1
sed 1d "$STUB/answers" > "$STUB/answers.next"; mv "$STUB/answers.next" "$STUB/answers"
printf '%s' "${answer#*|}" >&2
exit "${answer%%|*}"
"""


def _on_terminal(script: str, env: dict[str, str]) -> int:
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover -- replaced by exec
        os.execve(BASH, [BASH, str(SWARM / script)], env)  # noqa: S606
    # poll, not select: late in a full run the descriptor is above 1024.
    watcher = select.poll()
    watcher.register(fd, select.POLLIN)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if watcher.poll(200):
            try:
                if not os.read(fd, 4096):
                    break
            except OSError:
                break
    else:
        os.kill(pid, 9)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


@pytest.mark.parametrize("tool", ["whiptail", "dialog"])
def test_settings_menu_uses_the_dialog_program_on_a_terminal(
    stub: dict[str, str], tool: str, tmp_path: Path
) -> None:
    _configured(stub)
    bin_dir = tmp_path / "bin"
    if tool == "dialog":
        # Only `dialog` available: hide a whiptail installed on this machine.
        (bin_dir / "tools").mkdir()
        for name in ("bash", "sed", "mv", "mktemp", "diff", "rm", "cat", "stty", "awk",
                     "dirname", "chmod"):
            found = next(
                Path(p) / name
                for p in os.environ["PATH"].split(":")
                if (Path(p) / name).exists()
            )
            (bin_dir / "tools" / name).symlink_to(found)
        stub["PATH"] = f"{bin_dir}:{bin_dir / 'tools'}"
    program = bin_dir / tool
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    (Path(stub["STUB"]) / "answers").write_text(
        "0|PUBLISHED_PORT\n0|28003\n0|SAVE\n0|\n1|\n"
    )
    assert _on_terminal("settings.sh", stub) == 0
    assert "PUBLISHED_PORT=28003\n" in _env_file(stub).read_text()
    dialogs = (Path(stub["STUB"]) / "dialogs.log").read_text()
    assert "--menu" in dialogs
    assert "Veröffentlichter Port: (leer) → 28003" in dialogs
    assert "@@" not in dialogs
    # The list shows German names; the internal tags stay hidden.
    assert ("--no-tags" if tool == "dialog" else "--notags") in dialogs
    ok = "--ok-label" if tool == "dialog" else "--ok-button"
    assert ok in dialogs
    # The buttons of a confirmation name what happens, not yes/no.
    yes = "--yes-label" if tool == "dialog" else "--yes-button"
    assert f"{yes} Speichern" in dialogs
    assert f"{yes} Ausrollen" in dialogs
    # With --scrolltext the real whiptail keeps the focus on the text and Enter
    # does not confirm: only a text longer than the box may scroll.
    assert "--scrolltext" not in dialogs
    assert not _deployed(stub)


def test_setup_menu_returns_to_the_menu_when_the_image_cannot_be_pulled(
    stub: dict[str, str],
) -> None:
    _fresh(stub)
    del stub["FLEET_SWARM_LOCAL_IMAGES"]  # the stand-in knows no `docker pull`
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", "1.4.0"),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *("i", "j", "q", "j"),
        ],
    )
    assert "Image nicht ladbar" in result.stdout
    assert result.stdout.count("== Erstinstallation ==") == 5
    assert not _env_file(stub).exists()
    assert not any(" create " in c for c in _calls(stub))


def test_line_prompt_names_only_the_action_of_its_menu(stub: dict[str, str]) -> None:
    _configured(stub)
    settings = _menu("settings.sh", stub, ["PUBLISHED_PORT", "28001", "s", "j", "n"])
    assert "s = speichern" in settings.stdout
    assert "installieren" not in settings.stdout
    assert settings.stdout.count("(leer) → 28001") == 1
    _fresh(stub)
    setup = _menu("setup.sh", stub, ["q"])
    assert "i = installieren" in setup.stdout
    assert "s = speichern" not in setup.stdout


def test_settings_menu_keeps_the_env_file_when_a_secret_cannot_be_created(
    stub: dict[str, str],
) -> None:
    before = _configured(stub)
    stub["STUB_SECRET_FAIL"] = "1"
    result = _menu("settings.sh", stub, ["ALERTS", "mailer", SECRET, "", "s", "j", "n"])
    assert result.returncode != 0
    assert "Gespeichert" not in result.stdout
    assert _env_file(stub).read_text() == before
    assert not _deployed(stub)
    assert not list(_env_file(stub).parent.glob("stack.env.*"))


def test_setup_menu_returns_to_the_menu_when_a_digest_cannot_be_pulled(
    stub: dict[str, str],
) -> None:
    _fresh(stub)
    del stub["FLEET_SWARM_LOCAL_IMAGES"]
    digest = "ghcr.io/magicalwig34653/thermoctl-fleet@sha256:" + "a" * 64
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", digest),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *("i", "j", "q", "j"),
        ],
    )
    assert "Image nicht ladbar" in result.stdout
    assert not any(" create " in c for c in _calls(stub))


def test_end_of_input_at_the_update_question_means_no(stub: dict[str, str]) -> None:
    _configured(stub)
    result = _menu("settings.sh", stub, ["PUBLISHED_PORT", "28001", "s", "j"])
    assert result.returncode == 0, result.stderr
    assert "nichts geändert" not in result.stderr
    assert not _deployed(stub)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("FLEET_PROXY_NETWORK", "proxy", "FLEET_PROXY_NETWORK ist gesetzt"),
        ("FLEET_DATABASE_SECRET", "t_database_v9", "Docker-Secret t_database_v9 fehlt"),
    ],
)
def test_setup_menu_checks_what_update_would_reject(
    stub: dict[str, str], key: str, value: str, message: str
) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", NEW_IMAGE, "FLEET_STACK", "t"),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *(key, value, "i", "q", "j"),
        ],
    )
    assert message in result.stdout
    assert not _env_file(stub).exists()


@pytest.mark.parametrize("script", ["settings.sh", "setup.sh"])
def test_overview_shows_german_names_instead_of_variables_and_english_entries(
    stub: dict[str, str], script: str
) -> None:
    if script == "setup.sh":
        _fresh(stub)
    else:
        _configured(stub)
    out = _menu(script, stub, ["q"]).stdout
    entries = [line for line in out.splitlines() if re.match(r" ?\d+\) ", line)]
    assert len(entries) > 10
    for raw in ("FLEET_", "PUBLISHED_PORT", "ALERTS", "DATABASE_URL", "SAVE", "INSTALL"):
        assert not [line for line in entries if raw in line.split("  ")[0]], raw
    assert re.search(r"Öffentliche Adresse +(https://fleet.test|\(fehlt, Pflicht\))", out)
    assert "SMTP-Zugang/Webhooks" in out
    assert ("Jetzt installieren" if script == "setup.sh" else "Speichern") in entries[-1]


def test_setup_menu_asks_before_it_discards_entries(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh", stub, ["FLEET_PUBLIC_URL", "https://fleet.test", "q", "n", "q", "j"]
    )
    assert result.stdout.count("Änderungen verwerfen?") == 2
    assert result.stdout.count("== Erstinstallation ==") == 3  # "no" returns to the menu
    assert "abgebrochen; nichts geändert" in result.stderr
    assert not _env_file(stub).exists()


def test_setup_menu_leaves_without_question_when_nothing_was_entered(
    stub: dict[str, str],
) -> None:
    _fresh(stub)
    result = _menu("setup.sh", stub, ["q"])
    assert "verwerfen" not in result.stdout
    assert "abgebrochen" in result.stderr


def test_setup_dialog_asks_before_it_discards_entries(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _fresh(stub)
    program = tmp_path / "bin" / "whiptail"
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    # enter a value, Esc in the menu, keep, Esc again, discard
    (Path(stub["STUB"]) / "answers").write_text(
        "0|FLEET_STACK\n0|x\n255|\n1|\n1|\n0|\n"
    )
    assert _on_terminal("setup.sh", stub) != 0
    dialogs = (Path(stub["STUB"]) / "dialogs.log").read_text()
    assert dialogs.count("Änderungen verwerfen?") == 2
    assert not _env_file(stub).exists()


@pytest.mark.parametrize(
    ("missing", "message"),
    [("STUB_NO_SERVICE", "Der Stack läuft bereits"), ("STUB_NO_VOLUME", "TOTP-Secret")],
)
def test_setup_menu_keeps_the_entries_when_the_stack_or_volume_is_in_the_way(
    stub: dict[str, str], missing: str, message: str
) -> None:
    _fresh(stub)
    del stub[missing]  # the service resp. the data volume exists
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", NEW_IMAGE, "FLEET_STACK", "t"),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *("i", "q", "j"),
        ],
    )
    assert "Installation noch nicht möglich" in result.stdout
    assert message in result.stdout
    assert not any(" create " in c for c in _calls(stub))


def test_setup_summary_has_no_gaps_for_empty_values(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [
            *("FLEET_IMAGE_REF", NEW_IMAGE, "FLEET_STACK", "t"),
            *("FLEET_PUBLIC_URL", "https://fleet.test"),
            *("FLEET_UI_TRUSTED_PROXIES", "10.0.0.0/24"),
            *("FLEET_ALERT_SMTP_TLS_MODE", "implicit", "i", "n", "q", "j"),
        ],
    )
    summary = result.stdout.split("== Jetzt installieren ==\n")[1]
    values = summary.split("\n\nMit diesen Werten")[0].splitlines()
    assert len(values) == 5, values
    assert all(values)


def test_long_confirmation_with_blank_lines_can_be_scrolled(
    stub: dict[str, str], tmp_path: Path
) -> None:
    # 15 lines, 8 of them text: on 80x24 only 14 fit, blank ones count too.
    program = tmp_path / "bin" / "whiptail"
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    (Path(stub["STUB"]) / "answers").write_text("0|\n")
    script = (
        f'env_file=x; source "{SWARM}/menu.sh"; MENU_TOOL="{program}"; '
        "ui_msg t $'a\\n\\nb\\n\\nc\\n\\nd\\n\\ne\\n\\nf\\n\\ng\\n\\nh'"
    )
    subprocess.run([BASH, "-c", script], env=stub, check=True, timeout=60)  # noqa: S603
    assert "--scrolltext" in (Path(stub["STUB"]) / "dialogs.log").read_text()
