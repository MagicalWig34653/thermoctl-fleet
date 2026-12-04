# Konzept: Wohnungs-Gateway (Hardware)

Stand 4.12.2026, Karte 4366C90C. Reines Konzept: nichts gebaut, nichts bestellt,
nichts gemessen. Die Zahlen zu Strom, Datenvolumen und Speicher sind Planwerte, bis die
Pilotkarten sie am Muster messen.

Dieses Dokument fasst den Stand nach der Bestellung vom 2.12. zusammen. Es ersetzt
`thermoctl/docs/konzept-hardware.md` (Stand 30.11., damals noch CM4 mit Cat-1-HAT). Das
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

Rund **350 € je Wohnung** ohne Raumgeräte und SIM-Tarif (Abschnitt 4). Dazu je Raum ein
W100 (39,99 €). Das Gerät sitzt auf der Hutschiene im Sicherungs- oder Heizungskasten
und zieht geschätzt 4–6 W.

Warum diese Wahl:

- **Ein Gerät, eine Versorgung.** Board, CM5, LTE-Modul und SIM-Halter sitzen in einem
  Gehäuse. Kein zweiter USB-Kasten für das Modem, kein LTE-Router (Spezifikation 23.4).
- **Läuft auf dem vorhandenen Image.** Das CM5 gehört zur Pi-5-Familie, das Image „pi“
  (Spezifikation 19.1) deckt es ab. Keine dritte Wartungskette.
- **eMMC statt SD-Karte, 64 GB** für A/B-Systemupdates mit Reserve
  (`konzept-gateway-updates.md`, entschieden 2.12.).
- **WLAN eingebaut.** Nur das CM5102064 hat WLAN zum Preis eines CM4 mit WLAN. Das WLAN
  ist der Ersatzweg zu Fleet und der Weg zu lokalem Matter.
- **Bis fünf Wohnungen lohnt sich nichts Eigenes.** Eine eigene Platine kostet Entwicklung,
  Muster und Prüfung, die sich erst bei deutlich größerer Stückzahl verteilen.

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

- **Regelung lokal.** thermoctl, Zigbee2MQTT und die Matter-Bridge laufen auf dem
  Gateway. Fleet sieht nur den Heartbeat (Spezifikation 5 und 6).
- **Wege nach außen.** LTE ist der Standardweg. Fällt er aus und ist ein Mieter-WLAN mit
  Internet eingetragen, wechselt der Agent dorthin (`agent/endpoints.py`, Hauptweg und
  Ersatzweg). Ohne beides regelt das Gateway weiter und holt den Heartbeat nach (bis
  8 Stunden, Spezifikation 5).
- **Techniker-Zugang** nur über USB-C (Netz und Konsole als USB-Gadget), der
  Ethernet-Port nimmt nichts an. Entschieden am 1.12., umgesetzt in
  `image/common/technician/`.
- **Antennen nach außen.** Das ABS-Gehäuse des IO-WIRELESS-BASE hat keine
  Antennenlöcher. Zwei Löcher mit 6,5 mm an einer Schmalseite, ca. 25 mm Abstand. Im
  Metallkasten schirmt das Gehäuse ab: Antenne durch die Kastenwand oder mit Magnetfuß
  außen (Tausch WS-21371 mit Delock 88814, falls das Signal zu schwach ist).

## 4. Stückliste je Wohnung

Preise brutto aus der Bestellliste vom 2.12. (Listenpreise, keine Rechnungsbeträge).

| Teil | Zweck | Preis | Stand |
| --- | --- | ---: | --- |
| Raspberry Pi CM5102064 (2 GB, 64 GB eMMC, WLAN/BT) | Rechner | 118,60 € | bestellt |
| Waveshare CM5-IO-WIRELESS-BASE (Board, Hutschienengehäuse) | Träger, M.2, SIM, USB | 69,99 € | bestellt (Amazon) |
| CM5-FAN-3007-B-5V (aktiver Kühler) | Kühlung im Sommer | 14,99 € | bestellt, Modell bestätigen |
| Sonoff Dongle Max (Dongle-M, EFR32MG24) | Zigbee-Koordinator | 42,91 € | bestellt |
| Waveshare WS-18574 | LTE-Antenne, SMA | 4,90 € | bestellt |
| Raspberry Pi Antennenkit RPICM4-A | WLAN-Antenne, SMA | 5,45 € | bestellt |
| VARTA CR1220 | Uhr bei Stromausfall | 1,25 € | bestellt |
| Mean Well HDR-30-12 (12 V, 30 W) | Versorgung | 11,34 € | bestellt, Modell bestätigen |
| **Zwischensumme bestellt** | | **269,43 €** | |
| SIMCom SIM7600G-H-M.2 | LTE Cat-4 | 63,90 € | zurückgestellt (Frage 1) |
| USB-A auf USB-C, 2 m | Flashen, Dongle-Kabel | 2,80 € | fehlt (Frage 4) |
| KKSB DIN-Schienenclip 35 mm | Gehäuse auf Hutschiene | 4,50 € | fehlt (Frage 4) |
| 12-V-Leitung, Aderendhülsen, Zugentlastung | Verdrahtung | ca. 8,00 € | fehlt (Frage 4) |
| **Summe Gateway** | | **ca. 348,63 €** | ohne Versand |
| o2-Multi-SIM (physisch) | Mobilfunk | im Vertrag | Lino 1.12. |
| Aqara W100 je Raum | Messen und Bedienen | 39,99 € | vorhanden |

Nicht in der Summe, weil optional oder später:

- **Zweiter USB-WLAN-Stick** (ALFA AWUS036ACM, 50,19 €) für einen eigenen Access Point
  der Wand-Panels. Lino bestellt ihn nach, sobald sich die Hardware bewährt hat.
- **wM-Bus** für Wasserzähler nur optional per USB-Stick. Der Test läuft mit dem
  Meshnology ESP32 LoRa V4 (Karte 6F73ACB1).
- **eUICC-Karte** sysmoEUICC1-C2G (23,80 €) für eSIM. Vorgemerkt, erst wenn ein
  Profilwechsel aus der Ferne gebraucht wird (Spezifikation 24).

## 5. Kandidaten im Vergleich

Strom: geschätzte Dauerleistung an der Steckdose mit Funk, ohne Stellantriebe. Preise:
Gateway ohne Raumgeräte und Tarif.

| Kandidat | RAM / Speicher | LTE | Preis | Strom | Urteil |
| --- | --- | --- | ---: | ---: | --- |
| **CM5 + IO-WIRELESS-BASE** (Empfehlung) | 2 GB / 64 GB eMMC | M.2 im Board (Cat-4) | ca. 349 € | 4–6 W | Ein Gehäuse, Hutschiene, M.2 und SIM eingebaut. Antennenlöcher selbst bohren. |
| CM5 + CM5-HMI-BOX-A | 2 GB / 64 GB eMMC | M.2 im Gehäuse (Cat-4) | ca. 378 € | 4–6 W | Zwei fertige Antennendurchführungen, Clip dabei, Alu-Passivkühlung, Superkondensator. Rechnung: Box 113,99 € und RTC-Akku 5,70 € statt Board, Kühler, CR1220 und Clip. Gute Alternative für die Serie (Frage 3). |
| CM4 + Carrier + Cat-1-HAT (Plan vom 30.11.) | 2 GB / 16 GB eMMC | A7670E per USB | 232–247 € (ohne WLAN-Aufpreis) | 3–6 W | 16 GB zu knapp für A/B, CM4 mit WLAN teurer als CM5 mit WLAN, Modem als zweites Teil. Überholt. |
| Pi Zero 2 W | 512 MB / microSD | A7670E per USB, OTG-Hub | 133–158 € | 2–4 W | Kein eMMC, kein A/B, zu wenig RAM für z2m, Matter und thermoctl zusammen. Nein. |
| Fertiges Industriegateway (Seeed reComputer R1026-10) | 4 GB / 64 GB eMMC | EC25 mini-PCIe nachrüsten | 464–504 € | 4–9 W | Robust, Hutschiene, aber teurer und LTE muss trotzdem nachgerüstet werden. |
| Sixfab ALPON X4 | CM4/CM5-basiert | eingebaut | ca. 640 $ | mehr | Fertig mit LTE, aber Preis und Strom zu hoch für fünf Wohnungen. |
| Eigene Platine mit CM5 | wie CM5 | Cat-1-bis-Modul (z. B. EG915U) | ca. 220–280 € plus Entwicklung | 3–6 W | Erst ab größerer Stückzahl. Muster, Prüfung, Ersatzteile und Pflege fallen allein an. |
| **Nur Cloud** (Dongle Max im Mieter-WLAN) | Regelung in der Cloud | keins | 51–58 € plus Cloudbetrieb | 1–3 W | Nicht ausfallsicher, siehe Abschnitt 6. |

Das CM5 läuft wie das CM4 mit 64-Bit-Raspberry-Pi-OS. Die Wahl zwischen
IO-WIRELESS-BASE und HMI-BOX-A ändert am Image nichts.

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

**Urteil:** nicht für Mietwohnungen. Höchstens als Laborvergleich mit dem bestellten
Dongle Max (Frage 2).

## 7. LTE-Modul

| Klasse | Beispiel | Daten (theoretisch) | Bauform | Bewertung |
| --- | --- | --- | --- | --- |
| **Cat-4** | SIMCom SIM7600G-H-M.2 | 150/50 Mbit/s | M.2 B-Key, passt ins Board | Für dieses Board und die HMI-BOX vorgesehen (Bestellliste 2.12.). Teurer und im Senden etwas stromhungriger, aber kein Zusatzteil. **Empfehlung.** |
| Cat-1 | SIMCom A7670E | 10/5 Mbit/s | USB-HAT | Günstiger (ca. 36 €), weniger Strom. Für den M.2-Steckplatz ist in den bisherigen Recherchen kein Cat-1-Modul belegt: hieße ein zweites Teil per USB im Kasten. |
| Cat-1 bis | Quectel EG915U | 10/5 Mbit/s | LGA, zum Auflöten | Nur für eine eigene Platine. |
| Cat-M (LTE-M) | Quectel BG95, SIMCom SIM7080G | ca. 0,6/1,1 Mbit/s | verschieden | Gebaut für Batteriesensoren, nicht für Updates: 200 MB brauchen theoretisch rund 45 Minuten, ein Systemupdate mehrere Stunden. LTE-M-Abdeckung im o2-Multi-SIM-Vertrag ungeprüft. **Nein.** |

Was beim Einbau zählt (Spezifikation 23.4):

- **Antenne nach außen.** Der Kasten ist aus Metall. Ohne Außenantenne ist der Empfang
  dort am schlechtesten, wo das Gerät sitzt.
- **Spitzenstrom.** Ein Cat-4-Modul zieht beim Verbindungsaufbau kurz bis etwa 2 A an
  3,8 V. Das HDR-30-12 liefert 30 W, das reicht mit Reserve; gemessen wird auf Karte
  9AB7690F.
- **M.2-Jumper auf 4 V** am Board prüfen, bevor das Modul gesteckt wird (Prüfliste vom
  1.12.).
- **eSIM** nicht im Modul suchen. Das SIM7600 hat keine eingebaute eUICC. Weg zur eSIM ist
  eine eUICC-Karte im Nano-SIM-Halter (Spezifikation 24).

## 8. Datenvolumen je Monat

Die ausführliche Rechnung steht in `thermoctl/docs/konzept-fleet.md`, Abschnitt
„Datenvolumen und Tarif“. Zwei Nachträge aus dem heutigen Code:

- **SSE-Ping alle 15 s** (`protocol/commands.py`, `COMMANDS_SSE_PING_INTERVAL_S`): rund
  5.760 Pings am Tag mit je etwa 100–150 Byte samt TCP-Bestätigung, also **ca.
  17–26 MB im Monat**. Das ist mehr als die 5–20 MB Reserve der Fleet-Rechnung.
- **Heartbeat alle 120 s:** Die Fleet-Rechnung nimmt eine wiederverwendete Verbindung an
  (2–3 kB je Heartbeat). Schließt der Server die Verbindung zwischen zwei Heartbeats, kommt
  jedes Mal ein TLS-Handshake mit Zertifikatskette dazu (ca. 4–6 kB). Dann sind es **ca.
  130–190 MB statt 43–65 MB** im Monat. Am Muster mit dem Modemzähler messen.

| Anteil | MB je 30 Tage |
| --- | ---: |
| Heartbeat (Verbindung wiederverwendet / jedes Mal neu) | 43–65 / 130–190 |
| SSE-Ping und Wiederverbindungen | 20–30 |
| WireGuard-Keepalive (falls dauerhafter Tunnel) | 6–9 |
| Fernwartung (Shell, MCP, Diagnose) | 20–100 |
| Betriebsdaten-Backup (täglich, verschlüsselt) | 150+ |
| **Grundlast** | **ca. 240–480** |
| Anwendungsupdate (je Update) | 100–300 |
| Systemupdate RAUC (selten, je Bundle, Planwert) | 500–1.000 |

**Folgerungen:**

- **1 GB je Wohnung und Monat** reicht für Betrieb mit einem Anwendungsupdate. Monate mit
  Systemupdate brauchen bis zu 2 GB.
- Beim **o2-Multi-SIM-Vertrag** teilen sich bis zu fünf Gateways das Volumen des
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
| Netzteil-Verluste (ca. 85–88 %) | 0,5–0,8 W | 1,5 W |
| **Summe** | **ca. 4–6 W** | **Spitze ca. 12–15 W** |

4–6 W sind 35–53 kWh im Jahr, bei 0,35 €/kWh rund **12–18 € im Jahr**.

**RAM:** 2 GB. thermoctl, Zigbee2MQTT, Matter-Bridge, Agent und Watchdog passen nach den
bisherigen Planwerten hinein. Messung nach `thermoctl/docs/konzept-rust.md`, Abschnitt
„Speichervergleich auf kleiner Hardware“. Ein 4-GB-CM5 mit WLAN ist der Ausweg, falls der
Lasttest knapp wird.

**eMMC:** 64 GB, Partitionsplan in `konzept-gateway-updates.md` (2 × 256 MiB Boot,
2 × 2 GiB System, Rest Daten, ein Teil bewusst frei). Die Verschleißwerte meldet der Agent
an Fleet (`agent/storage_wear.py`), sofern das Modul sie liefert. Das prüft Karte
BAC55EB3.

## 10. Abweichungen von der Spezifikation

Die Spezifikation ist eine Kopie eines lokalen Dokuments und wird hier nicht geändert.
Diese Punkte weichen ab, jeweils mit Linos späterer Entscheidung:

| Spezifikation | Stand heute | Quelle |
| --- | --- | --- |
| 19.6: kein A/B für das System, Fehlschlag bei `apt` ist ein Vor-Ort-Termin | RAUC A/B mit Rückfall auf dem CM5 | `konzept-gateway-updates.md`, entschieden 2.12. |
| 23.4: mit LTE bleibt WLAN aus | Mieter-WLAN ist Ersatzweg zu Fleet und trägt lokales Matter | Karte 4366C90C, Lino 30.11. |
| 23.4: LTE als Aufsteckmodul auf der Stiftleiste | LTE als M.2-Modul im Board | Bestellung 2.12. |

Sollte die lokale Spezifikation nachgezogen werden, sind das die Stellen.

## 11. Offene Entscheidungen

Als Fragen an Lino auf Karte 4366C90C, Empfehlung jeweils zuerst:

1. **LTE-Modul und Zeitpunkt.** SIM7600G-H-M.2 nachbestellen, sobald der CM5/RAUC-Spike
   läuft (Empfehlung) – oder sofort, oder Cat-1 per USB, oder Cat-M.
2. **Variante „nur Cloud“.** Nicht weiter verfolgen (Empfehlung) – oder als Laborvergleich
   mit dem bestellten Dongle Max.
3. **Plattform für die weiteren Wohnungen.** IO-WIRELESS-BASE wie im Muster, Löcher bohren
   (Empfehlung) – oder ab der zweiten Wohnung CM5-HMI-BOX-A (ca. 29 € mehr).
4. **Fehlendes Zubehör für den ersten Aufbau.** USB-A-auf-USB-C-Kabel, DIN-Clip und
   12-V-Kleinteile nachbestellen (Empfehlung) – oder Vorhandenes nutzen. Dazu bitte das
   bestellte Netzteil- und Kühlermodell nennen.

## 12. Nächste Schritte (Pilotkarten)

| Karte | Inhalt |
| --- | --- |
| BAC55EB3 | CM5 flashen, RAUC A/B mit `tryboot`, Rückfall und eMMC-Werte messen |
| EC15624B | Dongle Max als Zigbee-Koordinator, Kanal 25/26, Werks-Hotspot schließen |
| 9AB7690F | 12-V-Hutschiene, Leistung unter Funklast, Verhalten bei Netzausfall |
| 6F73ACB1 | wM-Bus-Test mit ESP32 LoRa (optional) |
| F89D4434 | Abnahme Update und Rückfall am Muster, vor der ersten Pilotwohnung |

Erst nach diesen Messungen werden Strom, Datenvolumen und RAM in diesem Dokument von
Planwerten auf Messwerte umgestellt.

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
- [Seeed reComputer R1026-10](https://files.seeedstudio.com/Bazaar/product_pdf/100016292.pdf)
