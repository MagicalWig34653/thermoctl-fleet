# Emulierte Ersteinrichtung des CM5-Gateways

Spielt die Aufbau-Anleitung (`docs/konzepte/aufbau-prototyp/anleitung.typ`) in zwei VMs durch:
mit dem veröffentlichten Abbild, dem echten Flash-Werkzeug und einem echten Fleet-Container.

```
python -m tools.cm5_e2e.run --work <Ordner auf der SSD> [--release v0.12.0] [--minutes 90]
                            [--stage prepare|flash|boot|fleet]
```

Voraussetzungen: macOS auf Apple Silicon, `qemu`, `docker`, `gh`, Homebrew `e2fsprogs`, ein venv
mit `pip install -e '.[fleet,agent,flash]'`. Geschrieben wird nur unterhalb von `--work`; kein
echter Datenträger, kein Live-System. `--release HEAD` nimmt ein selbst gebautes Abbild aus
`<work>/HEAD/image/` (`*lite.img.xz` und `SHA256SUMS`) und das Flash-Werkzeug aus `HEAD`.

| Schritt | Was läuft |
|---|---|
| `prepare` | Abbild laden, Prüfsumme, Entpacken; `dummy_hcd` für den Pi-Kernel bauen; USB-Peripheral-Modus des CM5 aus `config.txt` und Device-Tree prüfen |
| `flash` | Debian-VM, Karte als Wechseldatenträger, `tools.flash_image` mit Verifikation |
| `boot` | QEMU `raspi4b` mit dem Pi-Kernel und initramfs aus dem Abbild; im Gateway prüft `guest.py` Dienste, USB-Gadget, DHCP, SSH-Menü, serielle Konsole, Ausschalten |
| `fleet` | Fleet-Container mit Test-Zertifikat, Agent aus dem Abbild-Digest, Gerät meldet sich |

Ergebnis in `<work>/<release>/report.txt`: PASS, FAIL oder MISSING (nicht gelaufen). Die serielle Ausgabe liegt in `serial-boot*.log`. Ein Start
dauert unter Emulation 10 bis 20 Minuten.

## Der ganze Weg gegen Fleet

```
python -m tools.cm5_e2e.journey --image <…lite.img.xz> --work <Ordner auf der SSD>
```

Hier läuft das System des Abbilds mit Netz in einer schnellen VM (Debian-Kernel, weil der Pi-Kernel keine
VM-Geräte kennt), Fleet auf dem Mac mit Test-Zertifikat, bedient im Browser: Wohnung anlegen, vorbereiten,
schreiben, einschalten, Bestätigungscode, erstes Lebenszeichen, thermoctl einrichten, Zertifikat erneuern und
ein fremdes ablehnen, Wartungsbefehle, Update, Netz weg und wieder da, Strom weg ohne Netz, Karte neu
schreiben mit falscher Uhr. Ergebnis und Bilder in `<work>/journey/`. Dauer etwa 45 Minuten.

- `SHA256SUMS` liegt neben dem Abbild. `--overlay` legt Rezept und Agent dieses Arbeitsstands auf die Karte
  (nur beim Entwickeln), `--only commands` läuft nur diesen späteren Schritt.
- Ein Container-Update führt das Gateway heute absichtlich nicht aus: Ihm fehlt die Außentemperatur. Der
  Test belegt diese Ablehnung in Fleet und danach den Tausch selbst mit vorgegebenen Messwerten.
- Nicht dabei: USB-Gadget, Pi-Kernel und Pi-Firmware. Dafür ist der Lauf oben da.

## Was anders ist als am Gerät (Lauf mit dem Pi-Kernel)

- BCM2711 (`raspi4b`) statt BCM2712, `kernel8.img` statt `kernel_2712.img`; die Pi-Firmware läuft
  nicht, `config.txt` wird deshalb nur gegen den Device-Tree des CM5 geprüft.
- USB: `dummy_hcd` statt `dwc2`; der „Laptop“ ist ein Netzwerk-Namensraum im selben System.
- Kein Netz auf `eth0`; der Fleet-Schritt startet den Agent in Docker auf dem Mac, nicht auf dem
  Gateway. Den ganzen Weg auf dem Gateway zeigt `journey.py`.
- `rpi-eeprom-update` schlägt fehl und langsame Dienste laufen in Zeitlimits: Folgen der Emulation.

## Nur an echter Hardware belegbar

1. Einbaurichtung und Sitz des CM5, Kühler, Temperatur, STAT-LED, Versorgung nur über USB-C.
2. Antenne: Wirkung von `dtparam=ant2`.
3. `rpiboot` mit BOOT-Schalter und Kabel; 64-GB-eMMC.
4. Flashen unter macOS (`diskutil`, `/dev/rdisk`, `sudo`, Festplattenvollzugriff, `debugfs`).
5. Pi-Firmware und `kernel_2712`; `dwc2` am USB-C-Anschluss.
6. macOS erkennt NCM und ACM, bekommt DHCP, `screen` auf `/dev/cu.usbmodem*`.
7. `eth0` und Firewall im echten Netz.
8. Batterie/RTC: Uhrzeit beim ersten Start ohne Netz.
9. UART/12-V-Messungen M1 und M2, Eigenheiten der Waveshare-Platine.
