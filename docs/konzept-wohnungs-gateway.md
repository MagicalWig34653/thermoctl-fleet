# Konzept: Wohnungs-Gateway (Hardware)

Stand 13.12.2026 (Fassung 4.3: Abschnitt 14, Netzwerkbuchse für den Dongle, Karte 5EEFBAB1; Fassung 4.2 vom 4.12.: Antworten zu Netzteil, Kühler und Thread eingearbeitet), Karte 4366C90C. Reines Konzept: Dieses Dokument löst nichts aus,
keinen Bau, keine Bestellung, keine Messung. Die Zahlen zu Strom, Datenvolumen und Speicher sind Planwerte, bis die
Pilotkarten sie am Muster messen.

Dieses Dokument fasst den Stand nach der Bestellung vom 2.12. zusammen. Es ersetzt
`thermoctl/docs/konzept-hardware.md` (Stand 30.11., damals noch CM4 mit Cat-1-HAT); dort
steht seit 4.12. oben ein Hinweis „überholt“ mit Verweis hierher. Das
Update-Konzept (`thermoctl/docs/konzept-gateway-updates.md`, RAUC A/B) und das
Fleet-Konzept (`thermoctl/docs/konzept-fleet.md`, Tunnel, WLAN-Einrichtung, Datenvolumen)
gelten weiter. Hier steht nur, was die Hardware betrifft.

## 1. Anforderungen (Lino, 30.11.)

- Möglichst kleines Gerät je Wohnung.
- Es muss ohne Internet und ohne das WLAN der Mieter auskommen. Regelung, Zigbee-Taster
  und Raumgeräte laufen lokal weiter.
- LTE ist Pflicht für Wartung und Updates. Ein eingetragenes Mieter-WLAN dient als
  Ersatzweg.
- Funk über Sonoff-Dongles, möglichst den Dongle Max (Zigbee und Thread).
- In der Wohnung nur das Nötigste: Gateway, Sensoren, je Raum ein Zigbee-Bediengerät
  (z. B. Aqara W100).
- Zu vergleichen: eigene Platine, Compute Module, Zero, fertiges Gateway und die Variante
  „nur Cloud“, jeweils mit Stückliste, Preis, Strom, RAM, eMMC, LTE-Modul und
  Datenvolumen.

## 2. Empfehlung

**Raspberry Pi CM5 (2 GB RAM, 64 GB eMMC, WLAN) auf dem Waveshare
CM5-IO-WIRELESS-BASE im Hutschienengehäuse, Sonoff Dongle Max per USB, LTE über ein
M.2-Modul im Board (SIM7600G-H-M.2), 12-V-Hutschienen-Netzteil.** Das ist die Hardware,
die Lino am 2.12. für das Muster bestellt hat, nur das LTE-Modul fehlt noch.

**Anschluss des Dongle Max seit 5.12.2026:** Ethernet trägt Zigbee und das Panel-Netz, USB-C
liefert Strom und ist der Rückfall für Zigbee. Maßgeblich ist Spezifikation 19.3; „per USB“ in
diesem Dokument beschreibt den Stand davor, ebenso „Ethernet nimmt nichts an“ für die Strecke zum
Dongle (dort sind MQTT und Kiosk erreichbar). Die Firewall dafür steht seit 13.12.2026 im Image
(Abschnitt 14, Karte 5EEFBAB1); Adresse von `eth0`, lokaler DNS und Docker-Adresspool noch nicht.

Rund **350 € je Wohnung** ohne Raumgeräte und SIM-Tarif (Abschnitt 4). Dazu je Raum ein
W100 (39,99 €). Das Gerät sitzt auf der Hutschiene im Sicherungs- oder Heizungskasten
und zieht geschätzt 3,5–5,7 W.

**Platz im Kasten:** Gehäuse 145 × 90 × 40 mm, Netzteil 35 × 90 × 54,5 mm (2 TE). Auf der
Hutschiene sind das zusammen **ca. 10 TE**, also knapp eine Reihe (12 TE) eines
kleinen Verteilers (1 TE = 18 mm). Dazu kommt der Dongle Max (169 × 32,5 × 22 mm, zwei
Stabantennen) am USB-Kabel daneben. Das Gehäuse ist kein Reiheneinbaugerät mit
45-mm-Front: Es gehört in einen Kasten ohne Abdeckungsausschnitt oder hinter eine
Blindabdeckung, z. B. Heizungs- oder Medienkasten. Lage auf der Schiene (lange oder kurze
Seite) und Tiefe samt Clip am Muster prüfen (Karte 9AB7690F).

**Warum nicht noch kleiner:** Kleiner wäre nur ein Pi Zero 2 W (Platine 65 × 30 mm), der
aber in Summe aus mehr Teilen besteht (Modem-HAT, USB-Hub, Netzteil, Gehäuse) und für
den RAM-Bedarf zu klein ist (Abschnitt 9). Oder eine eigene Platine im
Reiheneinbaugehäuse (Ziel ca. 4–6 TE), die sich erst bei größerer Stückzahl lohnt.

Warum diese Wahl:

- **Ein Gerät, eine Versorgung.** Board, CM5, LTE-Modul und SIM-Halter sitzen in einem
  Gehäuse. Kein zweiter USB-Kasten für das Modem, kein LTE-Router (Spezifikation 23.4).
- **Bleibt beim Image „pi“.** Das CM5 gehört zur Pi-5-Familie, das Image „pi“
  (Spezifikation 19.1) deckt es ab, keine dritte Wartungskette. Für RAUC A/B braucht das
  Image allerdings ein neues Partitionslayout und ein schreibgeschütztes System
  (Abschnitt 10).
- **eMMC statt SD-Karte, 64 GB** für A/B-Systemupdates mit Reserve
  (`konzept-gateway-updates.md`, entschieden 2.12.).
- **WLAN eingebaut.** Nur das CM5102064 hat WLAN zum Preis eines CM4 mit WLAN. Das WLAN
  ist der Ersatzweg zu Fleet und der Weg zu lokalem Matter.
- **Bis fünf Wohnungen lohnt sich nichts Eigenes.** Eine eigene Platine kostet Entwicklung,
  Muster und Prüfung, die sich erst bei deutlich größerer Stückzahl verteilen.

<!-- bild: empfehlung -->

## 3. Aufbau

```
            Sicherungs-/Heizungskasten (Hutschiene)
 ┌──────────────────────────────────────────────────────────────┐
 │ 230 V ─► Mean Well 12 V ─► CM5-IO-WIRELESS-BASE (7–36 V)      │
 │                            ├─ CM5102064: 2 GB, 64 GB eMMC,    │
 │                            │  WLAN/BT ─ Antenne RPICM4-A (SMA)│
 │                            ├─ M.2: SIM7600G-H (LTE) + Nano-SIM│
 │                            │        ─ Antenne WS-18574 (SMA)  │
 │                            ├─ USB: Sonoff Dongle Max (Zigbee) │
 │                            ├─ USB-C: Techniker (Gadget)       │
 │                            └─ CR1220: Uhr bei Stromausfall    │
 └──────────────────────────────────────────────────────────────┘
        │ LTE (Standard)     │ Mieter-WLAN (Ersatz)   │ Zigbee
        ▼                    ▼                        ▼
      Fleet (Cloud)        Fleet / lokales Matter   W100, Sensoren,
                                                    Stellantriebe
```

- **Regelung lokal.** thermoctl, Zigbee2MQTT, Mosquitto und die Matter-Bridge laufen auf
  dem Gateway. Fleet sieht nur den Heartbeat (Spezifikation 5 und 6).
- **Wege nach außen.** LTE ist der Standardweg. Fällt er aus und ist ein Mieter-WLAN mit
  Internet eingetragen, wechselt das Gateway dorthin. Dieser Wechsel der Verbindung
  (Link-Management, `thermoctl/docs/konzept-fleet.md`) ist noch nicht gebaut; der Agent
  wechselt heute nur zwischen zwei Fleet-Adressen. Ohne beides regelt das Gateway weiter
  und holt den Heartbeat nach (bis 8 Stunden, Spezifikation 5).
- **Techniker-Zugang** nur über USB-C (Netz und Konsole als USB-Gadget). Der
  Ethernet-Port nimmt nichts an, mit einer Ausnahme seit 5.12.: die Strecke zum Dongle
  (Abschnitt 14). Entschieden am 1.12., im System-Image umgesetzt.
- **Antennen nach außen.** Das ABS-Gehäuse des IO-WIRELESS-BASE hat keine
  Antennenlöcher. Zwei Löcher mit 6,5 mm an einer Schmalseite, ca. 25 mm Abstand. Im
  Metallkasten schirmt das Gehäuse ab: Antenne durch die Kastenwand oder mit Magnetfuß
  außen: Bei schwachem Signal die WS-18574 gegen die WS-21371 (Magnetfuß, 3 m Kabel)
  samt Adapter Delock 88814 tauschen.
- **USB-Anschlüsse.** Das Board hat drei USB-A-Buchsen (einmal USB 3.2, zweimal USB 2.0,
  laut Waveshare). Belegt: Dongle Max. Frei für später: zweiter WLAN-Stick und ein
  zweiter Funkstick für Thread. Ein wM-Bus-Stick wäre der vierte und bräuchte einen Hub.

### Funk: Zigbee und Thread

Der Dongle Max (Chip EFR32MG24) kann **Zigbee oder Thread**, je nachdem, welche Firmware
aufgespielt ist. SONOFF dokumentiert eine Zigbee-Firmware (Koordinator für Zigbee2MQTT)
und eine Thread-Firmware (OpenThread-RCP: der Stick funkt nur, das Thread-Netz verwaltet
ein „Border Router“-Dienst auf dem Gateway, der Thread-Funk und Gateway verbindet). Beides gleichzeitig
auf einem Chip (MultiPAN) beschreibt SONOFF für den Dongle Max nicht; es gilt als
experimentell.

| Weg | Was in der Wohnung läuft | Folge |
| --- | --- | --- |
| **Pilot: nur Zigbee** (gesetzt, Antwort D0880834 im thermoctl-Projekt) | Dongle Max als Zigbee-Koordinator. W100, Fühler und Stellantriebe sind Zigbee-Geräte. | Kein zusätzlicher Dienst, nichts weiter zu kaufen. |
| **Später: Zigbee und Thread mit zweitem Stick** (Empfehlung, sobald Thread-Geräte kommen) | Zweiter Dongle Max (42,91 €) mit Thread-Firmware an einer freien USB-Buchse, auf dem Gateway ein OpenThread Border Router | Zwei getrennte Funkchips, die beiden Funknetze teilen sich keinen Chip. Ca. 20–50 MiB RAM und 0,3–0,6 W mehr. Kanäle von Zigbee, Thread und WLAN je Wohnung getrennt wählen. |
| MultiPAN auf einem Stick | Zigbee und Thread auf demselben Chip | Spart den zweiten Stick, aber Firmware experimentell, Verhalten unter Funklast und nach Neustart unklar. Erst nach eigener Messung. |

**Bezug zu Matter.** Matter kommt auf zwei Wegen vor, die nichts miteinander zu tun haben:

- **Matter über WLAN:** Die thermoctl-Bridge erscheint in Apple Home, Google Home oder Home
  Assistant des Mieters. Das läuft über das Mieter-WLAN und braucht die Firewall-Ausnahme
  aus Abschnitt 10. Fällt das WLAN aus, fehlt nur diese Fernbedienung; die Regelung läuft
  weiter.
- **Matter über Thread:** Raumgeräte mit Thread (Fühler, Fensterkontakte, Thermostate)
  funken zum eigenen Thread-Netz des Gateways und brauchen **kein** Mieter-WLAN, genau wie
  Zigbee. Das setzt den zweiten Stick voraus. Ein Thread-Netz des Mieters (HomePod, Apple
  TV, Nest) bleibt getrennt.

Den Netzschlüssel des Thread-Netzes erzeugt das Gateway je Wohnung; er bleibt im Gerät und
geht nur verschlüsselt ins Backup, nie im Klartext in die Cloud.

**Entschieden 4.12. (Frage 6):** Das Muster wird nur mit Zigbee aufgebaut. Der zweite Stick
wird erst gekauft, wenn eine Wohnung Thread-Geräte bekommt.

## 4. Stückliste je Wohnung

Preise brutto aus der Bestellliste vom 2.12. (Listenpreise, keine Rechnungsbeträge). Der
Dongle Max steht nicht in der Liste, sein Preis ist der Listenpreis von Sonoff.

| Teil | Zweck | Preis | Stand |
| --- | --- | ---: | --- |
| Raspberry Pi CM5102064 (2 GB, 64 GB eMMC, WLAN/BT) | Rechner | 118,60 € | bestellt |
| Waveshare CM5-IO-WIRELESS-BASE (Board, Hutschienengehäuse) | Träger, M.2, SIM, USB | 69,99 € | bestellt (Amazon) |
| Waveshare CM5-FAN-3007-B-5V (aktiver Kühler, PWM) | Kühlung im Sommer | 14,99 € | bestellt, bestätigt 4.12. (Frage 4b) |
| Sonoff Dongle Max (Dongle-M, EFR32MG24) | Zigbee-Koordinator (Thread siehe Abschnitt 3) | 42,91 € | bestellt |
| Waveshare WS-18574 | LTE-Antenne, SMA | 4,90 € | bestellt |
| Raspberry Pi Antennenkit RPICM4-A | WLAN-Antenne, SMA | 5,45 € | bestellt |
| VARTA CR1220 | Uhr bei Stromausfall | 1,25 € | bestellt |
| Mean Well HDR-30-12 (12 V, 2 A, 24 W) | Versorgung | 11,34 € | bestellt, bestätigt 4.12. (Frage 4b) |
| **Zwischensumme bestellt** | | **269,43 €** | |
| SIMCom SIM7600G-H-M.2 | LTE Cat-4 | 63,90 € | zurückgestellt (Frage 1) |
| USB-A auf USB-C, 1 m (goobay 61076) | Flashen, Dongle-Kabel | 2,80 € | fehlt (Frage 4) |
| KKSB DIN-Schienenclip 35 mm | Gehäuse auf Hutschiene | 4,50 € | fehlt (Frage 4) |
| 12-V-Leitung, Aderendhülsen, Zugentlastung | Verdrahtung | ca. 8,00 € | fehlt (Frage 4) |
| **Summe Gateway** | | **ca. 348,63 €** | ohne Versand |
| o2-Datacard aus dem Multi-SIM-Vertrag (Nano, physisch) | Mobilfunk | im Vertrag | Lino 1.12. |
| Aqara W100 je Raum | Messen und Bedienen | 39,99 € | vorhanden |

Nicht in der Summe, weil optional oder später:

- **Zweiter USB-WLAN-Stick** (ALFA AWUS036ACM, 50,19 €) für einen eigenen Access Point
  der Wand-Panels. Lino bestellt ihn nach, sobald sich die Hardware bewährt hat.
- **wM-Bus** für Wasserzähler nur optional per USB-Stick. Der Test läuft mit dem
  Meshnology ESP32 LoRa V4 (Karte 6F73ACB1).
- **Zweiter Dongle Max** (42,91 €) mit Thread-Firmware, erst wenn eine Wohnung
  Thread-Geräte bekommt (Abschnitt 3, entschieden 4.12.). Nicht für das Muster.
- **eUICC-Karte** sysmoEUICC1-C2G (23,80 €) für eSIM. Vorgemerkt, erst wenn ein
  Profilwechsel aus der Ferne gebraucht wird (Spezifikation 24).

## 5. Kandidaten im Vergleich

Strom: geschätzte Dauerleistung an der Steckdose mit Funk, ohne Stellantriebe. Preise:
Gateway ohne Raumgeräte und Tarif. Maße laut Hersteller, 1 TE = 18 mm; wie das Gehäuse auf
der Schiene liegt, entscheidet über die Breite.

| Kandidat | Maße / Breite auf der Hutschiene | RAM / Speicher | LTE | Preis | Strom | Urteil |
| --- | --- | --- | --- | ---: | ---: | --- |
| **CM5 + IO-WIRELESS-BASE** (Empfehlung) | 145 × 90 × 40 mm, ca. 8 TE, mit Netzteil ca. 10 TE | 2 GB / 64 GB eMMC | M.2 im Board (Cat-4) | ca. 349 € | 3,5–5,7 W | Ein Gehäuse, Hutschiene, M.2 und SIM eingebaut. Antennenlöcher selbst bohren. |
| CM5 + CM5-HMI-BOX-A | 132,5 × 92 × 34,5 mm, ca. 8 TE, mit Netzteil ca. 10 TE | 2 GB / 64 GB eMMC | M.2 im Gehäuse (Cat-4) | ca. 378 € | 3,5–5,5 W | Zwei fertige Antennendurchführungen, Clip dabei, Alu-Passivkühlung, laut Waveshare Superkondensator (Recherche 1.12., nicht geprüft). Rechnung: Box 113,99 € und RTC-Akku SC1163 5,90 € statt Board, Kühler, CR1220 und Clip. Nicht gewählt: Lino 4.12. bleibt beim IO-WIRELESS-BASE (Frage 3). |
| CM4 + Carrier + Cat-1-HAT (Plan vom 30.11.) | Box und LTE-HAT getrennt, nicht erhoben | 2 GB / 16 GB eMMC | A7670E per USB | 232–247 € (ohne WLAN-Aufpreis) | 3–6 W | 16 GB zu knapp für A/B, CM4 mit WLAN teurer als CM5 mit WLAN, Modem als zweites Teil. Überholt. |
| Pi Zero 2 W | Platine 65 × 30 mm, dazu HAT, Hub, Netzteil: kein Hutschienengehäuse | 512 MB / microSD | A7670E per USB, OTG-Hub | 133–158 € | 2–4 W | Kein eMMC, kein A/B. RAM: Bedarf ca. 530–1.000 MiB, der Zero hat 512 MB (Abschnitt 9). Nein. |
| Fertiges Industriegateway (Seeed reComputer R1026-10) | 130 × 93 × 49,6 mm, Clip dabei, 3–8 TE je nach Lage | 4 GB / 64 GB eMMC | EC25 mini-PCIe nachrüsten | 464–504 € | 4–9 W | Robust, Hutschiene, aber teurer und LTE muss trotzdem nachgerüstet werden. |
| Sixfab ALPON X4 | nicht erhoben | CM4/CM5-basiert | eingebaut | ca. 640 $ | mehr | Fertig mit LTE, aber Preis und Strom zu hoch für fünf Wohnungen. |
| Eigene Platine mit CM5 | Ziel 4–6 TE im Reiheneinbaugehäuse | wie CM5 | Cat-1-bis-Modul (z. B. EG915U) | ca. 220–280 € plus Entwicklung | 3–6 W | Erst ab größerer Stückzahl. Muster, Prüfung, Ersatzteile und Pflege fallen allein an. |
| **Nur Cloud** (Dongle Max im Mieter-WLAN) | nur Dongle Max, 169 × 32,5 × 22 mm | Regelung in der Cloud | keins | 51–58 € plus Cloudbetrieb | 1–3 W | Nicht ausfallsicher, siehe Abschnitt 6. |

Das CM5 läuft wie das CM4 mit 64-Bit-Raspberry-Pi-OS. Die Wahl zwischen
IO-WIRELESS-BASE und HMI-BOX-A ändert am Image nur die Gerätedatei für das Board.

Stücklisten der Vergleichskandidaten (Quelle `thermoctl/docs/konzept-hardware.md`,
Preise vom 30.11.):

- **CM4:** CM4102016 (2 GB, 16 GB, WLAN) 93,30 €, Waveshare CM4-IO-BASE-BOX-B 44,90 €,
  A7670E-HAT 35,69 €, Dongle Max 42,91 €, Antennen und Kleinteile 15–30 €.
- **Pi Zero 2 W:** Board 18,90 €, A7670E 35,69 €, Dongle Max 42,91 €, Netzteil,
  High-Endurance-microSD, aktiver OTG-Hub, Gehäuse und Kabel 35–60 € (Schätzung).
- **Seeed R1026-10:** 355,81 €, EC25-EUX mit Antennen 50–70 €, WLAN-Antenne und Netzteil
  15–35 €, Dongle Max 42,91 €.
- **Eigene Platine:** CM5 118,60 €, Cat-1-bis-Modul 15–25 € (Zielpreis), bestückter
  Träger 45–80 €, Antennen, Netzteil, Gehäuse, Uhr 20–35 €, Dongle Max 42,91 €.
- **Nur Cloud:** Dongle Max 42,91 €, USB-Netzteil oder PoE 8–15 €.

<!-- bild: vergleich -->

## 6. Variante „nur Cloud“

In der Wohnung hängt nur der Dongle Max im Mieter-WLAN. Er baut selbst einen
WireGuard-Tunnel zur Cloud auf (von Sonoff für Zigbee2MQTT dokumentiert). thermoctl und
Zigbee2MQTT laufen für jede Wohnung in der Cloud.

**Vorteile**

- Am wenigsten Hardware: rund 50–60 € je Wohnung, 1–3 W.
- Updates, Backups und Fehlersuche an einer Stelle, kein Rechner in der Wohnung, der
  altern oder voll laufen kann.
- Gerätetausch heißt: Dongle tauschen, Zigbee-Netz aus der Sicherung zurückspielen.

**Nachteile**

- **Nicht ausfallsicher.** Fallen Mieter-WLAN, Internetanschluss, Tunnel oder Cloud aus,
  regelt in der Wohnung niemand mehr. Die Stellantriebe bleiben in ihrer letzten Stellung
  oder fallen auf ihren eigenen Notbetrieb zurück, die W100 bedienen nichts mehr.
- **Widerspricht den Anforderungen.** Kein LTE, Abhängigkeit vom Mieter-WLAN. Zieht der
  Mieter den Router ab oder ändert das Passwort, ist die Heizung blind.
- **Widerspricht dem Grundsatz „kein zweiter Regler“ und „kein Datensammler“.**
  Raumtemperaturen, Sollwerte und Zeitpläne lägen in der Cloud (Spezifikation 1 und 6).
  Fleet müsste dafür ein anderer Dienst werden.
- Zigbee über das Internet ist empfindlich gegen Latenz und Paketverlust. Sonoff
  beschreibt den Weg für den Heimgebrauch, nicht für Betrieb über fremde Anschlüsse.

**Entschieden (Lino, 4.12., Frage FF3177B8):** nicht weiter verfolgen. Auch kein
Laborvergleich.

## 7. LTE-Modul

| Klasse | Beispiel | Daten (theoretisch) | Bauform | Bewertung |
| --- | --- | --- | --- | --- |
| **Cat-4** | SIMCom SIM7600G-H-M.2 | 150/50 Mbit/s | M.2 B-Key, passt ins Board | Für dieses Board und die HMI-BOX vorgesehen (Bestellliste 2.12.). Teurer und im Senden etwas stromhungriger, aber kein Zusatzteil. **Empfehlung.** |
| Cat-1 | SIMCom A7670E | 10/5 Mbit/s | USB-HAT | Günstiger (ca. 36 €), weniger Strom. Für den M.2-Steckplatz ist in den bisherigen Recherchen kein Cat-1-Modul belegt: hieße ein zweites Teil per USB im Kasten. |
| Cat-1 bis | Quectel EG915U | 10/5 Mbit/s | LGA, zum Auflöten | Nur für eine eigene Platine. |
| Cat-M (LTE-M) | Quectel BG95, SIMCom SIM7080G | ca. 0,6/1,1 Mbit/s | verschieden | Gebaut für Batteriesensoren, nicht für Updates: 200 MB brauchen theoretisch rund 45 Minuten, ein Systemupdate mehrere Stunden. LTE-M-Abdeckung im o2-Multi-SIM-Vertrag ungeprüft. **Nein.** |

<!-- bild: lte -->

Was beim Einbau zählt (Spezifikation 23.4):

- **Antenne nach außen.** Der Kasten ist aus Metall. Ohne Außenantenne ist der Empfang
  dort am schlechtesten, wo das Gerät sitzt.
- **Spitzenstrom.** Ein Cat-4-Modul zieht beim Verbindungsaufbau kurz bis etwa 2 A an
  3,8 V. Das HDR-30-12 liefert 24 W, das reicht mit Reserve; gemessen wird auf Karte
  9AB7690F.
- **M.2-Jumper auf 4 V** am Board prüfen, bevor das Modul gesteckt wird (Prüfliste vom
  1.12.).
- **eSIM** nicht im Modul suchen. Das SIM7600 hat keine eingebaute eUICC. Weg zur eSIM ist
  eine eUICC-Karte im Nano-SIM-Halter (Spezifikation 24).

## 8. Datenvolumen je Monat

Die ausführliche Rechnung steht in `thermoctl/docs/konzept-fleet.md`, Abschnitt
„Datenvolumen und Tarif“. Zwei Nachträge aus dem heutigen Code:

- **Lebenszeichen auf dem Befehlskanal alle 15 s:** Fleet hält den Kanal für Befehle offen
  und schickt dazu regelmäßig einen kurzen Ping, rund 5.760 am Tag mit je etwa 150–180 Byte samt Verschlüsselung und Bestätigung, also
  **ca. 26–31 MB im Monat**. Das ist mehr als die 5–20 MB Reserve der Fleet-Rechnung.
- **Heartbeat alle 120 s:** Die Fleet-Rechnung nimmt eine offen gehaltene Verbindung an
  (2–3 kB je Heartbeat). Baut das Gateway die Verbindung jedes Mal neu auf, kommt der
  Verbindungsaufbau mit Zertifikaten dazu (ca. 4–6 kB). Dann sind es **ca.
  130–195 MB statt 43–65 MB** im Monat. Am Muster mit dem Modemzähler messen.

| Anteil | MB je 30 Tage |
| --- | ---: |
| Heartbeat (Verbindung wiederverwendet / jedes Mal neu) | 43–65 / 130–195 |
| Ping auf dem Befehlskanal und Wiederverbindungen | 26–35 |
| WireGuard-Keepalive (falls dauerhafter Tunnel) | 6–9 |
| Fernbedienung durch Mieter und Wartung (Planwert Fleet-Konzept) | 20–100 |
| Betriebsdaten-Backup (täglich, verschlüsselt) | 150+ |
| **Grundlast** | **ca. 245–490** |
| Anwendungsupdate (je Update) | 100–300 |
| Systemupdate RAUC (selten, je Bundle, Planwert) | 500–1.000 |

**Folgerungen:**

- **1 GB je Wohnung und Monat** reicht für Betrieb mit einem Anwendungsupdate. Monate mit
  Systemupdate brauchen bis zu 2 GB.
- Beim **o2-Multi-SIM-Vertrag** (Lino 1.12.: ein Vertrag, höchstens fünf Wohnungen) teilen
  sich die Gateways das Volumen des
  Hauptvertrags: rund **2–4 GB im Monat** mit je einem Anwendungsupdate, in Monaten mit
  Systemupdate mehr. Systemupdates
  daher gestaffelt ausrollen (wie Spezifikation 13 ohnehin vorsieht: eine Wohnung nach der
  anderen) und bevorzugt über das Mieter-WLAN laden, wenn es da ist.
- Größter Hebel ist das Backup, nicht der Heartbeat: Backups nur bei Änderung hochladen
  oder auf WLAN-Zeiten legen spart mehr als jede Protokolländerung.

## 9. Strom, RAM und Speicher

**Strom** (Schätzung, gemessen wird auf Karte 9AB7690F):

| Teil | Leerlauf | Last |
| --- | ---: | ---: |
| CM5 mit Board (12-V-Wandler) | 2,5–3,5 W | bis 8 W |
| SIM7600G-H, eingebucht / Senden | 0,1–0,3 W | 2–3 W, kurz bis 7 W |
| Dongle Max (Zigbee, WLAN des Dongles aus) | 0,3–0,6 W | 1 W |
| Kühler CM5-FAN-3007-B-5V (PWM, temperaturgeregelt) | 0–0,2 W | ca. 1 W |
| Netzteil-Verluste (bei so kleiner Last ca. 80 %) | 0,6–1,1 W | 2–3 W |
| **Summe** | **ca. 3,5–5,7 W** | **Spitze ca. 15–20 W** |

Netzteil und Kühler sind seit 4.12. bestätigt (Frage 4b), die Bilanz rechnet mit genau
diesen Teilen. Für den Kühler nennt Waveshare keine Leistung; das Schwestermodell
CM5-FAN-3007-5V hat 1 W (5 V, 0,2 A), die B-Ausführung dreht schneller, gemessen wird auf
Karte 9AB7690F. Im Winter läuft er im Heizungskasten meist langsam oder steht.

Die Spitze bleibt unter den 24 W des Netzteils. 3,5–5,7 W sind 31–50 kWh im Jahr, bei
0,35 €/kWh rund **11–18 € im Jahr**.

**RAM** (Planwerte, belegter Speicher je Dienst, heutiger Python-Stand, drei Räume):

| Dienst | MiB | Herkunft |
| --- | ---: | --- |
| Betriebssystem und Container-Laufzeit | 200–350 | Schätzung für Raspberry Pi OS Lite ohne Oberfläche |
| thermoctl mit Fleet-Agent und Watchdog | 120–250 | `thermoctl/docs/konzept-rust.md`, Grundbetrieb |
| Zigbee2MQTT und Mosquitto | 110–200 | dort, Differenz der Profile |
| Matter-Bridge | 100–200 | dort, Differenz der Profile |
| **Summe im Betrieb** | **ca. 530–1.000** | |
| Spitze beim Anwendungsupdate (neues Image entpacken) | +100–200 | Schätzung |
| Thread Border Router, nur mit zweitem Stick | +20–50 | Schätzung |
| **Summe mit Spitze und Thread** | **ca. 650–1.250** | |

- **2 GB reichen** mit rund 35–40 % Reserve auch im schlechtesten Fall. Ziel aus dem
  Rust-Konzept: mindestens 25 % Reserve im Lastfall, ohne Auslagerung und ohne verpasste
  Regelzyklen.
- **Der Pi Zero 2 W fällt heraus:** 512 MiB, davon nach Grafikspeicher rund 420–460 MiB
  nutzbar. Das ist weniger als schon der untere Planwert für den Betrieb (530 MiB). Selbst
  ohne Matter-Bridge (430–800 MiB) bräuchte er mit 25 % Reserve über 570 MiB.
- Ein 4-GB-CM5 mit WLAN ist der Ausweg, falls der Lasttest am Muster knapp wird.
  Gemessen wird nach dem Verfahren im Rust-Konzept, Abschnitt „Speichervergleich auf
  kleiner Hardware“ (Karte BAC55EB3).

**eMMC:** 64 GB, Partitionsplan in `konzept-gateway-updates.md` (2 × 256 MiB Boot,
2 × 2 GiB System, Rest Daten, ein Teil bewusst frei). Die Verschleißwerte meldet der Agent
an Fleet, sofern das Modul sie liefert. Das prüft Karte
BAC55EB3.

## 10. Abweichungen von der Spezifikation

Die Spezifikation ist eine Kopie eines lokalen Dokuments und wird hier nicht geändert.
Diese Punkte weichen ab oder sind durch spätere Entscheidungen offen:

| Spezifikation | Stand heute | Quelle |
| --- | --- | --- |
| 19.6: kein A/B für das System, ein misslungenes Systemupdate ist ein Vor-Ort-Termin | Zwei Systemstände (A/B) mit automatischem Rückfall auf dem CM5 | `konzept-gateway-updates.md`, entschieden 2.12. |
| 23.4: mit LTE bleibt WLAN aus | Mieter-WLAN ist Ersatzweg zu Fleet und trägt lokales Matter | Karte 4366C90C, Lino 30.11. |
| 23.4: LTE als Aufsteckmodul auf der Stiftleiste | LTE als M.2-Modul im Board | Bestellung 2.12. |
| 13 und 19.3: das Gerät installiert Sicherheitsupdates selbst | Mit schreibgeschütztem System kommen Systemupdates als fertiges, geprüftes Paket; Fleet nennt nur Version und Prüfsumme, die Bezugsquelle ist im Gerät fest hinterlegt. Das Gerät installiert keine Einzelpakete mehr | Folge aus `konzept-gateway-updates.md`, dort noch nicht ausgesprochen |
| 19.1: ein Rezept für „pi“ und „x86“ | Der A/B-Rückfall nutzt eine Startfunktion, die es nur beim Raspberry Pi gibt; „x86“ bleibt beim alten Modell, die beiden Images laufen auseinander | Folge aus `konzept-gateway-updates.md` |
| 23.1–23.3: Status-LEDs an GPIO 23/24 der 40-Pin-Leiste | Ungeklärt, ob das IO-WIRELESS-BASE die Leiste herausführt und ob LEDs im geschlossenen Gehäuse sichtbar sind | am Muster prüfen (Karte BAC55EB3) |
| 23.4: Ethernet bleibt frei | Ethernet nimmt nichts an, Techniker nur über USB-C (kein „Ethernet-Servicezugang“ mehr wie im alten Konzept); einzige Ausnahme seit 5.12.: die Strecke zum Dongle auf zwei Ports (Abschnitt 14) | Lino 1.12. und 5.12., im System-Image umgesetzt |

**Widerspruch im eigenen Stand:** Lokales Matter über das Mieter-WLAN (Abschnitt 3) geht
mit der heutigen Firewall nicht. Sie verwirft jede eingehende Verbindung außer über
USB-C, also auch die Gerätesuche (mDNS) und Matter im WLAN. Matter im WLAN braucht eine Ausnahme. **Entschieden (Lino, 4.12., Frage
7DECB3D1):** Ausnahme nur für Matter und die Gerätesuche (mDNS), nur im WLAN, nur aus dem
lokalen Netz. Im System-Image umgesetzt (Karte 79C4B820), Sicherheitsprüfung in
Abschnitt 13.

Sollte die lokale Spezifikation nachgezogen werden, sind das die Stellen.

## 11. Offene Entscheidungen

Als Fragen an Lino auf Karte 4366C90C, Empfehlung jeweils zuerst. Fragen 2, 3 und 5 hat
Lino am 4.12. beantwortet, ebenso die Fragen 4b und 6, jeweils mit der Empfehlung. Frage 4
hatte zwei Anliegen; die Bitte, Netzteil und Kühler zu bestätigen, steht seit Fassung 4 als
eigene Frage 4b.

| Frage | Empfehlung | Andere Wege und ihr Nachteil |
| --- | --- | --- |
| **1. LTE-Modul und Zeitpunkt** | SIM7600G-H-M.2 (63,90 €) nachbestellen, sobald der CM5/RAUC-Spike (BAC55EB3) läuft. Passt in das Board, kein Zusatzteil; vorher lohnt das Modem nicht, weil ohne laufendes System nichts zu prüfen ist. | Sofort bestellen: Geld liegt früher fest, Prüfung trotzdem erst nach dem Spike. Cat-1 per USB (A7670E, ca. 36 €): billiger, aber zweites Teil im Kasten. Cat-M: zu langsam für Updates. |
| **2. Variante „nur Cloud“** – entschieden 4.12. | **Gewählt:** nicht weiter verfolgen. Nicht ausfallsicher, ohne LTE, Regelung und Mieterdaten lägen in der Cloud. | Laborvergleich mit dem bestellten Dongle Max: kostet Zeit für eine Variante, die nicht eingesetzt wird. |
| **3. Plattform für die weiteren Wohnungen** – entschieden 4.12. | **Gewählt:** IO-WIRELESS-BASE wie im Muster, Antennenlöcher bohren. Eine Plattform, schon bestellt, günstiger. | CM5-HMI-BOX-A ab der zweiten Wohnung: fertige Antennenlöcher und Clip, ca. 29 € mehr je Wohnung, zweite Gerätedatei im Image. |
| **4. Fehlendes Zubehör für den ersten Aufbau** | Nachbestellen: USB-A-auf-USB-C-Kabel (Flashen), DIN-Clip, 12-V-Leitung mit Aderendhülsen, zusammen ca. 15 €. Ohne Kabel kann der erste Aufbau („CM5 flashen, RAUC A/B“, Karte BAC55EB3) nicht starten. | Vorhandenes nutzen: geht, wenn passende Teile da sind. |
| **4b. Netzteil und Kühler bestätigen** – entschieden 4.12. | **Gewählt:** wie in der Bestellliste, Mean Well HDR-30-12 und Waveshare CM5-FAN-3007-B-5V. Stückliste (Abschnitt 4) und Strombilanz (Abschnitt 9) rechnen damit. | Anderes Netzteil oder anderer Kühler: Modell nennen, Strombilanz und Platz (Abschnitt 2) werden nachgerechnet. |
| **5. Matter im Mieter-WLAN** – entschieden 4.12. | **Gewählt:** Firewall-Ausnahme nur für mDNS (UDP 5353) und Matter (Port 5540), nur auf dem WLAN-Anschluss, nur aus dem lokalen Netz. Umgesetzt auf Karte 79C4B820 (nur UDP), Sicherheitsprüfung in Abschnitt 13. | Kein Matter über das Mieter-WLAN: Firewall bleibt dicht, aber Apple Home und andere Matter-Steuerungen der Mieter sehen das Gateway nicht. |
| **6. Thread im Muster** – entschieden 4.12. | **Gewählt:** Muster nur mit Zigbee aufbauen; den zweiten Dongle Max für Thread erst kaufen, wenn eine Wohnung Thread-Geräte bekommt. Der Pilot ist ohnehin Zigbee (Abschnitt 3). | Zweiten Stick gleich mitbestellen (42,91 €): Thread lässt sich früh am Muster prüfen, kostet aber Geld und Zeit für eine Option. MultiPAN auf dem einen Stick testen: spart den Stick, Firmware experimentell. |

## 12. Nächste Schritte (Pilotkarten)

| Karte | Inhalt |
| --- | --- |
| BAC55EB3 | CM5 flashen, RAUC A/B mit Rückfall, eMMC-Werte und RAM messen |
| EC15624B | Dongle Max als Zigbee-Koordinator, Kanal 25/26, Werks-Hotspot schließen |
| 9AB7690F | 12-V-Hutschiene, Leistung unter Funklast, Verhalten bei Netzausfall, Platz und Lage im Kasten |
| 6F73ACB1 | wM-Bus-Test mit ESP32 LoRa (optional) |
| F89D4434 | Abnahme Update und Rückfall am Muster, vor der ersten Pilotwohnung |

Erst nach diesen Messungen werden Strom, Datenvolumen und RAM in diesem Dokument von
Planwerten auf Messwerte umgestellt.

## 13. Sicherheitsprüfung: Matter und mDNS im Mieter-WLAN (Karte 79C4B820)

Stand 5.12.2026. Geprüft wurde die Ausnahme in `image/common/technician/nftables.conf`
gegen Linos Entscheidung vom 4.12. (Frage 7DECB3D1) und gegen die Sicherheitsgrundsätze
der `CLAUDE.md`. **Ergebnis: vertretbar.** Die Ausnahme öffnet zwei UDP-Ports und die
Multicast-Abfragen des Routers, nur für das Netz, in dem die Mietpartei ohnehin wohnt. Drei Punkte sind erst am Muster
prüfbar (unten „Offen“).

**Was die Regel öffnet.** Die Ausnahme steht in der input-Kette, denn die Matter-Bridge läuft im
Host-Netz. Ein Docker-Bridge-Netz leitet mDNS-Multicast nicht weiter
(`thermoctl/docker/compose.beispiel.yml`).

| Regel | Schnittstelle | Quelle | Ziel |
| --- | --- | --- | --- |
| mDNS, UDP 5353 | nur `wl*` | `tenant_local4` / `tenant_local6` | Gruppe 224.0.0.251 bzw. ff02::fb oder eigene Adresse |
| Matter, UDP 5540 | nur `wl*` | `tenant_local4` / `tenant_local6` | nur eigene Adresse dieser Schnittstelle (`fib daddr . iif type local`), keine Gruppe, kein Broadcast |
| IGMP-Abfragen / MLD-Abfragen (ICMPv6 130) | nur `wl*` | `tenant_local4` / nur fe80::/10 | beantwortet der Kernel, kein Dienst dahinter |

`tenant_local4` umfasst 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 und 169.254.0.0/16,
`tenant_local6` umfasst fe80::/10 (Link-Local) und fc00::/7 (ULA). Alles andere bleibt wie
bisher verworfen: Ethernet (bis auf die Strecke zum Dongle, Abschnitt 14), LTE, TCP (auch
TCP 5540 und jedes TCP auf `wl*`), SSH außerhalb von USB-C und jeder weitere Port. Die forward-Kette bleibt unverändert, neue Verbindungen von `wl*` werden
dort weiter verworfen. IGMP und MLD kamen erst im Kreuzreview dazu, als Voraussetzung für
die Gerätesuche. Viele WLAN-Zugangspunkte leiten Multicast nur an Geräte weiter, die auf
die Abfragen des Routers antworten (Multicast-Snooping). Ohne diese Antworten fiele das
Gateway nach einigen Minuten aus der mDNS-Gruppe, und Apple Home fände es nicht mehr.

**Rücklesen 6.12.: IGMP/MLD bleibt.** Es ist eine Abweichung vom Wortlaut „nur mDNS und
Matter“, aber kein Dienst und kein Port. MLD ist nötig, weil ff02::fb beim Snooping wie jede
andere Gruppe gefiltert wird (RFC 4541, Abschnitt 3; nur ff02::1 ist ausgenommen). Für IPv4
verlangt RFC 4541, 224.0.0.x immer an alle Ports zu geben; die IGMP-Regel ist deshalb nur
die Absicherung gegen Zugangspunkte, die sich nicht daran halten. Enger ginge nur ohne sie.

**Nachweis.** `tests/test_firewall_e2e.py` lädt die ausgelieferte Datei mit dem echten
`nft` in einen eigenen Netz-Namespace (Debian 13, privilegierter Container; CI-Job
`firewall-e2e`). Von `wlan0`, `eth0` und `wwan0` aus schickt der Test je Quelle, Ziel und
Port ein echtes Paket, insgesamt 382 Proben (seit Abschnitt 14 mit der Strecke zum Dongle). Darunter ist je Anschluss eine IGMP- und eine
MLD-Abfrage, auf die das Gateway für die mDNS-Gruppe antworten muss. Jeder der beiden
Durchgänge läuft in frischen Namespaces. Jede Probe läuft zuerst ohne Regelwerk und
muss dort ankommen. Ein „verworfen“ mit Regelwerk liegt damit an der Firewall und nicht am
Testaufbau. `tests/test_image_technician_access.py` hält zusätzlich fest, dass jede
WLAN-Regel nur UDP 5353/5540 nennt und an eine der beiden Quellmengen gebunden ist. Jedes
Netz in den beiden Mengen muss in einem der sechs entschiedenen Bereiche liegen; enger geht,
weiter nicht. Pythons `is_private` reicht dafür nicht, es nennt zum Beispiel 2001::/32
(Teredo, aus dem Internet erreichbar) „privat“.

| Angriffsweg | Antwort der Regel | Beleg |
| --- | --- | --- |
| Internet über Portweiterleitung oder DMZ des Mieter-Routers (IPv4) | Quelle ist öffentlich, also verworfen, auch auf `wl*` | E2E, Quelle 198.51.100.x |
| Internet über eine offene IPv6-Firewall des Mieter-Routers | Globale Quelle, also verworfen | E2E, Quelle 2001:db8::/32 |
| LTE-Netz des Anbieters | Keine Ausnahme, alles verworfen wie bisher | E2E `wwan0` |
| Ethernet-Port im Kasten | Nur die Strecke zum Dongle, siehe Abschnitt 14; jede andere Quelle, jedes andere Ziel und jeder andere Port verworfen | E2E `eth0`, Abschnitt 14 |
| Gerät im Mieter-WLAN auf anderen Ports (thermoctl 8000, SSH 22, TCP 5540) | Verworfen. Mit Host-Netz hängt auch thermoctls Port 8000 am WLAN; die Firewall hält ihn zu | E2E, Port 8000, TCP 22/5540 |
| Broadcast oder Multicast an den Matter-Port | Verworfen: die Ziel-IP muss eine Adresse des Gateways sein, auch wenn der Rahmen an dessen MAC geht (Rücklesen 6.12.) | E2E, Ziele `l2uni-*` |
| Quelle, die der Mieter-Router selbst auf eine lokale Adresse umschreibt (VPN ins Heimnetz, Portweiterleitung mit Quell-NAT) | Kommt durch, wie jedes Gerät im WLAN | Entscheidung der Mietpartei über ihr eigenes Netz |
| Weiterleitung in Container über `wl*` | Verworfen (forward-Kette unverändert) | `test_firewall_blocks_new_inbound_forwarding_from_every_uplink` |
| Reboot, Docker-Neustart, Paket-Update | Eigene Tabelle, eigene Unit wie bisher, `nftables.service` maskiert | `test_firewall_unit_manages_only_its_own_table` |

**Was ein Gerät im Mieter-WLAN jetzt erreicht.** Ein Gerät im WLAN der Mietpartei kann
die Bridge finden und mit ihr sprechen. Das kann ein Gast sein, ein unsicheres
IoT-Gerät oder jemand mit dem WLAN-Passwort. Steuern kann es ohne Kopplung nichts:
Matter koppelt nur mit dem Kopplungscode (PASE). Gekoppelte Steuerungen sprechen nur mit
ihrem Betriebszertifikat (CASE). Die Bridge zeigt nur, was die Mietpartei in ihrer
Wohnung ohnehin bedienen darf. Sie ist kein Weg zu Fleet, zu Schlüsseln oder zu anderen
Wohnungen. Übrig bleibt die Angriffsfläche der Software selbst, also der UDP-Teil der
Bridge und der mDNS-Responder. Das ist der Preis der Entscheidung, und er bleibt auf das
lokale Netz der Mietpartei beschränkt.

**Bewusste Vereinfachungen.**

- **Feste private Bereiche statt des Subnetzes, das DHCP gerade vergibt.** Das
  WLAN-Subnetz ist beim Bau des Images unbekannt und kann sich ändern. Eine Menge, die ein
  NetworkManager-Skript bei jedem Verbindungswechsel nachführt, wäre ein weiteres
  bewegliches Teil an der Sicherheitsgrenze. Die Folge: Ein anderes privates Netz der
  Mietpartei hinter demselben Router (zum Beispiel ein Gast-VLAN mit Routing) erreicht die
  Bridge auch. Das ist immer noch das Netz der Mietpartei und nicht das Internet.
- **Nur UDP.** Matter verlangt UDP. TCP auf 5540 ist in Matter optional und bleibt zu,
  obwohl die Bridge laut thermoctl-Doku auch TCP annimmt. Braucht eine Steuerung TCP,
  ist das eine eigene Entscheidung und kein Nachtrag „nebenbei“.

**Offen (am Muster, Karte BAC55EB3).** Am Muster auch prüfen, dass das Gateway nach mehr als
fünf Minuten im WLAN noch in Apple Home auftaucht (Multicast-Snooping, siehe oben). Manche
Zugangspunkte fragen mit Absender 0.0.0.0; die IGMP-Regel nimmt das nicht an, das zeigt
sich dann genau dort.

1. **Globale IPv6-Adressen.** Wählt eine Steuerung für die Verbindung die globale
   IPv6-Adresse des Gateways, schickt sie von ihrer eigenen globalen Adresse, und die
   Regel verwirft das. Link-Local und ULA gehen. Das lässt sich nur mit Apple Home am Muster
   prüfen. Scheitert die Kopplung daran, ist die nachgeführte Menge (oben) der Weg; das
   wäre eine eigene Entscheidung.
2. **Wer auf 5353 antwortet.** Raspberry Pi OS Lite bringt `avahi-daemon` mit. Er
   antwortet über dieselbe Ausnahme und nennt Hostnamen und Adressen. Am Muster mit
   `ss -lunp 'sport = :5353'` prüfen, wer auf 5353 lauscht. Von einem Laptop im WLAN mit
   `avahi-browse -art` (oder `dns-sd -B` auf dem Mac) prüfen, dass Hostname und
   Bridge-Name keine Mieter- oder Raumnamen tragen.
3. **Bridge im Gateway noch nicht eingeschaltet.** In
   `image/common/agent-compose.yml` läuft thermoctl heute im Projektnetz mit
   `127.0.0.1:8000`. Für Matter braucht es Host-Netz und `THERMOCTL_BIND_HOST=127.0.0.1`
   als zweite Sicherung neben der Firewall. Das gehört auf eine eigene Karte. Die
   Abnahme am Gerät (Kopplung aus Apple Home im WLAN, Portscan von Ethernet und LTE ohne
   Treffer) folgt danach.

## 14. Sicherheitsprüfung: Netzwerkbuchse für den Dongle (Karte 5EEFBAB1)

Stand 13.12.2026. Mit Linos Wahl vom 5.12. (Variante e, Zigbee über Ethernet) ist die
Netzwerkbuchse des Gateways die Strecke zum Sonoff Dongle Max. Die Entscheidung vom 1.12.
(„Ethernet nimmt nichts an“) hat damit genau eine Ausnahme. **Ergebnis: vertretbar,
wenn die Ausnahme so eng bleibt, wie sie in `image/common/technician/nftables.conf` steht.**

**Was die Regel öffnet.** Eine einzige Regel in der input-Kette: TCP 8883 (MQTT-Listener
für die Panels, TLS) und TCP 8443 (Kiosk), nur an die Adresse `172.16.0.1` des Gateways auf der
Strecke, nur von `172.16.0.2` (der Dongle, bei Adressumsetzung auch die Quelle aller Panels) und
von `172.20.0.0/28` (das Panel-Netz, nur wenn der Dongle routet, Messung M4). Nur IPv4,
nur TCP, nur die Schnittstelle `eth0` (nicht `eth*`: ein zweiter USB-Ethernet-Adapter
öffnet dieselbe Tür nicht). Zigbee (TCP 6638 zum Dongle) geht vom Gateway aus und braucht keine
Regel; die Antworten laufen über `ct state established`.

**Was zu bleibt.** Jede andere Quelle auf dem Kabel, auch ein Laptop mit einer Adresse im
Strecken-Bereich `172.16.0.0/16`; jedes andere Ziel, etwa die zweite Adresse des Gateways auf
`eth0`; jeder andere Port (SSH, 8000, 5540); UDP; IPv6 bis auf Nachbarn-Erkennung. Die
forward-Kette bleibt zu: Panels erreichen weder LTE noch das Mieter-WLAN
(„Weiterleitung nach außen je Wohnung“ bleibt später eine eigene Entscheidung mit eigener
Prüfung). Das Gateway vergibt auf der Strecke keine Adressen (kein DHCP-Server), die
Adressen sind fest.

**Restrisiko.** Eine Quelladresse prüft die Regel, kein Gerät. Zwei Wege führen über sie:
(1) Wer am Kasten das Kabel zum Dongle abzieht und die Adresse `172.16.0.2` annimmt (auch per
ARP-Spoofing), und (2) alles, was der Dongle per Funk annimmt: ein kompromittierter Dongle oder
ein Panel-Client trägt bei Adressumsetzung genau die Quelle `172.16.0.2`. Die Regel schützt also
nicht gegen den Funkweg, sondern engt nur das Kabel ein. Gegen beides schützen allein TLS und ein
eigenes Konto je Panel bzw. das Kiosk-Token (Spezifikation, Wand-Panel-Konzept); ohne beides
gibt es auf den zwei Listenern nichts zu holen. **Diese Schutzschichten gibt es noch nicht**
(siehe „Offen“, Punkt 3): Die Listener müssen mit TLS und Konten gebaut werden, bevor das Image
sie freigibt. Der Kabelweg (1) setzt Zugang zum verschlossenen Hutschienenkasten voraus.

Der Zigbee-Pfad (TCP 6638, vom Gateway aus) hat dieselbe Schwäche: Wer die Dongle-Adresse auf dem
Kabel übernimmt, spricht als Dongle mit dem Gateway und kann Funkdaten einspeisen. Die Strecke ist
unverschlüsselt; das ändert diese Regel nicht und ist eine Eigenschaft der Zigbee-over-Ethernet-
Wahl (Variante e), kein neues Risiko dieser Regel. Wer das nicht will, fährt den Dongle über
USB-C (die Rückfallebene). Ebenfalls nicht neu: Antworten der Nachbarn-Erkennung, RA und
DHCP-Antworten (`udp sport 67`/`547`) stehen vor der Regel und gelten auf jedem Link; solange
`eth0` kein festes NetworkManager-Profil hat (Punkt 1), könnte ein DHCP-Server im Kabel die
Route setzen. Das Profil gehört deshalb zu den ersten offenen Punkten. Reverse-Path-Filter
und die Route `172.20.0.0/28` sind in der Probe nicht abgebildet; auf dem Gerät gilt der
Debian-Standard (loose), eine gefälschte Panel-Quelle aus dem Kabel kommt durch die Regel, ihre
Antwort ginge über die Default-Route, nicht zurück ins Kabel: ein Dienst antwortet dem
Fälscher nicht. Eine Bindung an die MAC-Adresse des Dongles wurde nicht gewählt: sie
schützt nicht gegen jemanden mit Zugang zum Kasten und erschwert den Gerätetausch
(Fleet kennt die Dongle-MAC nicht).

**Nachweis.** `tests/test_firewall_e2e.py` schickt echte Pakete von Dongle, Panel und einem
Fremden auf dem Kabel (jeweils TCP und UDP, alle Ports, beide Gateway-Adressen). Ohne
Regelwerk kommt jedes an; mit Regelwerk nur Dongle und Panel auf 8883 und 8443 an `172.16.0.1`.
`tests/test_image_technician_access.py` hält die Form der Regel fest (eine Regel, zwei Ports,
Quellmenge nicht weiter als die beiden Bereiche, kein IPv6, kein `en*`, kein `eth*`). Die
Probe prüft die Ränder des Panel-Netzes (`.15` drin, `.16` und `172.20.1.5` draußen).

**Offen, bewusst nicht in diesem Schritt.**
1. `eth0` mit `172.16.0.1/16` fest einrichten (NetworkManager-Profil) und Dockers Adresspool aus
   `172.16.0.0/12` herausnehmen; ohne das steht die Regel, aber die Buchse hat keine Adresse.
2. Lokaler DNS auf der Strecke (Spezifikation 19.3). Die Regel für UDP/TCP 53 kommt mit diesem
   Dienst und seiner eigenen Prüfung, nicht vorher.
3. Die zwei Listener selbst (MQTT mit TLS, Kiosk) gibt es in thermoctl noch nicht; solange hört
   auf 8883 und 8443 nichts, und die Regel öffnet damit nichts.
4. Auf x86-Geräten heißt die Buchse `enp…`: die Regel gilt nur für `eth0`, dort bleibt die
   Strecke zu (sicherer Ausfall). Das Image ist zunächst nur für den Pi gedacht.

## Quellen

- Bestellliste und Abgleich vom 2.12.: `orchestrator/runtime/thermoctl-gateway-bestellliste-20261202.xlsx`
  und `…-abgleich.md`; PDF-Fassungen an Karte 4366C90C (v1–v3 vom 1.12.).
- [Waveshare CM5-IO-WIRELESS-BASE](https://www.waveshare.com/cm5-io-wireless-base.htm)
- [Raspberry Pi Compute Module 5](https://www.raspberrypi.com/products/compute-module-5/)
- [SIMCom A7670X](https://cn.simcom.com/product/A7670X.html),
  [Quectel EG915U](https://www.quectel.com/product/lte-cat-1-bis-eg915u-series/),
  [Quectel BG95](https://developer.quectel.com/en/wp-content/uploads/sites/2/2024/11/Quectel_BG95_Series_LPWA_Specification_V2.0.pdf)
- [SONOFF Dongle-M](https://dongle.sonoff.tech/guide/dongle-m/donglem-getting-started/),
  [SONOFF Dongle-M über WireGuard](https://dongle.sonoff.tech/guide/dongle-m/wireguard/)
- [Aqara W100](https://eu.aqara.com/de-eu/products/aqara-klimasensor-w100),
  [Zigbee2MQTT W100](https://www.zigbee2mqtt.io/devices/TH-S04D.html)
- [Seeed reComputer R1026-10](https://files.seeedstudio.com/Bazaar/product_pdf/100016292.pdf),
  [Seeed reComputer R1000, Maße](https://wiki.seeedstudio.com/recomputer_r/)
- [Waveshare CM5-HMI-BOX-A, Maße](https://www.waveshare.com/CM5-HMI-BOX-A.htm),
  [Waveshare CM5-IO-WIRELESS-BASE, Anschlüsse](https://docs.waveshare.com/CM5-IO-WIRELESS-BASE)
- [Mean Well HDR-30, Datenblatt (35 × 90 × 54,5 mm)](https://www.meanwell.com/Upload/PDF/HDR-30/HDR-30-SPEC.PDF)
- [SONOFF Dongle-M, Hardware (169 × 32,5 × 22 mm)](https://dongle.sonoff.tech/guide/dongle-m/hardware-specification-dongle-m/),
  [SONOFF Dongle-M als Thread-RCP](https://dongle.sonoff.tech/guide/dongle-m/connecting-to-home-assistant-via-otbr-appformerly-add-on-2/)
- RAM-Profile und Thread-Weg: `thermoctl/docs/konzept-rust.md`, Abschnitte „Matter over
  Thread mit dem Dongle Max“ und „Speichervergleich auf kleiner Hardware“.
- Fundstellen im Code (für Entwickler): Ping-Takt `protocol/commands.py`,
  Fleet-Adressen `agent/endpoints.py`, Verschleißwerte `agent/storage_wear.py`,
  Firewall `image/common/technician/nftables.conf`.
- Fotos im PDF: Produktbilder aus der Bestellliste vom 2.12. (Händlerbilder) und von
  SONOFF; nur im PDF, nicht im Repository.
