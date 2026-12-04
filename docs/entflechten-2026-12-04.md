# Entflechten-Analyse und Ponytail-Audit, 2026-12-04

Pflege-Runde (Auftrag f-31747077, Karte 3ACB6732). Nur gelesen, kein Code geändert.
Stand: `main@72a664b`, nachgezogen auf `main@202b4c4` (PR #28: Herzschlag aus `run`, echtes `report_now`). Methode: Skill `entflechten-analyse` (Schritte 1 bis 3) und
`/ponytail-audit`. Höchstens 3 Aufräumkarten, der Rest steht unten unter „Später“.

## Rahmen

- Gelesen: `CLAUDE.md`, `docs/entscheidungen.md` (zwei CI-Einträge vom 4.12., keiner
  berührt diese Runde), `docs/STATUS.md` (offene Punkte).
- **Bewusst, kein Befund:**
  - Die Stufe-2-Platzhalter in `agent/loop.py` (`factory_reset`, `open_access`,
    `esim_*`, `NotImplementedError` mit Spezifikationsabschnitt) sind von der Spezifikation
    so vorgesehen. `open_access` ist der Prüfanker für Sicherheitsgrundsatz 5
    (`tools/sim/pentest/checks_agent.py:477`).
  - `report_now` ist seit PR #28 (Karte 0DC50CB8) echt und deshalb kein Thema mehr.
  - `_TOKEN_DOMAIN_PREFIX` ist absichtlich doppelt (`agent/registration.py:81`). Das
    Agent-Image darf `fleet/` nicht importieren, ein Test sichert die Gleichheit.
  - Die breiten `except Exception` im Agenten (14 Stellen) sind einzeln begründet: Sie
    melden einen ehrlichen Fehler, statt die Schleife abzubrechen.
  - Die Test-Skips hängen alle an der Umgebung (Docker, `age`, Go, Root, MariaDB). Keiner
    ist abgeschaltet.

## Graph-Zusammenfassung

- **Schichtgrenzen halten:** `agent → protocol` 23, `fleet → protocol` 44, keine Kante
  `agent ↔ fleet` und keine von `protocol` nach außen. `tools` importiert alle drei
  Pakete.
- **Schwerpunkte:** `fleet/storage.py` hat 8794 Zeilen und 33 Importeure (Fan-in 1). Es
  ändert sich in 39 % seiner Commits mit `fleet/ui_routes.py` (3422 Zeilen, Fan-out 32).
  `agent/loop.py` hat 5060 Zeilen und Fan-out 17.
- **Mitänderungen** (212 Commits seit 1.10.): CSS mit `apartment.html` 44 %, Template mit
  zugehörigem `ui_*.py` 73 bis 88 % (erwartet), `tools/docs_screenshots.py` mit CSS 42 %.
  Die Screenshot-Werkzeuge hängen also an Layoutdetails.
- Es gibt keine Module ohne Importeur. Die fünf scheinbaren Treffer werden alle per
  `from agent import …` oder `python -m fleet.admin` genutzt.

## Befunde

Fehlerarten: **V** = versteckte Kopplung, **U** = unnötige Kopplung, **Ü** = Überflüssiges,
**S** = Sonderfall.

| # | Stelle | Art | Befund |
|---|---|---|---|
| B1 | `agent/safe_io.py:143` gegen `agent/loop.py:330, 2055, 2111, 2213, 3252, 4017, 4048`, `agent/commands_channel.py:401, 650`, `agent/heartbeat_sender.py:90`, `agent/reauth_backoff.py:85`, `agent/registration.py:246` | V (doppelte Lösung) | Zwölf Stellen schreiben atomar „von Hand“: feste `.tmp`-Datei, `write_text`, `replace`. `safe_io.write_bytes_safe` macht dasselbe gehärtet (`lstat`-Vorprüfung, `O_EXCL | O_NOFOLLOW`, `fsync`, Aufräumen bei Fehler). Die Handkopien folgen einem untergeschobenen Symlink auf `<name>.tmp` und rufen kein `fsync` auf, auch beim privaten Geräteschlüssel (`registration.py:246`). |
| B2 | `agent/safe_io.py:11-13` | V | Laut Docstring schützt `safe_io` `commands_last_event_id` und `commands_outbox.json`. Das stimmt nur fürs Lesen, das Schreiben (B1) läuft daran vorbei. |
| B3 | `_naive_utc` in `fleet/storage.py:1566`, `ui_apartment.py:609`, `ui_house.py:231`, `ui_tasks.py:124`, `ui_users.py:111`, `_ensure_naive_utc` in `alarms.py:156`, `rollout.py:101`, `_naive_utc_now` in `ui_auth.py:727` | V (doppelte Lösung) | Dieselbe Umrechnung steht achtmal da. Die Kopien begründen sich selbst mit „private duplicate rather than importing a leading-underscore helper“, das Problem ist also nur der fehlende öffentliche Name. |
| B4 | `_relative_duration`/`_duration_text` in `fleet/ui_house.py:243`, `ui_tasks.py:134`, `ui_apartment.py:621/641` | V (doppelte Lösung) | Der Dauertext („< 1 Min.“, „2 Std.“, „5 Tagen“) steht dreimal da. Ändert jemand den Wortlaut nur an einer Stelle, zeigen Hausansicht, Aufgaben und Wohnung verschiedene Texte. `fleet/ui_format.py` ist laut eigenem Docstring der eine Ort für Zeitformate, nimmt Dauern aber ausdrücklich aus. |
| B5 | `_BERLIN` in `fleet/ui_format.py:37`, `ui_portfolio.py:28`, `storage_wear.py:45`. `ui_portfolio.py:247-262` formatiert Ortszeit selbst. | V | Eine zweite Stelle für absolute Zeitformate neben `ui_format` („heute, HH:MM“). |
| B6 | `fleet/ui_apartment.py:1136` `_detail_status` gegen `fleet/ui_house.py:287` `_category` | V | Zwei Reihenfolgen „Alarm > Störung > veraltet > nie gemeldet > ok“ müssen übereinstimmen. Das steht nur im Docstring. |
| B7 | `fleet/ui_apartment.py:174-176` gegen `protocol/commands.py:78`, `agent/loop.py:236` | V | Die Grenzen 1 und 500 für `fetch_logs` und der Standardwert 200 stehen als Zahlen in UI und Agent. Der Kommentar sagt „not re-deriving“, es sind aber Kopien. |
| B8 | `_CONTENT_HASH_PATTERN` in `fleet/app.py:1164` und `fleet/external_api.py:51`. `_MAX_ID` in `fleet/ui_external.py:57` und `fleet/ui_users_routes.py:52`. | V | Kleine Wertkopien. |
| B9 | `tests/tls_support.py:43`, `tools/e2e/gen_test_ca.py:40`, `tools/mac_test_vm/fleet_local.py:63`, `tools/sim/env/tls.py` | V (doppelte Lösung) | Viermal derselbe Wegwerf-CA- und Leaf-Erzeuger (je 12 bis 18 `x509`-Aufrufe). Laut ihren Docstrings unterscheiden sie sich nur in SAN-Liste und `not_before`. |
| B10 | `tools/flash_image.py:15-66, 192-204` | S, U | Das CLI exportiert macOS-Interna (`_diskutil`, `_stable_id`, `flash_image`, `verify_disk`) wieder und verzweigt mit `if backend is macos`. Grund: Tests patchen diese Namen (58 Stellen in `tests/test_flash_image.py`). macOS läuft damit über einen anderen Aufrufweg als Linux und Windows. |
| B11 | `agent/loop.py:1189, 1208, 1959` | Ü | `send_heartbeat`, `receive_commands` und `report_result` reichen nur an `heartbeat_sender` und `commands_channel` durch. `send_heartbeat` ruft seit PR #28 `agent/heartbeat_reporter.py:18` über `agent.loop` auf, die anderen beiden nur `run` in derselben Datei. Sie dienen als Test-Einstiegspunkte (`tests/test_agent_loop_run.py:660`, `test_agent_backup_e2e.py:123`). |
| B12 | `fleet/storage.py` (8794 Zeilen) | U | Eine Klasse für alle Tabellen (Wohnungen, Befehle, Backups, Benutzer, WebAuthn, Verschleiß …). Viele UI-Änderungen berühren sie mit (siehe Graph-Zusammenfassung). |
| B13 | `tools/e2e/` | S | Seit 2026-09-28 inhaltlich unverändert (danach nur Lint), läuft nicht in der CI. Es deckt als Einziges den echten Watchdog-Tausch ab (`mac-test-vm` kann das laut Kopf ausdrücklich nicht). Ob es gegen den heutigen Agenten noch läuft, ist unbelegt. |
| B14 | `tests/test_agent_desired_state_reconciler.py:1094, 1182, 1404, 1415`, `tests/test_agent_loop_desired_state.py:212, 336, 400, 543` | S | 19 `time.sleep` in Tests, vor allem Thread-Rennen („give the second thread a chance“). Die Tests sind damit zeitabhängig, aber zurzeit nicht rot. |

## Lösungen (Neuentwurf)

### L1: Ein Weg für Zustandsdateien im Agenten → Karte 1, Vorrang 1

Behebt **B1, B2**. Alle zwölf Schreibstellen nutzen `agent.safe_io.write_bytes_safe`.
Dafür bekommt es einen `mode`-Wert je Datei (heute 0600 als Standard) und legt bei
Bedarf das Elternverzeichnis an. Die Hilfsfunktionen `_atomic_write_text` und
`_save_*`/`_write_*` fallen weg. Der Docstring von `safe_io` beschreibt danach, was
wirklich gilt.

- **Nutzen:** eine Härtung statt zwölf ungehärteter Kopien, `fsync` für alle
  Zustandsdateien, rund 40 Zeilen weniger.
- **Risiko:** mittel. Der Dateimodus kann sich von der umask (meist 0644) zu 0600 ändern.
  Leser von `state.env`, `health.env` und der LED-Statusdatei ist der Watchdog
  (Vertrag: `watchdog/check_contract.sh`). Je Datei ist zu prüfen, ob der Leser mit 0600
  auskommt, sonst ist der Modus ausdrücklich zu setzen.
  Sicherheitsnah (Grundsätze 3 und 5): Gegenlesen in der Hauptsession.
- **Tests:** `test_agent_safe_io.py`, `test_agent_registration.py`, `test_agent_loop*.py`,
  `test_agent_commands_channel.py`, `test_agent_heartbeat_sender.py`, Watchdog-Vertrag
  (`watchdog/check_contract.sh`, `watchdog/watch_test.go`). Neu, zuerst rot: Ein Symlink auf `<name>.tmp` darf bei
  keiner der zwölf Dateien das Ziel überschreiben.
- **Sichtbares Verhalten:** keines außer dem Dateimodus.

### L2: Ein Ort für Zeit- und Dauertexte in der Fleet-UI → Karte 2, Vorrang 2

Behebt **B3, B4, B5**. `fleet/ui_format.py` bekommt öffentlich `naive_utc(value)`,
`duration_text(seconds)` und `relative_duration(now, moment)` sowie die eine
`BERLIN`-Zone. `storage.py` behält seinen `_naive_utc`, oder `ui_format` importiert
ihn von dort. Die Richtung ist bei der Umsetzung zu wählen, `storage` darf nicht von
`ui_*` abhängen. Alle Kopien entfallen, auch das Ortszeitformat in `ui_portfolio`.

- **Nutzen:** rund 100 Zeilen weniger, ein Wortlaut für Dauern.
- **Risiko:** klein, reines Verschieben.
- **Tests:** vorher und nachher unverändert grün: `test_ui_house*`, `test_ui_tasks*`,
  `test_ui_apartment*`, `test_ui_portfolio.py`, `test_alarms.py`, `test_rollout*.py`,
  `test_ui_rollout.py`, `test_ui_auth*`. Neu, zuerst rot: ein Test, dass kein `fleet/*.py` außer
  `ui_format`/`storage` eine eigene `astimezone(UTC).replace(tzinfo=None)`-Kopie oder
  `ZoneInfo("Europe/Berlin")` enthält.
- **Sichtbares Verhalten:** keines.

### L3: Ein Testzertifikat-Erzeuger für Tests und Werkzeuge → Karte 3, Vorrang 3

Behebt **B9**. Eine Funktion `tools/test_tls.py: generate_ca_and_leaf(sans, not_before=…)`
ersetzt die vier Kopien. `tests/tls_support.py` importiert sie, Tests dürfen `tools`
importieren, `tools` aber nicht `tests`.

- **Nutzen:** rund 150 Zeilen weniger. Die Unterschiede (SAN-Liste, Gültigkeit ab
  Vergangenheit) werden Parameter statt einer Abweichung, die man kennen muss.
- **Risiko:** klein, nur Test- und Entwicklerwerkzeuge.
- **Tests:** alle TLS-Tests (`tls_support`-Nutzer, 30 Dateien) grün, dazu
  `tests/sim/*` und ein Lauf von `python -m tools.e2e.gen_test_ca` mit einer
  Prüfung der SAN-Liste.
- **Sichtbares Verhalten:** keines.
- **Stand:** umgesetzt (Karte 4912AE25), `tools/test_tls.py`.

### Später (keine Karte in dieser Runde)

- **L4 (B12):** `fleet/storage.py` nach Bereichen in Mixins oder Repositories aufteilen.
  Großer Nutzen, aber Risiko groß. Erst nach L2 und mit eigener Analyse.
- **L5 (B10):** `tools/flash_image.py` ohne Wiederexporte. Die Tests patchen
  `tools.flash.macos` direkt, der Zweig `if backend is macos` entfällt. Dafür müssen
  Tests umgeschrieben werden, also erst nach Absprache.
- **L6 (B6, B7, B8):** Statusreihenfolge aus `ui_house` exportieren und in `ui_apartment`
  nutzen. Die `fetch_logs`-Grenzen als Konstanten in `protocol.commands`. Die kleinen
  Wertkopien zusammenlegen.
- **L7 (B11):** Durchreicher in `agent/loop.py` streichen, sobald die Tests
  `commands_channel` direkt patchen. `heartbeat_reporter` importiert `send_heartbeat`
  dann direkt aus `heartbeat_sender`.
- **L8 (B13):** Einmal von Hand prüfen, ob `tools/e2e/run_all.sh` noch läuft. Wenn nein:
  reparieren oder die Watchdog-Szenarien nach `tools/sim` holen und `tools/e2e` löschen.
- **L9 (B14):** Sleeps in Thread-Tests durch Ereignisse (`threading.Event`) ersetzen.

## Ponytail-Audit

```
shrink 12 hand-rolled tmp+replace writers. agent.safe_io.write_bytes_safe. [agent/loop.py, commands_channel.py, heartbeat_sender.py, reauth_backoff.py, registration.py]
delete 3 extra test-CA generators. one tools/test_tls.generate_ca_and_leaf(sans, not_before). [tools/e2e/gen_test_ca.py, tools/mac_test_vm/fleet_local.py, tools/sim/env/tls.py]
shrink _naive_utc x8, _relative_duration x3, _BERLIN x3. fleet.ui_format public helpers. [fleet/ui_*.py, alarms.py, rollout.py]
yagni re-exports of tools.flash internals + `if backend is macos` branches. call _backend() only. [tools/flash_image.py]
delete pass-through send_heartbeat/receive_commands/report_result. import from heartbeat_sender/commands_channel. [agent/loop.py]
shrink _CONTENT_HASH_PATTERN x2, _MAX_ID x2, fetch_logs 1/500/200 copies. one constant each. [fleet/app.py, external_api.py, ui_external.py, ui_users_routes.py, ui_apartment.py]
```

Abhängigkeiten: Keine ist sicher entbehrlich. `pyotp` ließe sich mit `hmac` nachbauen,
bleibt aber, weil eigener Krypto-Code dem Grundsatz „nichts Erfundenes bei
Kryptografie“ widerspräche. `httpx2` ist begründet (TestClient unter Python 3.14).

`net: -~400 lines, -0 deps possible.`
