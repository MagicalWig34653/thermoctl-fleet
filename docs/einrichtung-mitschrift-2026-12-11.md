# Mitschrift: Einrichtung im Wegwerf-Swarm (11.12.2026)

Aufbau: Docker-in-Docker-Swarm (`fleet-einrichtung-swarm`), MariaDB 12.3 als Wegwerf-Container (nur Administrator-Passwort, keine
Vorarbeit mit SQL), echtes Image `ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb` (main). Eingaben per Pty gesteuert,
Passwörter in der Mitschrift maskiert.

Nicht in dieser Mitschrift: Der Weg Oberfläche -> Basisstation -> Bestätigung -> 100 % verbunden liegt aus dem Lauf f-a8295936
vor (`mitschrift-ui.txt`, Abnahme-Anhänge); der Lauf dieser Runde hat nur setup.sh geprüft, die neue Seite „Basisstation
vorbereitet“ ist durch `tests/test_ui_device_registration.py` und `tests/test_ui_theme_browser.py` belegt, nicht erneut auf dem Swarm.
Der Proxy-Teil (`https://fleet.test`) war in diesem Lauf nicht erreichbar; die Checkliste meldet das, wie vorgesehen.

## A: von null, MariaDB wird von setup.sh angelegt

```
[00:00] == Schritt 1: Voraussetzungen prüfen

[00:00] == Schritt 2: Stack und Image

Der Stack-Name bestimmt die Namen der Dienste (<name>_fleet, <name>_migrate).
Stack-Name [fleet]: <<Enter>>

[00:03] Suche das neueste Image-Tag auf ghcr.io ...
[00:03] Registry: ghcr.io, Repository magicalwig34653/thermoctl-fleet
[00:04] latest = sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
[00:05] latest wurde aus Commit 26c9edb gebaut -> sha-26c9edb (geprüft)
[00:05] Image: ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb

[00:05] == Schritt 3: Öffentliche Adresse und Port

Der TLS-Reverse-Proxy ist extern und leitet an PUBLISHED_PORT weiter.
Öffentliche HTTPS-Adresse (leer = später) []: <<https://fleet.test>>
https://fleet.test
[00:05] Lese das Zertifikat von https://fleet.test ...

Basisstationen prüfen Fleet am Fingerabdruck dieses Zertifikats.
Fingerabdruck des Zertifikats (leer = später) [sha256:3040a233ea49785901fb96e28fcbeeed1eca3bdac4945595e783338338420856]: <<Enter>>

[00:08] Proxy-Adresse: das ingress-Subnetz 10.0.0.0/24 von Docker (so sieht Fleet Anfragen über den Port).
[00:08] Port 28000 auf jedem Swarm-Knoten. Dieser Port gehört nur dem Reverse Proxy: Firewall und Proxy beschreibt docs/PROXY.md, am Ende prüft die Liste, was noch fehlt.

[00:08] == Schritt 4: Alarme und Passkeys

Fleet meldet, wenn sich eine Wohnung nicht mehr meldet. Ohne Mailserver geht kein Alarm hinaus.
Mailserver für Alarm-Mails (leer = später) []: <<>>

[00:08] WARNUNG: Alarme gehen noch nirgends hin. Später einrichten: deploy/swarm/settings.sh (Alarme).
[00:08] Passkeys: Adresse https://fleet.test, Domain fleet.test.

[00:08] == Schritt 5: Externe MariaDB

Adresse, wie der Container den Server erreicht (nicht localhost).
MariaDB-Server (Hostname oder IP; - = SQLite im Volume) []: <<172.19.0.1>>
172.19.0.1
Port [3306]: <<33307>>
33307
Datenbankname [fleet]: <<Enter>>

Datenbankbenutzer [fleet]: <<Enter>>

Name des Swarm-Secrets für das DB-Passwort [thermoctl_fleet_db_password]: <<Enter>>


Das Passwort des Administrators wird nur dafür benutzt und nirgends gespeichert. Das Passwort des neuen Benutzers würfelt das Skript selbst und legt es als Swarm-Secret ab.
MariaDB-Administrator, der Datenbank und Benutzer anlegt (leer = beides gibt es schon) []: <<root>>
root

[00:17] == Schritt 6: Datenbank-Zugang
Passwort von MariaDB-Administrator 'root' (Eingabe wird nicht angezeigt): <<***************>>

Passwort von MariaDB-Administrator 'root' (Wiederholung): <<***************>>

[00:17] Lege Datenbank 'fleet' und Benutzer 'fleet' auf 172.19.0.1 an ...
WARNING: option --ssl-verify-server-cert is disabled, because of an insecure passwordless login.
[00:17] Datenbank und Benutzer sind angelegt; das Passwort des Benutzers kennt nur das Swarm-Secret 'thermoctl_fleet_db_password'.

[00:17] == Schritt 7: Verbindungsprüfung
[00:17] Datenbank: mariadb:12.3 Wegwerf-Container, 'select 1' gegen 172.19.0.1:33307/fleet ...
WARNING: option --ssl-verify-server-cert is disabled, because of an insecure passwordless login.
[00:18] Datenbank erreichbar, Anmeldung erfolgreich.

[00:18] == Schritt 8: Zusammenfassung
  Stack:      fleet
  Image:      ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb
  Adresse:    https://fleet.test
  Port:       28000 (alle Swarm-Knoten)
  Alarme:     noch nirgends hin
  Datenbank:  MariaDB fleet@172.19.0.1:33307/fleet
  Env-Datei:  /tmp/repo/.env
So anlegen und starten? [J/n] <<Enter>>


[00:21] == Schritt 9: Env-Datei schreiben
[00:21] Konfiguration geschrieben: /tmp/repo/.env

[00:21] == Schritt 10: Secrets und Volume anlegen
[00:21] Secret 'thermoctl_fleet_db_password' angelegt.
[00:21] Secret 'fleet_totp_v1' (TOTP-Schlüssel) angelegt.
[00:21] Secret 'fleet_alerts_v1' (Benachrichtigungen, leer) angelegt.
sha-26c9edb: Pulling from magicalwig34653/thermoctl-fleet
Digest: sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Status: Image is up to date for ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb
ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb

[00:22] == Schritt 11: Deploy (Migration, dann Rollout)
ghcr.io/magicalwig34653/thermoctl-fleet@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13: Pulling from magicalwig34653/thermoctl-fleet
Digest: sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Status: Image is up to date for ghcr.io/magicalwig34653/thermoctl-fleet@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Creating network fleet_internal
Creating config fleet_health_7e80e6a147518408
Creating config fleet_entry_276871ad8833de39
Creating service fleet_migrate
Migration abgeschlossen.
Updating service fleet_migrate (id: 2nhyebrn84gka39zj72jia52g)
Creating service fleet_fleet
Migration fertig, Rollout gestartet. Vor der Übernahme die Gesundheit prüfen.

[00:27] == Schritt 12: Rollout abwarten
[00:27] update=none
[00:33] Rollout abgeschlossen.
[00:33] fleet_fleet: gesund mit ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13.

[00:33] == Schritt 13: Prüfung: Health
[00:33] WARNUNG: GET https://fleet.test/healthz nicht erfolgreich
[00:33] GET http://127.0.0.1:28000/healthz -> 200
[00:33] WARNUNG: über die öffentliche Adresse nicht erreichbar: DNS, TLS und Reverse Proxy prüfen.

[00:33] == Schritt 14: Erster Zugang
[00:35] Es gibt noch kein Konto.

Passwort und Authenticator-Schlüssel legt das Skript gleich mit Ihnen fest; das Passwort tippen Sie selbst ein.
Benutzername des ersten Administrators (leer = später) []: <<Enter>>


Was jetzt noch fehlt
  [x] Fleet läuft (fleet_fleet, gesund).
  [ ] Über https://fleet.test erreichbar: noch nicht. Reverse Proxy einrichten (Zoraxy, nginx, Caddy: docs/PROXY.md), dann deploy/swarm/healthcheck.sh.
  [ ] Port 28000 nur für den Reverse Proxy offen (von hier aus nicht prüfbar). Auf einem anderen Rechner im Netz: curl -m 5 http://<Adresse-dieses-Servers>:28000/healthz - das muss scheitern (Firewall: docs/PROXY.md, Abschnitt Firewall).
  [x] Zertifikat-Fingerabdruck für die Basisstationen ist hinterlegt.
  [ ] Ersten Benutzer anlegen: deploy/swarm/admin.sh exec python -m fleet.admin create-user NAME
  [ ] Alarm-Mail einrichten: deploy/swarm/settings.sh (Alarme). Bis dahin geht kein Alarm hinaus.
  [ ] Sicherung einrichten: die Datenbank mit mariadb-dump --single-transaction sichern, dazu die Schlüssel (admin.sh exec cat /run/secrets/fleet_totp_key und fleet_alerts) und das Datenvolumen (docs/SWARM.md, Abschnitt Update und Rollback).
  [ ] Erste Wohnung anbinden: in der Oberfläche Einrichtung > Liegenschaft, Wohnung, Gerät, dann "Vorbereiten" (Schritt für Schritt: docs/EINRICHTUNG.md).
  Einstellungen später ändern: deploy/swarm/settings.sh   Updates: deploy/swarm/update.sh
[00:38] Fertig nach 00:38.

[Exit 0]
```

## B: halb fertige `.env` (DB_HOST gelöscht, Adresse geleert), laufender Stack

```
[00:00] == Schritt 1: Voraussetzungen prüfen

[00:00] == Schritt 2: Stack und Image
[00:00] Stack 'fleet' läuft bereits: das Skript führt ein Update (Migration + Rolling Update) aus.
[00:00] Image: ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb

[00:00] == Schritt 3: Öffentliche Adresse und Port
[00:00] Port 28000 auf jedem Swarm-Knoten. Dieser Port gehört nur dem Reverse Proxy: Firewall und Proxy beschreibt docs/PROXY.md, am Ende prüft die Liste, was noch fehlt.

[00:00] == Schritt 4: Alarme und Passkeys
[00:00] WARNUNG: Alarme gehen noch nirgends hin. Später einrichten: deploy/swarm/settings.sh (Alarme).

[00:00] == Schritt 5: Externe MariaDB

Adresse, wie der Container den Server erreicht (nicht localhost).
MariaDB-Server (Hostname oder IP; - = SQLite im Volume) []: <<172.19.0.1>>
172.19.0.1

[00:00] == Schritt 6: Datenbank-Zugang
[00:00] Secret 'thermoctl_fleet_db_password' (Datenbank-Passwort) existiert bereits und bleibt unverändert.
[00:00] Datenbank: Passwort liegt nur im vorhandenen Secret vor, Anmeldetest übersprungen.

[00:00] == Schritt 7: Zusammenfassung
  Stack:      fleet
  Image:      ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb
  Adresse:    (noch keine)
  Port:       28000 (alle Swarm-Knoten)
  Alarme:     noch nirgends hin
  Datenbank:  MariaDB fleet@172.19.0.1:33307/fleet
  Env-Datei:  /tmp/repo/.env
So anlegen und starten? [J/n] <<Enter>>


[00:03] == Schritt 8: Env-Datei schreiben
[00:03] Konfiguration geschrieben: /tmp/repo/.env

[00:03] == Schritt 9: Secrets und Volume anlegen
sha-26c9edb: Pulling from magicalwig34653/thermoctl-fleet
Digest: sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Status: Image is up to date for ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb
ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb

[00:04] == Schritt 10: Deploy (Migration, dann Rollout)
ghcr.io/magicalwig34653/thermoctl-fleet@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13: Pulling from magicalwig34653/thermoctl-fleet
Digest: sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Status: Image is up to date for ghcr.io/magicalwig34653/thermoctl-fleet@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13
Updating service fleet_migrate (id: 2nhyebrn84gka39zj72jia52g)
Datenbankschema ist aktuell.
Updating service fleet_migrate (id: 2nhyebrn84gka39zj72jia52g)
Updating service fleet_fleet (id: 0msyami7ljn66q43cb3g712c2)
Migration fertig, Rollout gestartet. Vor der Übernahme die Gesundheit prüfen.

[00:07] == Schritt 11: Rollout abwarten
[00:07] update=updating
[01:23] update=completed
[01:23] Rollout abgeschlossen.
[01:23] fleet_fleet: gesund mit ghcr.io/magicalwig34653/thermoctl-fleet:sha-26c9edb@sha256:fa2be6d3832c3dce81d2333938271d96d25c703eb1a224ba2fa8a9e6364b1a13.

[01:23] == Schritt 12: Prüfung: Health
[01:23] GET http://127.0.0.1:28000/healthz -> 200

[01:23] == Schritt 13: Erster Zugang
[01:24] Es gibt noch kein Konto.

Passwort und Authenticator-Schlüssel legt das Skript gleich mit Ihnen fest; das Passwort tippen Sie selbst ein.
Benutzername des ersten Administrators (leer = später) []: <<Enter>>


Was jetzt noch fehlt
  [x] Fleet läuft (fleet_fleet, gesund).
  [ ] Öffentliche HTTPS-Adresse festlegen und den Reverse Proxy darauf einrichten (docs/PROXY.md); Adresse eintragen mit deploy/swarm/settings.sh.
  [ ] Port 28000 nur für den Reverse Proxy offen (von hier aus nicht prüfbar). Auf einem anderen Rechner im Netz: curl -m 5 http://<Adresse-dieses-Servers>:28000/healthz - das muss scheitern (Firewall: docs/PROXY.md, Abschnitt Firewall).
  [x] Zertifikat-Fingerabdruck für die Basisstationen ist hinterlegt.
  [ ] Ersten Benutzer anlegen: deploy/swarm/admin.sh exec python -m fleet.admin create-user NAME
  [ ] Alarm-Mail einrichten: deploy/swarm/settings.sh (Alarme). Bis dahin geht kein Alarm hinaus.
  [ ] Sicherung einrichten: die Datenbank mit mariadb-dump --single-transaction sichern, dazu die Schlüssel (admin.sh exec cat /run/secrets/fleet_totp_key und fleet_alerts) und das Datenvolumen (docs/SWARM.md, Abschnitt Update und Rollback).
  [ ] Erste Wohnung anbinden: in der Oberfläche Einrichtung > Liegenschaft, Wohnung, Gerät, dann "Vorbereiten" (Schritt für Schritt: docs/EINRICHTUNG.md).
  Einstellungen später ändern: deploy/swarm/settings.sh   Updates: deploy/swarm/update.sh
[01:27] Fertig nach 01:27.

[Exit 0]
```

## Nachtrag (Abnahme f-e9e7b23f)

- Port, Datenbankname, Datenbankbenutzer und Secret-Name fragt `setup.sh` nicht mehr; Vorgaben gelten, Änderung über
  Antwortdatei oder `SETUP_<NAME>`. Die englischen Hinweise des MariaDB-Clients werden ausgefiltert; nach dem Schreiben
  der Konfiguration nennt das Skript die gesicherte alte Datei (`.env.bak`).
- Der Bestätigungscode erscheint nicht auf einer LED, sondern im Konsolenmenü der Basisstation („View logs“ > „Agent“).
  Seiten und Anleitung sagen das jetzt.
- Nicht erledigt: Die Firewall wird weiter nur mit Befehl und Prüfauftrag beschrieben (von diesem Server aus lässt sich
  „von außen gesperrt“ nicht beweisen). Ein erneuter Swarm-Lauf bis zur angebundenen Wohnung steht aus.
