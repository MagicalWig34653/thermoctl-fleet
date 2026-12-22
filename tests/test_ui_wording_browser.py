"""Card 9D351332 in Chromium: what a simulated base station answers, as a person reads it."""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from agent.commands_channel import RejectedCommand
from agent.loop import (
    AgentState,
    BackupConfig,
    ExecutionContext,
    _handle_rejected_command,
    execute_command,
)
from protocol import Heartbeat
from protocol.commands import Command, CommandResult, CommandType
from tests.conftest import set_apartment_token
from tests.test_agent_backup import (
    _write_fake_thermoctl_db,
    _write_fake_zigbee2mqtt_dir,
    _write_recipients_file,
)
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tests.test_ui_plain_wording import (
    COMMAND_NAMES,
    INTERNAL_WORDS,
    OLD_AGENT_TEXTS,
    TECHNICAL,
)
from tests.test_ui_zigbee_texts import _gateway, _heartbeat

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

APARTMENT = "wohnung-3b"


def _broken_log(container: str, lines: int) -> list[str]:
    raise OSError("socket missing")


def _run_on_base_station(instance: Instance, tmp_path: Path) -> None:  # noqa: F811
    """Real agent handlers against the running app; only the log source is made up."""

    now = datetime.now(UTC)
    token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(instance.storage, APARTMENT, token)
    client = httpx.Client(base_url=instance.url, headers={"Authorization": f"Bearer {token}"})
    for command_type, reader in (
        (CommandType.FETCH_LOGS, lambda container, lines: [
            "2026-12-22 08:00:00,000 WARNING  thermoctl.domain.reading: "
            "Zigbee2MQTT-Nutzlast ist kein gueltiges JSON"
        ]),
        (CommandType.FETCH_LOGS, _broken_log),
        (CommandType.DIAGNOSTIC_BUNDLE, _broken_log),
        # A log source that breaks in a way no handler expects.
        (CommandType.FETCH_LOGS, lambda container, lines: None),
    ):
        lines = 10 if command_type is CommandType.FETCH_LOGS else None
        stored = instance.storage.create_command(
            APARTMENT, command_type, lines=lines, ui_username="mara", now=now
        )
        context = ExecutionContext(
            watchdog_state_path=tmp_path / "state.env",
            local_log_path=tmp_path / "agent.log",
            now=lambda: now,
            client=client,
            log_reader=reader,
        )
        command = Command(
            id=stored.id,
            protocol_version=1,
            command=command_type,
            created_at=now,
            expires_at=now + timedelta(minutes=10),
            lines=lines,
        )
        outcome = execute_command(command, AgentState(), context, state_path=tmp_path / "ids")
        assert outcome.result is not None
        instance.storage.record_command_result(stored.id, APARTMENT, outcome.result, now)
    _fail_backups(instance, tmp_path, now)
    client.close()


def _fail_backups(instance: Instance, tmp_path: Path, now: datetime) -> None:  # noqa: F811
    """A backup refused by the server, one without keys, a rejected command
    and what a base station that is not updated yet reports."""

    database = tmp_path / "thermoctl.db"
    _write_fake_thermoctl_db(database)
    _write_fake_zigbee2mqtt_dir(tmp_path / "zigbee2mqtt")
    _write_recipients_file(tmp_path / "recipients.txt")
    refusing = httpx.Client(
        base_url="https://fleet.example",
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    for recipients in ("recipients.txt", "missing.txt"):
        stored = instance.storage.create_command(
            APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="mara", now=now
        )
        context = ExecutionContext(
            watchdog_state_path=tmp_path / "state.env",
            local_log_path=tmp_path / "agent.log",
            now=lambda: now,
            backup_config=BackupConfig(
                apartment_id=APARTMENT,
                agent_version="0.1.0",
                staging_dir=tmp_path / "staging",
                thermoctl_db_path=database,
                zigbee2mqtt_dir=tmp_path / "zigbee2mqtt",
                client=refusing,
                recipients_file=tmp_path / recipients,
            ),
        )
        command = Command(
            id=stored.id,
            protocol_version=1,
            command=CommandType.BACKUP_NOW,
            expires_at=now + timedelta(minutes=10),
        )
        outcome = execute_command(command, AgentState(), context, state_path=tmp_path / "ids")
        assert outcome.result is not None
        instance.storage.record_command_result(stored.id, APARTMENT, outcome.result, now)
    refusing.close()

    stored = instance.storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="mara", now=now
    )
    rejected = _handle_rejected_command(
        RejectedCommand(id=stored.id, reason="malformed command or unknown command type: x"),
        AgentState(),
        context,
        tmp_path / "ids",
    )
    assert rejected.result is not None
    instance.storage.record_command_result(stored.id, APARTMENT, rejected.result, now)

    old_backup = next(text for text in OLD_AGENT_TEXTS if "500 Internal" in text)
    stored = instance.storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="mara", now=now
    )
    result = CommandResult(id=stored.id, successful=False, duration_s=4.0, error_text=old_backup)
    instance.storage.record_command_result(stored.id, APARTMENT, result, now)


def _check(page: Page, name: str) -> None:
    text = page.locator("body").inner_text()
    found = INTERNAL_WORDS.search(text) or COMMAND_NAMES.search(text)
    assert not found, (name, text[max(found.start() - 60, 0) : found.end() + 60])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name


def _shot(page: Page, name: str, selector: str) -> None:
    output = os.environ.get("FLEET_WORDING_SCREENSHOTS")
    if output:
        page.locator(selector).first.screenshot(path=str(Path(output) / f"{name}.png"))


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_history_and_radio_messages_read_like_everyday_language(
    instance: Instance,  # noqa: F811
    tmp_path: Path,
    width: int,
    scheme: str,
) -> None:
    suffix = f"{scheme}-{width}"
    _gateway(instance.storage, APARTMENT)
    data = _heartbeat(APARTMENT, 80).model_dump()
    data["devices"]["zigbee_bridge"] = "disconnected"
    data["open_faults"] = [{"kind": "bridge_fault", "since": datetime.now(UTC), "zone": ""}]
    instance.storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(data), datetime.now(UTC))
    _run_on_base_station(instance, tmp_path)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page.set_default_timeout(60000)
        _login(
            page,
            instance.url,
            instance.username,
            instance.password,
            instance.totp,
            previous=True,
        )
        apartment = f"{instance.url}/ui/apartments/{APARTMENT}"

        page.goto(apartment + "?ansicht=wartung")
        expect(page.get_by_text("Das Protokoll der Heizungssteuerung ließ")).to_be_visible()
        _check(page, "history")
        for text in page.locator(".command-log .log-error").all_inner_texts():
            assert not TECHNICAL.search(text), text
        expect(page.get_by_text("unerwartet gescheitert")).to_be_visible()
        expect(page.get_by_text("Betriebsdaten: nicht gesichert").first).to_be_visible()
        expect(page.get_by_text("nicht verstanden")).to_be_visible()
        _shot(page, f"history-{suffix}", "main")

        page.goto(apartment + "?ansicht=ueberblick")
        expect(page.get_by_text("Zigbee-Funk", exact=True)).to_be_visible()
        expect(page.get_by_text("Funkfehler").first).to_be_visible()
        _check(page, "overview")
        _shot(page, f"overview-{suffix}", "main")

        for name, path in (
            ("maintenance", "/ui/maintenance"),
            ("settings", "/ui/settings"),
            ("tenant-change", f"/ui/apartments/{APARTMENT}/tenant-change/confirm"),
        ):
            page.goto(instance.url + path)
            expect(page.locator("h1")).to_be_visible()
            _check(page, name)
            _shot(page, f"{name}-{suffix}", "main")
        browser.close()
