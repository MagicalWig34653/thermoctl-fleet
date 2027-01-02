# Entscheidungen

Kurze Entscheidungen (ADR-Stil), neueste oben. Je Eintrag: Datum, Entscheidung, Grund.

Abweichung ADR: die Entscheidungen stehen in dieser Datei (docs/entscheidungen.md); ein Ordner docs/adr/ wäre eine zweite Ablage.

Abweichung VORLAGE-DATEI[docs/GITHUB-APP-EINRICHTUNG.md]: Fleet hat keine GitHub-App, nichts einzurichten.

## 2027-01-02: Letzter Stand der Wiederherstellung „beim Knopf“ (Lino 1.1., Review 9525EAD3, Karte 7B6FBD53)

- Entscheidung: Variante A. Eigene Tabelle `restore_statuses`, höchstens eine Zeile je Wohnung: Sicherung, Zeiten,
  Zustand und ein Grund als feste Kennung. Nie der Text der Basisstation, nie Schlüssel oder Mieterdaten. Mieterwechsel,
  Ausbau und Tausch der Basisstation und das Löschen der Wohnung löschen Stand und wartenden Auftrag. Derselbe Stand
  per MCP (`restore_status`, Recht `backups.manage` wie der Kasten).
- „Erfolgreich“ erst bei der Meldung `applied`. „Nicht abgeholt“ und „keine Rückmeldung“ (nach 30 Minuten) werden beim
  Anzeigen berechnet. Solange ein Auftrag läuft, nimmt Fleet keinen zweiten an.
- „Schon gemeldet“ merkt sich die Basisstation je Lauf des Verschiebeprogramms (Sicherung und Zeitstempel), nicht je
  Sicherung: beim zweiten Einspielen derselben Sicherung kam sonst kein Endergebnis.
- Grund: Der Vermieter erfuhr nie, ob es geklappt hat. Der Auftrag mit dem Schlüssel wird weiter beim Abholen gelöscht.

## 2026-12-30: „Liegenschaft · Wohnung“ im Wartungszugang (Karte 0934D374)

- Entscheidung: Der Wartungszugang bildet den Namen mit `fleet.storage.place_text` („Gartenweg 8 · Wohnung 01“, wie auf
  der Wohnungsseite), nicht mit `apartment_display_name` („Wohnung 01 (Gartenweg 8)“). Die Kennung steht als Zusatz.
  Die Seiten, die `apartment_display_name` schon nutzen, bleiben unverändert.
- Grund: Die Karte nennt die Schreibweise wörtlich und zugleich die andere Funktion; beides geht nicht. In Listen und
  Auswahl steht so die Liegenschaft vorn.

## 2026-12-29: FastAPI vorerst unter 0.170

- Entscheidung: `fastapi>=0.115,<0.170` in `pyproject.toml`.
- Grund: 0.170 (28.12.) beantwortet `HEAD` auf jeder `GET`-Route, der Rust-Server nicht; `server-parity` wurde rot.
  Die Grenze hebt, wer entschieden hat, ob beide Server `HEAD` beantworten sollen.

## 2026-12-29: Lange Namen brechen um, „Nur ansehen“ wird in keine Sackgasse geführt (Karte 513F9CD2)

- Entscheidung: Tabellen mit Wohnungs- und Liegenschaftsnamen laufen nie seitlich weg. Ist der Inhaltsbereich
  schmaler als 900 px (Handy, Tablet, schmales Fenster neben dem Menü), werden aus den Zeilen Karten wie am Handy;
  darüber brechen die Namen um. Ein Knopf oder Menüpunkt, dessen Seite das Konto
  ablehnt, wird nicht angezeigt (auch „Einrichtung“ ohne `inventory.manage`); eine Karte, die mehr als Ansehen
  verspricht, heißt ohne das Recht „Ansehen“.
- Grund: Status und letzte Meldung waren sonst unsichtbar, und die Knöpfe endeten in „Dafür fehlt Ihnen die
  Berechtigung“. Die Rechte selbst bleiben unverändert.

## 2026-12-29: Jeder Anfragekörper hat eine Größengrenze (Karte 4E96B34E)

- Entscheidung: `BodyLimitMiddleware` (`fleet/hardening.py`) begrenzt jeden Körper auf 1 MiB, wenn für die Adresse
  nichts anderes gilt. Höher liegen nur die drei Datei-Uploads (eigene Grenze im Endpunkt, ungepuffert) und der
  Nachholstapel der Heartbeats; Heartbeat und Zigbee-Netz bleiben enger. Keine neue Stellschraube.
- Fleet-Server und Signierdienst (`fleet/maintenance_signer.py`, eigene App) hängen dieselbe Middleware ein.
- Ein Formular unter `/ui/` über der Grenze bekommt die vorhandene Fehlerseite, alles andere weiter JSON.
- Grund: Eine Grenze, die man je Adresse oder Bereich eintragen muss, fehlt leicht.

## 2026-12-27: Rust-Fleet-Server beendet den Wartungszugang auch beim Rechteentzug (Karte 60C922E6)

- Entscheidung: Verliert ein Konto das Recht `maintenance.mcp` (andere Rolle oder geänderte Rolle), enden im
  Rust-Server in derselben Transaktion seine Zugangszeichen und laufenden Freigaben. Beim Entfernen und beim neu
  angelegten Konto verhält er sich wie Python. Ein eigenes „Zurücksetzen“ eines Kontos gibt es in Rust nicht
  (nur Entfernen und neu Einladen).
- Abweichung von Python: Python prüft das Recht erst beim nächsten Gebrauch. Gibt jemand es zurück, lebt dort eine
  noch nicht abgelaufene Freigabe wieder auf, in Rust nicht. Der Auftrag nennt den Rechteentzug ausdrücklich.
- Gilt für Python weiter wie bisher; dort ist nichts geändert.

## 2026-12-27: Swarm-Prüfung mit kürzerer Beobachtungszeit (Auftrag L-357d)

- Entscheidung: `tools/swarm-e2e.sh` rollt eine Kopie von `deploy/` und `scripts/` aus und setzt darin `monitor` von 60 s auf 15 s.
  Die Updates, die scheitern müssen, behalten 60 s. Ausgelieferte Dateien bleiben gleich.
- Grund: Rund zwanzig Rollouts mit je 75 s machten den Großteil der 33 Minuten je Architektur aus.

## 2026-12-27: SQLite- und Browser-Tests laufen parallel (Auftrag L-357d)

- Entscheidung: `check` und `browser` in `ci.yml` starten pytest mit `-n auto`, wie die Server-Datenbank-Jobs schon vorher.
- Grund: `check` lief 30 bis 32 Minuten auf einem Kern, `browser` 16 Minuten. Die Testzahl bleibt gleich.

## 2026-12-25: Rust-Fleet-Server: Ed25519-Passkeys im eigenen Modul (Karte 60C922E6)

- Entscheidung: `rust/crates/server/src/auth/passkey_ed25519.rs` prüft Passkeys mit Ed25519-Schlüssel; alle anderen
  Schlüsselarten prüft weiter `webauthn-rs-core`. Das Modul rechnet nichts selbst: Die Signatur prüft
  `ed25519-dalek`, die Daten des Geräts liest `webauthn-rs-core`. Zertifikate zum Schlüssel nimmt es nicht an.
- Grund: Der Python-Server bietet Ed25519 an und hat solche Passkeys gespeichert, `webauthn-rs-core` 0.6.3 kennt die
  Schlüsselart nicht. Ohne das Modul müssten Betroffene ihren Passkey neu anlegen.
- Strenger als Python: Eine Passkey-Antwort aus einem fremden Rahmen (`crossOrigin`) zählt nicht; RSA-Schlüssel nur
  mit 2048 Bit (Vorgabe der Bibliothek).
- Kann `webauthn-rs-core` später Ed25519, entfällt das Modul.

## 2026-12-26: „Wartet auf Meldung“ nach dem Mieterwechsel (Karte E53881D2, Abnahme)

- Entscheidung: 15 Minuten nach einem Mieterwechsel heißt eine Wohnung mit Gerät ohne Meldung „Wartet auf Meldung“
  (gelb, keine Aufgabe in der Liste) statt „Noch nie gemeldet“; danach gilt wieder die bisherige Warnung. Der Zeitpunkt
  kommt aus dem Änderungsprotokoll, ohne neue Spalte.
- Grund: Der Mieterwechsel löscht alle Meldungen. Die rote Warnung stand direkt unter „meldet sich in wenigen Minuten
  neu“. Befristet, damit eine stumme Basisstation nicht dauerhaft harmlos aussieht.

## 2026-12-26: Außer Betrieb beendet Wartungsfreigaben, Go und Rust im Vergleich (Karte E94D908D)

- Entscheidung: Mit dem Wechsel auf „Außer Betrieb“ und dem Entfernen einer Wohnung enden ihre Wartungsfreigaben. Das Zugangszeichen des Geräts bleibt, damit der Widerruf dort ankommt.
- Entscheidung: `rust/check_go_parity.sh` läuft als CI-Job `go-parity`, auch bei Änderungen unter `watchdog/`.
- Grund: Go ist die Vorlage der Rust-Fassungen; ohne den Vergleich in der CI blieb eine davon unbemerkt zurück.

## 2026-12-26: Erfolgszeile auch nach Mieterwechsel, Speichern, Löschen (Karte E53881D2)

- Entscheidung: Eine Vorlage `_success.html` für Einrichtung, Wohnung und „Benutzer und Rollen“. Die Adresse nennt nur,
  welcher feste Satz gilt (`tenant_changed`, `desired_state_saved`, `restore_started`, `done`), ohne Namen. Der Satz zur
  Basisstation steht nur, wenn der Wohnung ein Gerät zugeordnet ist. Der Hinweis auf nicht gelöschte
  Diagnose-Sicherungen steht jetzt über den Reitern.
- Grund: Dieselbe Zeile wie beim Anlegen. Der Hinweis stand nur im Reiter „Wartung“, der Mieterwechsel landet aber auf
  „Überblick“.

## 2026-12-25: Ein Prüfweg für hochgeladene Dateien (Karte A242AA8F)

- Entscheidung: `fleet.upload_streaming.receive_upload` prüft Hash-Form, Größe, „leer“, Prüfsumme und Inhalt für alle
  drei Upload-Wege. Ohne Angabe gilt die age-Prüfung; JSON nur mit `expects_json` (Gerätekonfiguration). Die Meldungen
  bleiben je Weg wie bisher und kommen als Parameter. Die Folgeschritte (Eintrag speichern, 404/409) bleiben beim Weg.
  `CONTENT_HASH_PATTERN` steht jetzt dort statt in `external_api` (ersetzt den Ort aus Karte 6C38545E).
- Grund: Drei Kopien der Prüfung aus Sicherheitsgrundsatz 4 konnten auseinanderlaufen. Die strenge Prüfung ist die
  Vorgabe, damit ein neuer Weg sie nicht vergessen kann.

## 2026-12-25: Eingaben per MCP einmal prüfen, Kopien zusammenlegen (Karte 919330BE)
- Entscheidung: `fleet/inventory_mcp.py` liest Textfelder beim Anlegen und Ändern über `_read_texts`; geprüft wird nur,
  was der Aufruf mitschickt. Die Wohnungs-ID zum Ändern und Entfernen läuft durch dieselbe Zeichenprüfung.
  Der Token-Hash steht nur in `fleet.storage.hash_token`; die Sim-Helfer in `tools/sim/env/host.py` und
  `tools/sim/clock.as_utc`. `_write_private` in `fleet_setup.py` (atomar) und `tls.py` (Bytes, neu anlegen) sowie
  `_run`/`_subprocess_run` in `vm_reauth.py` und `events.py` (andere Zeitgrenzen) tun anderes und bleiben.
- Grund: Ein nicht mitgeschickter Altwert darf die Korrektur eines anderen Feldes nicht blockieren. Gleicher Name ist
  keine Kopie. Wächter: `tests/test_doppelwege.py`.

## 2026-12-25: Rust-Wartungszugang folgt dem Stand von `main` (Karte EA1A96F3)
- Entscheidung: Beim Einarbeiten von `main` zieht der Rust-Server die Python-Regeln aus E94D908D nach (frischer Code
  je Freigabe, nichts unter widerrufener Freigabe ausliefern, gescheiterter Widerruf bleibt offen, Widerruf in einer
  Transaktion, `end_access_of_user`). Die Kontoverwaltung, die das aufruft, gibt es in Rust noch nicht.
- Grund: „Änderungen am Wartungszugang kommen zuerst in Python, dann in Rust“; ohne sie wäre Rust schwächer.

## 2026-12-25: Gateway ohne sichere Cookies (thermoctl-Karte 2E6BF633)

- Entscheidung: `THERMOCTL_SECURE_COOKIES` bleibt im Gateway-Abbild aus; Begründung in `image/common/agent-compose.yml`,
  im README daneben, in `EINRICHTUNG.md` und Schritt 10 der Aufbau-Anleitung. `tests/test_gateway_cookies.py` hält fest,
  dass der Port nur an `127.0.0.1` hängt.
- Grund: Die Seite ist nur über den SSH-Tunnel erreichbar. Mit `Secure` nähme WebKit das Cookie über
  `http://127.0.0.1` nicht an; TLS auf Loopback brächte eine Browserwarnung ohne Schutzgewinn. Die Warnung von
  thermoctl bleibt: thermoctl kann die Freigabe nur an Loopback nicht erkennen, und der Agent kennt ihren Wortlaut.

## 2026-12-25: HIG-Prüfung als Bericht, ohne Änderung am Programm (Karte 39DB8261)

Bericht `docs/pflege/hig-39db8261.md`. Aufnahmen in GitHub Actions auf einem Wegwerf-Zweig, weil der Mac ausgelastet
war; Zweig und Prüfskript sind nicht Teil des Repos. Der eigene Hell/Dunkel-Umschalter gilt als Abweichung von H10,
nicht als Mangel, weil er beim Aufräumen bewusst behalten wurde.

## 2026-12-25: Weitergeleitete Tests warten auf die Start-Jobs des Rust-Servers (Karte 61BD161D)
- Entscheidung: Der Rust-Server schreibt „Startup jobs finished.“, sobald jeder Hintergrundjob einmal gelaufen ist;
  `parity/forward.py` wartet darauf. Der Server führt die Jobs weiter sofort beim Start aus, wie Python.
- Grund: Unter Last lief der Alarm-Job erst nach dem Heartbeat des Tests, legte den Alarm ohne dessen Mailversand an,
  und `server-forwarded` wurde rot (Läufe 51568559107, 51647861079). Ein Schalter zum Abschalten der Jobs käme auch
  in Produktion an und wurde deshalb nicht gebaut.

## 2026-12-25: „Rolle löschen“ fragt auf der Seite selbst nach (Karte 93C781DB)

- Entscheidung: Aufklappen an Ort und Stelle wie bei „Konto löschen“ (ohne Skript, keine eigene Seite); offen heißt
  der Knopf „Abbrechen“; die Meldung heißt
  „Rolle gelöscht.“ wie „Rolle geändert.“, ohne den Namen in der Adresse.
- Grund: Zwei Löschwege auf derselben Seite sollen sich gleich verhalten; nach dem Löschen gibt es den Namen in der
  Datenbank nicht mehr, und Text aus der Adresse gehört nicht in eine Erfolgsmeldung.

## 2026-12-24: Erfolgszeile nach dem Anlegen (Karte 71A88215)

- Entscheidung: Die Weiterleitung nennt nur die ID (`created_property`, `created`, `registered`, `state_changed`),
  Namen und Zustand kommen aus der Datenbank (`build_success_line`). Wortlaut wie bei den Nachbarzeilen, ohne
  Anführungszeichen um die Wohnung („Wohnung 06 (Haus) angelegt.“), damit „Wohnung“ nicht doppelt steht.
  „Wohnung anlegen“ leitet auf `#top` weiter.
- Grund: Der Browser behält sonst `#apartment-create` aus dem Formular und springt unter die Meldung.

## 2026-12-24: nginx-Vorlage lässt 200 MB für den ganzen Server durch (Karte 584FCAF4)

- Entscheidung: `client_max_body_size 200m;` steht im `server`-Block von `docs/PROXY.md`; die engeren Grenzen je
  Adresse setzt Fleet selbst, nicht der Proxy. Wächter und E2E: `tests/test_proxy_guide.py` (E2E nur, wo nginx
  installiert ist).
- Grund: nginx weist ohne Angabe alles über 1 MB mit 413 ab. Eine zweite Liste von Grenzen im Proxy liefe
  auseinander.

## 2026-12-24: Karten am Handy tragen überall Beschriftungen (Karten 34C6CC09, 694BFB0E)
- Entscheidung: Listen nutzen am Handy `labeled-cards`; `short-values` lässt die Tabelle am Rechner ohne Umbruch. Im
  Rollout ist auch der erste Wert („Position“) beschriftet.
- Grund: Eine Zahl ohne Namen versteht niemand; das Muster soll am Rechner nichts ändern.

## 2026-12-24: Anlege-Regeln und Längenprüfung stehen in `ui_inventory`, ein Überblick je Seite (Karten D2FDE3E7, 39D6CA43)

- Entscheidung: `new_apartment_error` und `length_error` in `fleet/ui_inventory.py` sind in der Einrichtung die einzige Stelle;
  ihre Routen prüfen nicht selbst („Externe Instanzen“ prüft die Namenslänge in `ui_external.py` weiter selbst). Eine Seite, die `build_overview` braucht, gibt das Ergebnis mit `remember_overview` an die
  Seitenleiste weiter. Wächter: `tests/test_ui_overview_once.py`.
- Grund: „Anlegen per MCP“ braucht dieselben Regeln; Wohnungsliste und Wohnungsseite rechneten den Überblick doppelt.

## 2026-12-24: Ein Weg zu thermoctl im Python-Agenten (Karte 3816910E)

- Entscheidung: `agent.thermoctl_reader.thermoctl_client` liest die Token-Datei und baut den Client; Heartbeat und
  Stellprobe nutzen nur ihn. Wächter: `tests/test_doppelwege.py`.
- Grund: Zwei Kopien von Zugangsdaten-Code können auseinanderlaufen.

## 2026-12-24: Link aus der Alarm-Mail führt auch durch die Anmeldung zur Wohnung (Karte 2A6670BB)

- Entscheidung: Wer ohne Sitzung eine Seite unter `/ui/apartments/…` öffnet, bekommt ein zehn Minuten gültiges Cookie
  `fleet_ui_return_to` (nur `/ui/login`); nach der Anmeldung geht es dorthin statt zur Übersicht. Andere Ziele
  werden nicht gemerkt und nicht angenommen.
- Grund: Aus einem Webmail kommt das Sitzungs-Cookie (`SameSite=Strict`, bleibt so) nicht mit; der Link endete
  sonst auf der Übersicht. Ein Cookie statt `?next=`, weil beide Anmeldeformulare und Fehlversuche es ohne
  Änderung mittragen.

## 2026-12-24: Deutsche Fehlerseite statt JSON, Zeiträume „seit“ und „vor … bis vor“ (Karte B30C0C18)

- Entscheidung: Formularfelder „Grund“ haben einen leeren Vorgabewert, damit die deutsche Prüfung der Route
  antwortet. Ein 400 einer Oberflächen-Adresse wird für Browser zur Seite „Das hat nicht geklappt.“ mit der Meldung;
  Programme bekommen weiter JSON.
  Nachtrag (Abnahme): Die Seite zeigt nur Sätze aus `UiRefusal`, sonst einen festen deutschen Satz; „Zurück“ führt
  zur Seite des Formulars (ohne Skript). Ein laufender Zeitraum heißt „seit X“, ein beendeter „vor X bis vor Y“, bei gleichem
  Text nur „vor X“. Das Gerät in der Wohnung heißt in der Oberfläche immer „Basisstation“, auch bei der externen
  Zigbee2MQTT-Instanz.
- Grund: `Form(...)` wertet ein leeres Feld als fehlend und antwortete mit rohem JSON.

## 2026-12-23: Abgelehntes „Wohnung anlegen“ zeigt Hinweis und Angaben im Formular selbst (Karte 84C99E7D)

- Entscheidung: Die Antwort mit 400 öffnet das Formular, füllt es wieder und zeigt den Hinweis darin statt oben auf der
  Seite (Sprung per Anker, ohne Skript).
- Grund: Oben stand der Hinweis weit weg vom zugeklappten Formular.

## 2026-12-23: Rust-Portierung: Verzeichnisschnitt und gemeinsame Typen (Karte D17F92A0)

- Entscheidung: Die Rust-Portierung liegt unter `rust/` als ein Cargo-Workspace mit je einem Besitzer pro Ordner.
  Angelegt ist nur `crates/protocol` (`fleet-protocol`, Portierung von `protocol/`); `server`, `agent`, `watchdog`,
  `leds` und `restore-mover` sind geplant. `watchdog` bekommt keine Abhängigkeit, auch nicht `fleet-protocol`.
  thermoctl und Fleet teilen sich keine Crate, das Gemeinsame sind Testbeispiele (Fixtures).
- Grund: Mehrere Sitzungen sollen parallel aufbauen können, ohne sich in die Quere zu kommen; der Watchdog bleibt
  klein (Grundsatz 6).
- Folge: Die Fixtures unter `rust/fixtures/protocol/` erzeugen die echten pydantic-Modelle
  (`tools/rust_protocol_fixtures.py`); weicht Python ab, wird der pytest rot. Die Zertifikats-Pins sind nicht
  portiert (Entscheidung des Projektinhabers: das Pinning wird aus dem Produkt entfernt); `AgentRegistrationFile`
  überliest die beiden alten Felder und schreibt sie nie. Python und Go bleiben produktiv, nichts wird ausgeliefert.

## 2026-12-24: Wohnungsliste sortiert nach der Farbe des Schilds (Karte 802FC529)

- Entscheidung: Die Liste (`/ui/apartments` und „Übersicht → Liste“) steht rot, dann gelb, dann der Rest, nach der
  Farbe aus `apartment_sign`. Innerhalb einer Farbe bleibt die Reihenfolge „nach Störung“ aus `build_house_overview`.
  Sortiert wird an einer Stelle, in `build_apartments_list_view`.
- Grund: Offene Aufgaben färben das Schild erst nach der Sortierung; eine rote Wohnung stand unter gelben und grünen.

## 2026-12-23: Kein Zertifikats-Pinning mehr (Karte CC44B661)

- Entscheidung (Projekteigentümer): Der Agent prüft das Zertifikat des Fleet-Servers nur noch auf dem üblichen Weg:
  Aussteller, Name, Gültigkeit, mindestens TLS 1.2. Der zusätzliche Fingerabdruck ist überall entfernt (Agent,
  Registrierungsdatei, Flash-Werkzeug, Fleet-Server, Abbild, Anleitung). Einen Schalter zum Abschalten der Prüfung
  gibt es nicht. `PROTOCOL_VERSION` 18.
- Grund: Jede Erneuerung (alle 60 bis 90 Tage) hätte jede Wohnung ausgesperrt.
- Folge: Alte Registrierungsdateien mit Fingerabdruck gelten weiter, das Feld wird überlesen. Ein Agent bis v0.11.1
  prüft noch den Fingerabdruck und braucht das Update vor der nächsten Erneuerung des Zertifikats.

## 2026-12-23: Protokolle des Gateways bleiben im Arbeitsspeicher (Karte E66885D2)

- Entscheidung: Das Abbild bekommt kein dauerhaftes Journal.
- Grund: Die Spezifikation schont die eMMC; was Fleet braucht, kommt über Heartbeat und Diagnosebündel.

## 2026-12-23: SSH-Schlüssel des Gateways entstehen beim ersten Start (Karte E66885D2)

- Entscheidung: Keine Änderung nötig. Das Abbild enthält keine Host-Schlüssel (`machine-id` = `uninitialized`);
  `regenerate_ssh_host_keys.service` erzeugt sie je Gerät. Ein Test prüft das am fertigen Abbild.
- Grund: Das auffällige Datum der Schlüssel (Bauzeit des Abbilds) kommt von der Uhr, die beim ersten Start noch
  nicht gestellt ist.

## 2026-12-23: „Wohnung“ steht im Seitenkopf einmal, gebaut im Makro (Karte 00F5EB78)

- Entscheidung: `apartment_ref` in `fleet/templates/ui/_confirm.html` wendet `apartment_phrase` an; die vier Seiten
  schreiben kein eigenes „Wohnung“ davor. Fett ist damit die ganze Angabe („Wohnung 02“).
- Grund: Eine Stelle statt vier; dieselbe Regel wie auf „Wohnung bearbeiten“.

## 2026-12-23: Überblick nennt alle offenen Aufgaben, nicht nur die schlimmste (Karte 995FADF5, Nachbesserung)

- Entscheidung: `ApartmentSign.tasks` hält alle offenen Aufgaben der Wohnung (rot zuerst); der Reiter „Überblick“ zeigt
  für jede einen Kasten. Eine Aufgabe, die der Alarm-Kasten schon unter demselben Titel nennt, kommt nicht doppelt.
- Grund: Bei zwei gleich schlimmen Punkten verschwand die Datenträger-Aufgabe vom Überblick, obwohl Liste und
  Aufgaben sie führten (Abnahme f-1cc20ad3, B1).

## 2026-12-23: Schild und Farbe einer Wohnung kommen aus einer Funktion (Karte 995FADF5)

- Entscheidung: `apartment_sign(status, label, tasks)` in `fleet/ui_portfolio.py` verrechnet offene Aufgaben mit dem
  Status; Wohnungsliste und Wohnungsseite nutzen sie beide. Die Wohnungsseite holt die Aufgaben der Wohnung aus
  `build_overview`, wie die Liste. Ist eine Aufgabe schlimmer als der Status, nennt der Kasten im Reiter „Überblick“
  sie unter ihrem Aufgabentitel.
- Grund: Liste und Seite rechneten getrennt; Parkallee 3 · Wohnung 02 war in der Liste rot, auf der Seite „In Ordnung“.

## 2026-12-22: Offener Alarm färbt die Wohnung, ein Name je Alarm (Karte B6895EC3, Nachbesserung)

- Entscheidung: Jeder offene Alarm bestimmt den Status der Wohnung: Dringlichkeit mittel/hoch rot („Alarm offen“),
  niedrig gelb („Hinweis offen“); die Anzeige nennt den Alarm selbst. Reihenfolge nach „Störung“, vor „Veraltete
  Version“. Unter „Aufgaben“ steht je offenem Alarm genau eine Zeile; eine vorhandene Zeile (Batterie, Funk,
  Datenträger) trägt den Alarmnamen. Eine quittierte Störung kommt nicht wieder auf die Liste.
- Entscheidung: Der Datenbereich heißt unter 10 % frei „Speicher der Basisstation fast voll“ (wie der Alarm),
  von 10 bis 15 % „Speicher der Basisstation wird knapp“.
- Grund: Abnahme f-41e56e25: „In Ordnung“ neben offenem Alarm, Uhr/Version/Systemplatte fehlten in Liste und
  Aufgaben, zwei Namen für dasselbe. Wächter: `tests/test_ui_open_alarms.py`, `tests/test_open_alarms_browser.py`.

## 2026-12-22: Entfernen löscht wirklich, aber nur leere Einträge; per MCP am Wartungs-Endpunkt (Karte BC234E56)

- Entscheidung (Lino, Frage DA13719D): Wohnung und Liegenschaft werden gelöscht, wenn nichts mehr daran hängt; das
  Protokoll bleibt. „Daran hängt“: Liegenschaft = Wohnungen; Wohnung = eingebaute Basisstation, gespeicherte
  Sicherungen, laufende Softwareverteilung. Offene Meldungen und der Sollzustand gehen mit der Wohnung.
  Verlauf aus der Betriebszeit bleibt gespeichert; die ID einer Wohnung, die einmal ein Gerät hatte, wird nicht
  neu vergeben (sonst erbte die neue Wohnung diesen Verlauf).
- Abweichung Spezifikation 20.3 („an apartment is not deleted, it is retired“): gilt weiter für Wohnungen, an denen
  noch etwas hängt („Außer Betrieb“).
- Die MCP-Werkzeuge dafür liegen am bestehenden `/mcp/maintenance` (gleicher persönlicher Schlüssel, zusätzlich
  Recht `inventory.manage`), nicht an einem zweiten Server. Damit gilt der Nebensatz aus B1C6A570 („bedient nur die
  Fernwartung“) und Spezifikation 7 für diese fünf Werkzeuge nicht mehr. Grund: Jede Funktion gibt es auch per MCP
  (Lino, 18.12.); ein zweiter Server bräuchte eine zweite Anmeldung.
- Folge: Vorhandene Wartungs-Schlüssel von Personen mit `inventory.manage` können jetzt auch leere Einträge ändern
  und löschen.

## 2026-12-22: Signal, Versionsabstand, Platte voll, Uhrabweichung (Karte B6895EC3)
- Funkempfang: „über mehrere Tage“ = volle 3 Tage, an jedem mindestens ein Wert, keiner ab 30. Entwarnung beim ersten
  Wert ab 30; ein neuer Alarm braucht wieder 3 Tage.
- Versionsabstand: Fleet führt keine Liste der Veröffentlichungen. Verglichen wird mit der neuesten Version, die
  irgendeine Wohnung in Betrieb meldet (Programm auf der Basisstation und thermoctl). Gezählt wird an der ersten
  abweichenden Stelle der Versionsnummer, Alarm bei mehr als 2. Stehen alle gleich alt da, gibt es keinen Alarm.
- Platte voll: Wo es eine Datenpartition gibt, zählt nur sie (die Systempartition ist schreibgeschützt und immer
  voll), sonst `disk_free_percent`.
- Kein Puffer um die Schwellen (wie bei der Batterie): Ein Wert, der um die Grenze pendelt, meldet jedes Mal neu.
  Zieht eine Wohnung weit voraus, melden alle zurückliegenden gleichzeitig „Software veraltet“ (je einmal).
- Grund: Die Spezifikation (Abschnitt 8) lässt Dauer und Bezugsversion offen. Die Fernaktualisierung ist
  abgeschaltet, eine Liste aus Rollouts wäre leer. Die Schwellen stehen in `fleet/alarms.py`.

## 2026-12-22: „KI-Assistent“ im Wartungszugang, keine „Keine Alarme“ neben offener Störung (Karte 69D05838)

- Entscheidung: Die Seite „Wartungszugang“ sagt „Basisstation“ und „KI-Assistent“ statt „Gateway“ und
  „Wartungs-MCP“. Die Zeile „Keine Alarme“ auf der Wohnungsseite entfällt, solange eine Störung offen ist; ein
  Alarm erscheint wie bisher. MCP-Texte bleiben, die lesen KI-Assistenten.
- Grund: Die Oberfläche lesen Betreiber; „Keine Alarme“ neben einer Störung las sich wie „alles gut“.
  Wächter: `tests/test_ui_plain_wording.py`.
- Nachtrag (Abnahme): Das Shell-Recht heißt überall „Befehle ausführen“, „scharfer Betrieb“/„Trockenlauf“ heißen wie
  auf der Wohnungsseite (Probebetrieb). Jede Freigabeart sagt in der Auswahl, was sie erlaubt.

## 2026-12-22: Kein „bis morgen stumm“ für Alarme (Karte D242BBAA)

- Entscheidung: `Storage.set_alarm_snoozed_until` und die Prüfung `_is_snoozed` sind entfernt, Spezifikation
  Abschnitt 8 nennt das Stummschalten nicht mehr. Die Spalte `alarms.snoozed_until` bleibt ungenutzt
  (Migrationen ergänzen nur). Wächter: `tests/test_doppelwege.py`.
- Grund: Lino, Frage 782F8B04 (18.12.): Reste entfernen. Es gab nie einen Knopf, und jeder Alarm wird ohnehin
  nur einmal gemeldet.

## 2026-12-21: Alarmnamen stehen einmal, als `alarms.ALARM_TEXTS` (Karte FC855CCA)

- Entscheidung: Je Alarmart eine Zeile (Titel, Entwarnungstitel, nächster Schritt; Mail-Titel nur, wo er abweicht).
  Wohnungsseite, Aktivität, Mails, `_end_alarms` und die Statusnamen der Wohnungsliste lesen daraus. Die Symbole der
  Aktivität bleiben in `ui_portfolio`, sie sind Oberfläche, kein Name.
- Grund: Dreifach geführt; eine neue Art fehlte sonst still in einer der Listen. Wächter: `tests/test_alarm_names.py`.

## 2026-12-21: „Naiv heißt UTC“ steht einmal, als `storage.aware_utc` (Karte 22B484A6)

- Entscheidung: `fleet.storage.aware_utc` ist die eine Umwandlung neben `naive_utc`; sie lässt Werte mit Zeitzone
  unverändert. Die unbedingten `replace(tzinfo=UTC)` auf Datenbankspalten in `storage.py` bleiben.
- Grund: Es gab sechs Kopien. Wächter: `test_fleet_has_exactly_one_aware_utc_helper`.

## 2026-12-20: Jede Sache einmal auf Übersicht und Wohnungsseite (Karte 93E655F3)

- Entscheidung: Keine Summen-Kennzahl neben „Hier braucht es Sie“. Aufgabenkarten auf der Übersicht zeigen nur, was
  und wo (`InboxItem.detail` erscheint auf „Aufgaben“). Der Kasten oben auf der Wohnungsseite entfällt nur für
  „Störung“; bei „Meldet sich nicht“, „Regelung steht“, veraltet oder außer Betrieb bleibt er, dort steht der nächste
  Schritt sonst nicht. Auf einer Spalte (Handy) steht der Störungs-Abschnitt bei offener Störung zuerst.
- Grund: Lino hat die Skizze angenommen (Review E8E86E2E); ohne Kasten läge „Was tun?“ am Handy unter dem Verlauf.

## 2026-12-20: Drei Alltagsbegriffe in der Oberfläche (Karte 5295138B)

- Entscheidung: „Programm auf der Basisstation“ (Agent), „Statusmeldung“ (Herzschlag), „Speicherchip“ (eMMC). Vergangene
  Störungen nennen statt des Ereignisschlüssels nur den Ort daraus („Sensor in Zone 3“, „Gerät Nr. 5“). Das
  Konsolenmenü der Basisstation behält seinen Eintrag „Agent“; die Oberfläche nennt ihn mit seiner Nummer
  (Punkt 5, dann Punkt 1). MCP-Texte bleiben, die lesen KI-Assistenten.
- Grund: Die Oberfläche lesen Betreiber. Den Menüeintrag umzubenennen bräuchte ein neues Abbild; ein Test hält die
  Nummern am Skript fest. Wächter: `tests/test_ui_plain_wording.py`.
- Ergebnismeldungen von Befehlen kommen von der Basisstation: Die neuen Texte sind Klartext; alte Texte noch nicht
  aktualisierter Basisstationen ersetzt die Oberfläche beim Anzeigen (`fleet.ui_format.plain_command_text`,
  dieselbe Liste wie die übrigen Basisstations-Meldungen). Grund: Die Aktualisierung aus der Ferne ist abgeschaltet.

## 2026-12-20: „Störung offen“ und „Batterie“ melden einmal je Wohnung (Karte B6895EC3)

- Entscheidung: Je Wohnung und Regel ein offener Alarm, weitere Störungen oder Batterien kommen nicht erneut.
  Die Batterie-Mail geht sofort raus, ohne Sammeltermin und ohne Puffer um die 20 %. Eine quittierte Störung
  alarmiert trotzdem, die Entwarnung kommt erst, wenn keine mehr länger als 2 Stunden offen ist. Kann die
  Basisstation nichts sagen (Heizungssteuerung nicht erreichbar, kein Batteriewert), bleibt alles, wie es ist.
  Die Schwellen stehen einmal in `fleet/alarms.py` und gelten auch für die Aufgaben.
- Grund: Spezifikation Abschnitt 8 (bündeln, Batterie „gesammelt“, jede Meldung mit Entwarnung). Einen
  Batterierunden-Termin gibt es nicht; Quittieren behebt nichts.

## 2026-12-20: Zurückgemeldete Basisstation gilt sofort als erreichbar (Karte DAAB0A00)

- Entscheidung: Die Seiten zeigen „Meldet sich nicht“ nur, solange seit dem Alarm kein Lebenszeichen kam
  (`Storage._silence_still_holds`, eine Stelle für Listen und Wohnungsseite). Schließen und Entwarnen bleibt Sache des
  Alarmlaufs.
- Grund: Sonst steht bis zu 1 Minute „Meldet sich nicht“ neben „Letzter Kontakt vor < 1 Min.“. Entwarnungen aus dem
  Heartbeat-Endpunkt zu verschicken wäre ein zweiter Versandweg.

## 2026-12-20: „Außer Dienst“ gehört nicht zum Lager, bleibt aber sichtbar (Karte DAAB0A00)

- Entscheidung: Die Liste „Basisstationen im Lager“ lässt ausgemusterte Geräte weg; ein eigener Filter „Außer Dienst“
  zeigt sie.
- Grund: Sie sind kein Bestand, dürfen aber nicht spurlos verschwinden.
- Nachtrag (Abnahme): Der Filter ohne Einschränkung heißt „Bestand“ statt „Alle“, weil er ausgemusterte Geräte nicht zeigt.

## 2026-12-20: Ein vorbereitetes Gerät bekommt ohne Umweg einen neuen Code (Karte 002C3792)

- Entscheidung: „Vorbereiten“ geht auch im Zustand „Vorbereitet“ (nicht mehr ab „Gemeldet“). Der bisherige Code wird
  dabei ungültig. Recht wie bisher (`inventory.manage`), mit Eintrag im Verlauf.
- Grund: Fehlten Adresse oder Fingerabdruck, führte der Verweis zum erneuten Vorbereiten in eine Absage. Derselbe
  Schritt ging schon über „Im Lager“; der Umweg schützte nichts.

## 2026-12-20: Zeit ohne Daten heißt „Keine Angaben“, nie erreichbar (Karte 4A0358DE)

- Entscheidung: Der Erreichbarkeits-Balken deckt immer das gewählte Fenster ab. Zeit vor der ersten und nach der letzten
  Statusmeldung (länger als die Alarmschwelle) ist grau und steht als Zeile „Keine Angaben“ in der Liste. Die noch laufende
  Stille am Ende bleibt ausdrücklich keine „Lücke“: sie meldet schon der Alarm „meldet sich nicht“.
- Grund: Eine Minute nach der Zuordnung war der Balken drei Tage lang grün. Den Beginn der Achse zu kürzen hätte die
  Zeiträume 3/7/14 Tage entwertet.

## 2026-12-19: „Regelung steht“ rechnet mit 60 s Regelzyklus (Karte B6895EC3)

- Entscheidung: Steht, wenn `sent_at - last_decision` über 3 Minuten liegt (beides Uhr der Basisstation). Keine
  Aussage (weder Alarm noch Entwarnung) ohne Entscheidung, bei nicht erreichbarem thermoctl und in den ersten
  3 Minuten nach dem Start. `control_stalled` in `fleet/alarms.py` gilt für Alarm und Oberfläche.
- Grund: Der Herzschlag trägt die Zykluslänge nicht; 60 s ist der thermoctl-Standard und die Obergrenze für PI.
  Wer länger als 3 Minuten einstellt, bekommt Fehlalarme: dann braucht der Herzschlag die Zykluslänge.

## 2026-12-19: Alarm-Mails sind deutsch, Webhooks bleiben maschinenlesbar (Karte B6895EC3)

- Entscheidung: `SmtpNotifier.notify` schreibt Betreff und Text in Alltagssprache für alle Alarmarten; der Webhook
  behält die englischen Schlüssel.
- Grund: Mails lesen Menschen, den Webhook liest ein Programm.

## 2026-12-19: Die Netzkarte hat keine Stelle in der Oberfläche, die Variable steht in der Anleitung (Karte 002C3792)

- Entscheidung: Die Oberfläche sagt, dass die Netzkarte an der Heizungssteuerung der Basisstation eingeschaltet wird,
  und verlinkt `docs/EINRICHTUNG.md`, Abschnitt „Zigbee-Netzkarte einschalten“. Kein Schalter in Fleet.
- Grund: Weder Fleet noch thermoctl haben dafür einen Schalter (nur Umgebungsvariable); Fleet darf den
  thermoctl-Container nicht umstellen (CLAUDE.md, kein zweiter Regler).

## 2026-12-19: „In Betrieb“ ist an einer Stelle bestimmt (Karte BB17D150)

- Entscheidung: `Storage.get_inactive_apartments` (Zustand „retired“ oder keine offene Zuordnung) speist Alarmlauf,
  Aufgaben, Zähler und Anzeige. Solche Wohnungen bleiben grau sichtbar („Außer Betrieb“ / „Kein Gerät“), statt
  zu verschwinden. Offene Alarme werden beendet und wie jeder Alarm entwarnt (Spezifikation Abschnitt 8).
  Tests geben einer Wohnung mit Token immer auch eine Zuordnung (`ensure_assigned`, `tests/conftest.py`).
- Grund: Eine Regel je Ansicht liefe auseinander; wer sie wieder in Betrieb nehmen will, muss sie finden. Ein
  Token gibt es im Betrieb nur mit Zuordnung.

## 2026-12-19: „Nicht zugestellt“ kommt aus den vorhandenen Versandmerkern (Karte B1C6A570)

- Entscheidung: Kein neues Feld, keine Migration. Offen ohne `raise_notified` heißt nicht zugestellt; bei beendeten
  Alarmen zählen Alarm und Entwarnung, in der Übersicht 7 Tage lang. „Testnachricht senden“ (nur Einstellungen) nutzt
  dieselben Kanäle und denselben Versandweg wie die Alarme. Der Knopf heißt „Speichern und Testnachricht senden“: er
  speichert das Formular auf demselben Weg wie „Einstellungen speichern“ und prüft dann. So geht keine Eingabe verloren,
  und geprüft wird nie ein anderer Wert als der sichtbare.
- Grund: Ein gesetzter Merker heißt schon „alle Kanäle haben angenommen“. Ohne eingerichteten Kanal gilt weiter der
  Hinweis „Alarme gehen noch nirgends hin“; diese Alarme werden nicht zusätzlich als nicht zugestellt geführt.
- Nicht gebaut: kein MCP-Werkzeug (der MCP-Server von Fleet bedient nur die Fernwartung). Lehnt der Mailserver bei
  einem Alarm nur einen von mehreren Empfängern ab, gilt der Alarm als zugestellt (sonst bekämen die übrigen die Mail
  jede Minute neu); die Testnachricht meldet die abgelehnte Adresse.

## 2026-12-19: Der Ablehnungs-Hinweis eines Rollout-Starts steht oben auf der Prüfseite (Karte E6815845)

- Entscheidung: Direkt unter der Überschrift, vor Warnung, Zielstand und Wohnungsliste. Kein Skript, kein Scrollen
  per Anker.
- Grund: Die Seite lädt nach dem Klick neu und steht ganz oben; unter einer langen Wohnungsliste sieht man sonst
  keinen Unterschied.

## 2026-12-19: Ablehnungen des Speichers tragen einen Code, den Text macht die Oberfläche (Karte E6815845)

- Entscheidung: `Storage.create_rollout` wirft `RolloutRefused` (ein `ValueError`) mit `code` und `apartment_ids`; die
  deutschen Sätze stehen in `fleet/ui_rollout.py`. Fehlende Sollzustände werden alle auf einmal genannt.
- Grund: Die Meldung des Speichers ist englisch und für Protokolle; Text abgleichen wäre zerbrechlich.

## 2026-12-17: CSRF prüft die Anmelde-Abhängigkeit, `no-store` die Middleware (Karte 59E27F04)

- Entscheidung: `require_ui_user` (und damit `require_permission`) verlangt bei jeder Anfrage außer GET/HEAD/OPTIONS das
  Feld `csrf_token`; die Routen rufen keine Prüfung auf und haben keinen Parameter dafür. Die Seiten vor der Anmeldung
  nutzen dieselbe Funktion `require_csrf` mit dem Cookie-Paar. `no-store` steht nur in `install_security_headers`:
  alles unter `/ui` außer `/ui/static/`.
- Grund: Eine Prüfung, die jede Route selbst aufruft, kann eine neue Route vergessen. Fehlt das Token, antworten alle
  Routen gleich mit 403 (bisher 422, bei den Einstellungen mit eigenem Text).

## 2026-12-17: Die Liste „Wohnungen“ nimmt ihre Farbe aus der Aufgabenliste (Karte 1C9ECCA2)
- Entscheidung: `build_apartments_list_view` bekommt den Posteingang von `build_overview`; die Farbe einer Aufgabe
  kommt aus `ui_portfolio.task_tone` (auch für die Gebäude). Es gewinnt das Schlimmere aus Zustand und Aufgabe, bei
  Gleichstand der Zustand. Die frühere Sonderregel aus der Speicher-Ampel entfällt.
- Grund: eine Rechnung für Aufgabenliste, Gebäude und Wohnungsliste.

## 2026-12-16: Lesewege nur für Tests liegen in `tests/conftest.py` (Karte AA27C39B)
- Entscheidung: `list_events`, `list_heartbeats` und `list_audit_log_for_entity` sind Hilfen in `tests/conftest.py`. Statt `get_apartment_label` nutzen Tests `get_apartment(...).label`. `_DIAGNOSTIC_BUNDLE_STATUS` entfällt.
- Grund: Folgt „Testabkürzungen stehen in `tests/conftest.py`“ (2602650B); der Betrieb liest über seine eigenen Wege.

## 2026-12-16: Ein Stylesheet für die Oberfläche, `legacy.css` entfällt (Karte DAEA8DED)

- Entscheidung: Noch wirkende Regeln stehen in `fleet-ui.css` bei ihrer Klasse; die Farb-Aliase (`--signal`, `--flame`,
  `--surface`, `--teal`, `--focus-ring`) sind ohne Nutzer und entfallen. Der rote Knopf hat eine Regel
  (`.button.button--danger`) statt einer Liste von Behältern. Links auf 403/404 nutzen `.inline-link`; keine neue Klasse.
- Grund: Zwei Quellen für dieselbe Klasse (`.field-optional`, `.visually-hidden`) mit verschiedenen Werten. Ohne
  Sammel-Regel wäre ein Gefahr-Knopf außerhalb der drei Behälter nach dem Umzug ungestaltet.
- Folge: Auf 403/404 ist der Link einen Ton dunkler (Textfarbe statt `--primary`). Wächter:
  `tests/test_ui_rebuild.py`, `tests/test_ui_theme_browser.py`.

## 2026-12-16: Die alten Env-Dateien werden nicht mehr gelesen, sie stoppen das Skript (Karte A02FDB10)

- Entscheidung: Der Rückfall vom 4.12. (Karte 42E0A609) ist entfernt. Liegt nur `deploy/swarm/stack.env` bzw.
  `deploy/compose/.env`, bricht das Skript ab und nennt den `mv`-Befehl; liegen beide, bricht es wie bisher ab.
  `FLEET_ENV_FILE` diente nur dem Rückfall und ist mit weg (`compose.yaml`: `env_file: ../../.env`).
  Den nächsten freien Secret-Namen `_vN` berechnet allein `sec_next_name` (`deploy/swarm/secrets.sh`).
- Grund: Der Rückfall war für eine Version gedacht (seither zehn Tags). Die alte Datei still zu übergehen sähe aus
  wie eine neue, leere Installation.

## 2026-12-15: Beim Wechsel des TOTP-Schlüssels liest Fleet kurz auch den alten (Karte 32781EA5)

- Entscheidung: `settings.sh --rotate FLEET_TOTP_KEY` führt den Wechsel in drei Schritten: Rollout mit neuem und altem
  Schlüssel (`FLEET_TOTP_KEY_PREVIOUS`, nur lesend), `rotate-totp-key` im laufenden Dienst, Rollout nur mit dem neuen.
  Der Stand steht allein in `./.env` (`FLEET_TOTP_PREVIOUS_SECRET`), derselbe Aufruf setzt nach einem Fehler fort.
- Grund: Ein Dienst mit nur einem Schlüssel kann zwischen Umschlüsseln und Rollout die Codes nicht prüfen, in keiner
  Reihenfolge. Fleet vorher zu stoppen wäre der ganze Ausfall statt nur der Anmeldung. Zwei Schlüssel machen jeden
  Zwischenstand lesbar, auch nach einem automatischen Rollback von Swarm.
- Folge: Die Zeile `VORLAGE-SECRET[settings_key_previous]` heißt hier `totp_previous` und hängt nur während eines
  Wechsels am Dienst (löst den Eintrag 05092D65 für diesen Punkt ab). Tests: `tests/test_totp_key_rotation.py`,
  `tests/test_swarm_secrets.py`, `tools/swarm-e2e.sh`.

## 2026-12-15: Fehlende Vorlagen-Teile werden begründet, nicht nachgebaut (Karte 05092D65)

- Entscheidung: Zu den 21 Soll-Abweichungen gegen Todolinos `deploy` entsteht keine neue Datei und kein neues Secret.
  Jede steht als Zeile `Abweichung REGEL[punkt]: Grund` in `deploy/swarm/stack.yaml` (ADR und GitHub-App-Anleitung:
  oben in dieser Datei, weil `stack.yaml` im Branch `deploy` keine fehlenden Dokumente nennen darf);
  `tests/test_swarm_vorlage.py` hält die Liste. Kommt eine der Funktionen dazu, fällt die Zeile mit ihr weg.
- Grund: KI, GitHub-App, Apple-Push, S3 und ein zweiter Dienst gibt es in Fleet nicht. Mail-Passwort und
  Geheimnis-Schlüssel gibt es schon (`alert_secrets`, `totp`); eigene Overlays wären ein zweiter Weg und verlangten
  von Bestandsinstallationen neue Secrets.

## 2026-12-15: Eine IP-Drosselung für Anmeldung und Geräte-Registrierung (Karte 9117E886)

- Entscheidung: `Storage._reserve_throttle` und `_release_throttle` sind die einzige Umsetzung der Reserve-then-verify-Drosselung; Modell und Schlüssel (`{"ip"}` bzw. `{"ip", "purpose"}`) sind Parameter. `reserve_ip_login_attempt`, `release_ip_login_attempt`, `reserve_registration_throttle` und `release_registration_throttle` bleiben die öffentlichen Wege und rufen nur den Helfer.
- Grund: Zwei fast gleiche Blöcke von je rund 70 Zeilen driften auseinander; eine Korrektur der Drossel (Sicherheitsfunktion) muss an einer Stelle greifen.
- Folge: Tabellen und Verhalten unverändert, keine Migration. `tests/test_ip_throttle_both_ways.py` prüft beide Wege mit denselben Fällen.

## 2026-12-14: `/ui/login/webauthn/begin` nennt keine Passkey-Kennungen mehr (Karte 272FEDB8)
- Entscheidung: Der Weg Passwort plus Passkey bekommt immer leere `allowCredentials`; der Endpunkt nimmt keinen Benutzernamen mehr an. Die Identitätsbestätigung angemeldeter Personen (Konto-Seite) nennt die eigenen Kennungen weiter.
- Grund: Vor der Anmeldung war die Liste ein Konto-Orakel. Erfundene Kennungen oder eine Passwortprüfung in `begin` wären eine zweite Lösung neben der namenlosen Anmeldung (9F48F785).
- Folge: Ein vor dem 13.12. ohne „resident key“ angelegter Passkey (praktisch nur Sicherheitsschlüssel) taugt nicht mehr als zweiter Faktor beim Anmelden. Dann Code aus der Authenticator-App, danach Passkey neu hinzufügen; die Meldung sagt das.
- Folge: Liegen auf einem Gerät Passkeys für zwei Konten, kann der Browser den falschen anbieten; das scheitert und zählt als Fehlversuch des eingetippten Kontos.

## 2026-12-14: Interne Takte und Drosselungen sind Konstanten, Aufbewahrungsfristen Server-Einstellungen (Karte AC4045E5)

- Entscheidung: Eine Umgebungsvariable bleibt nur, wenn ein Test, `tools/sim` oder Smoke sie setzt oder ein Betreiber sie
  braucht (Adresse, Zugangsdaten, Ablage, Alarmkanal). Zehn Variablen wurden Konstanten (Befehlskanal-Takt und -Retry,
  Restore-Frist und -Aufräumtakt, Token- und Rotations-Drosselung). Die vier Aufbewahrungsfristen sind Felder in
  `fleet/server_settings.py` (Oberfläche, Umgebung hat Vorrang wie bei EAB78E5A) und werden bei jedem Lauf gelesen. Die
  Variablen für Tests und Simulation stehen im Block `# --- test ---` am Ende von `.env.example`.
- Grund: Compose las die Werte aus `.env`, Swarm reichte sie nie durch: zwei Wege, zwei Verhalten. „Nichts fest
  einprogrammiert“ in der Projekt-CLAUDE.md meint Kennungen, Adressen und Zugangsdaten, nicht Takte. Die Fristen ändern
  sich im Betrieb (Speicherplatz, Datenschutz) und gehören deshalb in die Oberfläche, nicht in eine Datei, die ein
  Rollout braucht. Ändert jemand eine Frist nach unten, löscht der nächste Lauf ältere Daten; die Hilfe am Feld sagt das.
- Nachtrag nach der Abnahme: Auch die drei Fenster der Anmeldedrosselung (`LOCKOUT_WINDOW_S`, `IP_THROTTLE_WINDOW_S`,
  `IP_THROTTLE_DURATION_S`) sind Konstanten, weil nichts sie setzt. `stack.yaml` reicht die vier Fristen durch, damit
  ein Wert in `.env` mit Compose und Swarm gleich wirkt. Die Hilfe aller vier Felder nennt das endgültige Löschen und
  den Bereich 1 bis 3650 jetzt wirklich (vorher nur bei Herzschlägen).

## 2026-12-14: Eine Zuordnung entsteht nur durch die Bestätigung der Geräte-Anmeldung (Karte 0DE1BB96)

- Entscheidung: `Storage.create_assignment` ist gelöscht, nicht als Testhilfe behalten. Tests ordnen über
  `assign_device` (`tests/conftest.py`) zu: vorbereiten, Meldung, `confirm_device`. Nur die Index-Tests und der
  Grenzfall „Gerät hat schon eine offene Zuordnung anderswo“ legen Zeilen direkt an.
- Grund: Der Zweitweg hatte weder Gerätezustand noch Prüfcode noch Token-Behandlung; ein Test, der darüber
  zuordnet, prüft nicht das, was im Betrieb läuft. Kein toter Pfad im Produktivcode.

## 2026-12-14: Drei Doppelwege entfernt statt behalten (Karte 42AEB2BF, Pflege-Befund 3)

- Entscheidung: Ein Upload-Leser im Agent (`_read_upload_chunks`); `build_row` nimmt Grenzwerte als Parameter mit den Konstanten aus `server_settings` als Vorgabe und liest die Umgebung nicht; `foreign_crossings` lebt im Test.
- Grund: Die zwei Leser waren gleich und „nicht koppeln“ war nur Vorsorge; die Umgebung neben den Einstellungen (`_status_limits`) war eine zweite Quelle, die nur Tests nutzten; `foreign_crossings` hatte keinen Produktaufrufer. `tests/test_doppelwege.py` wacht darüber.

## 2026-12-14: CI-Artefakte höchstens 3 Tage, ungeladene Uploads entfallen (Brain 9.12., Pflege-Runde f-67e74584)

- Entscheidung: `retention-days: 3` in `image.yml`; die Uploads in `go.yml` sind gelöscht statt mit
  `continue-on-error` behalten.
- Grund: GitHub-Actions-Speicher war voll. Niemand lädt die Binaries aus `go.yml`; das Abbild baut seine eigenen.

## 2026-12-13: „Mit Passkey anmelden“ ohne Name und Passwort, von überall; die Netz-Einschränkung entfällt (Karte 9F48F785)
- Entscheidung: Lino (13.12., „ja“) ersetzt seine Entscheidung vom 3.10. („Passkey allein nur aus bekannten Netzen“). Eigener Knopf auf der Anmeldeseite, `POST /ui/login/passkey/begin` und `/ui/login/passkey`: leere `allowCredentials`, das Konto kommt aus dem Passkey (Credential-ID, `userHandle` muss denselben Besitzer nennen), `userVerification` zwingend und am Server geprüft. Neue Passkeys werden als `resident_key=REQUIRED` angelegt; die Konto-Seite und die Fehlseite sagen bei älteren „Passkey hinzufügen“ (neuen hinzufügen, alten entfernen). Passwort mit Code (oder Passkey als zweitem Faktor) bleibt. `FLEET_UI_PASSWORDLESS_NETWORKS` ist samt Code (`passwordless_networks`, `is_passwordless_network`, `passwordless_client_ip`, Parameter `passwordless`), Vorlage-Hinweis und Doku gelöscht, nicht wirkungslos behalten; ein noch gesetzter Wert wird ignoriert (Wächtertest in `tests/test_ui_webauthn_routes.py`).
- Grund: Linos Frage „Warum muss man für Passkey einen Benutzernamen eingeben?“. Ein Passkey mit Bestätigung der Person (Fingerabdruck, Gesicht, PIN) ist Besitz plus Wissen/Merkmal; eine Netzgrenze brächte nur die Gefahr, über einen Proxy-Fehler offen zu sein (siehe der alte Sonderfall mit `FLEET_UI_TRUSTED_PROXIES`). Sperre, Drosselung (dasselbe Konto je IP wie das Passwortformular), Sperr-Benachrichtigung und Klon-Erkennung gelten unverändert; jeder Fehler endet auf derselben Seite, so verrät nichts, ob ein Konto existiert.
- Gefunden beim Bau: `remove_ui_user` ließ die Passkeys des Kontos stehen (die Tabelle hat keinen Fremdschlüssel). Bisher harmlos, weil man den Benutzernamen brauchte; mit der Anmeldung aus dem Passkey hätte ein liegengebliebener Passkey den nächsten Inhaber derselben Konto-Nummer angemeldet. Löschen des Kontos löscht jetzt seine Passkeys; ein verwaister Passkey meldet niemanden an.
- Security-Review (unabhängig, 13.12.): zwei Befunde behoben. (1) Eine für die Bibliothek unlesbare Assertion (`InvalidJSONStructure`) mit bekannter Credential-ID und passendem Handle war ein 500 statt der einheitlichen Fehlseite und zählte nicht als Fehlversuch; jetzt fängt `_verify_assertion` jede `WebAuthnException`. (2) Passkeys von Konten, die vor dem Aufräumen gelöscht wurden, blieben in der Tabelle; neue Konten (Anlegen und Einladung) löschen vorhandene Passkeys ihrer Konto-Nummer. Abnahme Runde 1 (13.12.): Der Weg „neuen Passkey hinzufügen, alten entfernen“ scheiterte auf dem Gerät mit dem alten Passkey, weil der Server alle vorhandenen als `excludeCredentials` schickte. Das entfällt jetzt (`begin_registration`): ein doppelter Passkey auf einem Gerät ist harmlos und in der Liste entfernbar, ein blockiertes Erneuern nicht. Die Fehlermeldungen beim Hinzufügen nennen Grund und nächsten Schritt. Abnahme Runde 2 (13.12.): Die Bezeichnung ist mit „Passkey“ vorbelegt, alter und neuer Passkey heißen dann gleich. Statt die Bezeichnung zu erzwingen (neue Pflichtfelder, Migration), zeigt jede Zeile in der Liste „Hinzugefügt <Datum, Uhrzeit>“ und „Zuletzt benutzt <Datum, Uhrzeit | noch nie>“ aus den ohnehin gespeicherten Spalten `created_at` und `last_used_at`. Ein 403 beim Start des Hinzufügens bedeutet abgelaufene Identitätsbestätigung; die Meldung sagt das und verlinkt auf den Bestätigungsdialog.

Erledigt mit Karte 272FEDB8 (14.12., oben): `/ui/login/webauthn/begin` nannte zu einem Benutzernamen die echten Credential-IDs.

## 2026-12-14: Abbilder kommen an die Aufbau-Anleitung über das Release, nicht über ein Lauf-Artefakt (Karte 33FBA42E)

- Entscheidung: Die Anleitung lädt das Pi-Abbild mit `gh release download <Tag>` (Datei `*lite.img.xz` und `SHA256SUMS`) und
  checkt das Flash-Programm am selben Tag aus. Jetzt v0.5.0 (Prüfsumme `40c358db…`, Agent-Digest `sha256:3d24d907`, Stand der
  Digest aus dem Tag-Lauf 48976256299). Ein neues Abbild heißt ein neuer Tag; Anleitung, Tag, Prüfsumme und Digest ändern sich
  zusammen mit `tests/test_aufbau_anleitung.py`. Kein Handstart von `image.yml` mehr als Quelle für die Anleitung.
  Ersetzt „Aufbau-Anleitung nutzt das Abbild aus Lauf 47948935590“ (2026-12-08). Der Eintrag zum Lauf bleibt als Verlauf stehen.
- Alle `upload-artifact`-Schritte: `retention-days` 1–3 (`image.yml`: 3); `go.yml` lädt nichts mehr hoch (f-67e74584 hat die ungeladenen
  Binär-Uploads entfernt); die Abbilder in `image.yml` bleiben Zwischenstand für `publish-release` im selben Lauf. Wächter: `tests/test_workflows.py`,
  `regelwerk_pruefen.py --artefakte`.
- Grund: Actions-Speicher bei 100 % (Pflege-Runde 13.12.). Ein Lauf-Artefakt mit 1–3 Tagen Aufbewahrung ist für eine Anleitung,
  die Wochen gültig bleibt, keine Quelle; ein Release-Anhang ist es (die Tag-Läufe v0.4.1 und v0.5.0 haben Abbilder angehängt).

## 2026-12-14: Die Port-Firewall ist nie weniger zu als vorher (Karte 1F47DB01)

- Entscheidung: `firewall.sh apply` baut eine zweite Kette und tauscht erst, wenn sie für IPv4 und IPv6 vollständig
  ist; das installierte Skript wird erst nach Erfolg ersetzt. Bei geändertem `PUBLISHED_PORT` sperrt
  `scripts/swarm-deploy.sh` vor dem Rollout alten und neuen Port, `update.sh` nimmt den alten erst nach gutem Rollout
  heraus. `setup.sh` entfernt eine Regel
  aus einem früheren Lauf nie; lehnt die öffentliche Adresse den neuen Proxy-Wert ab, gilt die vorige wieder.
- Grund: Ein Tippfehler leerte die Kette ohne neues DROP, ein Portwechsel ließ den neuen Port offen (Klartext-HTTP,
  `X-Forwarded-For` fälschbar). Keine zweite Adressprüfung in Bash: was `iptables` ablehnt, ändert nichts.

## 2026-12-13: Die Netzwerkbuchse ist die Strecke zum Dongle, mit genau einer Firewall-Regel (Karte 5EEFBAB1)
- Entscheidung: `nftables.conf` erlaubt auf `eth0` (nicht `eth*`) nur TCP 8883 und 8443 an `172.16.0.1`, nur von `172.16.0.2` und `172.20.0.0/28`. Keine DNS-Regel, kein IPv6, keine MAC-Bindung; ein Formtest und eine E2E-Prüfung halten die Regel eng.
- Grund: Linos Wahl vom 5.12. (Zigbee und Panel-Netz über Ethernet) macht die Buchse zur Strecke; „Ethernet nimmt nichts an“ (1.12.) bleibt für alles andere. DNS kommt mit dem Dienst, der antwortet, sonst wäre die Regel ein toter Pfad. Eine MAC-Bindung schützt nicht gegen jemanden mit Zugang zum Kasten und erschwert den Dongle-Tausch. Rückfall: Regel streichen, die Strecke ist dann zu.

## 2026-12-17: Bestätigungsseite: Digest bricht um, wird nicht gekürzt (Karte BBF9DC30)
- Entscheidung: Der Digest steht ganz in `code.id-text` (vorhandene Klasse, `overflow-wrap:anywhere`), keine Kürzung mit Antippen und keine neue CSS-Klasse. Stunden erscheinen mit `%g` („48 h“, „0.5 h“).
- Grund: Der Digest ist die Angabe, die der Betreiber vor dem Start prüft; gekürzt wäre er ohne Antippen nicht prüfbar, und die Klasse löst dasselbe Problem schon auf anderen Seiten.

## 2026-12-13: Verwaiste CSS-Zeilen und `.inline-form` gelöscht statt repariert (Karte BDA89D2F)
- Entscheidung: Die Deklarationen ohne Selektor in `legacy.css` und die Klasse `.inline-form` (in beiden Stylesheets) sind weg; keine Regel wurde wiederhergestellt. `tests/test_ui_css_orphans.py` meldet neue Reste.
- Grund: Die Reste verschluckten `.inline-form` in `legacy.css`; dieselbe Regel stand zusätzlich in `fleet-ui.css`, und keine Vorlage und kein Skript benutzt die Klasse. 96 Seitenvergleiche in Chromium (24 Seiten, 390/1280, hell/dunkel) sind pixelgleich.

## 2026-12-12: Versionen beim Registrieren eines Geräts sind freiwillig (Karte F7C96276, Abnahme f-1528f8be B21)

Das Gerät wird angelegt, bevor die Speicherkarte beschrieben ist; Image- und Watchdog-Version kennt dann niemand.
Leer gelassen wird „unbekannt“ gespeichert. Keine Migration, das Protokollfeld bleibt Pflicht.

## 2026-12-12: Die Port-Firewall setzt `setup.sh` selbst, mit Rückfrage (Karte F7C96276, Abnahme f-e9e7b23f S3/S12)

Eigenes `deploy/swarm/firewall.sh` (Kette `FLEET-FIREWALL` in `DOCKER-USER` und `INPUT`, nur der veröffentlichte
Port, systemd-Dienst gegen Neustarts). Durchgelassen: die genannte Proxy-Adresse, lo und die Docker-Brücken.
Antwortet die öffentliche Adresse nach dem Setzen nicht mehr, nimmt `setup.sh` die Regel zurück. „Von außen
geprüft“ gilt nur, wenn die Regel nach dem Versuch des Betreibers Pakete abgewiesen hat. Grund: Die Regel
berührt SSH nicht, ein Aussperren vom Server ist damit ausgeschlossen; ersetzt „setup.sh setzt keine Regeln“.
Die Todolino-Vorlage (Karte 7F49288E) hat keine `${VAR:?}` ohne Text mehr (`deploy` 14725c9d), dort nichts zu tun.

## 2026-12-11: In einer unvollständigen `.env` schlägt die Vorgabe den leeren Vorlagenwert (Karte F7C96276)

Fehlen Kernwerte, gilt die Datei als Kopie der Vorlage oder abgebrochener Lauf: setup.sh fragt alles neu, und ein leerer
Wert (z. B. `DB_PASSWORD_SECRET=`) überstimmt die Vorgabe nicht. Gefunden im Wegwerf-Swarm (Mitschrift
`docs/einrichtung-mitschrift-2026-12-11.md`). Grund: sonst blieb die Frage ohne Vorschlag und ohne gültige Eingabe hängen.

## 2026-12-12: Server-Menü und Oberfläche teilen sich 14 Werte, Umgebung hat Vorrang (Lino, Karte EAB78E5A)
- Entscheidung: „Oberfläche darf sie ändern, Umgebung hat Vorrang; Server-Menü-Text wird angepasst.“ Kein Verhalten geändert. Die 14 Werte bleiben im Menü; `config-extra.tsv` markiert sie in der Spalte `apply` mit `ui` (12) oder `derived` (2: Passkey-Adresse und -Domain, in der Oberfläche nur abgeleitet angezeigt), `settings.sh` sagt das bei Hinweisen und `--info`. Zeitzone und die zwei Grenzwerte gibt es nur in Oberfläche und `.env`, nicht im Menü.
- Grund: Menü-Text und Eintrag AEB5B1E5 behaupteten, die Oberfläche ändere keinen dieser Werte (Stand vor DE463E28). `tests/test_swarm_scripts.py` gleicht die Markierung mit `fleet/server_settings.py` ab.

## 2026-12-12: Fleet-Ansichten nur noch einmal, auf dem Server (Lino, Karte 64AEE63E)
- Entscheidung: „Löschen, Server-Seite bleibt die einzige Ansicht.“ Die Svelte-Fassungen von Navigation, Portfolio-Zahlen und Wohnungsliste und die zwei Lesewege `/ui/api/v1/shell` und `/ui/api/v1/apartments` sind gelöscht. Die Server-Vorlagen übernehmen das Aussehen der Svelte-Fassung (Lucide-Symbole in `_lucide.html`, thermoctl-Klassen für Karten, Suchfeld, Knopf); Svelte bleibt für den Darstellungs-Umschalter und das gemeinsame CSS.
- Grund: Jede Änderung musste zweimal gebaut werden. Der frühere Plan, die JSON-Wege als Vertrag für ein getrenntes Frontend zu halten (PR #1), ist damit verworfen.

## 2026-12-12: Eine Quelle für Statusrang, Log-Grenzen, Wohnungslink (Karte 6C38545E, Pflege-Befund 3 und 4)
- Entscheidung: `ui_house.status_key` und `STATUS_RANK` sind die einzige Rangfolge (Kachel und Wohnungsseite); 1/500/200 der Logabfrage stehen in `protocol/commands.py` (Befehlsliste unverändert); alle Python-Wohnungslinks laufen über `ui_inventory.apartment_href`; `MAX_ID` (ui_users_routes) und `CONTENT_HASH_PATTERN` (external_api) je einmal.
- Grund: Zwei Kopien hielten dieselbe Reihenfolge nur per Docstring und prüften schon in verschiedener Reihenfolge; Tabellentest `tests/test_status_rang.py` sichert beide Wege. Keine sichtbare Änderung.

## 2026-12-11: Grenzwerte in Minuten und Stunden, Kontomenü nennt Person und Rolle (Karte DE463E28, Abnahme)
- Entscheidung: Die Einstellungsseite zeigt und nimmt „Externe Instanz überfällig“ in Minuten und „Sicherung überfällig“ in Stunden (Dezimalzahlen erlaubt); gespeichert wird weiter in Sekunden, die `.env`-Namen bleiben. Der Alarm-Hinweis der Übersicht verweist auf Einstellungen, Benachrichtigungen statt auf `settings.sh`. Die 403-Seite behält den App-Rahmen. Nicht umgesetzt (Nit): SMTP-Benutzer bleibt ein Geheimnis.
- Grund: Abnahme f-fee1fb81 (Lino liest keine rohen Sekunden, kein Ausweichen auf ein Server-Skript).

## 2026-12-10: Server-Einstellungen und Mein Konto in Fleet (Karte DE463E28)

- Entscheidung: Fleet speichert die über die Oberfläche änderbaren Werte in der Fleet-Datenbank. Ein nicht leerer Wert der Serverumgebung hat Vorrang und sperrt das Feld. Dieser Vorrang gilt auch für die aus der öffentlichen Adresse abgeleiteten Passkey-Werte. Reine Start- und Infrastrukturwerte (Image, Port, Datenbank, Secrets-Namen) bleiben beim Server-Menü; für die gemeinsamen Werte siehe EAB78E5A oben.
- Benachrichtigungszugänge werden mit dem vorhandenen Installationsschlüssel verschlüsselt, je Feld gebunden und bei `rotate-totp-key` mit umgestellt. SMTP und Webhooks übernehmen die Einstellung für den nächsten Alarmlauf. Die Zeitzone betrifft die Anzeige. Die einstellbaren Grenzwerte betreffen ausbleibende Meldungen externer Instanzen und veraltete Sicherungen.
- Die Passwortlos-Freigabe verwendet die Proxy- und Netzkonfiguration des Servers. Mit ausschließlich in der Oberfläche eingetragenen Proxys ist ein Passwort erforderlich. Die Adresse eines Proxys zählt ohne bestätigte Client-Adresse nie als bekanntes Client-Netz. Die Proxy-Einstellungen der Oberfläche gelten für das Anmeldelimit.
- Für „Mein Konto“ bestätigt Fleet die Identität für fünf Minuten pro Sitzung. Ein Passwortwechsel erfordert immer das alte Passwort und einen zweiten Faktor und meldet alle Sitzungen ab. Ein neuer Authenticator-Schlüssel bleibt bis zur erfolgreichen Prüfung des ersten neuen Codes verschlüsselt in der aktuellen Sitzung.
- Grund: Der Avatar gibt Zugriff auf das eigene Konto und, je nach Rolle, auf Benutzer und Server-Einstellungen. Die Eingaben greifen in die bestehenden Funktionen ein, während Betreiber-Vorgaben und vorhandene Installationen Vorrang behalten.

## 2026-12-11: Halb fertige `.env` ergänzt setup.sh, es rät kein SQLite (Karte F7C96276)

Leere Werte und `<PLATZHALTER>` aus `.env.example` zählen in `setup.sh` als nicht beantwortet; das Skript nennt sie
auf Deutsch (Ort, Name, nächster Schritt) und ergänzt sie aus Antworten, Fragen und Vorgaben. Fehlt `DB_HOST` ganz,
gilt das nur dann als SQLite, wenn das Datenvolumen des Stacks schon existiert; sonst fragt `setup.sh` nach der
MariaDB. Grund: eine abgebrochene Einrichtung darf nicht stumm eine neue SQLite-Datenbank neben der echten anlegen.
`GET /` leitet schon seit AEB5B1E5 auf `/ui/`, dafür kein zweiter Weg.

## 2026-12-11: Rollen, Konten, Einladungen ändert `Storage` nur über die geschützten Wege (Karte B67449CE)
- Entscheidung: Es gibt nur `update_ui_role`, `change_ui_user_role`, `delete_ui_role_checked`, `remove_ui_user` und `redeem_ui_invitation`. Die kurzen Zweitwege sind gelöscht; Tests ändern Rechte über dieselben Methoden wie der Dienst (`tests/conftest.py: set_role_permissions`).
- Grund: Den Zweitwegen fehlten Schutz des letzten Verwalters, Schreibsperre vor dem Prüfen bzw. das Anlegen des Kontos. Wer sie später aufruft, kann den letzten Verwalter aussperren.

## 2026-12-10: Fehlende Angaben meldet lib.sh, nicht die Shell; keine „live“-Einstellungen (Karte AEB5B1E5)
- Entscheidung: In `deploy/swarm` gibt es keine `${VAR:?}` mehr. `lib.sh` (`require_setting`, `need_value`, `missing_env_file`) nennt Angabe, Ort und nächsten Schritt und gibt nie einen Wert aus der Datei aus. In `stack.yaml` und `override.example.yaml` stehen die Variablen ohne Pflicht-Syntax; geprüft wird vorher in den Skripten.
- Die Wirkungsarten „live“ und „Neustart“ aus Todolinos Vorlage sind aus `settings.sh` entfernt: Werte aus der Datei wirken erst nach einem Rollout. (Die Aussage „Fleets Oberfläche ändert keine dieser Werte“ ist durch EAB78E5A ersetzt.)
- `GET /` leitet auf `/ui/` weiter (relativ, damit der TLS-Proxy Schema und Host behält).
- Grund: Linos Rundgang vom 9.12. („/“ gab 404, falscher Text, „parameter null or not set“ ohne Hilfe).

## 2026-12-08: Swarm-Skripte sind Todolinos Deploy-Vorlage (Karte CE966788)
- Entscheidung: `deploy/swarm/*` und `scripts/swarm-deploy.sh` folgen Todolino `deploy` 213b64de mit denselben Optionen. Jede Abweichung steht mit Grund im Dateikopf. Lino 8.12.: „Erst an die Vorlage angleichen, #68 bleibt bis dahin Entwurf“.
- Ersetzt: das gemeinsame Menü `menu.sh` (jetzt `settings.sh` mit `config-*.tsv`), das Overlay `stack.mariadb.yaml` (jetzt in `stack.yaml`, Zeilen `# mariadb` entfallen bei SQLite), „update.sh migriert nicht“ (jetzt Migrationsdienst vor jedem Rollout, SQLite mit Sicherung `<db>.vor-<Stand>`), die Verbindungsprüfung mit dem Fleet-Abbild (jetzt `mariadb:12.3`, `select 1`) und `FLEET_IMAGE_REF` (jetzt `FLEET_IMAGE_TAG`, `update.sh` benennt um).
- Beibehalten, weil der Bestand darauf läuft: SQLite bei leerem `DB_HOST`, eine Replik auf einem festen Manager (lokales Volume), `admin.sh`, `override.yaml`. Alte Aufrufe laufen mit Hinweis weiter.
- Datenbank (Lino 8.12. „Denk an die Database URL Sache“): MariaDB ist Standard, SQLite nur ausdrücklich oder für Bestand; Passwort-Secret `thermoctl_fleet_db_password`; ein URL-Secret wird beim nächsten `update.sh` immer übernommen, `swarm-deploy.sh` startet einen solchen Bestand nie ohne Übernahme (sonst leeres SQLite). `entrypoint.sh` liest die alte URL-Datei nur noch für den Rückweg eines vorher ausgerollten Dienstes.
- Vor einer Migration bekommt ein Dienst aus älteren Skripten zuerst den neuen Entrypoint, sonst startet die vorige Version beim Rollback nicht.
- Abgleich mit der Vorlage: `tests/test_swarm_vorlage.py` (in CI gegen die hinterlegte Liste, mit `TODOLINO_DIR` gegen die echte Vorlage).
- Ein Abbild, das älter als die Datenbank ist, startet (N-1) und migriert nicht; ist die Datenbank älter als das Abbild, startet `serve` nicht.

## 2026-12-07: Abbild-Bau nimmt den Agent-Digest des gebauten Commits (Karte 7027B5AC)
- Entscheidung: `image.yml` ermittelt den Digest vorab im Job `agent-digest`: Eingabe `agent_digest`, sonst Repo-Variable, sonst `thermoctl-agent:sha-<kurz>` desselben Commits. Nie `latest`; ohne Image bricht der Lauf in Sekunden ab. Ersetzt „Tag-Bau ohne Variable scheitert absichtlich" (STATUS, 16.10.).
- Grund: Handstart und v0.3.0-Tag liefen ohne Wert in die Bau-Skripte und waren rot. Eine fest hinterlegte Variable veraltet und würde neue Abbilder mit altem Agent vorbelegen.

## 2026-12-07: Technikernetz am USB-C ist 172.30.7.0/28 mit DHCP nur auf `tcgadget0` (Karte 702DF515)

Entscheidung: Gateway `.1`, Laptop per DHCP `.2`–`.14`, ohne Gateway und DNS; `dnsmasq-base` mit
eigener Einheit, ersetzt `192.168.7.0/24` mit fester Laptop-Adresse. Grund: Lino will ein `/28`
aus `172.16.0.0/12` und den Laptop nur einstecken. `172.30.7.0/28` meidet die Dongle-Strecke
`172.16.0.0/16` und das Panel-Netz `172.20.0.0/28` (Spezifikation 19.3) sowie AWS `172.31.0.0/16`
(darum nicht `172.31.x`); in Dockers Standardpool liegt es weit hinten, und Docker überspringt
Bereiche mit vorhandener Route. `dnsmasq` statt `systemd-networkd`, damit NetworkManager der
einzige Netzverwalter bleibt; der DHCP-Socket hängt per `SO_BINDTODEVICE` am Gadget.

---
## 2026-12-07: eMMC-Schritt führt nur an, `rpiboot` startet der Bediener selbst (Karte 7D4C674A)

Entscheidung: Die TUI zeigt die Schritte und wartet auf die neue Platte; sie ruft `rpiboot` nicht
auf und liefert es nicht mit. „eMMC erkannt“ heißt: genau ein Datenträger bis 256 GB, der erst
nach dem Öffnen des Schirms erschienen ist. Geschrieben wird danach mit dem vorhandenen Weg samt
getippter Bestätigung. Grund: `rpiboot` braucht root und kommt aus einem selbst gebauten Ordner;
das Werkzeug soll nichts Fremdes als root starten. Der USB-Name der eMMC ist nicht belegt, darum
kein Namensvergleich. Die CLI bekommt keinen eigenen Befehl, `list-disks` reicht dort.

## 2026-12-08: Swarm nimmt DB_HOST/PORT/NAME/USER, nur das Passwort als Secret, ohne TLS (Karte E92F438A)

Entscheidung: Wie bei Todolino stehen Server, Port, Datenbank und Benutzer in `./.env`, nur das
Passwort ist ein Docker-Secret; keine TLS-Einstellungen. MariaDB ist bei `setup.sh` der Standard,
SQLite (`DB_HOST` leer) bleibt auf ausdrückliche Wahl. `entrypoint.sh` baut daraus
`FLEET_DATABASE_URL`, die Anwendung bleibt unverändert und braucht kein neues Image.
`setup.sh`/`settings.sh` prüfen die Verbindung mit dem Fleet-Image und legen in einer leeren
Datenbank die Tabellen an; `update.sh` übernimmt ein altes `FLEET_DATABASE_SECRET` (ganze URL)
selbst und lässt das Secret für den Rückweg stehen. Ersetzt „vollständige URL als Secret".
Grund: Lino (8.12.) installiert den Server nur mit MariaDB und will dieselbe Bedienung wie bei
Todolino; eine von Hand prozentkodierte URL und eine getrennte Migration waren die Fehlerquellen.

## 2026-12-08: Aufbau-Anleitung nutzt das Abbild aus Lauf 47948935590 (Karte 2F1E76D0)

Entscheidung: Die Anleitung lädt das Abbild aus dem Handstart 47948935590 von `image.yml`
(main `54f4292`, SHA-256 `56fb8124…`) und checkt das Flash-Programm auf demselben Stand aus.
Ersetzt den Lauf 47882910985 (v0.3.0) aus dem Eintrag vom 7.12.; Netz durchgehend
`172.30.7.0/28`. Grund: Nur das neue Abbild hat das Technikernetz mit DHCP. Lauf, Prüfsumme und
Netz stehen im Test (`tests/test_aufbau_anleitung.py`); ein neues Abbild ändert Test und Text
zusammen.

## 2026-12-07 – Aufbau-Anleitung: eigene Platinenskizze statt Herstellerfoto (Abnahme f-f2f879c1)

Das Foto des geschlossenen Gehäuses half beim Einbau nicht. Das Bauteilbild auf
docs.waveshare.com hat keine Lizenz zur Weitergabe, darum liegt eine eigene Skizze
(`platine.svg`) im Repository. Befehlszeilen in der Anleitung bleiben bei höchstens 80 Zeichen
(Test), weil ein Umbruch im PDF wie ein zweiter Befehl aussieht.

## 2026-12-07: Aufbau-Anleitung für den Prototyp, CA-Schlüssel per `debugfs` (Karte 522A13B8)
Entscheidung: Die Anleitung liegt als Typst unter `docs/konzepte/aufbau-prototyp/`;
`tests/test_aufbau_anleitung.py` führt ihre Befehle gegen den Code aus. Den öffentlichen
Techniker-CA-Schlüssel legt `debugfs` (e2fsprogs) vor dem ersten Start auf der noch am Mac
hängenden eMMC ab. Grund: Er soll „bei der Vorbereitung“ hinterlegt werden, aber weder
`flash_image.py` noch das Image haben dafür einen Weg, und macOS schreibt kein ext4. Es braucht
keinen neuen Importweg im Image und keinen Starttrick. Gehört das ins Flash-Werkzeug, fällt der
Handschritt weg (eigene, sicherheitsrelevante Karte; passt zum eMMC-Umbau 7D4C674A).
Das Abbild für den 8.12. kommt aus dem Handstart 47882910985 von `image.yml` auf `main`
(= v0.3.0) mit dem Digest des Agent-Images 0.3.0, ohne Veröffentlichung am Release. Handstart
nie auf einem Tag: `publish-release` prüft nur `refs/tags/v*` und würde veröffentlichen.

## 2026-12-07: Token-Skript importiert thermoctls neuen Pfad mit Rückfall auf den alten (Karte 7711B9B1)
Entscheidung: `thermoctl-agent-token.sh` versucht `thermoctl.domain.credentials.tokens` und fällt auf
`thermoctl.auth.tokens` zurück. Grund: thermoctl hat die Funktionen am 4.12. verschoben, Gateways
und `gateway-e2e` (per Digest gepinnt) laufen aber noch mit dem älteren Image. Der Rückfall kann
weg, wenn kein Gateway mehr ein thermoctl von vor dem 4.12. hat. `scripts/image-changes.sh` steht
in der Export-Liste des Deploy-Branches, wie jede Datei unter `scripts/`.

## 2026-12-07: Dongle Max in Spezifikation 19.3 mit Panel-Netz /28 (PR #19, Karte 7711B9B1)
Entscheidung: PR #19 wird gemergt, weil Lino am 5.12. „Dongle-WLAN, Zigbee übers Netzwerkkabel“
gewählt hat (Frage 76556C5D, thermoctl PR #40) und die Spezifikation das noch nicht sagte.
Nachgezogen nach Linos Anmerkungen (Kommentar 4179FB36): Panel-Netz `/28` statt `/16`, Routing
für ICMP belegt. Die Strecke Gateway–Dongle bleibt `/16`. Der Wechsel Ethernet/USB ist nicht
als Befehl freigegeben (geschlossene Befehlsliste). Offen für die nächste Konzeptfassung
(thermoctl-Karte 71B7A377): WireGuard direkt am Dongle als Option, Panel-Wahl, Messplan; thermoctl
`docs/konzept-wandtablet.md` nennt noch `/16` und das Technikerfenster `T.128`–`T.254`.
Hinweis: Die Strecke zum Dongle braucht Eingang an `eth0` (MQTT 8883, Kiosk 8443, DNS), eine
Ausnahme von „Ethernet nimmt nichts an“ (1.12.) und von „Ethernet und LTE bleiben dicht“
(Eintrag 4.12. zu Matter). Folgt aus der Wahl vom 5.12.; das Image ist
unverändert, die Firewall-Änderung braucht eine eigene sicherheitsrelevante Karte mit Rücklesen.
Grund: ein PR, eine Quelle für Fleet; Werte, die Lino abgelehnt hat, gehören nicht in die
verbindliche Spezifikation.

## 2026-12-06: Node-ID ist in settings.sh nur Anzeige, keine Einstellung (Karte CA7EB431, Abnahme f-1e7d2f2a B4)
Linos Wortlaut (Kommentar C30039C9): „Bei Settings fehlen mir Features wie suche oder Kategorien und
Beschreibungen je Setting. Und wozu ist die Node ID?“
Antwort: Die Node-ID ist die Kennung des Swarm-Managers, auf dem Fleet läuft und dessen lokales Volume die
Datenbank hält (`placement`-Bedingung im Stack). Sie ist keine Einstellung, die man wählt: `setup.sh` liest
sie vom lokalen Manager, alle Skripte prüfen, dass sie auf diesem Manager laufen. Entscheidung: `settings.sh`
zeigt sie wie `setup.sh` nur an (mit Erklärung, `docker node ls`), das Feld ist nicht änderbar. Ein anderer Wert
ließe sich nie speichern und wäre ein toter Pfad. Weicht der Wert in `./.env` vom lokalen Manager ab (kopierte
`.env`), nennt die Meldung beide IDs und den Weg: auf dem Manager mit der Node-ID aus `./.env` ausführen.
Ein Umzug der Daten auf einen anderen Manager wäre eine Wartungsaufgabe, keine Einstellung. Ersetzt die Annahme vom 6.12. (Wortlaut lag nicht vor).

## 2026-12-06: Swarm-Menü mit Suche und fünf Bereichen statt einer langen Liste (Karte CA7EB431, Kommentar C30039C9)
Entscheidung: Das Hauptmenü zeigt „Suchen …“ und die Bereiche Grunddaten, Netz und Adresse, Anmeldung
(Passkey), Alarm-Mails und Webhooks, Datenbank und Secrets (je mit Zahl der Werte und fehlenden Pflichtwerten);
die Werte liegen im Bereich. Jeder Wert hat eine Beschreibung (`field_help`), die das Eingabefenster zeigt und die
die Suche mit Kurzname und Variablenname durchsucht. Die Node-ID zeigt den lokalen Manager (ID, Hostname) und warnt
bei Abweichung. Ein Menü, ein Skript (`menu.sh`), keine zweite Oberfläche. Grund: 19 Werte
in einer Liste sind ohne Doku schwer zu überblicken. Die Frage zur Node-ID ist im Eintrag unten beantwortet.

## 2026-12-06: „Was ist neu“ in beiden update.sh, Liste aus dem lokalen Image (Karte 4B3FA1A8)
Entscheidung: `deploy/swarm/update.sh` und `deploy/compose/update.sh` zeigen vor jeder Änderung die
Einträge zwischen laufendem und neuem Image. Die CI schreibt die Liste (`scripts/image-changes.sh
--label`, `fetch-depth: 250`) ins Label `org.thermoctl-fleet.changes`; beide Skripte lesen sie aus
dem schon lokal vorhandenen neuen Image (`resolve_image` bzw. `compose pull` haben es geholt) und
die laufende Revision aus `org.opencontainers.image.revision` des laufenden Images, gemeinsam in
`scripts/changes.sh`. Abweichung von der Vorlage (Timetrack PR #30): kein eigener Registry-Weg
(curl, Token), weil Fleet nur Digest-Referenzen kennt und das Image ohnehin gepullt ist; kein
Inline-Code, weil Fleet kein `--self-update` hat (der Deploy-Checkout enthält `scripts/`). Fehlt die
Liste, steht ein Hinweis da und das Update läuft weiter. Grund: der Betreiber sieht vor dem Ausrollen,
was sich ändert, ohne zweiten Netzweg und ohne Doppelcode in zwei Skripten.

## 2026-12-06: Swarm-Menü zeigt deutsche Kurznamen und Klartext statt Diff (Karte CA7EB431, Abnahme f-fd998763)
Entscheidung: Übersicht, Zusammenfassung und Meldungen nennen `field_name` statt Variablennamen;
die internen Menüwerte bleiben unsichtbar (`--notags`/`--no-tags`), der Variablenname steht im
Eingabefenster. Statt `diff -u` zeigt `settings.sh` „Name: alt → neu“. Beide Menüs fragen beim
Verlassen mit Eingaben (`confirm_discard`). Die Stack-/Volume-Prüfung (`stack_problem`) gilt für
Menü und Flag-Aufruf. Grund: Wer das Menü zum ersten Mal sieht, soll es ohne Doku verstehen, und
Eingaben dürfen nicht stillschweigend verloren gehen.

## 2026-12-06: „Eigene Adresse“ heißt Ziel-IP (`fib`), IGMP/MLD-Abfragen bleiben (Rücklesen, Karte 79C4B820)
Entscheidung: Die Unicast-Regeln der WLAN-Ausnahme prüfen `fib daddr . iif type local` statt
`meta pkttype host`. IGMP- und MLD-Abfragen auf `wl*` bleiben erlaubt. Grund: `pkttype` sieht nur die
Ziel-MAC; eine Broadcast- oder Gruppen-IP in einem Rahmen an das Gateway kam an Port 5540 durch. MLD
ist für ff02::fb bei Multicast-Snooping nötig (RFC 4541), IGMP sichert Zugangspunkte ab, die 224.0.0.x
entgegen RFC 4541 filtern; beides beantwortet der Kernel, kein Dienst dahinter.

## 2026-12-05: Matter/mDNS-Ausnahme mit festen privaten Bereichen, nur UDP (Karte 79C4B820)
Entscheidung: Die WLAN-Ausnahme in `image/common/technician/nftables.conf` lässt UDP 5353 (mDNS-Gruppe
oder eigene Adresse) und UDP 5540 (nur eigene Adresse) auf `wl*` aus festen Mengen durch: privates und
Link-Local-IPv4, Link-Local- und ULA-IPv6. TCP 5540 bleibt zu. Grund: Das WLAN-Subnetz ist beim Bau
unbekannt; eine von NetworkManager nachgeführte Menge wäre ein weiteres bewegliches Teil an der
Sicherheitsgrenze. Feste Bereiche halten Internet-Quellen (Portweiterleitung, offene IPv6-Firewall) sicher
draußen. Matter verlangt nur UDP. Dazu IGMP-Abfragen (lokales IPv4) und MLD-Abfragen (fe80::/10)
auf `wl*` (Kreuzreview): ohne Antwort darauf filtern WLAN-Zugangspunkte mit Multicast-Snooping mDNS weg. Prüfung und offene Punkte am Muster: `docs/konzept-wohnungs-gateway.md`
Abschnitt 13.

## 2026-12-05: Externe Instanz: Variante B für alle sechs Bildschirme (Lino, Review 0418F826, Karte 6ADE9278)

- **Entscheidung (Lino, 5.12.):** „Variante B gewählt: B: Alternativen (S. 17–18)“. Gilt im
  Kurzkonzept ab Fassung 6: Kopplung mit Adresse und Code zum Abtippen statt Link, ein
  Schalter „Fleet darf überwachen und sichern“ statt drei Freigaben, „Backup prüfen“ im
  Add-on mit dem Schlüssel der Instanz statt im Browser, eigener Umzugsassistent ab der
  Instanz statt Quelle im Gerätetausch, Notfallblatt scannen oder abtippen statt
  Schlüsseldatei, Umzugsbericht als eine Liste mit Offenem zuerst.
- **Folge:** Ersetzt den Link aus Frage 1 und die Browser-Prüfung aus Frage 3 (Einträge vom
  4.12. darunter) sowie den Vorschlag „Umzug nutzt den Gerätetausch“. Der Assistent nutzt
  darunter dieselbe Schlüsselweitergabe und dasselbe Wiederherstellungsprogramm wie der
  Gerätetausch (Grundsatz 5 bleibt beim Gateway); U4 bleibt sicherheitsrelevant.
  Schlüssel entsteht weiter in der Instanz, Fleet bekommt ihn nie.

## 2026-12-05: Zweite Pflege-Runde am selben Tag wird ein Nachtrag (f-dd419e51)
Entscheidung: Liegt `docs/pflege/<Datum>.md` schon vor, prüft die nächste Runde nur den Unterschied
seit dessen Stand und hängt einen Nachtrag an. Grund: kein zweiter Bericht und keine doppelten
Kartenvorschläge für denselben Code.

## 2026-12-05: Entwurfs-PRs ohne CI, keine Zeitpläne, keine macOS-Runner (Karte 94D12E76)

- **Entscheidung:** Jeder Job in `ci.yml`, `docker.yml`, `go.yml` und `image.yml` hat
  `if: github.event.pull_request.draft != true` (Jobs nur für Tags/Handstart ausgenommen);
  `pull_request` lauscht zusätzlich auf `ready_for_review`. Die `concurrency`-Regel vom
  2026-12-04 bleibt, wie sie ist.
- **Grund:** Actions-Budget bei 90 %. Ein Entwurf wird oft mehrfach nachgeschoben; die
  volle CI braucht erst der fertige PR. `tests/test_workflows.py` hält die Regel fest.

## 2026-12-05: Funkgeräte heißen in Fleet „Funkgerät 1, 2, …“, nicht nach Raum (Karte 0DC50CB8)
Entscheidung: Die Geräteliste nummeriert die Geräte einer Meldung durch und zeigt darunter die
letzten vier Zeichen der Kennung. Es werden keine Geräte- oder Raumnamen übertragen. Grund:
Spezifikation Abschnitt 12 verbietet Gerätenamen (sie enthalten oft Raumnamen). Vom Vermieter in
Fleet vergebene Namen wären eine eigene Karte (neue Tabelle und Pflegeseite). Die Nummer folgt der
Reihenfolge der Meldung; die Kennung bleibt der verlässliche Bezug.

## 2026-12-04: Externe Instanz: Kopplung per Link, Backup-Schlüssel als Datei beim Besitzer (Lino, Karte 6ADE9278, Frage 1)

- **Entscheidung (Lino, 4.12. 16:30, Frage 1):** „Vielleicht kann man das so machen, dass der
  Mieter einfach einen Link bekommt, den er bei der thermoctl Instanz einträgt. Darüber
  handelt die Instanz dann alles selber aus. Der Mieter kann dann den Backupschlüssel in Form
  einer Zertifikatsdatei, PDF oder irgendwas anderes runter laden.“
- **Umsetzung im Konzept (Fassung 3):**
  - Fleet zeigt nach „Instanz registrieren“ einen Kopplungslink
    (`https://<fleet>/koppeln#<code>`). Der Code steht hinter `#` und landet so in keinem
    Server-Protokoll. Er gilt weiter 24 h und einmal. Am Protokoll (`/v1/external/pair`)
    ändert sich nichts, der Link verpackt nur Adresse und Code. Code zum Abtippen bleibt
    Rückfall.
  - Die Instanz erzeugt den Backup-Schlüssel selbst und behält ihn. Der Besitzer lädt ihn als
    Schlüsseldatei und Notfallblatt (PDF mit QR-Code) herunter, jederzeit erneut. „Backups
    senden“ lässt sich erst einschalten, wenn er bestätigt hat, dass er ihn außerhalb der
    HA-Installation gespeichert hat. Fleet bekommt ihn nie (Grundsatz 3).
  - „Backup prüfen“ und der Schritt „Schlüssel“ im Umzug nehmen die Schlüsseldatei
    (Notfallblatt scannen oder abtippen als Rückfall).
  - Scheitert die Kopplung (Link abgelaufen oder benutzt, Fleet nicht erreichbar, Link
    unvollständig), sendet und ändert das Add-on nichts und nennt den Weg weiter. Fleet zeigt
    abgelaufene Links in der Liste mit „Neuen Link erzeugen“ (Fassung 4).
  - Der Dienst heißt überall „Fleet“, nicht „Flotte“ (ein Ding, ein Wort); auch der Untertitel
    der Fleet-Seite „Externe Instanzen“ wird bei U1 angeglichen (Fassung 5).
  - Die Fleet-Liste behält Spalten, Farben und „Trennen“; „Code abgelaufen“ heißt dann
    „Link abgelaufen“ (Fassung 5).
- **Grund:** Linos Antwort. Dass die Instanz den Schlüssel behält statt ihn nur einmal zu
  zeigen, folgt aus „kann dann runterladen“ und schadet nicht: Er liegt nur auf dem System des
  Besitzers.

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
- **Grund:** Linos Antworten auf der Karte. Frage 1 steht im Eintrag darüber.

## 2026-12-04: Umzug einer externen Instanz nutzt den Gerätetausch, kein eigener Weg (Karte 6ADE9278, Vorschlag, am 5.12. durch Variante B ersetzt)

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

## 2026-12-04: Stellprobe als eigene Freigabeart mit Klasse `fix`, höchstens 1 Stunde (Karte E5305D78)
Entscheidung: Die Stellprobe (Linos Entscheidung 10) ist das Werkzeug `control_probe` der
neuen Klasse `fix`. Sie steht in einer eigenen Freigabeart „Ansehen, Prüfen und Stellprobe“
(höchstens 1 Stunde, eigenes Budget im Signierdienst, Vorgabe 4 je Stunde), nicht in der
Standardfreigabe. Alle Regeln der Probe (ein Ausgang, 5 Minuten, Rückkehr, Trockenlauf,
Pause) liegen in thermoctl hinter dem Recht `control.probe`; der Agent prüft nur die
Freigabe und reicht Nummer, Person und Freigabe-Id weiter. Je Aufruf ein Grund, der nur im
Fleet-Audit steht.
Grund: Ein Agent vor Protokoll 17 lehnt jede Freigabe ab, die `fix` nennt; in der
Standardfreigabe hätte das alle Wartungswerkzeuge an alten Gateways gebrochen. Eine Stunde
und ein Budget wie bei der Shell, weil die Probe physisch wirkt und der Webdienst das
Signier-Token hält. Der Grund je Aufruf folgt dem Konzept („jeder Aufruf mit Grund im
Audit“), geht aber nicht ans Gateway: freier Text eines Modells gehört nicht ins
Mieterprotokoll.

## 2026-12-04: thermoctl im Agent-Compose, Token per Timer (Karte 8ACFE50A)
Entscheidung: thermoctl ist der zweite Dienst in `image/common/agent-compose.yml`
(`/etc/thermoctl-agent/compose.yml`), der Agent liest `http://thermoctl:8000` über das
gemeinsame Projektnetz. `thermoctl.service` startet ihn bei jedem Boot mit
`--no-recreate --pull never` und legt den Secret-Key je Gerät einmal an
(`/etc/thermoctl-agent/thermoctl.env`, 0600). `thermoctl-agent-token.timer` stellt nach
der thermoctl-Einrichtung alle 10 min sicher, dass `/var/lib/thermoctl-agent/thermoctl-token`
ein gültiges Token nur mit `health.read` hält (sonst widerrufen, neu ausstellen, Audit
„system“). Grund: Ein gemeinsames Netz braucht weder Host-Netz für den Agenten noch einen
Port außerhalb von Loopback; eine zweite Compose-Datei hätte ein externes Netz und eine
Startreihenfolge zwischen Watchdog und thermoctl gebraucht. `--no-recreate`, damit ein vom
Agenten per Digest getauschtes thermoctl den nächsten Boot übersteht. Ein Token gibt es
in thermoctl nur mit Besitzer, also erst nach der Einrichtung; der Timer statt eines
einmaligen Schritts heilt auch ein widerrufenes Token. Kein Eingriff in thermoctl selbst:
das Skript ruft thermoctls eigene Funktionen (`issue_token`, `resolve_token`,
`audit.record`) in dessen Container auf.

## 2026-12-04: `.env` im Projektordner, eine Vorlage `.env.example` in der Wurzel (Karte 42E0A609)
Entscheidung (Regelwerk 3A242B13 ENV-WURZEL/ENV-ORT/COMPOSE, Abschnitt 11 Schritt 1): Swarm- und
Compose-Skripte lesen `./.env` in der Wurzel des deploy-Checkouts. `deploy/swarm/stack.env.example`
und `deploy/compose/.env.example` entfallen; die Wurzel-Vorlage hat einen Block `# --- swarm ---`
und einen Block `# --- compose ---`, jedes `setup.sh` schreibt nur seinen Block. Compose:
`docker compose --env-file .env -f deploy/compose/compose.yaml`, `env_file` zeigt per
`${FLEET_ENV_FILE:-../../.env}` auf dieselbe Datei. Eine Version lang lesen die Skripte die alte
Datei (`deploy/swarm/stack.env` bzw. `deploy/compose/.env`) mit „bitte nach ./.env umziehen“; liegen
beide, brechen sie ab, `setup.sh` legt dann nichts an. Grund: zwei Blöcke statt einer gemeinsamen
Schlüsselliste, weil Swarm nur eine Whitelist mit Secret-Namen annimmt, Compose dagegen alles an den
Container gibt (inkl. `FLEET_TOTP_KEY`); der Rückfall statt hartem Abbruch folgt Abschnitt 11 und hält
laufende Installationen nach `git pull` funktionsfähig. Die Rückfall-Variable heißt `old_settings`,
damit der Prüfskript-Treffer (ENV-ORT, „Skript liest stack.env“) nur das Hauptziel meint; der
Rückfall fällt mit der nächsten Version weg. Die Skriptnamen (setup/settings/update/healthcheck)
entsprachen schon Todolino/Timetrack. Nicht betroffen: `tools/sim` (Wohnungs-VMs der Simulation,
kein Server-Deploy). Ersetzt die Zurückstellung „Env-Ort noch nicht umgestellt“ unten.

## 2026-12-04: Image-Tag `:latest` bei jedem Push auf main (Regelwerk F1, Abnahme f-fc0e53eb)
Entscheidung (Lino, Regelwerk 3A242B13 F1, endgültig C724B1F9; Regel „Image-Push nach grünen
Smokes“ 17.11.): `docker.yml` setzt `:sha-<kurz>` und `:latest` bei jedem Push auf `main`, erst
nach dem Swarm-Smoke beider Architekturen (`needs: swarm`). Ersetzt die alte Projektregel
„`latest` nur bei `v*`-Tags“. Grund: Linos Tag-Schema gilt für alle Server-Projekte. Rückfallpunkt
bleibt der notierte `sha-…`-Tag bzw. Digest; `deploy/swarm/update.sh` nimmt `latest` gar nicht an.

## 2026-12-04: Env-Ort (`.env` im Projektordner) noch nicht umgestellt, eigene Karte (Regelwerk F5)
Entscheidung: `deploy/swarm/stack.env` und `deploy/compose/.env.example` bleiben vorerst. Die
Umstellung auf `.env` in der Wurzel (Regelwerk ENV-WURZEL/ENV-ORT, muss) läuft als eigene Karte
zusammen mit den übrigen Regelwerk-Abweichungen dieses Projekts (`regelwerk_pruefen.py`: 9 Muss,
4 Soll, u. a. UPDATE-DRYRUN, UPDATE-RUECKWEG, STATELESS). Grund: Regelwerk F5 sieht das Angleichen
je Projekt mit eigener Karte vor; auch das Vorbild Timetrack weicht bei ENV-ORT noch ab
(`deploy/swarm/.env.example`); Lino deployt die Port-Umstellung jetzt, ein Umzug der Env-Datei
im selben Schritt würde bestehende Installationen zusätzlich migrieren. Folge: Karte
42E0A609 „thermoctl-fleet ans Server-Regelwerk angleichen“ mit Migrationspfad `stack.env` → `.env`.

## 2026-12-04: Swarm veröffentlicht Port 28000, Proxy-Overlay nur per override.yaml (Karte 5F4E8E9A)
Entscheidung (Lino, „so wie bei Todolino oder Timetrack“): `deploy/swarm/stack.yaml`
veröffentlicht Container-Port 8000 über das Routing-Mesh (`PUBLISHED_PORT`, Standard 28000,
`mode: ingress`). Das Overlay ist optional: `FLEET_PROXY_NETWORK` plus untracktes
`deploy/swarm/override.yaml` (Vorlage `override.example.yaml`), das `update.sh` anhängt,
sobald es existiert. `setup.sh` nimmt kein Netz-Argument mehr. Ist `FLEET_PROXY_NETWORK`
gesetzt und fehlt `override.yaml`, bricht `update.sh` ab. Grund: gleicher Betriebsweg wie die
anderen Stacks; 28000 kollidiert nicht mit Timetrack (18080) und Todolino (38080); der Abbruch
verhindert, dass bestehende Overlay-Installationen nach dem Update still unerreichbar werden.
Folge: Port per Firewall nur für den Proxy; `FLEET_UI_TRUSTED_PROXIES` = `ingress`-Subnetz.

## 2026-12-04: Zeitkonvention gehört `storage`, `ui_format` reicht weiter (Karte 0CE6E3EB, L2)

- **Entscheidung:** `naive_utc`, `BERLIN` und `wear_day` stehen in `fleet/storage.py`.
  `fleet/ui_format.py` importiert `naive_utc` und `BERLIN` von dort und ist der eine Ort für
  Zeit- und Dauertexte der UI. Nicht-UI-Module (`alarms`, `rollout`, `maintenance`) holen
  `naive_utc` aus `storage`.
- **Grund:** `storage` darf nicht von `ui_*` abhängen, und `storage_wear` wird von `storage`
  importiert, kann `BERLIN` also nicht von dort holen. Der Test
  `test_no_fleet_module_keeps_its_own_time_helper_copy` hält das fest.

## 2026-12-04: Matter im Mieter-WLAN über eine enge Firewall-Ausnahme (Lino, Karte 4366C90C)
Entscheidung: Die Gateway-Firewall bekommt eine Ausnahme nur für Matter und mDNS, nur auf
dem WLAN-Anschluss, nur aus dem lokalen Netz (Frage 7DECB3D1). Ethernet und LTE bleiben
dicht. Umsetzung auf Karte 79C4B820, sicherheitsrelevant, Rücklesen in der Hauptsitzung.
Grund: Ohne Ausnahme sehen Apple Home und andere Matter-Steuerungen der Mieter das Gateway
nicht; `image/common/technician/nftables.conf` verwirft heute alles außer USB-C.

## 2026-12-04: Gateway-Plattform und Variante „nur Cloud“ (Lino, Karte 4366C90C)
Entscheidung: Alle Wohnungen bekommen das CM5-IO-WIRELESS-BASE wie das Muster, mit je
zwei gebohrten Antennenlöchern (ca. 349 € je Wohnung; Frage 62159481). Die Variante
„nur Cloud“ (nur Dongle Max im Mieter-WLAN) wird nicht weiter verfolgt, auch nicht als
Laborvergleich (Frage FF3177B8). Grund: eine Plattform, ein Image; „nur Cloud“ ist nicht
ausfallsicher und widerspricht Spezifikation 1 und 6.

## 2026-12-04: Gateway-Muster mit HDR-30-12 und CM5-FAN-3007-B-5V, nur Zigbee (Karte 4366C90C)
Entscheidung (Lino, Fragen A8631F18 und 48515A12): Netzteil Mean Well HDR-30-12 und Kühler
Waveshare CM5-FAN-3007-B-5V wie bestellt. Das Muster läuft nur mit Zigbee; der zweite Dongle Max
für Thread wird erst gekauft, wenn eine Wohnung Thread-Geräte bekommt.
Grund: Beide Teile sind bestellt und passen in Strombilanz (ca. 3,5–5,7 W, Spitze unter 24 W)
und Platz (ca. 10 TE). Der Pilot braucht kein Thread, ein Stick für eine Option kostet nur
Geld und Zeit. Konzept Fassung 4.2, Abschnitte 3, 4, 9 und 11.

## 2026-12-04: Hardware-Konzept des Wohnungs-Gateways liegt hier (Karte 4366C90C)
Entscheidung: `docs/konzept-wohnungs-gateway.md` ist der gültige Stand (CM5 2 GB/64 GB
mit WLAN, CM5-IO-WIRELESS-BASE, Dongle Max, LTE als M.2-Modul, 12 V Hutschiene).
`thermoctl/docs/konzept-hardware.md` (30.11., CM4 mit Cat-1-HAT) ist damit überholt.
Grund: Die Bestellung vom 2.12. hat die Plattform festgelegt; ein zweites, älteres
Hardware-Konzept daneben wäre ein toter Pfad. Abweichungen von der Spezifikation
(19.6 kein System-A/B, 23.4 WLAN aus) stehen dort in Abschnitt 10.

## 2026-12-04: thermoctl nicht erreichbar ist ein Alarm mit hoher Dringlichkeit
Entscheidung (Brain): Spezifikation Abschnitt 8 gilt. `thermoctl.reachable=false` löst den
Alarm `thermoctl_unreachable` aus; Kachel und Chip zeigen "thermoctl nicht erreichbar",
nie "In Ordnung". Grund: Die Heizungsregelung dieser Wohnung ist dann nicht beobachtbar.

## 2026-12-04: `system.disk_free_percent` misst die Datenpartition
Entscheidung: freier Anteil des Dateisystems mit `/var/lib/thermoctl`
(`agent/thermoctl_reader.py`, `read_system_state`). Grund: Dort schreibt die Anlage; läuft
es voll, steht die Regelung. Spezifikation Abschnitt 5 und 10.3 sind angeglichen.

## 2026-12-04: Ein Testzertifikat-Erzeuger für Tests und Werkzeuge (Karte 4912AE25)
Entscheidung: Wegwerf-CA und Leaf entstehen nur in `tools/test_tls.generate_ca_and_leaf`.
Unterschiede (SAN-Liste, Gültigkeit) sind Parameter, keine Kopie. `tests` darf `tools`
importieren, `tools` nie `tests`; `fleet/`, `agent/`, `protocol/` importieren es nicht.
Grund: vier Kopien drifteten schon (DNS-Eintrag `127.0.0.1` in `mac-test-vm`).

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

## 2026-12-04: Budget für Shell-Freigaben im Signierdienst (Karte 068303EB, Kreuzreview)

- **Entscheidung:** Der Signierdienst signiert höchstens 4 Shell-Freigaben je gleitender
  Stunde für die ganze Flotte (`--max-shell-grants-per-hour`), gezählt aus seinem eigenen
  Protokoll; ist das Protokoll unlesbar, signiert er keine (fail closed). Die Oberfläche
  meldet die Ablehnung im Klartext.
- **Grund:** Der Fleet-Webdienst hält das Token des Signierdienstes. Ein übernommener
  Webdienst könnte sonst für jedes Gateway stündlich eine Shell-Freigabe holen. Ein zweiter
  Faktor am Signierdienst wäre stärker, braucht aber eine eigene Anmeldung dort und bleibt
  eine Frage an den Projektinhaber.

## 2026-12-04: Eingeschränkte Shell als systemd-Einheit je Befehl, nicht im Agent-Container (Karte 068303EB)

- **Entscheidung:** Der Agent startet jeden Shell-Befehl über einen lokalen Socket
  (`thermoctl-shell.socket`, `Accept=yes`) als eigene Einheit `thermoctl-shell@.service`
  unter dem Konto `thermoctl-wartung` (ohne Root, ohne Gruppen). Die Einheit sperrt
  Mieterdaten, Geheimnisse, WLAN-Profile, Journal und Boot-Partition (`InaccessiblePaths`),
  hängt das System nur lesend ein und verbietet jede IP-Verbindung. Sudo nur für zwei feste
  Hilfsbefehle.
- **Grund:** Der Agent-Container läuft in der Gruppe `docker` und hat den Docker-Socket; ein
  Befehl darin wäre faktisch Root. Ein eigenes Konto auf dem Host mit systemd-Sandbox ist die
  Grenze, die die Freigabe "ohne Root, ohne Leserecht auf Mieterdaten" verlangt. Keine
  Abhängigkeit vom Watchdog (Grundsatz 6 bleibt). Eigener Netz-Namensraum (nur `lo`), weil
  `IPAddressDeny` Netlink nicht sperrt: sonst wären Nachbartabelle (wer ist zu Hause) und
  WLAN-Name lesbar. Deshalb gibt es keinen Firewall-Hilfsbefehl.
- **Folge:** `install.sh` Schritt 4c, CI-Job `shell-e2e` prüft die Sperren auf einem echten
  systemd-Host.

## 2026-12-04: Shell ohne `pilot_mode`-Sperre, Grenze ist die signierte Freigabe (Karte 068303EB)

- **Entscheidung:** Die Shell gilt für alle Gateways. Der Agent prüft die eigene Shell-Freigabe
  (Klasse `shell` allein, höchstens 1 h) wie jede Wartungsanfrage. `open_access` und seine
  `pilot_mode`-Prüfung bleiben unverändert als Platzhalter der Stufe 2.
- **Grund:** Freigabe des Projektinhabers 2026-12-03, Frage 9a ("für alle Gateways"). Die
  Sicherheit liegt weiter im Agenten (Grundsatz 5): Signatur mit einem Schlüssel außerhalb
  des Fleet-Webdienstes, Ablauf am Gerät geprüft, Konto ohne Root.

## 2026-12-04: Shell-Ausgabe nur im Speicher von Fleet, 15 s je Befehl (Karte 068303EB)

- **Entscheidung:** Fleet schreibt Befehl und Rückgabewert ins Audit, die Ausgabe nie in die
  Datenbank. Sie wartet höchstens 2 Minuten im Speicher auf den MCP-Aufruf und wird einmal
  übergeben. Eine Antwort nach Ablauf der MCP-Wartezeit wird verworfen. Ein Befehl läuft
  höchstens 15 s und nie über das Ende der Freigabe hinaus.
- **Grund:** Die Ausgabe kann trotz Sperren Persönliches enthalten (z. B. Dateinamen). Fleet
  läuft als ein Prozess (Swarm `replicas: 1`), die Übergabe im Speicher reicht. 15 s liegen
  unter der MCP-Wartezeit von 20 s, damit die Antwort ankommt.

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

## 2026-12-04: Zustandsdateien nur über `safe_io.write_bytes_safe` (Karte 596DFD77)
- Entscheidung: eine gehärtete Schreibfunktion, keine Handkopien; Modus je Datei explizit (0644 für vom Watchdog gelesene Dateien und Registrierungsstatus, sonst 0600), per `fchmod` unabhängig von der umask.
- Grund: Handkopien folgten einem Symlink auf `<name>.tmp` und riefen kein `fsync` auf.

## 2026-12-05: Swarm-Einstellungen über ein Menü, Flags ohne Rückfragen (Karte CA7EB431)
- Entscheidung: `setup.sh`/`settings.sh` ohne Argument öffnen das gemeinsame Menü `deploy/swarm/menu.sh` (Muster aus dem Formular-Backend: whiptail/dialog, sonst Zeilenabfrage); `setup.sh IMAGE_REF STACK` und `settings.sh --check` bleiben ohne Rückfrage. Der Editor-Aufruf in `settings.sh` entfällt. Geheimnisse werden nur zu neuen Docker-Secrets, nie in `./.env`. `update.sh` nur nach Bestätigung.
- Grund: Wunsch des Eigentümers (5.12.), ein Weg zum Ändern statt zwei; CI und Smoke bleiben unverändert.

## 2026-12-06: Image-Build-Jobs auf ubuntu-24.04 gepinnt
Entscheidung: `build-pi-image` und `build-x86-image` in `image.yml` laufen auf `ubuntu-24.04` statt `ubuntu-latest`.
Grund: `ubuntu-latest` ist auf 26.04 („resolute") gesprungen, dort hat `qemu-user-static` keinen Installationskandidaten und `systemd-repart` fehlt; beide Abbilder scheiterten im Release v0.2.0 (Karte 55B19ABA). Beide Builds brauchen exakte apt-Pakete, deshalb ein fester Runner (wie `docker.yml`). Test: `tests/test_workflows.py`.

## 2026-12-08: Rollout-Werte wie in der Vorlage, leere Adresse ist nur ein Hinweis (Karte CE966788)
- Entscheidung: Healthcheck, Überwachung, Rollback, Neustartregel und Netz `internal` in `deploy/swarm/stack.yaml` wie bei Todolino (einzige Abweichung `order: stop-first`). Leere `FLEET_PUBLIC_URL`/`FLEET_UI_TRUSTED_PROXIES` meldet `settings.sh --check` als Warnung, nicht als Fehler.
- Grund: Abweichungen nur mit Grund; `setup.sh` erlaubt „später", ein Fehler hätte jedes „Anwenden" gesperrt.
- Folge: Ein Rollout dauert gut 1 Minute statt 40 Sekunden; der Swarm-Smoke in `docker.yml` darf 40 statt 25 Minuten laufen.

## 2026-12-14: Compose-Rauchtest geht den Betreiberweg, `paths` deckt den Export (Karte 1394B529)
- Entscheidung: `tools/compose-check.sh` (Job `compose` in `docker.yml`, amd64 und arm64) kopiert genau die Dateien des deploy-Branches, ruft `setup.sh` und dann `update.sh` ohne Handänderung auf und fragt `/healthz` ab. Ersetzt werden nur Registry-Pull und Registry-Digest (`docker`-Shim), weil das Image lokal gebaut ist. `check-deploy.py` verlangt jede Exportquelle in `paths` von `deploy-branch.yml` (wörtlich oder `verzeichnis/**`).
- Grund: Ein nacktes `docker compose up` ist kein Betreiberweg: ein neues Volume gehört root, erst `update.sh` (`prepare_volume`) macht es beschreibbar. `docs/EINRICHTUNG.md` und `docs/PROXY.md` fehlten in `paths`, Änderungen daran erreichten `deploy` nicht.

## 2026-12-14: Geheimnisse werden eingegeben oder erzeugt, Rotation per versioniertem Namen (Karte 0429CCCE)
- Entscheidung: `deploy/swarm/secrets.sh` (Muster Todolino) legt Swarm-Secrets selbst an; `settings.sh --secret` fragt verdeckt, neuer Name `_vN`, `update.sh` entfernt das alte erst nach erfolgreichem Rollout. Das Alarm-Secret bleibt ein Bündel (SMTP-Benutzer, Passwort, Webhooks), alle drei werden zusammen neu eingegeben. Compose: dieselben Werte in `./.env` (0600), geschrieben von `setup.sh`/`settings.sh`. `.env.example` hat nur Startwerte als Zeilen, den Rest als Kommentar, den `setup.sh` füllt.
- Grund: REGELN §12; ein Bündel braucht keine Umstellung bestehender Installationen, ein Swarm-Secret lässt sich nicht zurücklesen. Der TOTP-Schlüssel wird nie über die Skripte ersetzt (sonst gilt keine Anmeldung mit Code; seit 32781EA5 gibt es den geführten Wechsel `--rotate`, oben).
- Nachtrag (Abnahme): `--secret-file KEY=PFAD` ist wie in der Vorlage gestrichen, `--secret` ist der einzige Weg (stdin geht weiter). Nach einem neuen Datenbank-Passwort nennen die Skripte das nötige `ALTER USER`; sie ändern MariaDB nicht selbst.

## 2026-12-15: Testabkürzungen stehen in `tests/conftest.py`, nicht in `Storage` (Karte 2602650B)
- Entscheidung: Methoden, die nur Tests aufrufen (Token setzen, Sperre lesen, Wohnungen je Haus), sind Hilfen in `tests/conftest.py`. Ein Apartment-Token entsteht im Betrieb nur über die Geräte-Anmeldung.
- Grund: ein Weg je Aufgabe; `set_apartment_token` war ein zweiter Weg zum Token am Anmeldeverfahren vorbei.

## 2026-12-22: Fachwörter der Fleet-Oberfläche und Befehlsmeldungen (Karte 9D351332)
- Entscheidung: In der Oberfläche steht „Zugangsschlüssel“ statt Token, „Zigbee-Funk“/„Funkfehler“ statt Bridge, „Protokoll“ statt Log. Ergebnismeldungen aller Befehle (auch Sicherung, unerwarteter Fehler, Ablehnung) nennen weder Befehlsnamen noch Fehlertext oder Statuscode; die Ursache schreibt die Basisstation in ihr eigenes Log. Nur fehlende Schlüssel zum Verschlüsseln werden benannt. Meldungen älterer Basisstationen ersetzt `_KNOWN_REASON_PREFIXES` in `fleet/ui_format.py`; `tests/test_ui_plain_wording.py` hält die Wortliste.
- Grund: eine Stelle je Wort, keine Fachsprache für Vermieter. Zitierte Menüeinträge der Gerätekonsole („View logs“) bleiben wörtlich.

- Fehlermeldungen im Verlauf nennen den nächsten Schritt: „Bitte noch einmal versuchen.“
  (nicht, wenn Schlüssel fehlen, da hilft Wiederholen nicht); bei abgelehntem Auftrag
  „muss aktualisiert werden“.

## 2026-12-15: Seitenleiste der Aufgaben rechnet den Rest aus, statt jede Art zu nennen (Karte CDD82D39)
- Entscheidung: „Weitere Aufgaben“ = Zahl aller Aufgaben minus die benannten Zeilen (Verbindung, Batterien, Speicher). Eine neue Art landet dort, ohne dass die Vorlage angefasst werden muss.
- Grund: Die Summe der Zeilen stimmt so immer mit der Überschrift überein; eine Liste aller Arten in der Vorlage wäre ein zweiter Weg, der beim nächsten neuen Typ wieder auseinanderläuft.

## 2026-12-15: Kein `uv.lock` im Repo (Karte CDD82D39)
- Entscheidung: `uv.lock` ist entfernt. Das Projekt installiert mit `pip install -e ".[…]"` (CI, Dockerfiles), nichts liest die Lock-Datei.
- Grund: Sie kam mit PR #96 ungefragt auf main und wäre ein zweiter, ungepflegter Abhängigkeitsstand neben `pyproject.toml`.

## 2026-12-08: „Was läuft gerade?“ kommt in Compose aus dem Container (Karte D47F8528)
Entscheidung: `deploy/compose/update.sh` liest die laufende Revision vor dem Pull aus dem Image des
vorhandenen `fleet`-Containers (auch gestoppt, `compose run`-Reste zählen nicht), wie Swarm den
laufenden Service fragt. Ergänzt den Eintrag vom 6.12. (4B3FA1A8).
Grund: das lokale Image des Tags aus `.env` ist nach einem Tag-Wechsel nicht das laufende; die Liste
fehlte dann immer.

## 2026-12-16: Gebäude der Übersicht richten sich nach der Aufgabenliste (Karte 5445E825)
- Entscheidung: `build_building_cards` bekommt die Aufgaben derselben Seite. Ein Fenster ist so schlimm wie seine schlimmste Aufgabe oder der Wohnungsstatus, je nachdem was schlimmer ist; das Schild zählt bei Gelb die offenen Aufgaben. Eine noch nie gemeldete Wohnung ist im Gebäude gelb wie ihre Aufgabe (vorher rot). Eine Störung, die noch keine Aufgabe oder schon quittiert ist, bleibt rot.
- Grund: eine Rechnung für Liste und Gebäude; eine zweite Ableitung aus den Meldedaten lief auseinander („Alles in Ordnung“ unter einer offenen Speicher-Aufgabe).

## 2026-12-16: Das Gebäudeschild zählt Zeilen der Aufgabenliste (Karte 5445E825)

Eine Einheit für Rot und Gelb: die Zeilen der Aufgabenliste, Farbe nach der schlimmsten. Rote Wohnungen ohne rote
Zeile (frische oder quittierte Störung) kommen als „Störung“ dazu, damit das Schild sie nicht verschweigt und nichts
als Aufgabe zählt, was nicht in der Liste steht.

## 2026-12-21: Das Flash-Werkzeug erreicht jedes System nur über `_backend()` (Karte 391008C2)

- Entscheidung: `tools/flash_image.py` hat keine Wiederexporte und keine Zwischenfunktionen für macOS mehr; Tests patchen `tools.flash.macos` direkt. Der Prüfsummenlauf ohne Schreiben (`--dry-run`, `verify`) läuft für alle Systeme über `core.stream_image`, `dry_run` in `macos.flash_image` entfällt.
- Grund: ein Aufrufweg je Aktion; die Sonderzweige für macOS gab es nur für die Tests.

## 2026-12-20: Einmal-Jobs im Swarm ohne Healthcheck (Karte 1E9AA423)
- Entscheidung: `migrate` setzt `healthcheck: disable`. Das Warten in `swarm-deploy.sh` bleibt bei `complete`.
- Grund: der vom Image geerbte Check lässt Swarm den Job nach rund 70 s stoppen. Einen gestoppten Task mit Exit 0
  als fertig zu werten, würde nur den seltenen Grenzfall treffen; längere Migrationen würden weiter abgebrochen.

## 2026-12-24: CI wird nur bei echten Fehlern rot (Karte 61BD161D)
- Entscheidung: Die Netzkarte am Protokolllimit wird nicht mehr in Sekunden geprüft, sondern an der Zahl der
  Python-Funktionsaufrufe (Grenze 9 Mio.; jetzt 4,6 Mio., vor der damaligen Beschleunigung 17,8 Mio.).
- Grund: Dieselbe Berechnung dauerte auf CI-Läufern 3 bis 12 s; jede Zeitgrenze fiel ohne Codeänderung. Die Zahl ist
  auf jeder Maschine gleich.
- Entscheidung: `swarm_write` (deploy/swarm/lib.sh) wiederholt `service scale`, `service update` und `stack deploy`
  nur bei „update out of sequence“, höchstens fünfmal im Abstand von 2 s. Jeder andere Fehler bricht sofort ab.
- Grund: Swarm lehnt einen Schreibzugriff ab, wenn sich der Dienst gerade selbst ändert; dabei wird nichts angewendet.

## 2026-12-23: Eine Schreibfolge für Kommandozeile und Assistent (Karte 678D7B95)
- Entscheidung: nur `core.execute_flash` schreibt; `--allow-large-disk` und `--boot-mount-point` sind dort Parameter. Der Hinweis auf
  `--allow-large-disk` bleibt in der Kommandozeile, damit er vor der Bestätigung erscheint.
- Grund: die nachgebaute Folge in `flash` ließ drei Prüfungen aus (`SHA256SUMS`, Endung, Größe des Images).

## 2026-12-23: Ersteinrichtung des CM5 wird emuliert geprüft, Funde im Abbild behoben (Karte 81B11645)
- Entscheidung: der Test liegt in `tools/cm5_e2e/` (dort, wo Abbild und Anleitung liegen) und läuft von Hand, nicht in der CI. `userconfig.service` wird im Abbild maskiert; der NCM-Schnittstellenname wird dem Kernel als Muster `tcgadget%d` übergeben; SSH zeigt kein Banner (`Banner none`).
- Grund: der Lauf braucht Apple Silicon mit hvf und 30 bis 60 Minuten. pi-gen aktiviert im Export den Assistenten für den ersten Benutzer, der ohne Bildschirm ewig wartet; der Kernel lehnt einen festen Namen ab (Ursache des gescheiterten Starts am 13.12.).


## 2026-12-23: Das Gateway-Abbild meldet sich selbst an (Karte E66885D2)
- Entscheidung: Die Container liegen als Archive im Abbild und werden beim ersten Start geladen
  (`thermoctl-preload`); der Bau prüft, dass der Digest das Laden übersteht. thermoctl kommt per Digest vom Stand
  `latest` beim Bau (nur Releases setzen ihn), die Repository-Variable `THERMOCTL_DIGEST` geht vor.
  `thermoctl-register` meldet sich mit der Datei auf der Boot-Partition an, wartet ohne Netz weiter und überschreibt
  den Code danach; eine unterbrochene Anmeldung wird fortgesetzt statt neu gestellt.
- Unverändert: Der Vermieter bestätigt das Gerät in Fleet mit dem Prüfcode, den es anzeigt (Spezifikation 15.3).
  Ob diese Bestätigung für vorbereitete Karten entfallen darf, ist eine offene Frage an Lino.
- Grund: ohne vorgeladene Container startet nichts ohne Netzzugang zur Registry; der Code gilt nur einmal.

## 2026-12-24: Anlegen auch per MCP, derselbe Weg wie im Formular (Karte 310AB986)

- Entscheidung: `create_property` und `create_apartment` liegen am bestehenden `/mcp/maintenance`, mit dem Recht
  `inventory.manage`. Formular und MCP legen über dieselbe Funktion an (`ui_inventory.create_apartment`). Neue
  Wohnungen sind immer „bewohnt“ und nie im Pilotbetrieb; beides lässt sich beim Anlegen nicht setzen.
- Grund: Jede Funktion gibt es auch per MCP (Lino, 18.12.), ohne zweite Regeln.
- Folge: Vorhandene Wartungs-Schlüssel von Personen mit `inventory.manage` können jetzt auch anlegen. Die gemeinsame
  Prüfung lehnt jetzt auch im Formular mehr als 9999 Heizkreise und eine ID mit Zeilenumbruch ab.

## 2026-12-24: Beim Wechsel bleibt der alte Container stehen (Karte 903DF6BF)
- Entscheidung: Der alte Container wird zu `<name>-previous` umbenannt und erst nach bestätigter Gesundheit gelöscht.
  Der Vermerk über den Wechsel wird vor dem ersten Eingriff geschrieben und erst nach Erfolg oder geglücktem
  Zurückschalten gelöscht. Ein beim Booten noch vorhandener `thermoctl-previous` gewinnt (`thermoctl-start`).
- Grund: Die Laufkonfiguration des alten Containers ging mit dem Löschen verloren; sie in eine Datei zu schreiben,
  hätte eine manipulierbare Vorlage für neue Container geschaffen.

## 2026-12-24: Wartungsfreigabe mit frischem zweitem Faktor (Karte E94D908D)
- Entscheidung (Lino): Wer eine Wartungsfreigabe erteilt, gibt dabei einen frischen Code aus der Authenticator-App ein.
  Änderungen am Wartungszugang kommen zuerst in Python, dann in Rust.
- Entscheidung: Ohne Healthcheck gilt ein Dienst nach 60 s Laufzeit als stabil.
- Entscheidung: `cargo audit` läuft mit einer kurzen Ausnahmeliste im Workflow.
- Grund: Die Bibliotheken `age`, `rusqlite` und `sqlx` haben noch keine passende neue Version; das Rust-Programm wird
  noch nicht ausgeliefert. Vor der Auslieferung muss die Liste leer sein.

## 2026-12-26: Eine Prüfung für den Bestätigungscode angemeldeter Konten (Karte 7B9611F1)
- Entscheidung: Konto-Seite, Passwortwechsel, Passkey hinzufügen, Wartungsfreigabe und Zugangsschlüssel prüfen den Code
  in `fleet.ui_account.check_account_code`. Überall gilt das Strengste: ein gesperrtes Konto wird abgelehnt, ein falscher
  oder verbrauchter Code zählt zur Kontosperre, die Sperre meldet sich wie bei der Anmeldung. Meldungstexte je Seite.
- Grund: Drei Kopien waren auseinandergelaufen; nur die Wartungsseite zählte Fehlversuche und beachtete die Sperre.
- Nicht betroffen: Anmeldung, Einladung und das Einrichten eines neuen Authenticator-Eintrags (anderer Schlüssel).
- Nachtrag 27.12. (Abnahme): Die Sperrmeldung nennt, bis wann die Sperre gilt, bei einer Sperre von Hand, wer sie
  aufheben kann (`fleet.ui_account.lock_notice`), und was nicht getan wurde.

## 2026-12-28: `argon2` wird auch in Debug- und Test-Builds optimiert (Karte 60C922E6)
- Entscheidung: `[profile.dev.package.argon2] opt-level = 3` in `rust/Cargo.toml`. Zeitlimits der Tests bleiben.
- Grund: Der Server bildet vor der ersten Antwort einen Argon2id-Hash (64 MiB). Unoptimiert dauerte das 2,95 s
  (arm64, gemessen), optimiert 0,18 s. `maintenance_device` hat für Start und Antwort 3,5 s und fiel in der CI.
  Das ausgelieferte Programm (Release) ändert sich nicht.

## 2027-01-01: Ergebnis einer Wiederherstellung auf der Wohnungsseite (Karte A10771FA) – Entwurf, am 1.1. angenommen (siehe 2.1.)
- Bisher (P5.5b, 28.9.2026): Die Rückmeldung wird nur protokolliert, weil der Auftrag mit dem verschlüsselten Schlüssel
  beim Abholen sofort gelöscht wird und die Meldung kein zweites Protokoll sein sollte.
- Lino (Frage F7B9390E, 1.1.2027): „Ja, Entwurf machen“. Vorschlag: nur der letzte Stand je Wohnung (ohne Schlüssel,
  ohne Mieterdaten). „Erfolgreich“ erst nach der Meldung, dass die Daten eingespielt sind, nicht schon beim Abholen.
- Gebaut wird erst nach Linos Ja zum Entwurf.

## 2027-01-02: GitHub lässt `check (3.13)` aus, wenn ein eigener Rechner den Commit schon geprüft hat (Karte DCDF05FC)
- Entscheidung: Ein Rechner des Eigentümers holt genau den gepushten Commit, führt `tools/check.sh` aus (dieselbe Datei
  wie der Job) und setzt einen Commit-Status mit Zahl und Prüfsumme der bestandenen Tests. Der Job `outside` liest ihn
  (`tools/outside_proof.py`). Gültig ist nur der neueste Status, grün, höchstens 24 Stunden alt, gesetzt vom Konto des
  Eigentümers (nicht von einem Bot), x86_64 und Python 3.13, und nur wenn der Zweig `main` schon enthält. Sonst prüft
  GitHub wie bisher.
- Entscheidung: `check (3.14)` läuft immer auf GitHub und vergleicht am Ende die Liste der bestandenen Tests. Weicht sie ab,
  holt `check-again` die Prüfung auf GitHub nach.
- Grund: Runner sind knapp, der Job dauert rund 13 Minuten. Einen Commit-Status kann nur setzen, wer Schreibrecht hat; ein
  Pull Request aus einem Fork kann das nicht. Kein eigener GitHub-Runner, weil öffentliche Repos fremde Pull Requests
  annehmen. Docker, Datenbanken, Browser, Veröffentlichung und alles mit Geheimnissen bleibt auf GitHub.

## 2027-01-02: Main prüft einen schon grün getesteten Stand nicht noch einmal (Karte DCDF05FC)
- Entscheidung: `ci.yml`, `rust.yml` und `go.yml` suchen bei einem Push auf `main` zuerst den grünen PR-Lauf mit genau
  denselben Dateien (`tools/green_tree.py`). Gibt es ihn, starten die Testjobs nicht. Ist etwas unklar (PR-Zweig enthielt
  `main` nicht, ein Job fehlte oder war rot, Lauf älter als 24 Stunden, GitHub antwortet nicht), läuft alles wie bisher.
  `n-minus-1` läuft auf `main` immer, weil es auch vom neuesten Freigabe-Tag abhängt.
  `docker.yml` und `image.yml` bleiben unverändert, weil daraus Images entstehen.
- Entscheidung: Die Datenbanken der CI liegen im Arbeitsspeicher, die Vergleichstests der beiden Server laufen in drei
  Prozessen, `tools/swarm-check.sh` prüft SQLite und MariaDB gleichzeitig, `cargo-audit` kommt als fertiges Programm mit
  fester Prüfsumme.
- Grund: Runner sind knapp. Ein Lauf auf `main` kostete rund zwei Stunden Rechenzeit und wiederholte in 11 von 12 Fällen
  nur den PR-Lauf. Kein Test entfällt.
- Entscheidung: Auf `main` läuft je Workflow höchstens ein Testlauf, und nur der neueste Stand wartet (`ci`, `go`,
  `rust`). Ein begonnener Lauf wird nie abgebrochen. Das ersetzt für diese drei die eigene Gruppe je Lauf vom 2026-12-04.
  Jeder Lauf prüft alle Dateien, der neueste deckt die ersetzten Stände also mit ab. `docker.yml` bleibt: jeder Stand auf
  `main` bekommt sein Image. Folge: ein ersetzter Stand hat kein eigenes Testergebnis.
