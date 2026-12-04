# Entscheidungen

Kurze Entscheidungen (ADR-Stil), neueste oben. Je Eintrag: Datum, Entscheidung, Grund.

## 2026-12-04: Protokoll 15, unbekannte Werte bleiben leer
Entscheidung: Version, Modus, Regelung, Geräte und Systemwerte dürfen fehlen.
Grund: Ist thermoctl nicht lesbar, wäre jeder Ersatzwert erfunden. Folge: erst Fleet,
dann Agents aktualisieren.

## 2026-12-04: Der Agent liest nur `GET /api/v1/health`
Entscheidung: ein Endpunkt, ein Token mit `health.read` (statt der vorhandenen Endpunkte,
Abschnitt 10 der Spezifikation). Grund: Der Agent braucht keine weiteren Rechte und sieht
keine Mieterdaten. Adresse und Tokendatei sind nur lokal einstellbar.

## 2026-12-04: Uhrabweichung aus dem `Date`-Header von Fleet
Entscheidung: `GET /healthz`, Genauigkeit rund 1 s. Grund: keine zweite Zeitquelle nötig,
die Alarmgrenze liegt bei 60 s.

## 2026-12-04: Spezifikationsplatzhalter gelten in Pflege-Runden nicht als tote Pfade (Karte 3ACB6732)

- **Entscheidung:** Die Stufe-2-Platzhalter in `agent/loop.py` (`factory_reset`,
  `open_access`, `esim_*` mit `NotImplementedError` und Abschnittsverweis) sind keine
  Aufräumbefunde. Eine Pflege-Runde schlägt sie nicht zum Löschen vor.
- **Grund:** Die Spezifikation verlangt sie so. `open_access` ist zudem der Prüfanker für
  Sicherheitsgrundsatz 5 (Pentest-Check). Sie zu löschen hieße, eine schon getroffene
  Entscheidung neu aufzurollen.
- **Folge:** Aufräumkarten zielen zuerst auf doppelte Lösungen
  (`docs/entflechten-2026-12-04.md`, L1 bis L3).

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
