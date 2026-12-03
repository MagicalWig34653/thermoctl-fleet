# Fleet im Docker Swarm

Fleet läuft als einzelner Swarm-Dienst auf dem Daten-Manager. Die Anwendung
verwendet standardmäßig ihre SQLite-Datenbank im Volume; eine externe
MariaDB ist wählbar (siehe „Externe MariaDB“). Das lokale Docker-Volume enthält
die Datenbank, verschlüsselte Wohnungsbackups und Diagnosepakete. SQLite und
die Hintergrundjobs brauchen genau einen laufenden Fleet-Prozess. Fällt der
Datenknoten aus, muss der Betreiber das Volume und die Secrets auf einem
neuen Datenknoten wiederherstellen. Der Stack plant Fleet nur auf dem
konfigurierten Knoten ein.

## Installation

Der Datenknoten ist ein aktiver Docker-Swarm-Manager auf amd64 oder arm64.
Führe die folgenden Befehle mit dem Docker-Kontext dieses Managers aus.
Benötigt werden Docker Engine, Git, Bash, OpenSSL, ein vorhandener
TLS-Reverse-Proxy und Zugriff auf GHCR. Bei einem privaten Image vorab
`docker login ghcr.io` ausführen.

```bash
git clone --branch deploy --single-branch https://github.com/MagicalWig34653/thermoctl-fleet.git
cd thermoctl-fleet
docker network create --driver overlay fleet-proxy
./deploy/swarm/setup.sh '<IMAGE_REF>' thermoctl-fleet fleet-proxy
./deploy/swarm/settings.sh
./deploy/swarm/update.sh
./deploy/swarm/healthcheck.sh
./deploy/swarm/admin.sh exec python -m fleet.admin create-user '<BENUTZERNAME>'
```

Hänge den bestehenden Proxy-Dienst an `fleet-proxy`. Die Beispiele
verwenden den Stack-Namen `thermoctl-fleet` als DNS-Namen auf diesem
Overlay. Verwende ein eigenes Overlay für Fleet und den Proxy, ohne
weitere Dienste. Wenn der Proxy als einzelner Container statt als
Swarm-Dienst läuft, braucht das Overlay bei seiner Erstellung
`--attachable`.

Wähle für `<IMAGE_REF>` einen veröffentlichten `sha-…`-Tag, eine
vollständige Versionsnummer oder die vollständige GHCR-Adresse mit
SHA-256-Digest. Der Start löst Tags in Digests auf und zeigt den
laufenden Digest an. Setup erstellt `deploy/swarm/stack.env` mit Modus
0600, das Datenvolume, die initiale Datenbank und zwei Docker-Secrets.
Die CLI fragt das Passwort interaktiv ab. Übernimm ihre TOTP-Daten in
deine Authenticator-App und melde dich unter `/ui/login` per HTTPS an.

### Docker-Secrets

Das TOTP-Secret `thermoctl-fleet_totp_v1` enthält den Schlüssel für
TOTP und Einladungssignaturen. Bewahre ihn bei einer Wiederherstellung
zusammen mit dem DB-Snapshot auf. Das optionale zweite Secret
`thermoctl-fleet_alerts_v1` enthält anfangs nur einen Kommentar.
Wenn du SMTP-Zugangsdaten oder Webhooks benötigst, lege ein neues
versioniertes Docker-Secret aus einer geschützten Quelle an. Erlaubte
Zeilen sind `FLEET_ALERT_SMTP_USER`, `FLEET_ALERT_SMTP_PASSWORD` und
`FLEET_ALERT_WEBHOOK_URLS`, jeweils im Format `NAME=Wert`. Werte werden
wörtlich gelesen. Hinterlege den Namen in `FLEET_ALERTS_SECRET` und
aktualisiere den Stack. Bewahre die zum Rückfall benötigten Secrets und
Docker-Configs auf. TLS-Schlüssel bleiben beim Proxy.

### TLS-Reverse-Proxy

Leite am Proxy die öffentliche HTTPS-Origin an
`http://thermoctl-fleet:8000` weiter. Fleet veröffentlicht keine Host-Ports.
Erhalte den ursprünglichen `Host`, setze `X-Forwarded-Proto: https` und
ersetze am äußeren Proxy das eingehende `X-Forwarded-For` durch die
tatsächliche Client-IP. Setze `FLEET_PUBLIC_URL` auf die öffentliche
HTTPS-Adresse für Einladungslinks und Geräte-Registrierung. Setze
`FLEET_UI_TRUSTED_PROXIES` auf die unmittelbaren
Proxy-Adressen aus Sicht von Fleet. Bei wechselnden Proxy-Task-IPs kann
der CIDR des dedizierten Overlays dienen. Mitglieder dieses Netzes
müssen dann vollständig unter Betreiberkontrolle stehen.

Für Basisstationen setze zusätzlich `FLEET_CERT_FINGERPRINT` auf den
SHA-256-Fingerabdruck des öffentlich ausgelieferten Zertifikats
(`sha256:` und 64 Hexzeichen in Kleinbuchstaben). Für Passkeys setze
Origin und RP-ID wie im [Compose-Betriebshandbuch](BETRIEB.md).
Deaktiviere die Pufferung für `/v1/commands` (SSE) und setze den
Proxy-Lese-Timeout über das Fleet-Ping-Intervall.

### Externe MariaDB (optional)

Standard ist SQLite im Datenvolume. Für eine externe MariaDB (ab 10.6,
getestet mit 11.4 LTS) die Datenbank wie in `docs/BETRIEB.md` beschrieben
anlegen. Die vollständige URL kommt in ein Docker-Secret, nie in
`stack.env` oder ins Repository:

```bash
umask 077
read -rs DB_URL   # mysql+pymysql:// gefolgt von fleet:PASSWORT@HOST:3306/fleet?charset=utf8mb4
printf '%s' "$DB_URL" | docker secret create thermoctl-fleet_database_v1 -
FLEET_DATABASE_URL=$DB_URL docker run --rm --pull never -e FLEET_DATABASE_URL \
  --entrypoint python '<IMAGE_DIGEST>' \
  -c 'import os; from fleet.storage import upgrade; upgrade(os.environ["FLEET_DATABASE_URL"])'
unset DB_URL
```

`-e FLEET_DATABASE_URL` ohne Wert übernimmt die Variable aus der Shell; die
URL samt Passwort landet so weder in einer Datei noch in der Prozessliste.
Solange der Migrationscontainer läuft, zeigt `docker inspect` sie allerdings
an. Sonderzeichen im Passwort (`@`, `:`, `/`, `%`) prozentkodiert eintragen.

Danach in `stack.env` `FLEET_DATABASE_SECRET=thermoctl-fleet_database_v1`
setzen und `update.sh` ausführen. `update.sh` ergänzt dann
`stack.mariadb.yaml`, das die URL als Secret einbindet; `entrypoint.sh`
ersetzt damit den SQLite-Standard. Das Datenvolume bleibt für
Wohnungsbackups und Diagnosepakete nötig. Die Migration eines neuen Images
läuft mit demselben `docker run` vor `update.sh`; vorher mit
`mariadb-dump --single-transaction` sichern und den Dienst anhalten
(`docker service scale thermoctl-fleet_fleet=0`). MariaDB führt Schemaänderungen
nicht transaktional aus, und der alte Dienst soll nicht auf ein halb migriertes
Schema schreiben. `update.sh` setzt die Replik danach wieder auf 1. `admin.sh backup`, `restore`
und `migrate` gelten nur für SQLite und brechen bei gesetztem
`FLEET_DATABASE_SECRET` ab. Der Fleet-Dienst muss den MariaDB-Server über
das Overlay erreichen können.

## Update und Rollback

Führe Update und Wartung nacheinander auf dem Daten-Manager aus.
Sichere vor dem Update die Daten und den zugehörigen Schlüssel. Notiere
den bisherigen Digest und behalte die bisherige `stack.env`. Hole den
aktuellen Stand des Deploy-Branches mit `git pull --ff-only`.

```bash
./deploy/swarm/update.sh '<NEUER_IMAGE_REF>'
./deploy/swarm/healthcheck.sh
```

Der Dienst aktualisiert eine Replik mit `stop-first`. Dabei entsteht eine
kurze Unterbrechung und offene SSE-Verbindungen verbinden sich neu.
Swarm überwacht den Ersatz-Task und stellt bei einem Fehler während
des Überwachungsfensters die vorige Dienstkonfiguration wieder her.
`update.sh` meldet einen Rückfall mit einem Fehlerstatus. Übernimm den
neuen Image-Ref erst nach Erfolg in `FLEET_IMAGE_REF`. Prüfe bei einem
Fehler `docker service ps thermoctl-fleet_fleet` und
`docker service logs thermoctl-fleet_fleet`.

Wenn sich das SQLite-Schema ändert, sichere die Daten und migriere
explizit im Wartungsfenster. `update.sh` prüft beim Start das
erwartete Alembic-Schema und führt keine Migration aus.

```bash
./deploy/swarm/admin.sh stop
./deploy/swarm/admin.sh backup /geschuetzt/fleet-vor-migration.sqlite3
./deploy/swarm/admin.sh migrate '<NEUER_IMAGE_REF>' /geschuetzt/fleet-vor-migration-2.sqlite3
./deploy/swarm/update.sh '<NEUER_IMAGE_REF>'
```

`migrate` legt vor der Migration selbst einen Snapshot unter dem
angegebenen neuen Pfad an (eine vorhandene Datei wird nie überschrieben)
und migriert nicht, wenn der Snapshot fehlschlägt.

Nach einer Schemaänderung stellt ein Image-Rückfall die SQLite-DB
nicht wieder her. Spiele vor dem Start des alten Images den zu
seinem Schema gehörenden Snapshot und gegebenenfalls das
Dateiarchiv zurück. Änderungen seit diesem Snapshot gehen dabei
verloren. Ohne Schemaänderung kann `update.sh '<ALTER_DIGEST>'`
das bisherige Image erneut ausrollen.

## Sicherung und Wiederherstellung

Lege Sicherungen außerhalb des Checkouts in einem geschützten und
bereits vorhandenen Verzeichnis ab. Der SQLite-Snapshot funktioniert
auch bei laufendem Betrieb. Für eine gemeinsame Sicherung mit dem
Dateiarchiv erst `admin.sh stop` ausführen.

```bash
umask 077
./deploy/swarm/admin.sh exec cat /run/secrets/fleet_totp_key > /geschuetzt/fleet-totp
./deploy/swarm/admin.sh exec cat /run/secrets/fleet_alerts > /geschuetzt/fleet-alerts
./deploy/swarm/admin.sh stop
./deploy/swarm/admin.sh backup /geschuetzt/fleet.sqlite3
docker run --rm --pull never --network none --user 10001:10001 \
  -v thermoctl-fleet_data:/data:ro --entrypoint tar '<LAUFENDER_DIGEST>' \
  -C /data --exclude='./fleet.sqlite3*' -cf - . > /geschuetzt/fleet-dateien.tar
./deploy/swarm/update.sh '<LAUFENDER_DIGEST>'
```

Sichere auch die `stack.env` und den zum Datenstand passenden
Image-Digest. Beim Wiederaufbau auf einem neuen Manager erstelle
TOTP- und Alerts-Secret aus diesen Sicherungen vor `setup.sh`.
Bei einem laufenden Stack stoppt der Restore Fleet vor dem
Schreiben. Das Skript kontrolliert DB-Integrität und
Migrationsrevision. Fleet bleibt danach bis zum Update gestoppt.

```bash
./deploy/swarm/admin.sh restore --replace /geschuetzt/fleet.sqlite3
docker run --rm -i --pull never --network none --user 10001:10001 \
  -v thermoctl-fleet_data:/data --entrypoint tar '<PASSENDER_DIGEST>' \
  -C /data -xpf - < /geschuetzt/fleet-dateien.tar
./deploy/swarm/update.sh '<PASSENDER_DIGEST>'
./deploy/swarm/healthcheck.sh
```

Spiele das Archiv aus derselben Sicherung auf ein frisches Volume
oder leere vorab die beiden Verzeichnisse für Wohnungsbackups und
Diagnosepakete nach einer separaten Sicherung des Ist-Stands.
Prüfe anschließend Anmeldung und Datenbestand.

## Entscheidung zum WireGuard-Hub

Ein zukünftiger WireGuard-Hub läuft außerhalb des Fleet-Stacks
auf einem dafür vorgesehenen Linux-System. Er verwaltet die
WireGuard-Schnittstelle mit `NET_ADMIN` auf einem Kernel mit
WireGuard-Unterstützung und bindet seinen UDP-Port direkt auf dem
Hub-Host. Dadurch kontrolliert der Betreiber Firewall und
Peer-Zustand am selben Ort. Der Swarm-Dienst behält seine bestehende
HTTPS/SSE-Schnittstelle und erhält weder Netzwerk-Adminrechte noch
Zugriff auf WireGuard-Schlüssel. Stage 1 benötigt keinen Hub.
Der Watchdog bleibt auf der Basisstation.
