# thermoctl-fleet auf dem Deploy-Branch

Fleet lässt sich mit Docker Compose oder Docker Swarm betreiben. Beide
Wege verwenden das veröffentlichte Image
`ghcr.io/magicalwig34653/thermoctl-fleet`. Im Swarm ist eine externe MariaDB
der Standard, mit Compose SQLite. Die Wohnungsagenten laufen separat auf den
Basisstationen.

## Installation im Docker Swarm

Klone den Deploy-Branch auf dem Swarm-Daten-Manager wie unter
„Betriebsdateien beziehen“ beschrieben. Verwende als Image einen
veröffentlichten `sha-…`-Tag oder einen Digest.

```bash
./deploy/swarm/setup.sh      # Menü; ohne Menü: setup.sh '<IMAGE_REF>' thermoctl-fleet (fragt die Datenbank ab)
./deploy/swarm/update.sh     # entfällt, wenn schon im Menü bestätigt
./deploy/swarm/healthcheck.sh
```

Wie bei Timetrack und Todolino veröffentlicht der Stack einen Port über das
Routing-Mesh (`PUBLISHED_PORT`, Standard 28000). Route HTTPS am Proxy an
`http://<KNOTEN>:28000` und lass den Port per Firewall nur für den Proxy zu.
Ein Proxy-Overlay ist optional (`deploy/swarm/override.example.yaml`).
Die [Swarm-Anleitung](docs/SWARM.md) führt durch Port und Firewall, die
Proxy-Konfiguration, den ersten Administrator, Docker-Secrets,
Updates und Wiederherstellung. Die folgenden Abschnitte beschreiben
Docker Compose.

Beide Wege lesen ihre Einstellungen aus `./.env` im Projektordner, also in
der Wurzel dieses Checkouts (wie Todolino und Timetrack). Die Setup-Skripte
erzeugen sie aus der [Vorlage](.env.example), jeweils nur mit dem eigenen
Block. Alle Befehle laufen aus dem Projektordner.

## Umzug einer bestehenden Installation nach ./.env

Ältere Stände legten die Einstellungen in `deploy/swarm/stack.env` (Swarm)
bzw. `deploy/compose/.env` (Compose) ab. Die Skripte lesen die alte Datei noch
eine Version lang und melden „bitte nach ./.env umziehen“. Umzug nach dem
`git pull --ff-only`, bei laufendem Fleet und ohne Neustart:

```bash
mv deploy/swarm/stack.env .env      # Swarm
mv deploy/compose/.env .env         # Compose
```

Liegen beide Dateien, brechen die Skripte ab, bis nur `./.env` übrig ist.
Rückweg zu einem älteren Checkout: vor dem Zurücksetzen der Betriebsdateien
die Datei zurückschieben (`mv .env deploy/swarm/stack.env` bzw.
`mv .env deploy/compose/.env`), sonst finden die alten Skripte keine
Einstellungen. Die [Swarm-Anleitung](docs/SWARM.md) beschreibt den Rückweg.

## Voraussetzungen

- Linux-Server mit amd64 oder arm64, Docker Engine und Docker Compose v2 oder
  neuer. Das Compose-Plugin muss `up --wait --wait-timeout` und `--pull never`
  unterstützen. Prüfe `docker compose version` und `docker compose up --help`.
- Ein Benutzerkonto mit Docker-Zugriff, außerdem Git, Bash und OpenSSL.
- Zugriff auf GitHub und GitHub Container Registry (GHCR). Falls das Paket
  Anmeldung verlangt, melde dich vor dem ersten Pull mit `docker login ghcr.io` an.
- Ein TLS-Reverse-Proxy auf dem Docker-Host, ein DNS-Name und ein gültiges
  Zertifikat für diesen Namen.

## Betriebsdateien beziehen

Führe die folgenden Befehle auf dem Server aus. Der Checkout enthält Compose,
die Betriebsskripte und die Vorlagen. Docker lädt das Anwendungsimage aus GHCR.

```bash
git clone --branch deploy --single-branch https://github.com/MagicalWig34653/thermoctl-fleet.git
cd thermoctl-fleet
```

Die folgenden Skriptbefehle starten im Wurzelverzeichnis dieses Checkouts.
Suche unter **Packages → thermoctl-fleet** im GitHub-Repository nach einer
veröffentlichten Image-Version. Der Docker-Workflow veröffentlicht auf
`main` kurze `sha-…`-Tags und bei semantischen Release-Tags die Version ohne
führendes `v` sowie den Major.Minor-Tag. `latest` folgt jedem Push auf `main`; für Deploys immer den `sha-…`-Tag oder Digest nehmen.
Wähle für eine festgelegte Version den vollständigen Versions- oder den
veröffentlichten `sha-…`-Tag. Wenn du das Image zum Stand der Betriebsdateien
suchst, zeigt `git log -1 --format=%s` den Quellcommit des Exports. Gleiche
dessen SHA-Präfix mit dem veröffentlichten `sha-…`-Tag ab. Halte den beim
Start ausgegebenen Digest fest.

## Konfiguration

```bash
./deploy/compose/setup.sh '<IMAGE_TAG>'
./deploy/compose/settings.sh
```

Ersetze `<IMAGE_TAG>` durch den gewählten Tag. Setup erzeugt
`./.env` mit Modus 0600, den SQLite- und Volume-Pfaden und einem
lokal erzeugten `FLEET_TOTP_KEY`. Eine vorhandene Datei bleibt erhalten.
Das Einstellungsskript öffnet den Editor aus `VISUAL` oder `EDITOR`
(standardmäßig `vi`) und prüft anschließend die Compose-Konfiguration.
`./deploy/compose/settings.sh --check` prüft sie ohne Editor.

Ergänze die erzeugte Datei beispielsweise so. Ersetze den Beispieldomainnamen
und den Proxy-CIDR durch die Werte deiner Installation.

```dotenv
FLEET_PUBLIC_URL=https://fleet.example.invalid
FLEET_UI_TRUSTED_PROXIES=<PROXY_CIDR>
# Für Registrierungsdateien der Basisstationen
# FLEET_CERT_FINGERPRINT=sha256:<64_KLEINE_HEXZEICHEN>
# Bei Verwendung von Passkeys
# FLEET_WEBAUTHN_ORIGIN=https://fleet.example.invalid
# FLEET_WEBAUTHN_RP_ID=fleet.example.invalid
```

Für Registrierungsdateien setzt du den SHA-256-Fingerabdruck des öffentlich
ausgelieferten Serverzertifikats in Kleinbuchstaben, ohne Doppelpunkte zwischen
den Hexzeichen. Aktualisiere den Wert beim Zertifikatswechsel für neu
ausgestellte Registrierungsdateien. Für Passkeys entspricht die Origin exakt
der öffentlichen HTTPS-Origin und die RP-ID ihrem Hostnamen.
Die Konfigurationsvorlage enthält alle weiteren Einstellungen. Bewahre die
lokale Env-Datei mit ihrem Schlüssel geschützt außerhalb von Git auf.
[Konfigurationsvorlage](.env.example)

## TLS-Reverse-Proxy

Leite HTTPS am Proxy an `http://127.0.0.1:8100` weiter. Compose bindet den
Host-Port 8100 nur an Loopback und leitet ihn an Container-Port 8000 weiter.
Erhalte den ursprünglichen `Host`, setze `X-Forwarded-Proto: https` und
ersetze am äußeren Proxy eingehendes `X-Forwarded-For` durch die tatsächliche
Clientadresse. Setze `FLEET_UI_TRUSTED_PROXIES` auf die unmittelbaren
Proxy-Adressen aus Sicht von Fleet als CIDRs. Das kann das Docker-Bridge-Gateway
sein. Lasse `FLEET_UI_PASSWORDLESS_NETWORKS` für die Anmeldung mit Passwort
und zweitem Faktor ungesetzt.

Schalte die Proxy-Pufferung für den SSE-Stream `/v1/commands` aus. Der
Lese-Timeout muss länger als das Ping-Intervall
`FLEET_COMMANDS_SSE_PING_INTERVAL_S` sein.

## Start und erster UI-Account

```bash
./deploy/compose/update.sh
docker compose --env-file .env -f deploy/compose/compose.yaml exec fleet python -m fleet.admin create-user '<BENUTZERNAME>'
```

Das Startskript lädt das Image, gibt dessen Registry-Digest aus, richtet die
Volume-Berechtigungen ein, migriert die Datenbank und wartet bis zu 120 Sekunden
auf den Start und den Compose-Healthcheck für `/healthz`.
Ersetze `<BENUTZERNAME>` durch den gewünschten Namen. Die CLI erstellt
standardmäßig einen Administrator, fragt das Passwort interaktiv ab und gibt
die TOTP-Einrichtungsdaten aus. Übernimm sie in deine Authenticator-App und
melde dich über die öffentliche HTTPS-Adresse unter `/ui/login` an.

## Update

1. Sichere die DB und die dazugehörige `.env` wie unten beschrieben. Halte den
   bisherigen Image-Tag und Digest für einen Rollback fest.
2. Aktualisiere die Betriebsdateien mit `git pull --ff-only` und setze den
   gewünschten `FLEET_IMAGE_TAG` in `./.env`. Für die Auswahl aus
   der Datei muss `FLEET_IMAGE_TAG` in der aufrufenden Shell ungesetzt sein.
3. Führe `./deploy/compose/settings.sh --check` und anschließend
   `./deploy/compose/update.sh` aus. Fleet ist während Migration und Neustart
   kurz unterbrochen. Führe Updates und Wiederherstellungen nacheinander aus.

Prüfe bei einem Fehler den Status und die Logs.

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml ps
docker compose --env-file .env -f deploy/compose/compose.yaml logs fleet
```

## Rollback

Setze den bisherigen Image-Tag. Ist das aktuelle DB-Schema mit diesem Image
kompatibel, starte es mit `./deploy/compose/update.sh`. Das Skript führt die
Migrationen des gewählten Images aus. Bei geändertem Schema oder unklarer
Kompatibilität verwende die Konfiguration und den Datenbankstand von vor dem
Update und folge der Wiederherstellung unten. Dabei gehen spätere DB-Änderungen
verloren. Sichere den aktuellen Stand zuvor separat, wenn du ihn behalten willst.

## Sicherung und Wiederherstellung

Ersetze `/geschuetzt` durch ein vorhandenes, geschütztes Verzeichnis außerhalb
des Checkouts. Der Zielname muss neu sein. Die SQLite-Online-Sicherung
funktioniert bei laufendem Fleet und schreibt eine Datei mit Modus 0600.

```bash
./scripts/backup-db.sh /geschuetzt/fleet-vor-update.sqlite3
```

Sichere die zugehörige `./.env` mit dem ursprünglichen
`FLEET_TOTP_KEY` separat in geschütztem Speicher. Die DB-Sicherung enthält nur
die Datenbank. Die Wohnungsbackups (`/data/apartment-backups`) und
Diagnosepakete (`/data/diagnostic-bundles`) im Volume `fleet-data` sicherst du
zusätzlich als Archiv. Damit DB und Dateien zusammenpassen, hältst du Fleet
dafür an, sicherst beides und startest es wieder.

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml stop fleet
./scripts/backup-db.sh /geschuetzt/fleet-komplett.sqlite3
(umask 077; docker compose --env-file .env -f deploy/compose/compose.yaml run --rm -T --no-deps fleet \
  tar -C /data --exclude='./fleet.sqlite3*' -cf - . > /geschuetzt/fleet-dateien.tar)
docker compose --env-file .env -f deploy/compose/compose.yaml start fleet
```

Behalte das Volume bei Updates: `docker compose down -v` löscht es samt Daten.

Für die Wiederherstellung lege die zum Snapshot passende `.env` mit Modus
0600 und einem kompatiblen Image-Tag im Projektordner ab. Das Restore-Skript
lädt das Image, stoppt Fleet, prüft den Snapshot und ersetzt die SQLite-DB.
Fleet bleibt danach gestoppt.

```bash
./scripts/restore-db.sh --replace /geschuetzt/fleet-vor-update.sqlite3
```

Spiele danach bei gestopptem Fleet das zugehörige Datei-Archiv zurück.
Vorhandene gleichnamige Dateien werden überschrieben.

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml run --rm -T --no-deps fleet \
  tar -C /data -xpf - < /geschuetzt/fleet-dateien.tar
```

Starte Fleet dann mit `./deploy/compose/update.sh` und prüfe Healthcheck und
Anmeldung.

Weitere Hinweise stehen im [Betriebshandbuch](docs/BETRIEB.md).
Die README und die übrigen Betriebsdateien werden auf `main` gepflegt.
Der Export-Workflow übernimmt die README-Vorlage als `README.md` auf `deploy`.

[AGPL-3.0-only](LICENSE)
