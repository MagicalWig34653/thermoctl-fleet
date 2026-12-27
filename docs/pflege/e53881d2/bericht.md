# Karte E53881D2: Bestätigung nach Mieterwechsel, Speichern, Löschen, Einladung, Wiederherstellung

Testserver mit erfundenen Daten, Chromium am Mac, kein Deploy.

## Abgleich

| Weg | Zeile auf der Folgeseite |
| --- | --- |
| Mieterwechsel | „Mieterwechsel durchgeführt.“, mit zugeordnetem Gerät dazu „Die Basisstation meldet sich in wenigen Minuten neu.“ |
| Sollzustand speichern | „Sollzustand gespeichert.“ |
| Wiederherstellung anstoßen | „Wiederherstellung angestoßen.“ |
| Einladung zurückziehen | „Einladung zurückgezogen.“ |
| Konto löschen | „Konto gelöscht.“ |

## Bilder
| Bild | Hier prüfen |
| --- | --- |
| `apartment-phone.png`, `apartment-desktop.png` | grüne Zeile über den Reitern der Wohnung |
| `users-phone.png`, `users-desktop.png` | grüne Zeile unter der Überschrift „Benutzer und Rollen“ |

## Nach der Abnahme
- Mieterwechsel: grüne Zeile, darunter gelb „Wartet auf Meldung“ (Uhr), gleiche Marke in Kopf und Listen. Nach
  15 Minuten ohne Meldung wieder „Noch nie gemeldet“ (Test).
- Der Browsertest läuft in der CI; Kein Bild-Artefakt: das Repository erlaubt Uploads nur bei Bildbauten (`tests/test_workflows.py`); die Bilder liegen hier.

## HIG-Prüfung (Selbstprüfung des Erbauers, nur die neue Zeile)
- Erfüllt: H1, H2 (390 und 1280 px, kein Querscrollen), H9, H11, H14 (Haken und Text), H16 (kleinste Schrift 11 px,
  Stil der bestehenden Zeile), H17, H19, H50, H52, H53.
- Nicht geprüft: H12 (Kontrast nicht nachgerechnet, bestehende Farben), H18, H25 (VoiceOver; `role="status"` gesetzt),
  820 px (Tablet).
- Zustände: voll belegt; Fehler nutzt die bestehenden Meldungen; leer und ladend gibt es für die Zeile nicht.
- N/A (die Zeile hat keine Bedienung, Liste, Eingabe, Bewegung, Navigation oder Berechtigung): H3–H8, H10, H13, H15,
  H20–H24, H26–H49, H51, H54–H58.

## Offen
- Auf „Mein Konto“ und „Einstellungen“ hat die Erfolgsmeldung noch den anderen Stil (ohne Haken).
