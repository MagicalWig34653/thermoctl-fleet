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
| Öffentliche HTTPS-Adresse | Passkey-Adressen aus der Adresse, Zertifikat-Fingerabdruck vom Proxy |
| Alarm-Mail: Server, Absender, Empfänger | Datenbank und Datenbank-Benutzer anlegen (wenn Sie den MariaDB-Administrator nennen), Passwort würfeln, als Swarm-Secret ablegen |
| MariaDB-Adresse, Administrator und dessen Passwort (wird nicht gespeichert) | TOTP-Schlüssel und weitere Secrets anlegen, Datenvolumen, Migration, Rollout, Gesundheitsprüfung |
| Name und Passwort des ersten Benutzers | Authenticator-Schlüssel erzeugen und einmal anzeigen |

Eine halb fertige `.env` (abgebrochener Lauf, Datei von Hand kopiert) erkennt `setup.sh`, nennt auf Deutsch, was
fehlt, und ergänzt es; vorhandene Werte bleiben, die alte Datei liegt danach als `.env.bak`. `setup.sh` ist
beliebig oft wiederholbar.

Am Ende steht die Liste **„Was jetzt noch fehlt“**. Arbeiten Sie sie von oben nach unten ab.

## 2. Proxy und Firewall

Eine HTTPS-Adresse für Fleet anlegen, die auf `<Swarm-Knoten>:28000` zeigt, mit ausgeschalteter Pufferung für
`/v1/commands`. Vorlagen für Zoraxy, nginx und Caddy und die Firewall-Regel stehen in
[PROXY.md](PROXY.md). Danach `deploy/swarm/healthcheck.sh`: `https://<Adresse>/healthz` muss antworten.
Haben Sie die Adresse bei `setup.sh` noch offen gelassen, tragen Sie sie jetzt mit `deploy/swarm/settings.sh` (Adresse und Proxy) nach.

## 3. Erste Wohnung

1. Unter `https://<Adresse>/ui/login` anmelden (Benutzername, Passwort, sechsstelliger Code aus der
   Authenticator-App).
2. **Einrichtung**: Liegenschaft anlegen, dann die Wohnung, dann das Gerät (die Basisstation) mit seiner
   Gerätenummer.
3. **Vorbereiten** am Gerät. Fleet zeigt einmalig den *Registrierungscode* und den fertigen Inhalt der Datei
   `agent-registration.json` (Adresse, Fingerabdruck, Code). Der Code gilt 24 Stunden.
4. Die Datei kommt auf die Basisstation, am einfachsten beim Beschreiben der Speicherkarte:
   `python -m tools.flash_tui` (Terminal-Assistent; er fragt Adresse, Fingerabdruck und Code ab) oder
   `python -m tools.flash_image flash ... --registration-code <Code>` (README, Abschnitt Flash-Tool). Ein
   bereits laufendes Gerät: die Datei als `/boot/firmware/agent-registration.json` ablegen.
5. Basisstation einschalten und ans Netz hängen. Sie meldet sich bei Fleet und zeigt einen
   **Bestätigungscode** (die LEDs zeigen ihn nicht; an der Basisstation mit Bildschirm und Tastatur im Konsolenmenü „View logs“, dann „Agent“, oder per SSH `docker logs thermoctl-agent`; auch in der Datei `/var/lib/thermoctl-agent/registration_status`).
6. In Fleet unter **Einrichtung > Registrierung bestätigen**: den Bestätigungscode vom Gerät eintragen, die
   Wohnung wählen, beim Grund kurz festhalten, was Sie tun (z. B. „Erstinstallation“). Das Gerät ist
   zugeordnet.
7. Nach der ersten Meldung (innerhalb weniger Minuten) zeigt die Übersicht die Wohnung als verbunden.

## 4. Gesundheitsdaten der Wohnung (Heartbeat)

Damit die Übersicht mehr als „meldet sich“ zeigt, muss die Basisstation thermoctl befragen dürfen: in thermoctl
ein API-Token mit dem Recht `health.read` ausstellen (nichts weiter; für die Steuerungsprobe zusätzlich
`control.probe`) und auf der Basisstation in `<Datenverzeichnis>/thermoctl-token` ablegen (Rechte 0600). Ohne
Token kommt der Heartbeat trotzdem an und sagt „thermoctl erreichbar: Nein“. Einzelheiten: `docs/BETRIEB.md`,
Abschnitt „Heartbeat“.

## 5. Danach

- **Alarm:** ohne Alarm-Mail merkt niemand, wenn sich eine Wohnung nicht mehr meldet. Mailserver, Anmeldung
  und Empfänger: `deploy/swarm/settings.sh` (Alarme).
- **Sicherung:** Datenbank mit `mariadb-dump --single-transaction`, dazu die Schlüssel (`admin.sh exec cat
  /run/secrets/fleet_totp_key`, `fleet_alerts`) und das Datenvolumen. `setup.sh` nennt den Befehl für Ihre
  Datenbank. Eine zeitgesteuerte Sicherung (Cron) richten Sie selbst ein.
- **Zweite Adresse** für den Ausfall der ersten: ein zweiter Eingang mit eigenem Zertifikat und eigener
  Domain; beide Adressen stehen in `agent-registration.json` (Flash-Werkzeug: `--fallback-fleet-address`
  und `--fallback-certificate-fingerprint`). Die Basisstation wechselt selbst; die Cloud kann die zweite
  Adresse nie setzen. Einzelheiten: `docs/BETRIEB.md`, Abschnitt „Two independent addresses“.
- **Externe Instanzen** (z. B. Home Assistant): in der Oberfläche unter „Externe Instanzen“ koppeln; ihre
  Sicherungen laden sie verschlüsselt hoch, Fleet kann sie nicht lesen. Einzelheiten: `docs/BETRIEB.md`.
- **Updates:** `deploy/swarm/update.sh`. Mehr in [SWARM.md](SWARM.md).
