# Fleet einrichten: von null bis zur ersten Wohnung

Für Betreiber. Der Weg hat drei Teile: Server mit `setup.sh`, Proxy davor, dann die erste Wohnung in der
Oberfläche. `setup.sh` fragt nur nach echten Entscheidungen und Passwörtern; alles andere liest oder
erzeugt es selbst und meldet am Ende, was noch fehlt.

## 1. Server (etwa 10 Minuten)

Voraussetzungen: ein Linux-Rechner mit Docker, Git, Bash und OpenSSL; eine MariaDB, die vom Server erreichbar
ist; ein Reverse Proxy mit eigener HTTPS-Adresse (Teil 2).

```bash
git clone --branch deploy --single-branch https://github.com/MagicalWig34653/thermoctl-fleet.git
cd thermoctl-fleet
./deploy/swarm/setup.sh
```

Was `setup.sh` fragt, und was nicht:

| Es fragt | Es macht selbst |
|---|---|
| Stack-Name, ob ein Swarm angelegt werden darf | Image-Tag (neuester geprüfter), Port 28000, Proxy-Adresse (ingress-Subnetz) |
| Öffentliche HTTPS-Adresse | Passkey-Adressen aus der Adresse |
| Alarm-Mail: Server, Absender, Empfänger | Datenbank und Datenbank-Benutzer anlegen (wenn Sie den MariaDB-Administrator nennen), Passwort würfeln, als Swarm-Secret ablegen |
| MariaDB-Adresse, Administrator und dessen Passwort (wird nicht gespeichert) | TOTP-Schlüssel und weitere Secrets anlegen, Datenvolumen, Migration, Rollout, Gesundheitsprüfung |
| IP-Adresse des Proxys (für die Firewall), Name und Passwort des ersten Benutzers | Authenticator-Schlüssel erzeugen und einmal anzeigen |

Eine halb fertige `.env` (abgebrochener Lauf, Datei von Hand kopiert) erkennt `setup.sh`, nennt auf Deutsch, was
fehlt, und ergänzt es; vorhandene Werte bleiben, die alte Datei liegt danach als `.env.bak`. `setup.sh` ist
beliebig oft wiederholbar.

Am Ende steht die Liste **„Was jetzt noch fehlt“**. Arbeiten Sie sie von oben nach unten ab.

## 2. Proxy und Firewall

Eine HTTPS-Adresse für Fleet anlegen, die auf `<Swarm-Knoten>:28000` zeigt, mit ausgeschalteter Pufferung für
`/v1/commands`. Vorlagen für Zoraxy, nginx und Caddy stehen in [PROXY.md](PROXY.md).

Die Firewall setzt `setup.sh` selbst: Es fragt nach der IP-Adresse des Proxys, setzt nach Ihrer Zustimmung die
Regel (nur dieser Proxy und der Server selbst erreichen Port 28000, SSH bleibt unberührt, die Regel bleibt nach
einem Neustart) und bittet Sie, von einem anderen Rechner den angezeigten `curl`-Befehl auszuführen. Kam der
Versuch bei der Regel an, steht in der Liste „Von außen geprüft“. Läuft der Proxy auf demselben Rechner,
antworten Sie `lokal`. Haben Sie den Proxy noch nicht, lassen Sie die Frage leer und starten `setup.sh` später
noch einmal. Danach `deploy/swarm/healthcheck.sh`: `https://<Adresse>/healthz` muss antworten.
Haben Sie die Adresse bei `setup.sh` noch offen gelassen, tragen Sie sie jetzt mit `deploy/swarm/settings.sh`
(Adresse und Proxy) nach.

## 3. Erste Wohnung

1. Unter `https://<Adresse>/ui/login` anmelden (Benutzername, Passwort, sechsstelliger Code aus der
   Authenticator-App).
2. **Einrichtung**: Liegenschaft anlegen, dann die Wohnung, dann das Gerät (die Basisstation) mit seiner
   Gerätenummer. Beim Modell reicht, was für ein Rechner es ist (z. B. „Raspberry Pi 5“); Image- und
   Watchdog-Version dürfen leer bleiben.
3. **Vorbereiten** am Gerät. Fleet zeigt seine Adresse und einmalig den *Registrierungscode*. Der Code gilt
   24 Stunden.
4. Beides kommt auf die Basisstation, siehe
   [Registrierungsdatei auf die Basisstation bringen](#registrierungsdatei-auf-die-basisstation-bringen).
5. Basisstation einschalten und ans Netz hängen. Sie meldet sich von selbst bei Fleet (ohne Netz versucht sie
   es weiter) und erzeugt dabei einen **Bestätigungscode**; den Registrierungscode löscht sie danach von der
   Boot-Partition. Den Bestätigungscode lesen Sie an der Basisstation ab, die LEDs zeigen ihn nicht: per
   USB-C-Kabel (oder mit Bildschirm und Tastatur) im Konsolenmenü „View logs“, dann „Fleet registration“. Er
   steht auch in der Datei `/var/lib/thermoctl-agent/registration_status`. Der erste Start braucht einige
   Minuten: die mitgelieferten Container werden entpackt.
6. In Fleet unter **Einrichtung > Registrierung bestätigen**: den Bestätigungscode vom Gerät eintragen, die
   Wohnung wählen, beim Grund kurz festhalten, was Sie tun (z. B. „Erstinstallation“). Das Gerät ist
   zugeordnet.
7. Nach der ersten Meldung (innerhalb weniger Minuten) zeigt die Übersicht die Wohnung als verbunden.

## 4. Gesundheitsdaten der Wohnung (Heartbeat)

Auf der vorbereiteten Basisstation ist nichts zu tun: Sobald thermoctl dort seine eigene Ersteinrichtung hinter
sich hat (ein Benutzer ist angelegt), stellt die Basisstation innerhalb von zehn Minuten selbst ein Zugriffsrecht
nur zum Lesen des Zustands aus. Bis dahin meldet sich die Wohnung schon und sagt „thermoctl erreichbar: Nein“.

Die Ersteinrichtung von thermoctl geht nur am Gerät, über das USB-C-Kabel: Einmal-Code im Konsolenmenü „View logs“,
dann „Heating controller“ ablesen, mit `ssh -L 8000:127.0.0.1:8000 techniker@172.30.7.1` verbinden und
`http://127.0.0.1:8000` öffnen.

`http` ist hier richtig: thermoctl ist auf der Basisstation nur für das Gerät selbst geöffnet, nicht für WLAN oder
Netzwerkbuchse, und die Anmeldung läuft verschlüsselt durch die SSH-Verbindung. Darum ist
`THERMOCTL_SECURE_COOKIES` aus (Safari ließe die Anmeldung sonst nicht zu). thermoctl sieht die Freigabe nur für
das Gerät nicht und schreibt beim Start trotzdem eine Warnung dazu ins Protokoll; auf der Basisstation ist sie normal.

Nur bei einem selbst gebauten Gerät ohne unser Image: in thermoctl ein API-Token mit dem Recht `health.read`
ausstellen (nichts weiter) und als Datei `/var/lib/thermoctl-agent/thermoctl-token` ablegen (Rechte 0600,
Besitzer: Benutzer 10002).

## Registrierungsdatei auf die Basisstation bringen

Am einfachsten beim Beschreiben der Speicherkarte. Das geschieht auf Ihrem Arbeitsrechner aus einem Klon des
Branches `main` (im Branch `deploy` liegt das Werkzeug nicht): `python -m tools.flash_tui` (Terminal-Assistent; er
fragt Adresse und Code ab) oder `python -m tools.flash_image flash ... --registration-code <Code>`
(README, Abschnitt Flash-Tool). Auf ein bereits laufendes Gerät: Adresse und Code aus Fleet
in diese Form bringen und als `/boot/firmware/agent-registration.json` ablegen:

```json
{"fleet_address": "https://fleet.example.invalid", "registration_code": "<Code>"}
```

## Zigbee-Netzkarte einschalten

Die Netzkarte zeigt in Fleet den Empfang der Zigbee-Geräte. Sie wird an der Heizungssteuerung der Basisstation
eingeschaltet, nicht in Fleet. Auf einer Basisstation mit unserem Image, als Administrator (root):

```bash
echo 'THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json' >> /etc/thermoctl-agent/thermoctl.env
docker compose -f /etc/thermoctl-agent/compose.yml up -d --pull never thermoctl
```

Der zweite Befehl legt den Container neu an; ein bloßer Neustart übernimmt die Einstellung nicht. Dabei läuft wieder
die thermoctl-Version aus `thermoctl:current` (nach einer Aktualisierung über Fleet also vorher prüfen). Bei einem
selbst gebauten Gerät dieselbe Variable im thermoctl-Container setzen und ihn neu anlegen. `/data` ist im Container
das Verzeichnis `/var/lib/thermoctl` der Basisstation. Die erste Karte erscheint nach dem nächsten stündlichen Scan.
Mehr Details: [image/common/README.md](../image/common/README.md#zigbee-netzkarte).

## 5. Danach

- **Alarm:** ohne Alarm-Mail merkt niemand, wenn sich eine Wohnung nicht mehr meldet. Mailserver, Anmeldung
  und Empfänger: `deploy/swarm/settings.sh` (Alarme). Prüfen mit „Speichern und Testnachricht senden“ unter
  Einstellungen, Benachrichtigungen.
- **Sicherung:** Datenbank mit `mariadb-dump --single-transaction`, dazu die Schlüssel (`admin.sh exec cat
  /run/secrets/fleet_totp_key`, `fleet_alerts`) und das Datenvolumen. `setup.sh` nennt den Befehl für Ihre
  Datenbank. Eine zeitgesteuerte Sicherung (Cron) richten Sie selbst ein.
- **Zweite Adresse** (freiwillig, für den Ausfall der ersten): ein zweiter Eingang mit eigenem Zertifikat und
  eigener Domain bei einem anderen Anbieter, dahinter dieselbe Fleet. Beide Adressen stehen in
  `agent-registration.json` (Flash-Werkzeug: `--fallback-fleet-address`). Die Basisstation wechselt selbst, sobald die erste dreimal nicht
  antwortet; die Cloud kann die zweite Adresse nie setzen. Ein erneuertes Zertifikat braucht
  auf den Geräten nichts.
- **Externe Instanzen** (z. B. Home Assistant, freiwillig): in der Oberfläche unter „Externe Instanzen“
  koppeln; ihre Sicherungen laden sie verschlüsselt hoch, Fleet kann sie nicht lesen.
- **Updates:** `deploy/swarm/update.sh`. Mehr in [SWARM.md](SWARM.md).
