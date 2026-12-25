# Bericht zur Karte 584FCAF4: nginx-Vorlage und große Sicherungen (24.12.2026)

## Verlangt und erledigt

| Karte | Beleg |
|---|---|
| Grenze in der nginx-Vorlage (`client_max_body_size 200m;`) | `docs/PROXY.md`, Abschnitt nginx |
| Zeile in „Was jeder Proxy tun muss“ | `docs/PROXY.md`, Tabelle |
| Caddy prüfen | Caddy 2.6.2 mit der Vorlage: 200 MB angenommen, keine Änderung nötig |
| Zoraxy prüfen | Quelltext (Zweig `main`, 24.12.2026): keine Grenze im Proxy-Pfad, Schreib-Zeitgrenze standardmäßig aus |
| Test zuerst rot | `tests/test_proxy_guide.py`: 3 Tests rot vor der Änderung (E2E: 413 bei 5 MB), danach grün |

## Durchlauf (nginx 1.26.3 mit TLS, Caddy 2.6.2, echtes Fleet, alles auf einem Rechner)

![vorher und nachher](584FCAF4-proxy-vorher-nachher.png)

## Offen

- Zoraxy nicht an einem laufenden Zoraxy geprüft.
- Nicht auf dem Proxy des Betreibers geprüft; wer die alte Vorlage nutzt, trägt die Zeile selbst nach.
- Die Grenze gilt für den ganzen Server. Enge Grenzen je Adresse in Fleet sind die eigene Karte dazu.
- Der E2E-Test braucht ein installiertes nginx und wird sonst übersprungen; ob er in der CI läuft, zeigt erst der CI-Lauf.
- Volle Suite nicht lokal gelaufen (Sache der CI).
