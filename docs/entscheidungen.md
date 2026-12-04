# Entscheidungen

Kurze Entscheidungen (ADR-Stil), neueste oben. Je Eintrag: Datum, Entscheidung, Grund.

## 2026-12-04: Externe Instanz: Zigbee2MQTT, Backup-Prüfung, MariaDB, Schlüssel im Pilot (Lino, Karte 6ADE9278)

- **Entscheidung (Lino, 4.12., Fragen 2, 3, 4, 5, 6):**
  - Zigbee2MQTT wird nur mitgesichert, wenn es im selben System wie thermoctl läuft. Läuft es
    getrennt (z. B. eigenes HA-Add-on), kommt es nicht ins Backup, und Add-on, Fleet und
    „Backup prüfen“ weisen darauf hin. Beim Umzug heißt das: Zigbee-Geräte neu koppeln.
  - „Wiederherstellen testen“ ist „Backup prüfen“ im Browser (Schlüssel bleibt lokal),
    Erinnerung alle 90 Tage.
  - MariaDB-Instanzen werden von Anfang an unterstützt: Das Gateway überträgt den Dump beim
    Einspielen in SQLite (Zeilenzahlen und `integrity_check` geprüft, sonst Abbruch).
  - Fleet zeigt von den Räumen einer Instanz nur die Zahl, wie gebaut. Namen können
    Mieterdaten enthalten.
  - Kein eigener Schlüsselweg für fremde Besitzer: Im Pilot ist Lino einziger Betreiber und
    Pilotnutzer, Mieter bekommen später gleich ein Gateway.
- **Grund:** Linos Antworten auf der Karte. Offen bleibt Frage 1 (wem der Backup-Schlüssel
  gehört).

## 2026-12-04: Umzug einer externen Instanz nutzt den Gerätetausch, kein eigener Weg (Karte 6ADE9278, Vorschlag)

- **Entscheidung (Vorschlag im Kurzkonzept, Lino entscheidet):** Der Umzug einer externen
  Instanz aufs Gateway ist eine zweite Datenquelle im vorhandenen Gerätetausch
  (Spezifikation 15.3: Schlüssel im Browser für das Gerät verschlüsselt, Einspielen nur in
  ein leeres Gateway). Das Backup der Instanz ist der vorhandene thermoctl-Datenpunkt,
  verschlüsselt mit `age`. Konzeptquellen liegen als Typst unter `docs/konzepte/<thema>/`,
  das PDF hängt an der Karte.
- **Grund:** Registrierung (Schritt 1) und Backups (Schritt 2) sind gebaut, Datenpunkt und
  Wiederherstellungsprogramm gibt es schon. Ein eigener Umzugs- oder Backupweg wäre eine
  zweite Lösung für ein gelöstes Problem.
- **Folge:** Neu sind nur Add-on-Seite, „Backup prüfen“ im Browser, die Quelle „externe
  Instanz“ mit Vorprüfungen und der Umzugsbericht. Fragen 1 bis 6 stehen auf der Karte.

## 2026-12-04: CI läuft auf Feature-Branches nur über den PR (Karte D837E75D)

- **Entscheidung:** `push` startet `ci.yml`, `go.yml`, `image.yml` und `docker.yml` nur auf
  `main` (plus Tags `v*`, wo veröffentlicht wird). Ein Branch läuft über seinen PR, ohne PR
  nur per `workflow_dispatch` (`ci.yml`). `concurrency` gruppiert nur PR-Läufe, ein neuer
  Commit bricht den älteren ab. Läufe außerhalb eines PR sind über `run_id` je eine eigene
  Gruppe.
- **Grund:** `push` auf jedem Branch plus `pull_request` ließ jeden PR-Commit doppelt laufen,
  auch jede Rotmeldung kam doppelt. Eine gemeinsame Gruppe auf `main` würde einen wartenden
  main-Lauf durch einen neueren ersetzen, auch ohne `cancel-in-progress`. Dann hätte nicht
  mehr jeder main-Commit ein eigenes Ergebnis.
- **Folge:** Wer nach grünen Tests einen Branch pusht, sieht CI erst im PR. Für einen
  Branch ohne PR gibt es `gh workflow run CI --ref <branch>`.

## 2026-12-04: Tests mit Deadline nutzen eine laufende Uhr ab Mittag, nicht die Wanduhr (Karte D837E75D)

- **Entscheidung:** Tests, die auf ihr eigenes `now()` warten (Health-Deadline), bekommen
  `tests.conftest.running_clock_from(start)`. Die Uhr startet bei einer festen Mittagszeit
  und läuft in Echtzeit weiter. Prüfungen ohne Wartezeit bekommen eine feste Uhrzeit.
- **Grund:** Eine eingefrorene Uhr erreicht die Deadline nie. Die Wanduhr liegt zwischen
  23:59 und Mitternacht außerhalb des Update-Fensters 00:00 bis 23:59, und der Test wird
  rot. Neue Uhrzeit-Abhängigkeiten findet ein lokaler Lauf der Suite mit der Uhr auf
  23:59:30 UTC (time-machine). Diesen Lauf vergleicht man mit einem um 12:00. Er gehört
  nicht in die CI, weil die TLS- und Packaging-Tests unter einer verstellten Uhr auch
  mittags scheitern.
