# Mitschrift: Fleet von null bis „Wohnung verbunden“ (12.12.2026)

Wegwerf-Swarm (`docker:29-dind`), Stand 6d015fb, Image daraus lokal gebaut (`FLEET_SWARM_LOCAL_IMAGES=1`).
Container: Fleet-Host, MariaDB 12.3 (leer), Caddy als Reverse Proxy (`tls internal`), ein „fremder Rechner“,
Basisstation als Agent-Container, thermoctl (dasselbe Image wie in der CI). Alles danach entfernt.

## 1. setup.sh von null (vollständig, Dauer 01:05)

`<<…>>` = Eingabe. Passwörter und der Authenticator-Schlüssel sind ausgeblendet.

```
[00:00] == Schritt 1: Voraussetzungen prüfen
[00:00] Docker Swarm ist auf diesem Host nicht aktiv.
'docker swarm init' jetzt ausführen (macht diesen Host zum Swarm-Manager)? [j/N] <<j>>j
Advertise-Adresse für den Swarm (IP oder Interface, leer = automatisch): <<eth0>>eth0
[00:04] Swarm initialisiert.

[00:05] == Schritt 2: Stack und Image

Der Stack-Name bestimmt die Namen der Dienste (<name>_fleet, <name>_migrate).
Stack-Name [fleet]: <<Enter>>
[00:07] Image: ghcr.io/magicalwig34653/thermoctl-fleet:sha-6d015fb

[00:07] == Schritt 3: Öffentliche Adresse und Port

Der TLS-Reverse-Proxy ist extern und leitet an PUBLISHED_PORT weiter.
Öffentliche HTTPS-Adresse (leer = später) []: <<https://fleet.test>>https://fleet.test
[00:09] Lese das Zertifikat von https://fleet.test ...

Basisstationen prüfen Fleet am Fingerabdruck dieses Zertifikats.
Fingerabdruck des Zertifikats (leer = später) [sha256:38943160361d0f13d31d15f01931a89505bba1ade9721522636b66aa5cd45b20]: <<Enter>>
[00:11] Proxy-Adresse: das ingress-Subnetz 10.0.0.0/24 von Docker (so sieht Fleet Anfragen über den Port).
[00:11] Port 28000 auf jedem Swarm-Knoten. Dieser Port gehört nur dem Reverse Proxy: Firewall und Proxy beschreibt docs/PROXY.md, am Ende prüft die Liste, was noch fehlt.

[00:11] == Schritt 4: Alarme und Passkeys

Fleet meldet, wenn sich eine Wohnung nicht mehr meldet. Ohne Mailserver geht kein Alarm hinaus.
Mailserver für Alarm-Mails (leer = später) []: <<Enter>>
[00:13] WARNUNG: Alarme gehen noch nirgends hin. Später einrichten: deploy/swarm/settings.sh (Alarme).
[00:13] Passkeys: Adresse https://fleet.test, Domain fleet.test.

[00:13] == Schritt 5: Externe MariaDB

Adresse, wie der Container den Server erreicht (nicht localhost).
MariaDB-Server (Hostname oder IP; - = SQLite im Volume) []: <<172.18.0.3>>172.18.0.3

Das Passwort des Administrators wird nur dafür benutzt und nirgends gespeichert. Das Passwort des neuen Benutzers würfelt das Skript selbst und legt es als Swarm-Secret ab.
MariaDB-Administrator, der Datenbank und Benutzer anlegt (leer = beides gibt es schon) []: <<root>>root

[00:19] == Schritt 6: Datenbank-Zugang
Passwort von MariaDB-Administrator 'root' (Eingabe wird nicht angezeigt): <<(Passwort)>>
Passwort von MariaDB-Administrator 'root' (Wiederholung): <<(Passwort)>>
[00:23] Lege Datenbank 'fleet' und Benutzer 'fleet' auf 172.18.0.3 an ...
[00:23] Datenbank und Benutzer sind angelegt; das Passwort des Benutzers kennt nur das Swarm-Secret 'thermoctl_fleet_db_password'.

[00:23] == Schritt 7: Verbindungsprüfung
[00:23] Datenbank: mariadb:12.3 Wegwerf-Container, 'select 1' gegen 172.18.0.3:3306/fleet ...
[00:23] Datenbank erreichbar, Anmeldung erfolgreich.

[00:23] == Schritt 8: Zusammenfassung
  Stack:      fleet
  Image:      ghcr.io/magicalwig34653/thermoctl-fleet:sha-6d015fb
  Adresse:    https://fleet.test
  Port:       28000 (alle Swarm-Knoten)
  Alarme:     noch nirgends hin
  Datenbank:  MariaDB fleet@172.18.0.3:3306/fleet
  Env-Datei:  /root/thermoctl-fleet/.env
So anlegen und starten? [J/n] <<Enter>>

[00:25] == Schritt 9: Env-Datei schreiben
[00:25] Konfiguration geschrieben: /root/thermoctl-fleet/.env

[00:25] == Schritt 10: Secrets und Volume anlegen
[00:25] Secret 'thermoctl_fleet_db_password' angelegt.
[00:25] Secret 'fleet_totp_v1' (TOTP-Schlüssel) angelegt.
[00:25] Secret 'fleet_alerts_v1' (Benachrichtigungen, leer) angelegt.

[00:26] == Schritt 11: Deploy (Migration, dann Rollout)
Creating network fleet_internal
Creating config fleet_health_7e80e6a147518408
Creating config fleet_entry_276871ad8833de39
Creating service fleet_migrate
Migration abgeschlossen.
Updating service fleet_migrate (id: 8o0ozc8kw4j7ro4v47tamvj71)
Creating service fleet_fleet
Migration fertig, Rollout gestartet. Vor der Übernahme die Gesundheit prüfen.

[00:32] == Schritt 12: Rollout abwarten
[00:32] update=none
[00:41] Rollout abgeschlossen.
[00:41] fleet_fleet: gesund mit ghcr.io/magicalwig34653/thermoctl-fleet:sha-6d015fb.

[00:41] == Schritt 13: Prüfung: Health
[00:41] GET https://fleet.test/healthz -> 200

[00:42] == Schritt 14: Firewall: Port 28000 nur für den Reverse Proxy

Der Port spricht unverschlüsselt. Die Firewall lässt dann nur den Proxy und diesen Rechner durch; SSH und alle anderen Ports bleiben, wie sie sind.
IP-Adresse des Reverse Proxy (lokal = läuft auf diesem Rechner, leer = später) []: <<172.18.0.5>>172.18.0.5
Firewall-Regel jetzt setzen (Port 28000 nur für 172.18.0.5)? [J/n] <<Enter>>
WARNUNG: ohne systemd fehlt die Regel nach einem Neustart; dann /usr/local/sbin/thermoctl-fleet-firewall erneut ausführen.
Regel gesetzt: Port 28000 nur noch für den Proxy (172.18.0.5) und diesen Rechner.

Jetzt von außen prüfen: auf einem anderen Rechner im Netz (nicht dem Proxy) ausführen:
  curl -m 5 http://172.18.0.2:28000/healthz
Es muss mit einer Zeitüberschreitung scheitern. Danach hier Enter drücken (s = später): 
<<auf dem fremden Rechner: curl -m 5 http://172.18.0.2:28000/healthz
  -> Exit 28: curl: (28) Connection timed out after 5001 milliseconds>>

[00:55] Die Firewall hat den Versuch abgewiesen (5 Pakete).

[00:55] == Schritt 15: Erster Zugang
[00:57] Es gibt noch kein Konto.

Passwort und Authenticator-Schlüssel legt das Skript gleich mit Ihnen fest; das Passwort tippen Sie selbst ein.
Benutzername des ersten Administrators (leer = später) []: <<lino>>lino
Passwort: <<(Passwort)>>
Passwort wiederholen: <<(Passwort)>>
Konto 'lino' angelegt.
In die Authenticator-App eintragen (wird nur jetzt angezeigt):
otpauth://totp/thermoctl-fleet:lino?secret=(ausgeblendet)&issuer=thermoctl-fleet
Schlüssel zum Abtippen: (ausgeblendet)

Was jetzt noch fehlt
  [x] Fleet läuft (fleet_fleet, gesund).
  [x] Über https://fleet.test erreichbar (healthz ok).
  [x] Port 28000: die Firewall lässt nur den Reverse Proxy (172.18.0.5) durch.
  [x] Von außen geprüft: ein Zugriff von einem anderen Rechner wurde abgewiesen.
  [x] Zertifikat-Fingerabdruck für die Basisstationen ist hinterlegt.
  [x] Es gibt ein Konto zum Anmelden.
  [ ] Alarm-Mail einrichten: deploy/swarm/settings.sh (Alarme). Bis dahin geht kein Alarm hinaus.
  [ ] Sicherung einrichten: die Datenbank mit mariadb-dump --single-transaction sichern, dazu die Schlüssel (admin.sh exec cat /run/secrets/fleet_totp_key und fleet_alerts) und das Datenvolumen (docs/SWARM.md, Abschnitt Update und Rollback).
  [ ] Erste Wohnung anbinden: in der Oberfläche Einrichtung > Liegenschaft, Wohnung, Gerät, dann "Vorbereiten" (Schritt für Schritt: docs/EINRICHTUNG.md).
  Einstellungen später ändern: deploy/swarm/settings.sh   Updates: deploy/swarm/update.sh
  Hinweis: Dieses Skript hat den Swarm initialisiert ('docker swarm leave --force' macht das rückgängig).
[01:05] Fertig nach 01:05.

[Exit 0]
```

## 2. Firewall: von außen geprüft

- Schritt 14 oben: `curl -m 5` vom fremden Rechner auf Port 28000 läuft in die Zeitüberschreitung, der Zähler der
  Regel steigt um 5 Pakete. Der Beleg kommt also aus der Firewall selbst, nicht nur vom Ausbleiben der Antwort.
- Über den Proxy bleibt Fleet erreichbar (Schritt 13 und alle Seitenaufrufe unten).
- Dieselbe Prüfung läuft als Test mit echten Paketen: `tests/test_swarm_firewall_e2e.py` (CI-Job `firewall-e2e`).
- Grenze: Der Wegwerf-Swarm hat kein systemd. setup.sh warnt dort, dass die Regel einen Neustart nicht übersteht.
  Die systemd-Unit ist nur gegen Attrappen getestet, nicht auf einem echten Debian mit Neustart.

## 3. Oberfläche

1. `https://fleet.test/` führt auf die Anmeldung; angemeldet mit Passwort und Code aus Schritt 15.
2. „Registrierung bestätigen“ ist leer und nennt den nächsten Schritt.
3. Liegenschaft „Haus Lindenstraße“, Wohnung „Wohnung 1, EG links“, Gerät bs-0001 angelegt.
4. Gerät vorbereitet: Registrierungscode und `agent-registration.json` angezeigt.
5. Die Datei auf die Basisstation gelegt, Agent gestartet (`register`): Bestätigungscode 8302-N6MB.
6. Gerät wartet unter „Registrierung bestätigen“; Code und Wohnung eingetragen, zugewiesen.
7. Übersicht: **1/1 erreichbar, 100 % verbunden**.

## 4. Was hier von Hand nachgestellt wurde

Die Basisstation war ein Container, nicht das fertige Systemabbild. Deshalb wurden drei Dinge von Hand getan, die
auf einer echten Station das Abbild übernimmt: thermoctl starten und einrichten, den Lese-Token `health.read`
ausstellen (dort `thermoctl-agent-token.timer`) und die Zustandspfade des Agents setzen. „Verbunden“ erscheint
erst, wenn der Agent thermoctl lesen kann. Der Reverse Proxy und sein Zertifikat standen vor setup.sh bereit; das
ist die eine Voraussetzung, die setup.sh nicht selbst schafft.

Der Weg auf einer echten Basisstation mit Abbild (flashen, einschalten) ist damit **nicht** geprüft.
