# Fleet: Abläufe aus Nutzersicht, Stand 19.12.2026 (Karte 1637342F)

Am lokal laufenden Fleet (Stand `b218b14`) mit einer **simulierten** Basisstation durchgespielt, am 18.12. und
ein zweites Mal am 19.12.: echte Registrierungs- und Befehlskanal-Funktionen des Agenten, Herzschläge aus
`tools/sim`. Keine echte Hardware, kein echter Mailserver. Übersicht mit Bildern: [`ablaeufe.pdf`](ablaeufe.pdf).

## Ergebnis

| Ablauf | Stand | Was geht | Was nicht |
|---|---|---|---|
| 1 Gerät aufnehmen | geht | Liegenschaft, Wohnung, Gerät, Code, Bestätigung; falscher Code wird abgelehnt; erste Meldung kommt an | Erreichbarkeit zeigt nach einer Meldung 3 Tage grün; Seiten verweisen auf Skript und Gerätepfad (Karten 6, 7) |
| 2 Konfigurieren | geht halb | Einstellungen speichern; „Sofort melden“ und „Agent neu starten“ mit Verlauf | Keine Testmail; Liegenschaft nicht änderbar (Karten 3, 5) |
| 3 Update | geht halb | Sollzustand setzen, Rollout anlegen; Rollout läuft und wartet aufs Gerät (Ablehnung und Ergebnis: 18.12.) | Ohne gespeicherten Sollzustand: Rohfehlerseite; am echten Gerät abgeschaltet; „erfolgreich“ kam nur vom Simulator (Karten 2, 10) |
| 4 Ausfall | geht halb | Störung, Alarm nach 6 Min., Aufgaben, Hinweis beim Befehl, Entwarnung, Lücke im Verlauf | Gescheiterte Alarm-Mail unsichtbar; kein Stummschalten; nur 2 von 9 Alarmregeln (Karten 3, 4, 8) |
| 5 Entfernen | geht halb | Gerät ausbauen (Token gesperrt), außer Betrieb nehmen, Mieterwechsel | Stillgelegte Wohnung alarmiert weiter; Wohnung/Liegenschaft nicht entfernbar (Karten 1, 5) |

Nicht durchgespielt: Sicherung/Wiederherstellung, Log-Abruf und Diagnosepaket (im Simulator nicht nachgebaut),
externe Instanzen, Wartungszugang, Benutzer und Rollen.

## Baukarten nach Vorrang

Alle Karten liegen auf dem Board (Projekt thermoctl), die Kennung steht in der Überschrift.

### Karte 1 (hoch, Fehler, BB17D150): Ausgebaute oder „Außer Betrieb“ gesetzte Wohnung darf nicht mehr alarmieren
- Beobachtet: Gerät ausgebaut, Wohnung „Außer Betrieb“; 7 Min. später neuer Alarm „Meldet sich nicht“ samt
  Mailversuch. Sie zählt weiter in „Erreichbar“, Aufgaben und Listen. Übersicht und Wohnungsseite sagen nirgends,
  dass sie außer Betrieb ist. Ein Mieterwechsel macht daraus die Daueraufgabe „Noch nie gemeldet“.
- Ursache: `fleet/alarms.py::check_absence_alarms` läuft über alle Wohnungen, ohne Zustand und Zuordnung.
- Fertig, wenn: ohne offene Zuordnung oder „Außer Betrieb“ kein neuer Alarm, offene werden beendet, keine
  Aufgabe und kein Zähler; Test zuerst rot.

### Karte 2 (hoch, Fehler, E6815845): Update-Start ohne gespeicherten Sollzustand endet auf einer Rohfehlerseite
- Beobachtet: neue Wohnung, „Rollout starten“ → weiße Seite mit englischem JSON-Text.
- Fertig, wenn: die Prüfseite bleibt stehen, sagt auf Deutsch, was fehlt, und verlinkt den Sollzustand.

### Karte 3 (hoch, B1C6A570): Alarm-Mail prüfen können und Fehlschlag zeigen
- Beobachtet: Versand scheitert (Server nicht erreichbar), die Oberfläche zeigt nur „offen“; der Fehler steht
  allein im Server-Log. Der Vermieter glaubt, er würde benachrichtigt.
- Fertig, wenn: „Testnachricht senden“ in den Einstellungen mit Klartext-Ergebnis; ein nicht zugestellter Alarm
  ist am Alarm und in der Übersicht sichtbar.

### Karte 4 (hoch, B6895EC3): Die übrigen 7 Alarmregeln aus Abschnitt 8
- Heute nur „meldet sich nicht“ und „thermoctl antwortet nicht“. Regelung steht, Störung offen > 2 h, Batterie,
  Signal, Versionsabstand, Platte voll und Uhrabweichung schicken keine Nachricht (bekannt, `docs/STATUS.md`).
- Fertig, wenn: je Regel Alarm und Entwarnung; „Regelung steht“ (hoch) zuerst.

### Karte 5 (mittel, BC234E56): Liegenschaft bearbeiten, leere Wohnung und Liegenschaft entfernen
- Es gibt nur „anlegen“ und bei Wohnungen „bearbeiten“. Ein Tippfehler in Adresse oder ein Testeintrag bleibt.
- Zuerst klären (Lino): wirklich löschen oder nur ausblenden (Audit-Log und Sicherungen bleiben).

### Karte 6 (mittel, Fehler, 4A0358DE): Erreichbarkeitsbalken zeigt Zeiten ohne Daten als erreichbar
- Beobachtet: eine einzige Meldung vor weniger als 1 Min., der Balken ist über „Jetzt … vor 3 Tagen“ voll grün.
- Ursache: `fleet/ui_apartment.py` verteilt die Balkenbreite nur über die Zeit mit Daten.
- Fertig, wenn: die Zeit ohne Daten ist sichtbar „keine Daten“, nicht grün.

### Karte 7 (mittel, 002C3792): Technikjargon aus der Oberfläche
- „Gerät vorbereiten“ ohne Einstellungen: nennt `FLEET_PUBLIC_URL` und `deploy/swarm/settings.sh`, obwohl es die
  Felder unter „Einstellungen“ gibt.
- Bestätigungscode: nennt den Gerätepfad `/var/lib/thermoctl-agent/registration_status`.
- Zigbee-Kasten der Wohnung: Umgebungsvariable und Pfade; behauptet auch während des Ausfalls „meldet sich“.
- Update-Hinweise: „Fail-closed Vorprüfung des Agenten“, „Technischer Hinweis (Agent)“.
- „Wohnung bearbeiten“: „Pilotbetrieb (schaltet den Agent-Befehl "open_access" frei)“.

### Karte 8 (mittel, D242BBAA): Alarm stummschalten („bis morgen früh“)
- Abschnitt 8 verlangt es; gespeichert werden kann es schon, eine Bedienung fehlt.
- Schon als eigene Karte offen (bauen oder Reste entfernen, wartet auf Lino); keine zweite angelegt.

### Karte 9 (niedrig, DAAB0A00): Kleinigkeiten
- Erfolgsmeldung nach Zuordnung und Rollout-Seiten zeigen die Kennung `wohnung-3b` statt „3. OG links“.
- „Falscher Bestätigungscode“ ist normaler Text, nicht als Fehler erkennbar.
- „Basisstationen im Lager“ listet auch „Außer Dienst“.
- Adresse eines unbekannten Rollouts zeigt eine leere Rollout-Seite statt „Nicht gefunden“.
- Nach „Gerät ausbauen“ und „Wohnung bearbeiten“ keine Erfolgsmeldung.
- Kommt die Basisstation zurück, steht bis zu 1 Min. noch „Meldet sich nicht“.

### Karte 10 (mittel, blockiert, 22606043): Update am echten Gerät
- Bekannt: wartet auf die Gesundheits-/Außentemperatur-Schnittstelle von thermoctl; bis dahin lehnt der Agent ab.
