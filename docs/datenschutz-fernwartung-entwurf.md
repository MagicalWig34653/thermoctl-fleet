# Entwurf: Datenschutzhinweis Fernwartung (bewohnte Wohnungen)

> **Entwurf, keine Rechtsberatung.** Geschrieben zu Karte 068303EB
> (eingeschränkte Shell, Spezifikation Abschnitt 7 „Maintenance access“ und
> 21.4). Vor dem Einsatz in einer bewohnten Wohnung prüft der Projektinhaber
> den Text, ergänzt die Angaben in eckigen Klammern und lässt ihn bei Bedarf
> rechtlich prüfen. Der Text richtet sich an Mieterinnen und Mieter und ist
> deshalb bewusst ohne Fachbegriffe geschrieben.

---

## Fernwartung der Heizungssteuerung in Ihrer Wohnung

In Ihrer Wohnung steht ein kleines Steuergerät für die Heizung (die
„Basisstation“). Damit wir Störungen beheben können, ohne Sie für jeden
Besuch um einen Termin bitten zu müssen, kann sich ein Techniker von
[Name des Vermieters / Dienstleisters] aus der Ferne mit diesem Gerät
verbinden.

### Wann das passiert

Nur bei einer Störung oder einer Wartung, und nur nach einer eigenen
Freigabe für genau Ihr Gerät. Es gibt zwei Arten:

- **Ansehen und Prüfen:** feste Abfragen zum Zustand des Geräts, Freigabe
  höchstens 24 Stunden.
- **Befehle eingeben** (eingeschränkte Kommandozeile): Freigabe **höchstens
  eine Stunde**, jeder einzelne Befehl höchstens 15 Sekunden.

Jede Freigabe endet von selbst; das Gerät prüft das selbst, auch ohne
Internetverbindung. Jede Freigabe hat einen eingetragenen Grund und eine
verantwortliche Person.

### Was der Techniker dabei sehen kann

Technische Zustände des Geräts: ob die Programme laufen, wie voll der
Speicher ist, ob die Netzwerkverbindung steht, welche Version installiert
ist, die Uhrzeit des Geräts.

### Was der Techniker dabei **nicht** sehen kann

Das Gerät sperrt diese Daten für die Fernwartung technisch, nicht nur durch
eine Anweisung:

- Raumtemperaturen, eingestellte Wunschtemperaturen und Heizzeiten,
- wann Sie zu Hause oder abwesend sind,
- Ihren Namen und Ihre Kontaktdaten,
- WLAN-Namen und -Passwörter,
- Schlüssel und Zugangsdaten des Geräts,
- beim Eingeben von Befehlen: das Systemprotokoll des Geräts (beim
  „Ansehen“ gibt es nur vorher gefilterte Protokollzeilen der
  Heizungssteuerung, ohne die oben genannten Angaben).

Der Techniker kann aus der Ferne die Heizung **nicht** regeln: keine
Temperatur ändern, keine Heizzeiten ändern, den Frostschutz nicht
abschalten. Er arbeitet ohne Administratorrechte und kann keine Verbindung
aus dem Gerät heraus zu anderen Geräten in Ihrem Netz aufbauen.

### Was aufgezeichnet wird

Jede Abfrage und jeder einzelne Befehl des Technikers mit seinem Ergebnis
(erfolgreich oder Fehlernummer) werden mit Datum, Uhrzeit und Person protokolliert, auf dem
Gerät selbst und bei [Name des Vermieters / Dienstleisters]. Was der Befehl
auf dem Bildschirm ausgegeben hat, wird **nicht** gespeichert.

Aufbewahrung des Protokolls: [Dauer eintragen, z. B. 12 Monate].

### Ihre Rechte

Sie können Auskunft verlangen, wann und warum aus der Ferne auf das Gerät in
Ihrer Wohnung zugegriffen wurde. Ansprechpartner:
[Name, Anschrift, E-Mail]. [Hinweis auf weitere Rechte nach DSGVO und
Beschwerderecht bei der Aufsichtsbehörde ergänzen.]

Rechtsgrundlage: [vom Projektinhaber zu bestimmen, z. B. Vertrag über die
Heizungssteuerung oder berechtigtes Interesse an einer funktionierenden
Heizung].

---

## Hinweise für den Projektinhaber (nicht Teil des Aushangs)

- Die Aussagen oben stützen sich auf die eingebaute Technik: Konto
  `thermoctl-wartung` ohne Root, ohne `docker`/`adm`/`systemd-journal`,
  gesperrte Pfade, eigener Netz-Namensraum (`PrivateNetwork=yes`) in
  `image/common/shell/thermoctl-shell@.service`, Freigabe höchstens 1 h
  (`protocol.maintenance.MAX_SHELL_GRANT_DURATION`), Prüfung im Agenten
  (`agent/maintenance.py`), Ausgabe nicht gespeichert (`fleet/maintenance.py`).
  Ändert sich davon etwas, muss dieser Text mitgezogen werden.
- „Kann keine Verbindung zu anderen Geräten aufbauen“ gilt für die Befehle
  der Shell selbst; die Anfrage kommt über die ohnehin bestehende
  ausgehende Verbindung des Geräts zur Fleet.
- Die Vor-Ort-Wartung über USB-C oder Konsole (Karte 763F0B77) ist ein
  anderer Weg und hier nicht beschrieben.
