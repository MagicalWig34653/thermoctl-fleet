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

Skripte und Stack folgen Todolinos Deploy-Vorlage (gleiche Namen und
Optionen). Jede Abweichung steht mit Grund im Kopf der betroffenen Datei.

Der Datenknoten ist ein aktiver Docker-Swarm-Manager auf amd64 oder arm64.
Führen Sie die folgenden Befehle mit dem Docker-Kontext dieses Managers aus.
Benötigt werden Docker Engine, Git, Bash, OpenSSL, ein vorhandener
TLS-Reverse-Proxy, eine Firewall vor den Swarm-Knoten und Zugriff auf GHCR. Bei einem privaten Image vorab
`docker login ghcr.io` ausführen.

```bash
git clone --branch deploy --single-branch https://github.com/MagicalWig34653/thermoctl-fleet.git
cd thermoctl-fleet
./deploy/swarm/setup.sh     # fragt nur Entscheidungen und Passwörter ab, startet Fleet, prüft /healthz
```

`setup.sh` legt den ersten Zugang an (am Terminal; Passwort tippen Sie selbst), legt auf Wunsch Datenbank und
Datenbank-Benutzer an und endet mit einer Liste, was noch fehlt. Der ganze Weg bis zur ersten Wohnung steht in
[EINRICHTUNG.md](EINRICHTUNG.md), Proxy und Firewall in [PROXY.md](PROXY.md). Ohne Terminal oder später legt
`./deploy/swarm/admin.sh exec python -m fleet.admin create-user '<BENUTZERNAME>'` einen weiteren Zugang an.

Wie bei Timetrack und Todolino veröffentlicht der Stack einen Port über
das Swarm-Routing-Mesh (`mode: ingress`): Jeder Knoten nimmt auf
`PUBLISHED_PORT` an (Standard `28000`; Timetrack nutzt 18080, Todolino
38080) und leitet an Fleet weiter. Der Reverse Proxy zeigt auf diesen
Port. Ein eigenes Overlay ist nicht nötig; wer den Proxy weiter über ein
Overlay anbindet, nimmt `override.yaml` (siehe „Proxy-Overlay (optional)“).

`setup.sh` schlägt den neuesten veröffentlichten `sha-…`-Tag vor
(`FLEET_IMAGE_TAG`); beim Ausrollen wird er auf seinen Digest festgelegt.
Es schreibt `./.env` im Projektordner (Swarm-Block von `.env.example`, Modus
0600), legt Datenvolume und Docker-Secrets an, migriert die Datenbank, rollt
aus und prüft `/healthz`. Die CLI von `create-user` fragt das Passwort
interaktiv ab. Übernehmen Sie die TOTP-Daten in Ihre Authenticator-App und melden
Sie sich unter `/ui/login` per HTTPS an.

### Befehle

| Befehl | wichtige Optionen |
|---|---|
| `setup.sh` | `--non-interactive --answers-file DATEI`, `--tag`, `--stack`, `--reconfigure`, `--no-deploy`, `--dry-run`, `--skip-checks`, `--swarm-init`, `--yes` |
| `update.sh` | `--tag TAG`, `--force` (auch ohne neuen Tag ausrollen), `--dry-run`, `--yes`, `--env-file`, `--stack` |
| `settings.sh` | ohne Option Menü; `--list`, `--get`, `--set KEY=WERT`, `--unset`, `--info`, `--secret NAME`, `--generate FLEET_TOTP_KEY`, `--rotate FLEET_TOTP_KEY` (`--yes`), `--check` |

`update.sh` sucht den neuesten `sha-…`-Tag, zeigt „Was ist neu:“ (aus dem
Image-Label `org.thermoctl-fleet.changes`), fragt nach, sperrt gegen parallele
Läufe (Swarm-Config `<STACK>_deployment-lock`), schreibt den Tag in `./.env`,
migriert und beobachtet den Rollout. Scheitert etwas, steht wieder der alte
Tag in der Datei. `settings.sh` ändert nur die Datei; ausgerollt wird im Menü
unter „Anwenden“ oder mit `update.sh --force`.

Alte Aufrufe laufen weiter und nennen den neuen:
`setup.sh IMAGE_REF STACK` (ohne Rückfragen, startet nichts),
`update.sh IMAGE_REF`, `admin.sh migrate IMAGE_REF [SNAPSHOT]` und
`healthcheck.sh`.

### Menü und Weboberfläche

Öffentliche Adresse, Proxys, Zertifikats-Fingerabdruck, Passkey-Name, SMTP
(samt Benutzer und Passwort) und Webhooks lassen sich auch in der
Weboberfläche unter „Einstellungen“ ändern. Ein nicht leerer Wert aus
`./.env` oder dem Alarm-Secret hat Vorrang und sperrt dort das Feld; soll
die Oberfläche ihn pflegen, lass ihn hier leer (nach einem Rollout wirksam).
Adresse und Domain für Passkeys leitet die Oberfläche aus der öffentlichen
Adresse ab. `settings.sh --info NAME` sagt es je Wert. Alle übrigen Werte des
Menüs stehen nur in Datei oder Secret.

### Docker-Secrets

Keine Datei von Hand: Geheimnisse tippt man ein (verdeckt), Zufallsschlüssel
entstehen selbst. `setup.sh` erzeugt beim ersten Lauf den TOTP-Schlüssel
(`thermoctl-fleet_totp_v1`), fragt das Datenbank-Passwort ab (oder würfelt es,
wenn es Datenbank und Benutzer selbst anlegt) und, wenn ein Mailserver genannt
ist, SMTP-Benutzer, SMTP-Passwort und Webhook-Adressen für
`thermoctl-fleet_alerts_v1`. Ohne Terminal kommen sie aus der Antwortdatei
(`DB_PASSWORD`, `FLEET_ALERT_SMTP_USER`, `FLEET_ALERT_SMTP_PASSWORD`,
`FLEET_ALERT_WEBHOOK_URLS`, jeweils auch als `…_FILE`).

Später ändern (Menü „SecretAnlegen“ oder Kommandozeile):

```bash
./deploy/swarm/settings.sh --secret FLEET_ALERTS   # fragt alle drei neu ab und ersetzt alle drei
./deploy/swarm/settings.sh --secret DB_PASSWORD
./deploy/swarm/update.sh --force
```

**Datenbank-Passwort:** dasselbe Passwort vor `update.sh` auch in MariaDB
setzen, sonst scheitert der Rollout und wird zurückgerollt:

```sql
ALTER USER 'fleet'@'%' IDENTIFIED BY '<neues Passwort>';
```

(`fleet` steht für den Wert von `DB_USER`.) Laufende Verbindungen bleiben dabei
offen, neue brauchen schon das neue Passwort, also direkt danach ausrollen.

Ein Swarm-Secret lässt sich nicht ändern, darum entsteht ein neues mit
versioniertem Namen (`…_v2`), und `./.env` nennt es. `update.sh` entfernt das
ersetzte erst nach einem erfolgreichen Rollout; scheitert er, bleibt es. Der
TOTP-Schlüssel wird nie einfach ersetzt (`--generate FLEET_TOTP_KEY` legt nur
einen fehlenden an), gewechselt wird er mit `--rotate` (nächster Abschnitt).
Bewahre ihn bei einer Wiederherstellung zusammen mit dem DB-Snapshot auf.

Bewahre die zum Rückfall benötigten Secrets und
Docker-Configs auf. TLS-Schlüssel bleiben beim Proxy.

### TOTP-Schlüssel wechseln

Der Schlüssel verschlüsselt die TOTP-Geheimnisse der Konten und die in der
Weboberfläche gespeicherten Zugänge (SMTP, Webhooks). Der Wechsel läuft in
einem Befehl auf dem Daten-Manager; die Anmeldung mit Code bleibt dabei
gültig, die Authenticator-Apps ändern sich nicht.

1. Vorher sichern: Datenbank und alten Schlüssel (Befehle unter „Sicherung und
   Wiederherstellung“). Ältere Datenbankstände lassen sich nur mit dem alten
   Schlüssel lesen.
2. Fleet muss gesund laufen, mit einem Image, das den Wechsel kennt (sonst
   zuerst `update.sh`; der Befehl prüft das und ändert dann nichts).
3. Wechseln:

```bash
./deploy/swarm/settings.sh --rotate FLEET_TOTP_KEY        # fragt nach; ohne Terminal: --yes
```

Der Befehl legt den neuen Schlüssel als Docker-Secret `…_totp_vN` an, rollt
Fleet mit beiden Schlüsseln aus (der neue verschlüsselt, der alte liest nur),
verschlüsselt alle Einträge neu (`fleet.admin rotate-totp-key`) und rollt noch
einmal ohne den alten aus. Das alte Secret wird erst nach diesem guten Rollout
entfernt. Kein Schlüssel erscheint in Ausgaben, Argumenten oder `./.env`; dort
stehen nur die Namen. Jeder der beiden Rollouts unterbricht Fleet kurz (eine
Replik, `order: stop-first`), wie bei jedem Update.

**Abgebrochen oder gescheitert?** Die Ursache beheben und denselben Befehl noch
einmal aufrufen; er setzt fort und legt keinen weiteren Schlüssel an. Solange
`FLEET_TOTP_PREVIOUS_SECRET` in `./.env` steht, ist der Wechsel offen
(`settings.sh --check` warnt) und Fleet kennt beide Schlüssel. Diese Zeile
nicht von Hand löschen: noch nicht umgeschlüsselte Konten könnten sich dann
nicht mehr mit Code anmelden.
Solange der Wechsel offen ist, rollt auch `update.sh` nur ein Image aus, das
den alten Schlüssel lesen kann, und migriert bei einem älteren nichts.

4. Danach den neuen Schlüssel zusammen mit einer frischen Datenbanksicherung
   ablegen und in der Weboberfläche einmal mit Code anmelden. Eine beim Wechsel
   offene Einladung einmal neu laden.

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
`setup.sh` setzt diese Regel nach Rückfrage selbst (`deploy/swarm/firewall.sh`,
auf jedem weiteren Knoten `firewall.sh apply --proxy <IP>` ausführen).

Bei einem neuen `PUBLISHED_PORT` zieht die Regel dieses Knotens beim
Ausrollen mit: vor dem Rollout sperrt sie alten und neuen Port, nach gutem
Rollout nur den neuen (scheitert er, bleiben beide gesperrt). Lässt sie sich
nicht erweitern, wird nichts ausgerollt. Auf weiteren Knoten selbst
ausführen: `firewall.sh apply --proxy <IP> --port <NEU>`. Scheitert ein
`apply` (z. B. Tippfehler `1.2.3.400`), bleibt die bisherige Regel in Kraft.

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
./deploy/swarm/update.sh --force
```

`update.sh` nimmt `override.yaml` hinter `stack.yaml` auf, sobald die Datei
existiert. Sie ist nicht versioniert, `git pull` lässt sie in Ruhe. Ist
`FLEET_PROXY_NETWORK` gesetzt und fehlt `override.yaml`, bricht `update.sh`
ab, statt dem Proxy still den Weg zu nehmen. Der veröffentlichte Port
bleibt auch mit Overlay bestehen (ein Override kann ihn nicht entfernen),
die Firewall-Regel gilt also immer.

Der Migrationsdienst bekommt aus `override.yaml` nur, was unter `migrate:` steht.
Das braucht es nur, wenn die Datenbank allein über ein solches Netz erreichbar
ist; bei einer älteren `override.yaml` dann den Block aus
`override.example.yaml` ergänzen.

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
   dann `./deploy/swarm/update.sh --force`.
3. **Weg 3, auf den Port umstellen:** Proxy auf `http://<KNOTEN>:28000` zeigen,
   `FLEET_UI_TRUSTED_PROXIES` auf das `ingress`-Subnetz,
   `FLEET_PROXY_NETWORK=` leeren, `rm deploy/swarm/override.yaml` (sonst
   verlangt die Vorlage weiter das Netz), `./deploy/swarm/update.sh --force`. Danach den
   Proxy vom Overlay lösen und `docker network rm fleet-proxy`.

#### Zurück zum alten Stand

Nur mit den neuen Skripten zurück auf das alte Image (Betriebsdateien
bleiben neu): `./deploy/swarm/update.sh --tag <ALTER_TAG> --yes`. Das reicht
auch nach einer Migration, siehe „Update und Rollback“.

Ganz zurück, also auch die alten Betriebsdateien ohne veröffentlichten Port:
Zuerst `mv .env deploy/swarm/stack.env`, denn die alten Skripte kennen
nur diesen Ort (siehe „Umzug nach ./.env“).
Die alten Skripte verlangen `FLEET_PROXY_NETWORK` und brechen bei jeder
`PUBLISHED_PORT`-Zeile mit „Unbekannter Konfigurationsschlüssel“ ab, auch
wenn sie leer ist. Sie kennen auch `FLEET_IMAGE_TAG` nicht: Die Zeile in
`FLEET_IMAGE_REF=<ALTER_DIGEST>` zurückbenennen.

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
Skripte lesen sie nicht mehr: Solange sie dort liegt, brechen sie ab und nennen
den Befehl, damit nicht aus Versehen eine leere Installation entsteht. Nach
`git pull --ff-only` im Projektordner:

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

`setup.sh` fragt die Werte ab und prüft die Anmeldung mit einem
`mariadb:12.3`-Wegwerf-Container (`select 1`), bevor irgendetwas entsteht.
Braucht der Container ein bestimmtes Netz, nennt es `CHECK_NETWORK` in der
Antwortdatei. Ohne Terminal: `--non-interactive --answers-file` mit `DB_HOST`,
`DB_PORT`, `DB_NAME`, `DB_USER` und `DB_PASSWORD` oder `DB_PASSWORD_FILE`; ein
leeres `DB_HOST=` wählt SQLite, ein fehlendes `DB_HOST` bricht ab. Die Tabellen
legt der Migrationsdienst an. Das Passwort-Secret heißt
`thermoctl_fleet_db_password` (bei einem anderen Stack-Namen als `fleet` oder
`thermoctl-fleet`: `<STACK>_db_password`); ein Name in `./.env` bleibt gültig.

Ein neues Passwort: `settings.sh --secret DB_PASSWORD` (verdeckte Eingabe,
neues Secret mit versioniertem Namen), dann `update.sh --force`. Ein Wechsel zwischen SQLite und MariaDB nimmt keine
Daten mit. `entrypoint.sh` baut aus den `DB_*`-Werten die Verbindung;
Sonderzeichen im Passwort brauchen keine Behandlung. Das Datenvolume bleibt für
Wohnungsbackups und Diagnosepakete nötig.

**Installationen mit URL-Secret** (`FLEET_DATABASE_SECRET` in `./.env`)
übernimmt `update.sh` beim nächsten Lauf selbst, auch wenn sich der Image-Tag
nicht ändert; danach hängt kein URL-Secret mehr am Dienst. Ein kurzlebiger Dienst
`<STACK>_db-import` liest das Secret, die Werte wandern nach `./.env` und in ein
Passwort-Secret, sobald die Datenbank sie angenommen hat. Die vorherige Datei
bleibt als `.env.vor-db-umstellung`, das alte Secret bleibt bestehen. Übernommen
wird nur eine Adresse ohne Zusätze außer `charset=utf8mb4`; sonst bricht
`update.sh` ab und ändert nichts.

Schemaänderungen laufen mit `update.sh` von selbst. Vorher mit
`mariadb-dump --single-transaction` sichern (MariaDB führt Schemaänderungen
nicht transaktional aus). `admin.sh backup` und `restore` gelten nur für
SQLite. Der Fleet-Dienst muss den MariaDB-Server erreichen können (über die
Adresse des Rechners oder ein Overlay per `override.yaml`).

## Update und Rollback

Führe Update und Wartung auf dem Daten-Manager aus. Sichere vor dem Update die
Daten und den zugehörigen Schlüssel. Hole den aktuellen Stand des
Deploy-Branches mit `git pull --ff-only`.

```bash
./deploy/swarm/update.sh              # neuester Stand, fragt nach
./deploy/swarm/update.sh --tag sha-1234567 --yes
```

Wurde der laufende Dienst noch von einer älteren Skriptfassung ausgerollt,
bekommt er zuerst nur den neuen Entrypoint (ein zusätzlicher kurzer Neustart,
gleiches Image). Sonst könnte die vorige Version nach einer Migration nicht mehr
starten.

Zuerst läuft der Dienst `<STACK>_migrate` mit dem neuen Image (Datenbank-
Migration), das laufende Fleet bleibt dabei unberührt. Schlägt sie fehl,
rollt nichts aus. Danach aktualisiert Swarm die eine Replik mit `stop-first`:
kurze Unterbrechung, offene SSE-Verbindungen verbinden sich neu. Startet der
Ersatz nicht, stellt Swarm den vorigen Stand wieder her und `update.sh` endet
mit Fehler. Prüfe dann `docker service ps thermoctl-fleet_fleet` und
`docker service logs thermoctl-fleet_fleet`. Eine liegengebliebene Sperre
erklärt `update.sh` selbst und gibt sie erst nach Eintippen von `freigeben` frei.

### Datenbankmigration

Vor einer Schemaänderung legt der Migrationsdienst bei SQLite eine Kopie
`/data/fleet.sqlite3.vor-<REVISION>-<ZEIT>` im Datenvolume an. Ein neuer
Versuch überschreibt keine frühere Kopie. Sie ersetzt keine Sicherung außerhalb
des Servers.

**Rollback:** `./deploy/swarm/update.sh --tag <ALTER_TAG>`. Migrationen fügen
nur hinzu (N-1), das vorige Release läuft also auf der neueren Datenbank; der
Migrationsdienst erkennt das und ändert nichts. Weiter zurück als ein Release:
vorher den zum Schema gehörenden Snapshot und gegebenenfalls das Dateiarchiv
zurückspielen; Änderungen seit dem Snapshot gehen dabei verloren.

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
./deploy/swarm/update.sh --tag <LAUFENDER_TAG> --force --yes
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
./deploy/swarm/update.sh --tag <PASSENDER_TAG> --force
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
