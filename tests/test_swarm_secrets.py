"""Secrets are typed in (hidden) or generated, never prepared as a file (card 0429CCCE).

The real scripts run against the `docker` stub of `test_swarm_scripts`; where a terminal
matters they get a pseudo terminal. The real Swarm path is `tools/swarm-e2e.sh`.
"""

# ruff: noqa: F811 -- `stub` is an imported pytest fixture
from __future__ import annotations

import os
import pty
import re
import selectors
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_swarm_scripts import (  # noqa: F401 -- `stub` is a fixture
    BASH,
    DB_PASSWORD,
    ROOT,
    SWARM,
    _append_env,
    _calls,
    _env_text,
    _ok,
    _run,
    _set_env,
    _setup,
    stub,
)

SMTP_PASSWORD = "Mail $ecret 'x' #1"
# Todolino's rule ENV-ZAHL: only what has to be fixed before the first start.
BEFORE_THE_START = re.compile(
    r"(^|_)(PUBLIC_URL|DB_(HOST|PORT|NAME|USER)|(PROXY_)?NETWORK|STACK|IMAGE_TAG)$|_PORT$"
)


def _terminal(command: list[str], env: dict[str, str], dialog: list[tuple[str, str]],
              cwd: Path | None = None) -> str:
    """Run on a pseudo terminal, answer each expected question once; returns what was shown."""
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover -- replaced by the script
        os.chdir(cwd or ROOT)
        os.execve(command[0], command, env)  # noqa: S606 -- fixed argument list
    shown, seen, pending = b"", 0, list(dialog)
    deadline = time.monotonic() + 60
    # not select.select: in the full CI run the descriptor is above its limit of 1024
    watch = selectors.DefaultSelector()
    watch.register(fd, selectors.EVENT_READ)
    while time.monotonic() < deadline:
        if watch.select(0.2):
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            shown += chunk
        if pending:
            found = shown.find(pending[0][0].encode(), seen)
            if found >= 0:
                time.sleep(0.2)  # `read -s` switches the echo off after the prompt
                os.write(fd, (pending.pop(0)[1] + "\n").encode())
                seen = found + 1
    watch.close()
    os.close(fd)
    _, status = os.waitpid(pid, 0)
    text = shown.decode(errors="replace")
    assert os.waitstatus_to_exitcode(status) == 0, text
    assert not pending, f"never asked: {pending}\n{text}"
    return text


def _secret(env: dict[str, str], name: str) -> str:
    return (Path(env["STUB"]) / f"secret_{name}").read_text()


def _fresh_db(env: dict[str, str]) -> None:
    env["STUB_FRESH"] = "1"
    (Path(env["STUB"]) / "volume").touch()
    _append_env(env, "DB_HOST=db.test\nDB_PASSWORD_SECRET=t_db_password\n")
    for name in ("t_db_password", "totp", "alerts"):  # what an installation already has
        (Path(env["STUB"]) / f"secret_{name}").write_text("old")


def test_the_password_from_stdin_becomes_a_new_versioned_secret(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    out = _ok(_run("settings.sh", stub, "--secret", "DB_PASSWORD", stdin=DB_PASSWORD + "\n"))
    assert _secret(stub, "t_db_password_v2") == DB_PASSWORD
    assert "DB_PASSWORD_SECRET=t_db_password_v2" in _env_text(stub)
    assert DB_PASSWORD not in out and DB_PASSWORD not in _env_text(stub)
    retire = Path(stub["FLEET_SWARM_ENV"] + ".retire")
    assert retire.read_text() == "t_db_password\n"
    assert "ALTER USER 'fleet'@'%'" in out  # MariaDB must get the same password
    assert "update.sh --force" in out  # plain update.sh does nothing on an unchanged tag
    assert _secret(stub, "t_db_password") == "old"  # stays until the rollout succeeded


def test_the_password_is_typed_hidden_and_twice(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    shown = _terminal([BASH, str(SWARM / "settings.sh"), "--secret", "DB_PASSWORD"], stub,
                      [("nicht angezeigt", "s3cret-typed"), ("Wiederholung", "s3cret-typed")])
    assert _secret(stub, "t_db_password_v2") == "s3cret-typed"
    assert "s3cret-typed" not in shown


def test_the_alert_logins_are_typed_hidden(stub: dict[str, str]) -> None:
    stub["STUB_FRESH"] = "1"
    (Path(stub["STUB"]) / "secret_alerts").write_text("# old\n")
    hook = "https://hooks.example.org/T0ken"
    shown = _terminal(
        [BASH, str(SWARM / "settings.sh"), "--secret", "FLEET_ALERTS"], stub,
        [("SMTP-Benutzer", "fleet@example.org"), ("SMTP-Passwort", SMTP_PASSWORD),
         ("Wiederholung", SMTP_PASSWORD), ("Webhook", hook)],
    )
    assert _secret(stub, "alerts_v2") == (
        "FLEET_ALERT_SMTP_USER=fleet@example.org\n"
        f"FLEET_ALERT_SMTP_PASSWORD={SMTP_PASSWORD}\nFLEET_ALERT_WEBHOOK_URLS={hook}\n"
    )
    assert "FLEET_ALERTS_SECRET=alerts_v2" in _env_text(stub)
    assert SMTP_PASSWORD not in shown and "T0ken" not in shown
    assert shown.index("Alle drei Werte werden ersetzt") < shown.index("SMTP-Benutzer")


@pytest.mark.parametrize("args,stdin", [
    (("--secret", "DB_PASSWORD"), ""),
    (("--secret", "DB_PASSWORD"), "two\nlines\n"),
    (("--secret", "FLEET_ALERTS"), "OTHER=1\n"),
    (("--secret", "FLEET_TOTP_KEY"), "x\n"),
    (("--generate", "DB_PASSWORD"), ""),
])
def test_unusable_secret_input_creates_and_saves_nothing(
    stub: dict[str, str], args: tuple[str, str], stdin: str
) -> None:
    _fresh_db(stub)
    before = _env_text(stub)
    assert _run("settings.sh", stub, *args, stdin=stdin).returncode != 0
    assert _env_text(stub) == before
    assert sorted(p.name for p in Path(stub["STUB"]).glob("secret_*")) == [
        "secret_alerts", "secret_t_db_password", "secret_totp"]


def test_generate_creates_a_missing_login_key_and_never_replaces_it(stub: dict[str, str]) -> None:
    stub["STUB_FRESH"] = "1"
    _ok(_run("settings.sh", stub, "--generate", "FLEET_TOTP_KEY"))
    first = _secret(stub, "totp")
    assert len(first.strip()) >= 43
    out = _ok(_run("settings.sh", stub, "--generate", "FLEET_TOTP_KEY"))
    assert "schon" in out and _secret(stub, "totp") == first and first.strip() not in out


def test_update_removes_the_replaced_secret_after_a_successful_rollout(
    stub: dict[str, str],
) -> None:
    _fresh_db(stub)
    _ok(_run("settings.sh", stub, "--secret", "DB_PASSWORD", stdin="next\n"))
    _ok(_run("update.sh", stub, "--tag", "sha-2222222", "--yes"))
    assert not (Path(stub["STUB"]) / "secret_t_db_password").exists()
    assert _secret(stub, "t_db_password_v2") == "next"


def test_update_keeps_the_replaced_secret_when_the_rollout_fails(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    _ok(_run("settings.sh", stub, "--secret", "DB_PASSWORD", stdin="next\n"))
    stub["STUB_ROLLOUT"] = "rollback_completed"
    assert _run("update.sh", stub, "--tag", "sha-2222222", "--yes").returncode != 0
    assert _secret(stub, "t_db_password") == "old"


def test_setup_asks_for_the_mail_login_and_stores_it_only_as_a_secret(
    stub: dict[str, str], tmp_path: Path
) -> None:
    stub["STUB_FRESH"] = stub["STUB_NO_SERVICE"] = "1"
    stub.pop("FLEET_SWARM_ENV", None)
    answers = tmp_path / "answers"
    answers.write_text(
        "FLEET_PUBLIC_URL=\nDB_HOST=\nFLEET_ALERT_SMTP_HOST=mail.example.org\n"
        "FLEET_ALERT_SMTP_TLS_MODE=starttls\nFLEET_ALERT_SMTP_PORT=587\n"
        "FLEET_ALERT_SMTP_FROM=fleet@example.org\nFLEET_ALERT_SMTP_TO=me@example.org\n"
    )
    target = tmp_path / "new.env"
    shown = _terminal(
        [BASH, str(SWARM / "setup.sh"), "--env-file", str(target), "--answers-file", str(answers),
         "--stack", "t", "--tag", "sha-2222222", "--no-deploy", "--yes"], stub,
        [("Stack-Name", ""), ("SMTP-Benutzer", "fleet@example.org"),
         ("SMTP-Passwort", SMTP_PASSWORD), ("Wiederholung", SMTP_PASSWORD), ("Webhook", "")],
    )
    assert _secret(stub, "t_alerts_v1") == (
        f"FLEET_ALERT_SMTP_USER=fleet@example.org\nFLEET_ALERT_SMTP_PASSWORD={SMTP_PASSWORD}\n"
    )
    assert SMTP_PASSWORD not in shown and SMTP_PASSWORD not in target.read_text()


def test_setup_takes_the_mail_login_from_the_answers(stub: dict[str, str], tmp_path: Path) -> None:
    result, target = _setup(
        stub, tmp_path, "DB_HOST=\nFLEET_ALERT_SMTP_PASSWORD=from-answers\n", "--no-deploy"
    )
    out = _ok(result)
    assert "FLEET_ALERT_SMTP_PASSWORD=from-answers\n" in _secret(stub, "t_alerts_v1")
    assert "from-answers" not in out + target.read_text()
    text = target.read_text()
    assert re.search(r"(?m)^FLEET_TOTP_SECRET=t_totp_v1$", text)
    assert re.search(r"(?m)^FLEET_NODE_ID=NODE1$", text)


def test_there_is_one_way_for_a_secret_and_it_takes_no_path(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    assert _run("settings.sh", stub, "--secret-file", "DB_PASSWORD=/tmp/x").returncode == 64
    assert "--secret-file" not in _ok(_run("settings.sh", stub, "--help"))
    for name in ("docs/SWARM.md", "docs/BETRIEB.md"):
        assert "--secret-file" not in (ROOT / name).read_text(), name


def test_the_env_template_only_asks_for_what_is_needed_before_the_start() -> None:
    names = re.findall(r"(?m)^[ \t]*([A-Z][A-Z0-9_]*)=", (ROOT / ".env.example").read_text())
    assert [n for n in names if not BEFORE_THE_START.search(n)] == []


def test_stack_secrets_are_only_passwords_and_keys() -> None:
    stack = (SWARM / "stack.yaml").read_text()
    assert re.findall(r"(?m)^  (\w+): \{ external: true, name: \"\$\{\w+_SECRET", stack) == [
        "totp", "totp_previous", "alert_secrets", "db_password"]


# --- compose -----------------------------------------------------------------


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    names = (".env.example", "deploy/compose", "deploy/swarm/secrets.sh", "scripts/db-common.sh")
    for name in names:
        source = ROOT / name
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, root / name)
        else:
            shutil.copy(source, root / name)
    return root


def _env_values(checkout: Path) -> dict[str, str]:
    """What Compose itself makes of ./.env (needs the docker CLI, no daemon)."""
    probe = checkout / "probe.yaml"
    probe.write_text("name: probe\nservices:\n  a:\n    image: x\n    env_file: .env\n")
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker compose not installed")
    out = subprocess.run(  # noqa: S603
        [docker, "compose", "-f", str(probe), "config", "--format", "json"],
        capture_output=True, text=True, check=True,
    ).stdout
    import json

    values = json.loads(out)["services"]["a"]["environment"]
    return {k: v.replace("$$", "$") for k, v in values.items()}


def test_compose_setup_asks_hidden_and_writes_the_file_itself(checkout: Path) -> None:
    shown = _terminal(
        [BASH, str(checkout / "deploy/compose/setup.sh"), "sha-1234567"], dict(os.environ),
        [("MariaDB-Server", "db.example.org"), ("Datenbank", ""), ("Benutzer", ""),
         ("Passwort", DB_PASSWORD), ("Wiederholung", DB_PASSWORD),
         ("Mailserver", "mail.example.org"), ("Absender", "fleet@example.org"),
         ("Empfänger", "me@example.org"), ("SMTP-Benutzer", "fleet"),
         ("SMTP-Passwort", SMTP_PASSWORD), ("Wiederholung", SMTP_PASSWORD)],
    )
    env = checkout / ".env"
    assert env.stat().st_mode & 0o777 == 0o600
    assert DB_PASSWORD not in shown and SMTP_PASSWORD not in shown
    values = _env_values(checkout)
    assert values["FLEET_ALERT_SMTP_PASSWORD"] == SMTP_PASSWORD
    from sqlalchemy.engine import make_url

    url = make_url(values["FLEET_DATABASE_URL"])
    assert (url.host, url.username, url.password) == ("db.example.org", "fleet", DB_PASSWORD)
    assert len(values["FLEET_TOTP_KEY"]) >= 43

    changed = _terminal(
        [BASH, str(checkout / "deploy/compose/settings.sh"), "--secret", "DB_PASSWORD"],
        dict(os.environ), [("nicht angezeigt", "rot@ted"), ("Wiederholung", "rot@ted")],
    )
    assert "rot@ted" not in changed and env.stat().st_mode & 0o777 == 0o600
    assert "Neues Datenbank-Passwort" in changed and "ALTER USER 'fleet'@'%'" in changed
    assert "Angelegt:" in shown and "Created" not in shown and "gespeichert" in changed
    rotated = make_url(_env_values(checkout)["FLEET_DATABASE_URL"])
    assert (rotated.host, rotated.password) == ("db.example.org", "rot@ted")


def test_compose_setup_without_a_terminal_keeps_sqlite_and_generates_the_key(
    checkout: Path,
) -> None:
    run = subprocess.run(  # noqa: S603
        [BASH, str(checkout / "deploy/compose/setup.sh"), "sha-1234567"],
        capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    values = _env_values(checkout)
    assert values["FLEET_DATABASE_URL"] == "sqlite:////data/fleet.sqlite3"
    assert len(values["FLEET_TOTP_KEY"]) >= 43 and values["FLEET_TOTP_KEY"] not in run.stdout


# --- changing the TOTP key (card 32781EA5) -----------------------------------


def _rotate(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run("settings.sh", env, "--rotate", "FLEET_TOTP_KEY", "--yes")


def _steps(env: dict[str, str]) -> list[str]:
    return [
        "rekey" if "rotate-totp-key" in line else line
        for line in _calls(env)
        if line.startswith("TOTP ") or "rotate-totp-key" in line
    ]


def test_rotate_rolls_out_both_keys_rekeys_and_then_drops_the_old_one(
    stub: dict[str, str],
) -> None:
    _fresh_db(stub)
    out = _ok(_rotate(stub))
    assert _steps(stub) == [
        "TOTP totp_v2 previous=totp mounted=2", "rekey", "TOTP totp_v2 previous= mounted=0",
    ]
    key = _secret(stub, "totp_v2")
    assert len(key.strip()) >= 43
    assert "FLEET_TOTP_SECRET=totp_v2" in _env_text(stub)
    assert not re.search(r"^FLEET_TOTP_PREVIOUS_SECRET=", _env_text(stub), re.MULTILINE)
    assert not (Path(stub["STUB"]) / "secret_totp").exists()
    for shown in (out, _env_text(stub), "\n".join(_calls(stub))):
        assert key.strip() not in shown
    assert "Umgeschlüsselt" in out and "Schlüssel gewechselt" in out


@pytest.mark.parametrize(
    ("failure", "done"),
    [("STUB_ROLLOUT", []), ("STUB_REKEY_FAIL", ["rekey"]), ("STUB_FAIL_AFTER_REKEY", ["rekey"])],
)
def test_a_failed_step_keeps_both_keys_and_the_same_command_finishes(
    stub: dict[str, str], failure: str, done: list[str]
) -> None:
    _fresh_db(stub)
    stub[failure] = "rollback_completed" if failure == "STUB_ROLLOUT" else "1"
    result = _rotate(stub)
    assert result.returncode != 0
    assert "--rotate FLEET_TOTP_KEY" in result.stdout + result.stderr
    assert re.search(r"^FLEET_TOTP_PREVIOUS_SECRET=totp$", _env_text(stub), re.MULTILINE)
    assert _secret(stub, "totp") == "old"
    assert [s for s in _steps(stub) if s == "rekey"] == done

    del stub[failure]
    out = _ok(_rotate(stub))
    assert "wird fortgesetzt" in out
    assert "FLEET_TOTP_SECRET=totp_v2" in _env_text(stub)
    assert not (Path(stub["STUB"]) / "secret_totp_v3").exists()
    assert not (Path(stub["STUB"]) / "secret_totp").exists()


def test_rotate_needs_an_image_that_knows_the_previous_key(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    stub["STUB_OLD_IMAGE"] = "1"
    before = _env_text(stub)
    result = _rotate(stub)
    assert result.returncode != 0 and "update.sh" in result.stderr
    assert _env_text(stub) == before
    assert not (Path(stub["STUB"]) / "secret_totp_v2").exists() and not _steps(stub)


def test_rotate_without_a_terminal_needs_yes(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    before = _env_text(stub)
    result = _run("settings.sh", stub, "--rotate", "FLEET_TOTP_KEY", stdin="j\n")
    assert result.returncode != 0 and "--yes" in result.stderr
    assert _env_text(stub) == before and not _steps(stub)


def test_an_unfinished_key_change_is_reported_by_check(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    _append_env(stub, "FLEET_TOTP_PREVIOUS_SECRET=totp\n")
    out = _run("settings.sh", stub, "--check").stdout
    assert "--rotate FLEET_TOTP_KEY" in out


def test_no_rollout_during_a_key_change_with_an_image_that_lacks_it(stub: dict[str, str]) -> None:
    _fresh_db(stub)
    _append_env(stub, "FLEET_TOTP_PREVIOUS_SECRET=totp\n")
    stub["STUB_OLD_TARGET"] = "1"
    result = _run("update.sh", stub, "--tag", "sha-2222222", "--yes")
    assert result.returncode != 0
    assert "Schlüsselwechsel" in result.stdout + result.stderr
    assert not [line for line in _calls(stub) if line.startswith("STACK ")]


def test_an_interrupted_last_step_is_continued_not_started_again(stub: dict[str, str]) -> None:
    _fresh_db(stub)  # the env file lost the line, the running service still mounts the old key
    (Path(stub["STUB"]) / "secret_totp_v2").write_text("new")
    _set_env(stub, _env_text(stub).replace("FLEET_TOTP_SECRET=totp\n",
                                           "FLEET_TOTP_SECRET=totp_v2\n"))
    stub["STUB_LIVE_PREVIOUS"] = "totp"
    out = _ok(_rotate(stub))
    assert "wird fortgesetzt" in out
    assert _steps(stub) == [
        "TOTP totp_v2 previous=totp mounted=2", "rekey", "TOTP totp_v2 previous= mounted=0",
    ]
    assert not (Path(stub["STUB"]) / "secret_totp_v3").exists()
