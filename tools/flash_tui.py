"""Keyboard-first German Textual image writer for macOS, Linux and Windows."""

from __future__ import annotations

# mypy: disable-error-code="import-not-found,misc,untyped-decorator"
# Textual is an optional extra; the base development environment need not install it.
import lzma
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from textual import work
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Button, Footer, Header, Input, Label, ProgressBar, Select, Static

from tools.flash.core import (
    FlashError,
    RemovableDisk,
    checksum_status,
    execute_flash,
    generate_emergency_key,
    validate_settings,
)
from tools.flash_image import _backend


def default_image_folders() -> tuple[Path, ...]:
    """Where the operator usually has the image: current directory and Downloads."""
    return (Path.cwd(), Path.home() / "Downloads")


def image_choices(folders: Iterable[Path] | None = None) -> list[tuple[str, str]]:
    """Offer compressed images from `folders` (default: `default_image_folders()`)."""
    found = {
        path.resolve()
        for folder in (default_image_folders() if folders is None else folders)
        for path in folder.glob("*.img.xz")
        if path.is_file()
    }
    return [(str(path), str(path)) for path in sorted(found)]


def friendly_error(error: Exception, retry: str = "Erneut versuchen.") -> str:
    """Give the operator a short next step without echoing credentials."""
    detail = str(error).lower()
    if "root required" in detail:
        return (
            "Schreibrechte fehlen. Starten Sie das Terminal mit sudo und versuchen Sie es erneut."
        )
    if "administratorrechte" in detail:
        return "Administratorrechte fehlen. Starten Sie das Terminal als Administrator."
    if "identity" in detail or "changed" in detail or "disappeared" in detail:
        return (
            "Datenträger wurde geändert oder entfernt. Neu anschließen und Auswahl aktualisieren."
        )
    if "verification" in detail or "readback" in detail:
        return (
            "Prüfung fehlgeschlagen. Verwenden Sie diesen Datenträger so nicht; "
            "schreiben Sie erneut oder wählen Sie einen anderen."
        )
    if "sha256sums" in detail:
        return "Prüfsumme stimmt nicht. Laden Sie das Image erneut herunter."
    if "larger than target" in detail or "exceeds 256" in detail:
        return "Image oder Größe ist nicht zulässig. Wählen Sie einen passenden Datenträger."
    if "unmount" in detail:
        return (
            "Datenträger ließ sich nicht aushängen. Fenster und Programme, die darauf "
            "zugreifen, schließen und erneut versuchen."
        )
    for command in ("lsblk", "diskutil", "powershell", "udisksctl"):
        if f"{command} not found" in detail:
            return f"Befehl {command} nicht gefunden. Bitte installieren und erneut versuchen."
    for command in ("lsblk", "diskutil", "powershell"):
        if command in detail:
            return (
                f"Datenträger-Abfrage fehlgeschlagen (Befehl {command}). {retry} "
                "Bleibt die Meldung, den Rechner neu starten."
            )
    return "Vorgang fehlgeschlagen. Image und Datenträger prüfen und erneut versuchen."


def settings_error_message(error: ValueError | ValidationError) -> str:
    """Render validation errors in German without including entered secrets."""
    if isinstance(error, ValidationError):
        names = {
            "fleet_address": "Fleet-Adresse",
            "certificate_fingerprint": "Zertifikats-Fingerabdruck",
            "registration_code": "Registrierungscode",
            "fallback_fleet_address": "Ersatzweg-Adresse",
            "fallback_certificate_fingerprint": "Ersatzweg-Fingerabdruck",
        }
        return "; ".join(
            f"{names.get(str(issue['loc'][0]), str(issue['loc'][0]))}: ungültiger Wert"
            for issue in error.errors(include_input=False)
        )
    detail = str(error).lower()
    if "password" in detail or "passwort" in detail:
        return "WLAN-Passwort: 8–63 druckbare ASCII-Zeichen oder 64 Hex-Zeichen eingeben."
    if "ssid" in detail:
        return "WLAN SSID: 1–32 Bytes ohne Steuerzeichen eingeben."
    if "ersatzweg" in detail:
        return "Ersatzweg: https-Adresse auf einem anderen Host mit eigenem Fingerabdruck eingeben."
    if "recipient" in detail:
        return "Backup-Empfänger: nur öffentliche age1-Schlüssel eingeben."
    return "Einstellungen prüfen und erneut versuchen."


class WizardScreen(Screen[None]):
    """Common compact screen layout."""

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="body"):
            yield from self.fields()
        yield Footer(compact=True)

    def fields(self) -> ComposeResult:
        raise NotImplementedError


class ImageScreen(WizardScreen):
    def fields(self) -> ComposeResult:
        yield Label("1/5 · Image wählen")
        yield Select(image_choices(), prompt="*.img.xz auswählen", id="images")
        yield Input(placeholder="Pfad zur .img.xz", id="image-path")
        yield Static("", id="image-info")
        yield Button("Image prüfen", id="next-image", variant="primary")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "images" and isinstance(event.value, str):
            self.query_one("#image-path", Input).value = event.value

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "next-image":
            return
        path = Path(self.query_one("#image-path", Input).value).expanduser()
        if not path.is_file() or not path.name.endswith(".img.xz"):
            self.query_one("#image-info", Static).update("Bitte eine vorhandene .img.xz wählen.")
            return
        app = self.app
        assert isinstance(app, FlashApp)
        if app.image_path == path and app.image_status != "SHA256SUMS FEHLER":
            app.push_screen(DiskScreen())
            return
        self.inspect_image(path)

    @work(thread=True)
    def inspect_image(self, path: Path) -> None:
        try:
            status = checksum_status(path)
            size = path.stat().st_size
            if status == "SHA256SUMS FEHLER":
                self.app.call_from_thread(self._reject_image, f"{size} Bytes · {status}")
                return
            self.app.call_from_thread(self._accept, path, size, status)
        except (OSError, UnicodeError, lzma.LZMAError) as exc:
            self.app.call_from_thread(self._set_image_info, str(exc))

    def _set_image_info(self, message: str) -> None:
        self.query_one("#image-info", Static).update(message)

    def _reject_image(self, message: str) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        app.image_path = None
        app.image_status = "SHA256SUMS FEHLER"
        self._set_image_info(message)

    def _accept(self, path: Path, size: int, status: str) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        app.image_path = path
        app.image_size_bytes = size
        app.image_status = status
        self.query_one("#image-info", Static).update(f"{size} Bytes · {status}")
        self.query_one("#next-image", Button).label = "Weiter"


def emmc_steps(platform: str) -> str:
    """What the operator does so a CM5 module's eMMC shows up as a disk."""
    start = (
        "Im Startmenü „rpiboot - Mass Storage Gadget“ starten (Windows ungetestet)."
        if platform == "win32"
        else "In einem zweiten Terminal im Ordner usbboot starten und offen lassen "
        "(vorher einmal einrichten: image/README.md):\n     sudo ./rpiboot -d mass-storage-gadget64"
    )
    steps = (
        "Board stromlos machen und nicht benötigte USB-Sticks und Karten abziehen.\n\n"
        "1. Waveshare-Board: Schalter BOOT auf ON stellen "
        "(Raspberry-Pi-IO-Board: Jumper nRPIBOOT an J2).\n"
        f"2. {start}\n"
        "3. Board per USB-C mit diesem Rechner verbinden (Waveshare: Buchse „PWR & USB“, "
        "Raspberry-Pi-IO-Board: J11). Sonst nichts am Board anstecken."
    )
    if platform == "darwin":
        steps += "\n\nMeldet macOS „nicht lesbar“: „Ignorieren“ wählen, nicht initialisieren."
    return steps


def volume_names(disk: RemovableDisk) -> str:
    return ", ".join(v[0] for v in disk.volumes) or "keine Volumes"


class DiskScreen(WizardScreen):
    def fields(self) -> ComposeResult:
        yield Label("2/5 · Karte oder eMMC · r = aktualisieren")
        yield Static("Datenträger werden gesucht …", id="disk-info")
        yield Select([], prompt="Datenträger wählen", id="disks")
        yield Button("Weiter", id="next-disk", variant="primary")
        yield Button("CM5 mit eMMC anschließen", id="emmc")

    def on_mount(self) -> None:
        self.refresh_disks()

    @work(thread=True)
    def refresh_disks(self) -> None:
        try:
            backend = _backend()
            disks = backend.list_removable_disks()
            self.app.call_from_thread(self._show_disks, disks)
        except (FlashError, OSError) as exc:
            self.app.call_from_thread(self._set_disk_info, friendly_error(exc))

    def _set_disk_info(self, message: str) -> None:
        self.query_one("#disk-info", Static).update(message)

    def _show_disks(self, disks: list[RemovableDisk]) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        app.disks = {d.device: d for d in disks}
        labels = []
        for disk in disks:
            volumes = volume_names(disk)
            reason = " · über 256 GB: gesperrt" if disk.size_bytes > 256_000_000_000 else ""
            labels.append(
                (
                    f"{disk.device} · {disk.name} · {disk.size_human} · {volumes}{reason}",
                    disk.device,
                )
            )
        self.query_one("#disks", Select).set_options(labels)
        image_note = f"Image: {app.image_size_bytes} Bytes · {app.image_status}. "
        self.query_one("#disk-info", Static).update(
            image_note
            + (
                "Nur externe, physische ganze Datenträger ohne System-/Boot-Volume. "
                "Andere Datenträger sind gesperrt."
                if disks
                else "Keine zulässigen Datenträger gefunden. r = neu suchen."
            )
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "emmc":
            self.app.push_screen(EmmcScreen())
            return
        if event.button.id != "next-disk":
            return
        app = self.app
        assert isinstance(app, FlashApp)
        value = self.query_one("#disks", Select).value
        disk = app.disks.get(value) if isinstance(value, str) else None
        if disk is None or disk.size_bytes > 256_000_000_000:
            self.query_one("#disk-info", Static).update(
                "Datenträger nicht zulässig (maximal 256 GB)."
            )
            return
        app.disk = disk
        app.emmc = False
        app.push_screen(SettingsScreen())


class EmmcScreen(WizardScreen):
    """Guide through rpiboot and wait for the eMMC to appear as a new disk.

    "New" means: no disk with this name, size and identifier at the first
    successful scan. The device path is left out, a replugged stick gets a new
    one. The gadget's media name differs between hosts and versions, so it is
    not matched on.
    """

    poll_seconds = 2.0

    def __init__(self) -> None:
        super().__init__()
        self.before: set[tuple[str, int, str]] | None = None
        self.found: RemovableDisk | None = None
        self.scanning = False
        self.timer: Timer | None = None

    def fields(self) -> ComposeResult:
        yield Label("2/5 · eMMC anschließen · r = aktualisieren")
        yield Static(emmc_steps(sys.platform), id="emmc-steps")
        yield Static("Datenträger werden gesucht …", id="emmc-status")
        yield Button("Weiter", id="next-emmc", variant="primary", disabled=True)
        yield Button("Zurück zur Datenträgerliste", id="back-emmc")

    def on_mount(self) -> None:
        self.scan()
        self.timer = self.set_interval(self.poll_seconds, self.scan)

    def on_screen_suspend(self) -> None:
        if self.timer:
            self.timer.pause()

    def on_screen_resume(self) -> None:
        if self.timer:
            self.timer.resume()

    def scan(self) -> None:
        if not self.scanning:
            self.scanning = True
            self._scan()

    @work(thread=True)
    def _scan(self) -> None:
        try:
            disks = _backend().list_removable_disks()
        except (FlashError, OSError) as exc:
            retry = "rpiboot offen lassen, es wird automatisch erneut gesucht."
            self.app.call_from_thread(self._show, None, friendly_error(exc, retry))
            return
        self.app.call_from_thread(self._show, disks, "")

    def _show(self, disks: list[RemovableDisk] | None, error: str) -> None:
        self.scanning = False
        if not self.is_attached:
            return
        self.found = None
        if disks is not None:
            if self.before is None:
                self.before = {(d.name, d.size_bytes, d.stable_id) for d in disks}
            new = [
                d
                for d in disks
                if (d.name, d.size_bytes, d.stable_id) not in self.before
                and d.size_bytes <= 256_000_000_000
            ]
            if len(new) == 1:
                self.found = new[0]
                error = (
                    f"eMMC erkannt: {self.found.device} · {self.found.name} · "
                    f"{self.found.size_human} · {volume_names(self.found)}"
                )
            elif new:
                listed = "".join(f"\n{d.device} · {d.name} · {d.size_human}" for d in new)
                error = f"Mehrere neue Datenträger. Alles außer der eMMC abziehen:{listed}"
            else:
                error = (
                    "Warte auf die eMMC … Schon vor dem Öffnen dieser Seite angeschlossen? "
                    "Dann zurück zur Datenträgerliste."
                )
        self.query_one("#emmc-status", Static).update(error)
        self.query_one("#next-emmc", Button).disabled = self.found is None

    def on_button_pressed(self, event: Button.Pressed) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        if event.button.id == "back-emmc":
            app.pop_screen()
            if isinstance(app.screen, DiskScreen):
                app.screen.refresh_disks()
        elif event.button.id == "next-emmc" and self.found is not None:
            app.disk = self.found
            app.emmc = True
            app.push_screen(SettingsScreen())


class SettingsScreen(WizardScreen):
    def fields(self) -> ComposeResult:
        yield Label("3/5 · Einstellungen")
        for name, label in (
            ("fleet", "Fleet-Adresse"),
            ("fingerprint", "Zertifikats-Fingerabdruck"),
            ("code", "Registrierungscode"),
            ("fallback", "Ersatzweg: zweite Fleet-Adresse (optional)"),
            ("fallback_fingerprint", "Ersatzweg: Fingerabdruck (optional)"),
            ("backup", "Backup-Empfänger (optional)"),
            ("ssid", "WLAN SSID (optional)"),
            ("password", "WLAN Passwort (optional)"),
        ):
            yield Input(placeholder=label, id=name, password=name in {"code", "password"})
        yield Static("", id="settings-error")
        yield Button("Weiter", id="next-settings", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "next-settings":
            return
        app = self.app
        assert isinstance(app, FlashApp)
        values = {
            name: self.query_one(f"#{name}", Input).value
            for name in (
                "fleet",
                "fingerprint",
                "code",
                "fallback",
                "fallback_fingerprint",
                "backup",
                "ssid",
                "password",
            )
        }
        recipients = [line.strip() for line in values["backup"].splitlines() if line.strip()]
        try:
            validate_settings(
                values["fleet"],
                values["fingerprint"],
                values["code"],
                recipients,
                values["ssid"],
                values["password"],
                values["fallback"],
                values["fallback_fingerprint"],
            )
        except ValidationError as exc:
            self.query_one("#settings-error", Static).update(settings_error_message(exc))
            return
        except ValueError as exc:
            self.query_one("#settings-error", Static).update(settings_error_message(exc))
            return
        app.settings = dict(
            fleet_address=values["fleet"],
            certificate_fingerprint=values["fingerprint"],
            registration_code=values["code"],
            fallback_fleet_address=values["fallback"],
            fallback_certificate_fingerprint=values["fallback_fingerprint"],
            backup_recipients=recipients,
            wifi_ssid=values["ssid"],
            wifi_password=values["password"],
            emergency_key=generate_emergency_key(),
        )
        app.push_screen(SummaryScreen())


class SummaryScreen(WizardScreen):
    def fields(self) -> ComposeResult:
        yield Label("4/5 · Zusammenfassung + Bestätigung")
        yield Static("", id="summary")
        yield Input(placeholder="Datenträgerkennung exakt eintippen", id="confirmation")
        yield Static("", id="confirm-error")
        yield Button("Schreiben / Probelauf", id="start", variant="warning")

    @staticmethod
    def _fallback_line(app: FlashApp) -> str:
        address = app.settings.get("fallback_fleet_address")
        return f"\nErsatzweg: {address}" if address else ""

    def on_mount(self) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        disk = app.disk
        assert disk is not None
        self.query_one("#summary", Static).update(
            f"Image: {app.image_path}\nDatenträger: {disk.device} · {disk.name} · {disk.size_human}"
            f"\nFleet: {app.settings['fleet_address']}\nRegistrierungscode: ••••"
            f"{self._fallback_line(app)}"
            f"\nWLAN: {app.settings['wifi_ssid'] or 'ohne'}\n"
            f"{'PROBELAUF · kein Schreiben' if app.dry_run else 'ALLE DATEN WERDEN GELÖSCHT'}\n"
            f"Zur Bestätigung exakt {disk.device} eingeben."
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "start":
            return
        app = self.app
        assert isinstance(app, FlashApp)
        if app.disk is None or self.query_one("#confirmation", Input).value != app.disk.device:
            self.query_one("#confirm-error", Static).update(
                "Kennung stimmt nicht. Kein Schreibvorgang gestartet."
            )
            return
        app.push_screen(WorkScreen())


class WorkScreen(WizardScreen):
    def fields(self) -> ComposeResult:
        yield Label("5/5 · Schreiben und Prüfen")
        yield Static("Vorbereitung …", id="work-status")
        yield ProgressBar(total=100, id="progress")

    def on_mount(self) -> None:
        self.run_flash()

    @work(thread=True, exclusive=True)
    def run_flash(self) -> None:
        app = self.app
        assert isinstance(app, FlashApp)
        assert app.disk is not None and app.image_path is not None
        started = time.monotonic()

        def progress(stage: str, count: int, total: int) -> None:
            elapsed = max(time.monotonic() - started, 0.001)
            speed = count / elapsed
            eta = (total - count) / speed if speed else 0
            self.app.call_from_thread(self._progress, stage, count, total, speed, eta)

        try:
            execute_flash(
                _backend(),
                app.image_path,
                app.disk,
                dry_run=app.dry_run,
                progress=progress,
                **app.settings,
            )
        except (FlashError, OSError, ValueError, ValidationError, lzma.LZMAError) as exc:
            self.app.call_from_thread(self.app.push_screen, ResultScreen(friendly_error(exc)))
            return
        self.app.call_from_thread(
            self.app.push_screen,
            ResultScreen(
                None,
                dry_run=app.dry_run,
                emergency_key="" if app.dry_run else app.settings["emergency_key"],
            ),
        )

    def _progress(self, stage: str, count: int, total: int, speed: float, eta: float) -> None:
        self.query_one("#progress", ProgressBar).update(progress=100 * count / max(total, 1))
        self.query_one("#work-status", Static).update(
            f"{stage}: {count}/{total} Bytes · {speed / 1048576:.1f} MiB/s · ETA {eta:.0f} s"
        )


class ResultScreen(WizardScreen):
    def __init__(
        self, error: str | None, *, dry_run: bool = False, emergency_key: str = ""
    ) -> None:
        super().__init__()
        self.error = error
        self.dry_run = dry_run
        self.emergency_key = emergency_key

    def fields(self) -> ComposeResult:
        yield Label("Fehler" if self.error else "Fertig")
        yield Static(
            self.error
            or (
                "Probelauf abgeschlossen. Kein Datenträger beschrieben."
                if self.dry_run
                else "Image geprüft und Boot-Dateien geschrieben."
            ),
            id="result",
        )
        if self.emergency_key:
            yield Static(
                "Notschlüssel dieses Geräts (Login 'techniker' nur an USB-C oder serieller "
                f"Konsole), nur jetzt sichtbar:\n\n    {self.emergency_key}\n\n"
                "Auf das Blatt schreiben und versiegelt in den Kasten legen.",
                id="emergency-key",
            )
        yield Static(self._next_step())
        yield Button("Beenden", id="quit")

    def _next_step(self) -> str:
        if self.error:
            return "Datenträger prüfen und erneut versuchen."
        if self.dry_run:
            return "Zum Schreiben Probelauf ausschalten und erneut bestätigen."
        app = self.app
        assert isinstance(app, FlashApp)
        if app.emmc:
            eject = ""
            if sys.platform == "darwin" and app.disk is not None:
                eject = f" (diskutil eject {app.disk.device})"
            return (
                f"eMMC sicher auswerfen{eject}, USB-C abziehen, Schalter BOOT zurück auf OFF "
                "(bzw. Jumper nRPIBOOT entfernen), dann das Board normal mit Strom versorgen."
            )
        return "Datenträger sicher auswerfen und Gerät starten."

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "quit":
            self.app.exit()


class FlashApp(App[None]):
    """Image writer. Windows support is ungetestet on real hardware."""

    # English, and with it the footer does not fit a narrow window.
    ENABLE_COMMAND_PALETTE = False

    CSS = (
        "#body { padding: 0 1; } Input, Select { width: 100%; } "
        "#emmc-status { margin: 1 0; text-style: bold; }"
    )
    BINDINGS = [
        ("d", "toggle_dry", "Probelauf"),
        ("r", "refresh_disks", "Aktualisieren"),
        ("t", "toggle_dark", "Farbe"),
        ("q", "quit", "Beenden"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.image_path: Path | None = None
        self.image_size_bytes = 0
        self.image_status = ""
        self.disk: RemovableDisk | None = None
        self.disks: dict[str, RemovableDisk] = {}
        self.emmc = False
        self.settings: dict[str, Any] = {}
        self.dry_run = False

    def on_mount(self) -> None:
        self.push_screen(ImageScreen())
        if _backend().__name__.endswith("windows"):
            self.title = "thermoctl Flash · Windows ungetestet"
        else:
            self.title = "thermoctl Flash"

    def action_refresh_disks(self) -> None:
        if isinstance(self.screen, DiskScreen):
            self.screen.refresh_disks()
        elif isinstance(self.screen, EmmcScreen):
            self.screen.scan()

    def action_toggle_dry(self) -> None:
        if isinstance(self.screen, (WorkScreen, ResultScreen)):
            return
        self.dry_run = not self.dry_run
        self.sub_title = "PROBELAUF · keine Schreibzugriffe" if self.dry_run else "Schreibmodus"
        if isinstance(self.screen, SummaryScreen):
            self.screen.on_mount()


def main() -> None:
    FlashApp().run()


if __name__ == "__main__":  # pragma: no cover -- launching the console requires a real terminal
    main()
