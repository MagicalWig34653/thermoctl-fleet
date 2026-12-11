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
| Zertifikat, dem die Basisstationen trauen: sein Fingerabdruck steht in `FLEET_CERT_FINGERPRINT` | Basisstationen prüfen Fleet am Fingerabdruck |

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
5. Prüfen: `curl -i https://fleet.example.org/healthz` liefert `200`. Danach in `setup.sh` die Adresse
   eintragen (`deploy/swarm/settings.sh`) und den Fingerabdruck übernehmen (`setup.sh` liest ihn vom Zertifikat).

## nginx

```nginx
server {
    listen 443 ssl;
    server_name fleet.example.org;
    ssl_certificate     /etc/ssl/fleet.example.org.pem;
    ssl_certificate_key /etc/ssl/fleet.example.org.key;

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

`flush_interval -1` schaltet die Pufferung aus. Caddy setzt `Host` und `X-Forwarded-Proto` selbst.

## Firewall: Port nur für den Proxy

Der Port `28000` muss von außen und aus dem übrigen Netz gesperrt sein; offen ist er nur für die Adresse des
Proxys. `setup.sh` kann das nicht beweisen (von diesem Rechner aus sieht jede Regel anders aus) und setzt
keine Regeln: ein Fehler hier sperrt Sie vom Server aus. Es nennt stattdessen die Prüfung:

```bash
# auf einem anderen Rechner im Netz (nicht dem Proxy):
curl -m 5 http://<Adresse-des-Servers>:28000/healthz     # muss scheitern
# auf dem Proxy:
curl -m 5 http://<Adresse-des-Servers>:28000/healthz     # muss {"status":"ok"} liefern
```

Docker veröffentlicht Ports vorbei an `ufw`; eine `ufw`-Regel allein reicht darum nicht. Vorlage für die Kette
`DOCKER-USER` (auf jedem Swarm-Knoten, `PROXY-IP` ist die Adresse des Proxys im Netz):

```bash
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 28000 --ctdir ORIGINAL ! -s PROXY-IP -j DROP
```

Die Regel überlebt keinen Neustart ohne `iptables-persistent` o. Ä. Bequemer und sicherer ist meist die
Firewall des Routers oder des Hosters: Port `28000` nur für die Adresse des Proxys erlauben.
