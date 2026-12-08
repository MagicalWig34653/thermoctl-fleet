# Fleet im Docker Swarm

Fleet läuft als einzelner Swarm-Dienst auf dem Daten-Manager. Die Datenbank
ist eine externe MariaDB (siehe „Externe MariaDB“) oder, auf ausdrücklichen
Wunsch, SQLite im Volume. Das lokale Docker-Volume enthält verschlüsselte
Wohnungsbackups, Diagnosepakete und gegebenenfalls die SQLite-Datenbank. SQLite und
die Hintergrundjobs brauchen genau einen laufenden Fleet-Prozess. Fällt der
Datenknoten aus, muss der Betreiber das Volume und die Secrets auf einem
neuen Datenknoten wiederherstellen. Der Stack plant Fleet nur auf dem
konfigurierten Knoten ein.

## Installation

Der Datenknoten ist ein aktiver Docker-Swarm-Manager auf amd64 oder arm64.
Führe die folgenden Befehle mit dem Docker-Kontext dieses Managers aus.
Benötigt werden Docker Engine, Git, Bash, OpenSSL, ein vorhandener
TLS-Reverse-Proxy, eine Firewall vor den Swarm-Knoten und Zugriff auf GHCR. Bei einem privaten Image vorab
`docker login ghcr.io` ausführen.

```bash
git clone --branch deploy --single-branch https://github.com/MagicalWig34653/thermoctl-fleet.git
cd thermoctl-fleet
./deploy/swarm/setup.sh
./deploy/swarm/update.sh   # entfällt, wenn schon im Menü bestätigt
./deploy/swarm/healthcheck.sh
./deploy/swarm/admin.sh exec python -m fleet.admin create-user '<BENUTZERNAME>'
```

`update.sh` zeigt vor jeder Änderung unter „Was ist neu:“ die Einträge zwischen dem
laufenden und dem neuen Image (je Commit eine Zeile, ohne Tests, CI und Doku). Die Liste
steckt im Image-Label `org.thermoctl-fleet.changes`; fehlt sie (ältere Images), steht ein
Hinweis da und das Update läuft weiter.

Wie bei Timetrack und Todolino veröffentlicht der Stack einen Port über
das Swarm-Routing-Mesh (`mode: ingress`): Jeder Knoten nimmt auf
`PUBLISHED_PORT` an (Standard `28000`; Timetrack nutzt 18080, Todolino
38080) und leitet an Fleet weiter. Der Reverse Proxy zeigt auf diesen
Port. Ein eigenes Overlay ist nicht nötig; wer den Proxy weiter über ein
Overlay anbindet, nimmt `override.yaml` (siehe „Proxy-Overlay (optional)“).

Wähle für `<IMAGE_REF>` einen veröffentlichten `sha-…`-Tag, eine
vollständige Versionsnummer oder die vollständige GHCR-Adresse mit
SHA-256-Digest. Der Start löst Tags in Digests auf und zeigt den
laufenden Digest an. Setup erstellt `./.env` im Projektordner (Wurzel des Checkouts, wie bei
Todolino und Timetrack) aus dem Swarm-Block von `.env.example`, mit Modus
0600, das Datenvolume, die Tabellen der Datenbank und die Docker-Secrets.
Die CLI fragt das Passwort interaktiv ab. Übernimm ihre TOTP-Daten in
deine Authenticator-App und melde dich unter `/ui/login` per HTTPS an.

### Menü: setup.sh und settings.sh

`./deploy/swarm/setup.sh` (Erstinstallation) und `./deploy/swarm/settings.sh`
(spätere Änderungen) öffnen ein Hauptmenü mit **Suchen …** und fünf Bereichen (Grunddaten,
Netz und Adresse, Anmeldung (Passkey), Alarm-Mails und Webhooks, Datenbank und
Secrets), jeweils mit der Zahl der Werte und der noch fehlenden Pflichtwerte. Ein Bereich
zeigt seine Werte mit aktuellem Stand; man wählt einen und ändert ihn. Im Terminal erscheint das Menü mit `whiptail` oder `dialog`
(`apt install whiptail`), sonst eine nummerierte Zeilenabfrage (`s`
speichern, `i` installieren, `q` abbrechen, `-` löscht einen Wert);
`FLEET_PLAIN_PROMPT=1` erzwingt die Zeilenabfrage. In einem Bereich führt
Abbrechen („Zurück“, in der Zeilenabfrage `q`) ins Hauptmenü.

- **Suche:** sucht ohne Beachtung der Groß-/Kleinschreibung in Kurzname,
  Beschreibung und Variablenname (`firewall` findet den veröffentlichten Port,
  `smtp_to` den Alarm-Empfänger) und listet die Treffer zum direkten Ändern.
- **Beschreibung:** das Eingabefenster nennt zuerst, wofür der Wert da ist,
  dann das erwartete Format und die Variable in `./.env`.
- **Node-ID:** unter „Grunddaten“; das Fenster nennt den lokalen Manager
  (ID und Hostname) und warnt, wenn `./.env` einen anderen Wert enthält. Sie ist
  die Kennung des Managers, dessen lokales Volume die Daten hält, und in beiden
  Skripten nur zu sehen: `setup.sh` übernimmt sie selbst. Weicht sie ab, die
  Skripte auf dem Manager mit der Node-ID aus `./.env` ausführen (`docker node ls`).

- Die Übersicht nennt jeden Wert mit deutschem Kurznamen; der Variablenname
  steht im Eingabefenster.
- Geschrieben wird erst nach Bestätigung. `settings.sh` zeigt vorher jede
  Änderung als „Name: alt → neu“, prüft wie `update.sh` und behält Kommentare in `./.env`.
- Wer das Menü nach Eingaben verlässt, wird gefragt „Änderungen verwerfen?“.
- `update.sh` läuft nur nach einer zweiten Bestätigung (Vorgabe: nein).
- „SMTP-Zugang/Webhooks“ und „DB-Passwort“ fragen verdeckt ab und legen beim Speichern
  ein neues Docker-Secret `<STACK>_alerts_vN` bzw. `<STACK>_db_password_vN` an.
  Ein neues Alerts-Secret ersetzt das alte vollständig. Ein neues DB-Passwort
  wird vor dem Speichern gegen die Datenbank geprüft.
- Beim Installieren ohne `DB_HOST` fragt das Menü ausdrücklich nach SQLite.
- Ohne Menü: `setup.sh '<IMAGE_REF>' <STACK>` fragt im Terminal nur die
  Datenbank ab (ohne Terminal: `SETUP_DB_*`, siehe „Externe MariaDB“);
  `settings.sh --check` fragt nichts.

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

### Port und Firewall

`PUBLISHED_PORT` in `./.env` legt den Port fest (leer = `28000`). Er ist
auf **jedem** Swarm-Knoten offen und spricht unverschlüsseltes HTTP.

**Pflicht:** Die Firewall lässt den Port nur vom Reverse Proxy zu, sonst
niemanden. Hinter dem Routing-Mesh sieht Fleet das `ingress`-Netz als
Gegenstelle. Damit `X-Forwarded-For` zählt, gehört das `ingress`-Subnetz in
`FLEET_UI_TRUSTED_PROXIES`:

```bash
docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' ingress
```

Dann kann jede Verbindung, die den Port erreicht, `X-Forwarded-For`
fälschen und die adressbasierten Anmeldegrenzen umgehen. Ist der Port für
andere erreichbar, das `ingress`-Subnetz nicht eintragen: Dann teilen sich
alle Clients eine adressbasierte Grenze, der sicherere Fehlerfall.
Am einfachsten sperrt die Firewall des Anbieters vor den Knoten den Port
für alle außer dem Proxy. Auf dem Knoten selbst greift `ufw` bei
veröffentlichten Docker-Ports nicht; die Regel gehört in die Kette
`DOCKER-USER` (Schnittstelle und Proxy-Adresse anpassen, dauerhaft z. B.
über `iptables-persistent`):

```bash
iptables -I DOCKER-USER -i <EXTERNE_SCHNITTSTELLE> -p tcp --dport 28000 ! -s <PROXY_IP> -j DROP
```

Prüfe von einem fremden Rechner, dass `curl http://<KNOTEN>:28000/healthz`
scheitert und vom Proxy aus `{"status":"ok"}` liefert.

### TLS-Reverse-Proxy

Leite am Proxy die öffentliche HTTPS-Origin an
`http://<KNOTEN>:28000` weiter (beliebiger Swarm-Knoten, `PUBLISHED_PORT`).
Erhalte den ursprünglichen `Host`, setze `X-Forwarded-Proto: https` und
ersetze am äußeren Proxy das eingehende `X-Forwarded-For` durch die
tatsächliche Client-IP. Setze `FLEET_PUBLIC_URL` auf die öffentliche
HTTPS-Adresse für Einladungslinks und Geräte-Registrierung. Setze
`FLEET_UI_TRUSTED_PROXIES` auf die unmittelbaren
Proxy-Adressen aus Sicht von Fleet: über den veröffentlichten Port das
`ingress`-Subnetz (siehe „Port und Firewall“), über ein Proxy-Overlay
dessen CIDR. Mitglieder dieses Netzes müssen dann vollständig unter
Betreiberkontrolle stehen.

Für Basisstationen setze zusätzlich `FLEET_CERT_FINGERPRINT` auf den
SHA-256-Fingerabdruck des öffentlich ausgelieferten Zertifikats
(`sha256:` und 64 Hexzeichen in Kleinbuchstaben). Für Passkeys setze
Origin und RP-ID wie im [Compose-Betriebshandbuch](BETRIEB.md).
Deaktiviere die Pufferung für `/v1/commands` (SSE) und setze den
Proxy-Lese-Timeout über das Fleet-Ping-Intervall.

### Proxy-Overlay (optional)

Läuft der Proxy im selben Swarm und soll Fleet über ein eigenes Overlay
erreichen (`http://thermoctl-fleet:8000`), kommt das Netz nur per
Override dazu, wie bei Timetrack:

```bash
docker network create --driver overlay fleet-proxy   # nur falls noch nicht vorhanden
cp deploy/swarm/override.example.yaml deploy/swarm/override.yaml
# in ./.env: FLEET_PROXY_NETWORK=fleet-proxy
./deploy/swarm/settings.sh --check
./deploy/swarm/update.sh
```

`update.sh` nimmt `override.yaml` hinter `stack.yaml` auf, sobald die Datei
existiert. Sie ist nicht versioniert, `git pull` lässt sie in Ruhe. Ist
`FLEET_PROXY_NETWORK` gesetzt und fehlt `override.yaml`, bricht `update.sh`
ab, statt dem Proxy still den Weg zu nehmen. Der veröffentlichte Port
bleibt auch mit Overlay bestehen (ein Override kann ihn nicht entfernen),
die Firewall-Regel gilt also immer.

### Rückweg für bestehende Overlay-Installationen

Installationen von vor dem veröffentlichten Port haben in ihrer Konfiguration
(`deploy/swarm/stack.env`, nach dem Umzug `./.env`, siehe unten)
`FLEET_PROXY_NETWORK=fleet-proxy` und ein angeschlossenes Overlay.
Notiere vor `git pull` den bisherigen Stand: `git rev-parse HEAD` (das ist
`<ALTER_COMMIT>`) und den laufenden Digest (`<ALTER_DIGEST>`, Ausgabe von
`update.sh` oder `docker service inspect --format
'{{.Spec.TaskTemplate.ContainerSpec.Image}}' thermoctl-fleet_fleet`).

Nach `git pull --ff-only`:

1. Firewall-Regel für `28000` (oder den gewählten `PUBLISHED_PORT`) auf
   allen Knoten setzen, **bevor** `update.sh` läuft.
2. **Weg 2, weiter über das Overlay** (nichts am Proxy ändern):
   `cp deploy/swarm/override.example.yaml deploy/swarm/override.yaml`,
   dann `./deploy/swarm/update.sh`.
3. **Weg 3, auf den Port umstellen:** Proxy auf `http://<KNOTEN>:28000` zeigen,
   `FLEET_UI_TRUSTED_PROXIES` auf das `ingress`-Subnetz,
   `FLEET_PROXY_NETWORK=` leeren, `rm deploy/swarm/override.yaml` (sonst
   verlangt die Vorlage weiter das Netz), `./deploy/swarm/update.sh`. Danach den
   Proxy vom Overlay lösen und `docker network rm fleet-proxy`.

#### Zurück zum alten Stand

Nur mit den neuen Skripten zurück auf das alte Image (Betriebsdateien
bleiben neu): `./deploy/swarm/update.sh '<ALTER_DIGEST>'`. Das reicht, solange
das alte Image kein anderes Datenbankschema braucht.

Ganz zurück, also auch die alten Betriebsdateien ohne veröffentlichten Port:
Zuerst `mv .env deploy/swarm/stack.env`, denn die alten Skripte kennen
nur diesen Ort (siehe „Umzug nach ./.env“).
Die alten Skripte verlangen `FLEET_PROXY_NETWORK` und brechen bei jeder
`PUBLISHED_PORT`-Zeile mit „Unbekannter Konfigurationsschlüssel“ ab, auch
wenn sie leer ist.

- **Weg 2 (Overlay behalten):** in `deploy/swarm/stack.env` die Zeile `PUBLISHED_PORT=`
  löschen (falls vorhanden), dann
  `git checkout <ALTER_COMMIT> -- deploy/swarm` und
  `./deploy/swarm/update.sh '<ALTER_DIGEST>'`. `override.yaml` darf liegen
  bleiben, die alten Skripte lesen es nicht.
- **Weg 3 (auf den Port umgestellt):**
  1. Overlay neu anlegen, falls gelöscht:
     `docker network create --driver overlay fleet-proxy` (läuft der Proxy
     als einzelner Container, zusätzlich `--attachable`) und den Proxy wieder
     anhängen.
  2. In `deploy/swarm/stack.env`: `FLEET_PROXY_NETWORK=fleet-proxy` setzen, die Zeile
     `PUBLISHED_PORT=` ganz löschen und `FLEET_UI_TRUSTED_PROXIES` wieder auf
     das Overlay-Subnetz stellen
     (`docker network inspect --format '{{(index .IPAM.Config 0).Subnet}}' fleet-proxy`).
  3. `git checkout <ALTER_COMMIT> -- deploy/swarm`, dann
     `./deploy/swarm/update.sh '<ALTER_DIGEST>'`. Der alte Stack hat keine
     `ports`; Swarm schließt den veröffentlichten Port dabei selbst.
  4. Den Proxy wieder auf `http://thermoctl-fleet:8000` zeigen lassen und
     `./deploy/swarm/healthcheck.sh` ausführen. Die Firewall-Regel für den
     Port kann bleiben.

Später wieder vorwärts: `git checkout HEAD -- deploy/swarm` (oder
`git pull --ff-only`), `mv deploy/swarm/stack.env .env` und wie oben Weg 2
oder Weg 3.

### Umzug nach ./.env (bestehende Installationen)

Ältere Stände legten die Einstellungen in `deploy/swarm/stack.env` ab. Die
Skripte lesen sie noch eine Version lang und melden dann „bitte nach ./.env
umziehen“. Nach `git pull --ff-only` im Projektordner:

```bash
mv deploy/swarm/stack.env .env
./deploy/swarm/settings.sh --check
```

Der Umzug ändert keinen Wert und löst allein keinen Neustart aus. Das
erste `update.sh` nach dem Pull rollt Fleet trotzdem normal neu aus, weil
sich Kommentare in `stack.yaml` geändert haben (Rollout-Revision). Liegen beide
Dateien, bricht jedes Skript ab, bis nur `./.env` übrig ist; `setup.sh`
überschreibt keine der beiden.

**Rückweg:** Vor dem Zurücksetzen der Betriebsdateien auf einen älteren
Commit (`git checkout <ALTER_COMMIT> -- deploy/swarm`) die Datei
zurückschieben: `mv .env deploy/swarm/stack.env`. Die alten Skripte suchen
nur dort. Das laufende Fleet berührt keiner der beiden Schritte.

### Externe MariaDB

Für den Serverbetrieb ist eine externe MariaDB der Standard (ab 10.6, getestet
mit 11.4 LTS), SQLite im Datenvolume die Wahl auf ausdrücklichen Wunsch. Die
Datenbank wie in `docs/BETRIEB.md` beschrieben anlegen; Tabellen braucht sie
keine. Server, Port, Datenbankname und Benutzer stehen in `./.env`
(`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`), nur das Passwort ist ein
Docker-Secret (`DB_PASSWORD_SECRET`). Die Verbindung läuft ohne TLS; Fleet und
Datenbank gehören deshalb in ein vertrauenswürdiges Netz. `DB_HOST` ist die
Adresse, unter der ein Container den Server erreicht: auf demselben Rechner
die Adresse des Rechners, nicht `localhost`. `DB_HOST` leer bedeutet SQLite.

`setup.sh` fragt die Werte ab, prüft die Verbindung mit dem Fleet-Image und
legt in einer leeren Datenbank die Tabellen an, bevor irgendetwas anderes
entsteht. Ohne Terminal antworten `SETUP_DB_HOST`, `SETUP_DB_PORT`,
`SETUP_DB_NAME`, `SETUP_DB_USER` und `SETUP_DB_PASSWORD`; ein leeres
`SETUP_DB_HOST` wählt SQLite.

Alle Werte ändert `settings.sh` unter „Datenbank und Secrets“. Ein neu
eingegebenes Passwort wird vor dem Speichern gegen die Datenbank geprüft und
landet in einem neuen Secret `<STACK>_db_password_vN`. Ein Wechsel zwischen
SQLite und MariaDB nimmt keine Daten mit. `update.sh` ergänzt
`stack.mariadb.yaml`, und `entrypoint.sh` baut daraus die Verbindung;
Sonderzeichen im Passwort brauchen keine Behandlung. Das Datenvolume bleibt für
Wohnungsbackups und Diagnosepakete nötig.

**Installationen mit URL-Secret** (`FLEET_DATABASE_SECRET` in `./.env`)
übernimmt `update.sh` beim nächsten Lauf selbst: Ein kurzlebiger Dienst
`<STACK>_db-import` liest das Secret, die Werte wandern nach `./.env` und in ein
Passwort-Secret, sobald die Datenbank sie angenommen hat. Die vorherige Datei
bleibt als `.env.vor-db-umstellung`, das alte Secret bleibt bestehen. Übernommen
wird nur eine Adresse ohne Zusätze außer `charset=utf8mb4`; sonst bricht
`update.sh` ab und ändert nichts.

Schemaänderungen eines neuen Images: vorher mit
`mariadb-dump --single-transaction` sichern (MariaDB führt Schemaänderungen
nicht transaktional aus), dann

```bash
./deploy/swarm/admin.sh stop
./deploy/swarm/admin.sh migrate '<NEUER_IMAGE_REF>'   # fragt das DB-Passwort ab
./deploy/swarm/update.sh '<NEUER_IMAGE_REF>'
```

`admin.sh backup` und `restore` gelten nur für SQLite. Der Fleet-Dienst muss den
MariaDB-Server erreichen können (über die Adresse des Rechners oder ein Overlay
per `override.yaml`).

## Update und Rollback

Führe Update und Wartung nacheinander auf dem Daten-Manager aus.
Sichere vor dem Update die Daten und den zugehörigen Schlüssel. Notiere
den bisherigen Digest und behalte die bisherige `./.env`. Hole den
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

Wenn sich das Datenbankschema ändert, sichere die Daten und migriere
explizit im Wartungsfenster (bei MariaDB wie unter „Externe MariaDB“; die
folgenden Befehle gelten für SQLite). `update.sh` prüft beim Start das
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

Sichere auch die `./.env` und den zum Datenstand passenden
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
