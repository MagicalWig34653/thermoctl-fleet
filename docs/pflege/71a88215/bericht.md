# Karte 71A88215: Nach dem Anlegen fehlt die Bestätigung

## Die Karte verlangt
- Beim Anlegen (Liegenschaft, Wohnung, Gerät) und beim Gerätestatus dieselbe Erfolgszeile wie beim Ändern: erledigt.
- Erst nach PR 161: war gemergt (a8e2409).
- Test zuerst rot, je Weg die Zeile auf der Folgeseite: `tests/test_ui_create_success.py` war vor dem Fix in den fünf
  Fällen zu den Wegen rot.

## Belege (Demodaten, Chromium auf VM132)
| Bild | Hier prüfen |
| --- | --- |
| `property-light-1280.png` | Zeile „Liegenschaft … angelegt.“ über den Reitern (Rechner) |
| `apartment-dark-1280.png` | Zeile „Wohnung … angelegt.“ mit „Zur Wohnung“ (Rechner, dunkel) |
| `apartment-light-390.png` | dieselbe Zeile am Handy, ohne Scrollen sichtbar |
| `device-dark-390.png` | Zeile „Gerät … registriert.“ (Handy, dunkel) |
| `state-light-390.png` | Zeile „Gerät … steht jetzt auf „Defekt“.“ (Handy) |

Vorher-Bild: Anhang `after-create-apartment.png` an der Karte.

## Tests
- Gezielte UI-, Inventar- und Browsertests: 225 bestanden.
- Danach nur Zeilenumbruch in einem Test und Wartezeit vor den Bildern geändert: die betroffenen 4 Tests erneut
  bestanden; `ruff check .` und `mypy protocol fleet agent tools` ohne Befund.

## Offen
- Volle Suite läuft erst in der CI.
- Selbstabnahme-Liste und HIG-Liste liegen auf dem Mac und wurden hier nicht durchgegangen.
- „Gerät vorbereiten“ und Wege außerhalb der Einrichtung wurden nicht geprüft.
