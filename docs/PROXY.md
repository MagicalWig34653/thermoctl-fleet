# Reverse Proxy und Firewall für Fleet

Fleet spricht nur HTTP auf einem Port (`PUBLISHED_PORT`, Standard `28000`) jedes Swarm-Knotens. Die
HTTPS-Adresse, das Zertifikat und der Schutz des Ports sind Sache des Proxys davor. Dieser Text sagt, was
der Proxy können muss, und gibt Vorlagen für Zoraxy, nginx und Caddy. `deploy/swarm/setup.sh` trägt die
Proxy-Adresse (das ingress-Subnetz von Docker) selbst ein und listet am Ende, was noch fehlt.

## Was jeder Proxy tun muss

| Anforderung | Warum |
|---|---|
| Ziel `http://<Swarm-Knoten>:28000` (ohne TLS zum Ziel) | Fleet selbst spricht kein TLS |
| `Host` unverändert weitergeben | Passkeys und Links hängen am Namen |
| `X-Forwarded-Proto: https` und `X-Forwarded-For` mit der echten Client-Adresse setzen, vom Client mitgeschickte Werte ersetzen | Fleet erkennt daran bekannte Netze und sperrt falsche Anfragen aus |
| Pufferung für `/v1/commands` ausschalten | Das ist der SSE-Strom zu den Basisstationen; gepuffert kommen Befehle nie an |
| Lese-Timeout für `/v1/commands` länger als das Ping-Intervall (mindestens 120 s, besser 1 h) | Sonst bricht der Proxy die offene Verbindung ab |
| Anfragen bis mindestens 200 MB durchlassen | Sicherungen sind bis 200 MB groß, Diagnosepakete bis 50 MB, nachgereichte Meldungen bis 4 MB; ein Proxy mit kleinerer Grenze weist sie mit `413` ab |
| Gültiges Zertifikat einer öffentlichen Stelle (z. B. Let’s Encrypt) für genau diesen Namen, automatisch erneuert | Basisstationen prüfen Aussteller, Name und Laufzeit wie ein Browser; ein erneuertes Zertifikat nehmen sie ohne Handgriff an |

## Zoraxy

Stand: nach der Beschreibung der Oberfläche, nicht an Ihrer Version geprüft; Menünamen können abweichen.

1. In Zoraxy unter *HTTP Proxy* eine neue Regel anlegen: *Matching Domain* ist Ihre Fleet-Adresse (z. B.
   `fleet.example.org`), *Target* ist `<IP eines Swarm-Knotens>:28000`, *Require TLS to target* bleibt aus.
2. Zertifikat für die Domain unter *TLS / SSL certificates* hinterlegen oder von Zoraxy ausstellen lassen.
3. In den Regel-Einstellungen: Host-Header nicht umschreiben (*Preserve Host* an bzw. nichts eintragen),
   `X-Forwarded-For` und `X-Forwarded-Proto` an lassen.
4. Unter den erweiterten Einstellungen der Regel den Lese-/Antwort-Timeout hoch setzen (mindestens 120 s),
   und Pufferung/Kompression für diese Regel ausschalten, sofern Ihre Zoraxy-Version die Einstellung hat
   (an einem laufenden Zoraxy nicht nachgeprüft: die Namen der Felder können abweichen; bei nginx und Caddy
   unten sind die Zeilen geprüft). Gilt für die ganze Regel; `/v1/commands` ist der Pfad, der es braucht.
5. Prüfen: `curl -i https://fleet.example.org/healthz` liefert `200`. Danach die Adresse
   eintragen (`deploy/swarm/settings.sh`).

Für die Größe von Anfragen ist nichts einzustellen: Der Quelltext von Zoraxy begrenzt durchgereichte Anfragen
nicht (nachgesehen am 24.12.2026, nicht an einem laufenden Zoraxy geprüft).

## nginx

```nginx
server {
    listen 443 ssl;
    server_name fleet.example.org;
    ssl_certificate     /etc/ssl/fleet.example.org.pem;
    ssl_certificate_key /etc/ssl/fleet.example.org.key;
    client_max_body_size 200m;   # ohne diese Zeile endet alles über 1 MB mit 413

    location / {
        proxy_pass http://SWARM-KNOTEN:28000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;   # ersetzt Werte vom Client
    }
    location /v1/commands {
        proxy_pass http://SWARM-KNOTEN:28000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

## Caddy

```caddyfile
fleet.example.org {
    reverse_proxy SWARM-KNOTEN:28000 {
        header_up X-Forwarded-For {remote_host}
        flush_interval -1
        transport http {
            read_timeout 1h
        }
    }
}
```

`flush_interval -1` schaltet die Pufferung aus. Caddy setzt `Host` und `X-Forwarded-Proto` selbst. Die Größe
von Anfragen begrenzt Caddy von sich aus nicht; wer `request_body` mit `max_size` ergänzt, setzt mindestens 200 MB.

## Firewall: Port nur für den Proxy

Der Port `28000` spricht unverschlüsselt und darf nur für den Proxy offen sein. `setup.sh` fragt nach der
Adresse des Proxys und setzt die Regel nach Zustimmung. Ohne `setup.sh` oder auf weiteren Swarm-Knoten:

```bash
deploy/swarm/firewall.sh apply --proxy <IP-des-Proxys>   # lokal = Proxy läuft auf diesem Rechner
deploy/swarm/firewall.sh status                          # aktiv? wie viele Zugriffe abgewiesen?
deploy/swarm/firewall.sh remove                          # wieder öffnen
```

Die Regel betrifft nur diesen Port (nicht SSH), filtert die Docker-Kette `DOCKER-USER` (eine `ufw`-Regel allein
wirkt bei Docker nicht) und wird über den Dienst `thermoctl-fleet-firewall` nach Neustarts wieder gesetzt.
Von außen prüfen:

```bash
# auf einem anderen Rechner im Netz (nicht dem Proxy):
curl -m 5 http://<Adresse-des-Servers>:28000/healthz     # muss scheitern
# auf dem Proxy:
curl -m 5 http://<Adresse-des-Servers>:28000/healthz     # muss {"status":"ok"} liefern
```

Hat der Anbieter eine eigene Firewall vor dem Server, sperren Sie den Port dort zusätzlich.
