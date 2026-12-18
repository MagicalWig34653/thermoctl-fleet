# Fleet: Abläufe aus Nutzersicht, Stand 18.12.2026 (Karte 1637342F)

Am lokal laufenden Fleet (Stand `b218b14`) mit einer **simulierten** Basisstation durchgespielt: echte
Registrierungs- und Befehlskanal-Funktionen des Agenten, Herzschläge aus `tools/sim`. Keine echte Hardware,
kein echter Mailserver. Übersicht mit Bildern: [`ablaeufe.pdf`](ablaeufe.pdf).

## Ergebnis

| Ablauf | Stand | Was geht | Was nicht |
|---|---|---|---|
| 1 Gerät aufnehmen | geht | Liegenschaft, Wohnung, Gerät, Code, Bestätigung; falscher Code wird abgelehnt; erste Meldung kommt an | Fehlen Adresse/Fingerabdruck, verweist die Seite auf ein Skript statt auf „Einstellungen“ (Karte 5) |
| 2 Konfigurieren | geht halb | Einstellungen speichern; „Sofort melden“ und „Agent neu starten“ mit Verlauf | Keine Testmail; Liegenschaft nicht änderbar (Karten 2, 4) |
| 3 Update | geht halb | Sollzustand setzen, Rollout anlegen, Ablehnung und Ergebnis werden angezeigt | Am echten Gerät ist die Ausführung abgeschaltet; „erfolgreich“ kam nur vom Simulator (Karte 8) |
| 4 Ausfall | geht halb | Störung, Alarm nach 6 Min., Aufgaben, Hinweis beim Befehl, Entwarnung, Lücke im Verlauf | Gescheiterte Alarm-Mail unsichtbar; kein Stummschalten; nur 2 von 9 Alarmregeln (Karten 2, 3, 6) |
| 5 Entfernen | geht halb | Gerät ausbauen (Token gesperrt), außer Dienst nehmen, Mieterwechsel | Stillgelegte Wohnung alarmiert weiter; Wohnung/Liegenschaft nicht entfernbar (Karten 1, 4) |

Nicht durchgespielt: Sicherung/Wiederherstellung, Log-Abruf und Diagnosepaket (im Simulator nicht nachgebaut),
externe Instanzen, Wartungszugang, Benutzer und Rollen.

## Baukarten

### Karte 1 (hoch, Fehler): Ausgebaute oder „Außer Betrieb“ gesetzte Wohnung darf nicht mehr alarmieren
- Beobachtet: Gerät ausgebaut, Wohnung „Außer Betrieb“; 7 Min. später neuer Alarm „Meldet sich nicht“ samt
  Mailversuch. Sie zählt weiter in „Erreichbar“, Aufgaben und Listen. Ein Mieterwechsel macht daraus die
  Daueraufgabe „Noch nie gemeldet“.
- Ursache: `fleet/alarms.py::check_absence_alarms` läuft über alle Wohnungen, ohne Zustand und Zuordnung.
- Fertig, wenn: ohne offene Zuordnung oder „Außer Betrieb“ kein neuer Alarm, offene werden beendet, keine
  Aufgabe und kein Zähler; Test zuerst rot.

### Karte 2 (hoch): Alarm-Mail prüfen können und Fehlschlag zeigen
- Beobachtet: Versand scheitert (Server nicht erreichbar), die Oberfläche zeigt nur „offen“; der Fehler steht
  allein im Server-Log. Der Vermieter glaubt, er würde benachrichtigt.
- Fertig, wenn: „Testnachricht senden“ in den Einstellungen mit Klartext-Ergebnis; ein nicht zugestellter Alarm
  ist am Alarm und in der Übersicht sichtbar.

### Karte 3 (hoch): Die übrigen 7 Alarmregeln aus Abschnitt 8
- Heute nur „meldet sich nicht“ und „thermoctl antwortet nicht“. Regelung steht, Störung offen > 2 h, Batterie,
  Signal, Versionsabstand, Platte voll und Uhrabweichung schicken keine Nachricht (bekannt, `docs/STATUS.md`).
- Fertig, wenn: je Regel Alarm und Entwarnung; „Regelung steht“ (hoch) zuerst.

### Karte 4 (mittel): Liegenschaft bearbeiten, leere Wohnung und Liegenschaft entfernen
- Es gibt nur „anlegen“ und bei Wohnungen „bearbeiten“. Ein Tippfehler in Adresse oder ein Testeintrag bleibt.
- Zuerst klären (Lino): wirklich löschen oder nur ausblenden (Audit-Log und Sicherungen bleiben).

### Karte 5 (mittel): Technikjargon aus der Oberfläche
- „Gerät vorbereiten“ ohne Einstellungen: nennt `FLEET_PUBLIC_URL` und `deploy/swarm/settings.sh`, obwohl es die
  Felder unter „Einstellungen“ gibt.
- Zigbee-Kasten der Wohnung: Umgebungsvariable und Pfade; behauptet auch während des Ausfalls „meldet sich“.
- Update-Hinweise: „Fail-closed Vorprüfung des Agenten“, „Technischer Hinweis (Agent)“.

### Karte 6 (mittel): Alarm stummschalten („bis morgen früh“)
- Abschnitt 8 verlangt es; gespeichert werden kann es schon, eine Bedienung fehlt.

### Karte 7 (niedrig): Kleinigkeiten
- Erfolgsmeldung nach Zuordnung und Rollout-Seiten zeigen die Kennung `wohnung-3b` statt „3. OG links“.
- „Falscher Bestätigungscode“ ist normaler Text, nicht als Fehler erkennbar.
- „Basisstationen im Lager“ listet auch „Außer Dienst“.

### Karte 8 (mittel, blockiert): Update am echten Gerät
- Bekannt: wartet auf die Gesundheits-/Außentemperatur-Schnittstelle von thermoctl; bis dahin lehnt der Agent ab.
