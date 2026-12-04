# Entscheidungen

## 2026-12-04: Protokoll 15, unbekannte Werte bleiben leer
Entscheidung: Version, Modus, Regelung, Geräte und Systemwerte dürfen fehlen.
Grund: Ist thermoctl nicht lesbar, wäre jeder Ersatzwert erfunden. Folge: erst Fleet,
dann Agents aktualisieren.

## 2026-12-04: Der Agent liest nur `GET /api/v1/health`
Entscheidung: ein Endpunkt, ein Token mit `health.read` (statt der vorhandenen Endpunkte,
Abschnitt 10 der Spezifikation). Grund: Der Agent braucht keine weiteren Rechte und sieht
keine Mieterdaten. Adresse und Tokendatei sind nur lokal einstellbar.

## 2026-12-04: Uhrabweichung aus dem `Date`-Header von Fleet
Entscheidung: `GET /healthz`, Genauigkeit rund 1 s. Grund: keine zweite Zeitquelle nötig,
die Alarmgrenze liegt bei 60 s.
