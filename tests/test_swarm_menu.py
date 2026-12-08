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


def _in(category: str, *answers: str) -> list[str]:
    """Open a category, enter the answers there, go back to the main menu."""
    return [category, *answers, "q"]


SETUP_VALUES = [
    *_in("GRUND", "FLEET_IMAGE_REF", NEW_IMAGE, "FLEET_STACK", "t"),
    *_in(
        "NETZ",
        "FLEET_PUBLIC_URL",
        URL.split("=")[1].strip(),
        "FLEET_UI_TRUSTED_PROXIES",
        "10.0.0.0/24",
    ),
]
CATEGORY_OF = {"FLEET_PROXY_NETWORK": "NETZ", "DB_HOST": "DATEN"}
# "Jetzt installieren" without a database server: confirm SQLite, then the summary.
SQLITE = ("i", "j", "j")


def _menu(script: str, env: dict[str, str], lines: list[str]) -> subprocess.CompletedProcess[str]:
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
    result = _menu(
        "settings.sh",
        stub,
        [
            *_in("GRUND"),
            *_in("ALARM"),
            *_in("NETZ", "PUBLISHED_PORT", "28001"),
            *("s", "j", "n"),
        ],
    )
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
    result = _menu("settings.sh", stub, [*_in("NETZ", "PUBLISHED_PORT", "28001"), "s", "j", "j"])
    assert result.returncode == 0, result.stderr
    assert _deployed(stub)


@pytest.mark.parametrize(
    "answers",
    [
        [*_in("NETZ", "PUBLISHED_PORT", "28001"), "q", "j"],
        [*_in("NETZ", "PUBLISHED_PORT", "28001"), "s", "n", "q", "j"],
        ["NETZ", "PUBLISHED_PORT", "28001"],  # input ends early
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
        [
            *_in("NETZ", "PUBLISHED_PORT", "70000", "28002"),
            *_in("ALARM", "FLEET_ALERT_SMTP_HOST", "-"),
            *("s", "j", "n"),
        ],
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
    result = _menu(
        "settings.sh",
        stub,
        [
            *_in("DATEN", "DB_HOST", "db.test", "DB_PASSWORD", SECRET),
            *_in("ALARM", "ALERTS", "mailer", SECRET, ""),
            *("s", "j", "n"),
        ],
    )
    assert result.returncode == 0, result.stderr
    state = Path(stub["STUB"])
    assert (state / "secret_t_db_password_v1").read_text() == SECRET
    assert (state / "secret_t_alerts_v1").read_text() == (
        f"FLEET_ALERT_SMTP_USER=mailer\nFLEET_ALERT_SMTP_PASSWORD={SECRET}\n"
    )
    text = _env_file(stub).read_text()
    assert "DB_HOST=db.test\n" in text
    assert "DB_PASSWORD_SECRET=t_db_password_v1\n" in text
    assert "FLEET_ALERTS_SECRET=t_alerts_v1\n" in text
    assert "Secret Benachrichtigungen: totp" not in result.stdout
    assert "→ t_alerts_v1" in result.stdout
    assert "→ t_db_password_v1" in result.stdout
    assert "neues Docker-Secret" in result.stdout
    for output in (result.stdout, result.stderr, text, "\n".join(_calls(stub))):
        assert SECRET not in output


def test_settings_menu_creates_no_secret_when_cancelled(stub: dict[str, str]) -> None:
    _configured(stub)
    _menu("settings.sh", stub, [*_in("ALARM", "ALERTS", "mailer", SECRET, ""), "q", "j"])
    assert not list(Path(stub["STUB"]).glob("secret_*"))


def test_setup_menu_installs_the_chosen_values(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [
            *SETUP_VALUES,
            *SQLITE,
            "n",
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


def test_setup_menu_installs_with_mariadb_after_trying_the_password(
    stub: dict[str, str],
) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [*SETUP_VALUES, *_in("DATEN", "DB_HOST", "db.test", "DB_PASSWORD", SECRET), "i", "j", "n"],
    )
    assert result.returncode == 0, result.stderr
    text = _env_file(stub).read_text()
    for line in ("DB_HOST=db.test", "DB_PORT=3306", "DB_NAME=fleet", "DB_USER=fleet",
                 "DB_PASSWORD_SECRET=t_db_password_v1"):
        assert f"\n{line}\n" in text
    assert (Path(stub["STUB"]) / "secret_t_db_password_v1").read_text() == SECRET
    assert "RUN db host=db.test port=3306 name=fleet user=fleet database-prepare" in _calls(stub)
    assert SECRET not in result.stdout + result.stderr + text


def test_setup_menu_asks_before_it_settles_for_sqlite(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu("setup.sh", stub, [*SETUP_VALUES, "i", "n", "q", "j"])
    assert "SQLite im Datenvolume nutzen?" in result.stdout
    assert not _env_file(stub).exists()


@pytest.mark.parametrize("script", ["setup.sh", "settings.sh"])
def test_menu_saves_nothing_while_the_database_refuses(stub: dict[str, str], script: str) -> None:
    if script == "setup.sh":
        _fresh(stub)
        before = None
        values, finish = SETUP_VALUES, ["i", "j", "q", "j"]
    else:
        before = _configured(stub)
        values, finish = [], ["s", "j", "q", "j"]
    result = _menu(
        script,
        stub | {"STUB_DB_FAIL": "1"},
        [*values, *_in("DATEN", "DB_HOST", "db.test", "DB_PASSWORD", SECRET), *finish],
    )
    assert "Datenbank nicht nutzbar" in result.stdout
    assert (_env_file(stub).read_text() if _env_file(stub).exists() else None) == before
    assert not list(Path(stub["STUB"]).glob("secret_*"))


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
        for name in (
            "bash",
            "sed",
            "mv",
            "mktemp",
            "diff",
            "rm",
            "cat",
            "stty",
            "awk",
            "dirname",
            "chmod",
        ):
            found = next(
                Path(p) / name for p in os.environ["PATH"].split(":") if (Path(p) / name).exists()
            )
            (bin_dir / "tools" / name).symlink_to(found)
        stub["PATH"] = f"{bin_dir}:{bin_dir / 'tools'}"
    program = bin_dir / tool
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    (Path(stub["STUB"]) / "answers").write_text(
        "0|NETZ\n0|PUBLISHED_PORT\n0|28003\n1|\n0|SAVE\n0|\n1|\n"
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
            *_in("GRUND", "FLEET_IMAGE_REF", "1.4.0"),
            *_in(
                "NETZ",
                "FLEET_PUBLIC_URL",
                "https://fleet.test",
                "FLEET_UI_TRUSTED_PROXIES",
                "10.0.0.0/24",
            ),
            *SQLITE,
            *("q", "j"),
        ],
    )
    assert "Image nicht ladbar" in result.stdout
    assert result.stdout.count("== Erstinstallation ==") == 4
    assert not _env_file(stub).exists()
    assert not any(" create " in c for c in _calls(stub))


def test_line_prompt_names_only_the_action_of_its_menu(stub: dict[str, str]) -> None:
    _configured(stub)
    settings = _menu("settings.sh", stub, [*_in("NETZ", "PUBLISHED_PORT", "28001"), "s", "j", "n"])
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
    result = _menu(
        "settings.sh", stub, [*_in("ALARM", "ALERTS", "mailer", SECRET, ""), "s", "j", "n"]
    )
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
            *_in("GRUND", "FLEET_IMAGE_REF", digest),
            *_in(
                "NETZ",
                "FLEET_PUBLIC_URL",
                "https://fleet.test",
                "FLEET_UI_TRUSTED_PROXIES",
                "10.0.0.0/24",
            ),
            *SQLITE,
            *("q", "j"),
        ],
    )
    assert "Image nicht ladbar" in result.stdout
    assert not any(" create " in c for c in _calls(stub))


def test_end_of_input_at_the_update_question_means_no(stub: dict[str, str]) -> None:
    _configured(stub)
    result = _menu("settings.sh", stub, [*_in("NETZ", "PUBLISHED_PORT", "28001"), "s", "j"])
    assert result.returncode == 0, result.stderr
    assert "nichts geändert" not in result.stderr
    assert not _deployed(stub)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("FLEET_PROXY_NETWORK", "proxy", "FLEET_PROXY_NETWORK ist gesetzt"),
        ("DB_HOST", "db.test", "DB-Passwort: Pflichtwert fehlt"),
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
            *SETUP_VALUES,
            *_in(CATEGORY_OF[key], key, value),
            *("i", "q", "j"),
        ],
    )
    assert message in result.stdout
    assert not _env_file(stub).exists()


@pytest.mark.parametrize("script", ["settings.sh", "setup.sh"])
def test_main_menu_has_search_and_categories_with_german_names(
    stub: dict[str, str], script: str
) -> None:
    if script == "setup.sh":
        _fresh(stub)
    else:
        _configured(stub)
    out = _menu(script, stub, ["q"]).stdout
    entries = [line for line in out.splitlines() if re.match(r" ?\d+\) ", line)]
    assert len(entries) == 7, entries
    assert "Suchen" in entries[0]
    for name in (
        "Grunddaten",
        "Netz und Adresse",
        "Anmeldung (Passkey)",
        "Alarm-Mails und Webhooks",
        "Datenbank und Secrets",
    ):
        assert any(name in line for line in entries), name
    for raw in ("FLEET_", "PUBLISHED_PORT", "ALERTS", "SEARCH", "SAVE", "INSTALL", "NETZ"):
        assert not [line for line in entries if raw in line], raw
    assert ("Jetzt installieren" if script == "setup.sh" else "Speichern") in entries[-1]
    # single settings only show up inside their category
    assert "Veröffentlichter Port" not in out


def test_main_menu_counts_the_missing_required_values(stub: dict[str, str]) -> None:
    _fresh(stub)
    out = _menu("setup.sh", stub, ["q"]).stdout
    assert re.search(r"Grunddaten +3 Werte, 1 Pflichtwert fehlt", out)  # image
    assert re.search(r"Netz und Adresse +5 Werte, 2 Pflichtwerte fehlen", out)
    assert re.search(r"Anmeldung \(Passkey\) +3 Werte\n", out)


def test_category_lists_only_its_settings_with_the_current_values(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, ["NETZ", "q", "q"]).stdout
    shown = out.split("== Netz und Adresse ==")[1]
    assert re.search(r"Öffentliche Adresse +https://fleet.test", shown)
    assert "Veröffentlichter Port" in shown
    assert "SMTP-Server" not in shown
    assert "Nummer (q = zurück): " in shown


def test_alerts_and_database_live_in_their_categories(stub: dict[str, str]) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, ["ALARM", "q", "DATEN", "q", "q"]).stdout
    alarm, daten = out.split("== Alarm-Mails und Webhooks ==")[1].split("== Datenbank")
    assert "SMTP-Zugang/Webhooks" in alarm
    for name in ("DB-Server", "DB-Port", "Datenbankname", "DB-Benutzer", "DB-Passwort"):
        assert name in daten
        assert name not in alarm


def test_edit_prompt_describes_the_setting_and_names_the_variable(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, [*_in("NETZ", "PUBLISHED_PORT", "")]).stdout
    prompt = out.split("== Netz und Adresse ==")[1].split("Veröffentlichter Port [")[0]
    assert "Firewall" in prompt  # what it is for, not only the format
    assert "In ./.env: PUBLISHED_PORT" in prompt


@pytest.mark.parametrize(
    ("term", "found", "not_found"),
    [
        ("firewall", "Veröffentlichter Port", "SMTP-Server"),  # word of the description
        ("smtp_to", "Alarm-Empfänger", "Alarm-Absender"),  # variable name
        ("PASSKEY", "Passkey-Domain", "SMTP-Server"),  # any case
        ("Stack-Name", "Stack-Name", "Fleet-Image"),  # name
    ],
)
def test_search_finds_settings_by_name_description_and_variable(
    stub: dict[str, str], term: str, found: str, not_found: str
) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, ["SEARCH", term, "q", "q"]).stdout
    hits = out.split(f"== Suche: {term} ==")[1]
    assert found in hits
    assert not_found not in hits


def test_search_hit_can_be_edited_and_saved(stub: dict[str, str]) -> None:
    before = _configured(stub)
    result = _menu(
        "settings.sh",
        stub,
        ["SEARCH", "firewall", "PUBLISHED_PORT", "28001", "q", "s", "j", "n"],
    )
    assert result.returncode == 0, result.stderr
    assert _env_file(stub).read_text() == before + "PUBLISHED_PORT=28001\n"


def test_search_without_hits_says_so_and_empty_term_goes_back(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, ["SEARCH", "gibtesnicht", "SEARCH", "", "q"]).stdout
    assert "Keine Treffer für „gibtesnicht“" in out
    assert out.count("== Einstellungen ==") == 3


def test_every_setting_has_a_description_and_exactly_one_category() -> None:
    script = (
        f'env_file=x; source "{SWARM}/menu.sh"; '
        'for k in "${ALL_KEYS[@]}" ALERTS DB_PASSWORD; do '
        'h=$(field_help "$k"); echo "$k|${#h}|$(category_of "$k")"; done'
    )
    out = subprocess.run(  # noqa: S603
        [BASH, "-c", script], capture_output=True, text=True, check=True, timeout=60
    ).stdout.splitlines()
    assert len(out) == 25
    for line in out:
        key, size, category = line.split("|")
        assert 30 <= int(size) <= 220, key
        assert category in {"GRUND", "NETZ", "PASSKEY", "ALARM", "DATEN"}, key


def test_node_id_names_the_local_manager_and_warns_about_a_mismatch(
    stub: dict[str, str],
) -> None:
    _configured(stub)
    out = _menu("settings.sh", stub, _in("GRUND", "FLEET_NODE_ID", "")).stdout
    shown = out.split("== Grunddaten ==")[1]
    assert re.search(r"Node-ID +NODE1", shown)
    assert "Dieser Manager: NODE1 (manager-1)" in shown
    assert "weicht" not in shown
    env_file = _env_file(stub)
    env_file.write_text(env_file.read_text().replace("NODE1", "OLDNODE"))
    out = _menu("settings.sh", stub, _in("GRUND", "FLEET_NODE_ID", "")).stdout
    assert "weicht vom lokalen Manager NODE1 (manager-1) ab" in out


def test_setup_menu_shows_the_node_id_but_fills_it_in_itself(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu("setup.sh", stub, ["GRUND", "FLEET_NODE_ID", "q", "q", "j"])
    shown = result.stdout.split("== Grunddaten ==")[1]
    assert re.search(r"Node-ID +NODE1", shown)
    assert "wird von setup.sh automatisch" in shown
    assert "leer = behalten" not in shown


def test_setup_menu_asks_before_it_discards_entries(stub: dict[str, str]) -> None:
    _fresh(stub)
    result = _menu(
        "setup.sh",
        stub,
        [*_in("NETZ", "FLEET_PUBLIC_URL", "https://fleet.test"), "q", "n", "q", "j"],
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


def test_setup_dialog_asks_before_it_discards_entries(stub: dict[str, str], tmp_path: Path) -> None:
    _fresh(stub)
    program = tmp_path / "bin" / "whiptail"
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    # enter a value, Esc in the menu, keep, Esc again, discard
    (Path(stub["STUB"]) / "answers").write_text(
        "0|GRUND\n0|FLEET_STACK\n0|x\n1|\n255|\n1|\n1|\n0|\n"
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
            *SETUP_VALUES,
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
            *SETUP_VALUES,
            *_in("ALARM", "FLEET_ALERT_SMTP_TLS_MODE", "implicit"),
            *("i", "j", "n", "q", "j"),
        ],
    )
    summary = result.stdout.split("== Jetzt installieren ==\n")[1]
    values = summary.split("\n\nMit diesen Werten")[0].splitlines()
    assert len(values) == 6, values  # with the Node-ID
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


def test_dialog_menu_has_categories_search_and_descriptions(
    stub: dict[str, str], tmp_path: Path
) -> None:
    _configured(stub)
    program = tmp_path / "bin" / "whiptail"
    program.write_text(WHIPTAIL_STUB)
    program.chmod(0o755)
    (Path(stub["STUB"]) / "answers").write_text(
        "0|SEARCH\n0|firewall\n0|PUBLISHED_PORT\n0|28004\n1|\n0|SAVE\n0|\n1|\n"
    )
    assert _on_terminal("settings.sh", stub) == 0
    assert "PUBLISHED_PORT=28004\n" in _env_file(stub).read_text()
    # one entry per dialog call (a text with line breaks spans several log lines)
    dialogs = (Path(stub["STUB"]) / "dialogs.log").read_text().split("--backtitle ")[1:]
    main = next(d for d in dialogs if "--menu" in d)
    for entry in ("SEARCH Suchen", "NETZ Netz und Adresse", "ALARM Alarm-Mails und Webhooks"):
        assert entry in main
    assert "PUBLISHED_PORT Veröffentlichter Port" not in main
    search = next(d for d in dialogs if "--inputbox" in d and "Suche" in d)
    assert "Name, Beschreibung oder Variable" in search
    hits = next(d for d in dialogs if "Suche: firewall" in d and "--menu" in d)
    assert "PUBLISHED_PORT Veröffentlichter Port" in hits
    assert "SMTP-Server" not in hits
    prompt = next(d for d in dialogs if "--inputbox" in d and "In ./.env: PUBLISHED_PORT" in d)
    assert "Firewall" in prompt


def test_settings_shows_the_node_id_read_only_with_the_reason(stub: dict[str, str]) -> None:
    # Lino 6.12.: "Und wozu ist die Node ID?" -- it is not a setting but the manager
    # holding the data volume, so settings.sh does not offer to change it.
    _configured(stub)
    out = _menu("settings.sh", stub, _in("GRUND", "FLEET_NODE_ID", "")).stdout
    shown = out.split("== Grunddaten ==")[1]
    assert re.search(r"Node-ID +NODE1", shown)
    assert "lässt sich nicht ändern" in shown
    assert "docker node ls" in shown
    assert "Eingabe:" not in shown.split("Node-ID des Daten-Managers")[-1]


def test_node_id_mismatch_names_both_ids_and_the_way(stub: dict[str, str]) -> None:
    _configured(stub)
    env_file = _env_file(stub)
    env_file.write_text(env_file.read_text().replace("NODE1", "OLDNODE"))
    result = subprocess.run(  # noqa: S603 -- fixed argument list
        [BASH, str(SWARM / "settings.sh"), "--check"],
        env=stub,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    assert "OLDNODE" in result.stderr
    assert "NODE1" in result.stderr
    assert "docker node ls" in result.stderr


def test_node_id_is_marked_read_only_in_the_list_and_not_under_the_change_header(
    stub: dict[str, str],
) -> None:
    # Abnahme f-6452b15b B6: the list must not present the Node-ID like a changeable value.
    _configured(stub)
    shown = _menu("settings.sh", stub, _in("GRUND", "")).stdout.split("== Grunddaten ==")[1]
    assert re.search(r"Node-ID +NODE1 \(nur Anzeige\)", shown)
    assert not re.search(r"Fleet-Image +\S+ \(nur Anzeige\)", shown)
    assert "Node-ID nur Anzeige" in shown
