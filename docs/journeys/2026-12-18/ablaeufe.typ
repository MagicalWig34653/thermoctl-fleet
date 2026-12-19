#set document(title: "Fleet: Abläufe aus Nutzersicht")
#set page(paper: "a4", margin: 16mm, numbering: "1")
#set text(font: "Helvetica Neue", size: 10pt, lang: "de")
#show raw: set text(font: "Menlo")
#let shot(file, caption, w: 100%) = block(breakable: false, below: 14pt)[
  *Hier prüfen:* #caption \
  #box(stroke: 0.6pt + gray, image("bilder/" + file + ".jpg", width: w))
]
#let st(t) = text(weight: "bold", fill: if t == "geht" { rgb("#166534") } else if t == "fehlt" { rgb("#991b1b") } else { rgb("#92400e") }, t)

= Fleet: Abläufe aus Nutzersicht
Stand 19.12.2026, `b218b14`. Lokal durchgespielt mit *simulierter* Basisstation; keine echte Hardware, kein echter Mailserver.

#table(columns: (auto, auto, 1fr), inset: 6pt,
  [*Ablauf*], [*Stand*], [*Größte Lücke*],
  [1 Gerät aufnehmen], st("geht"), [Erreichbarkeit zeigt nach einer Meldung 3 Tage grün.],
  [2 Konfigurieren], st("geht halb"), [Keine Testmail, Liegenschaft nicht änderbar.],
  [3 Update], st("geht halb"), [Ohne Sollzustand Rohfehlerseite; am echten Gerät abgeschaltet.],
  [4 Ausfall], st("geht halb"), [Gescheiterte Alarm-Mail sieht niemand; nur 2 von 9 Alarmregeln.],
  [5 Entfernen], st("geht halb"), [Stillgelegte Wohnung alarmiert weiter; nichts löschbar.],
)

== Baukarten nach Vorrang
#table(columns: (auto, auto, 1fr), inset: 6pt,
  [*Nr.*], [*Vorrang*], [*Karte*],
  [1], [hoch], [Fehler: ausgebaute oder stillgelegte Wohnung darf nicht mehr alarmieren und mitzählen.],
  [2], [hoch], [Fehler: Update-Start ohne Sollzustand zeigt eine Rohfehlerseite.],
  [3], [hoch], [Testmail senden; nicht zugestellten Alarm anzeigen.],
  [4], [hoch], [Die übrigen 7 Alarmregeln, „Regelung steht“ zuerst.],
  [5], [mittel], [Liegenschaft bearbeiten; leere Wohnung und Liegenschaft entfernen.],
  [6], [mittel], [Fehler: Erreichbarkeitsbalken zeigt Zeiten ohne Daten grün.],
  [7], [mittel], [Technikjargon aus der Oberfläche, Zigbee-Kasten im Ausfall korrigieren.],
  [8], [mittel], [Alarm stummschalten.],
  [9], [niedrig], [Kleinigkeiten: Name statt Kennung, Fehler als Fehler, Erfolgsmeldungen, „Lager“.],
  [10], [blockiert], [Update am echten Gerät, hängt an thermoctl.],
)
Nicht durchgespielt: Sicherung/Wiederherstellung, Log-Abruf, Diagnosepaket, externe Instanzen, Wartungszugang, Benutzer und Rollen.

#pagebreak()
= 1 Gerät aufnehmen: #st("geht")
#shot("1a-zugewiesen", [Einrichtung nach der Bestätigung: Gerät ist zugeordnet (mit Kennung statt Name).], w: 85%)
#shot("1b-datei-fehlt", [Seite „Basisstation vorbereitet“: der Hinweistext nennt Variablen und ein Skript.], w: 75%)
#shot("1c-balken", [*Fehler:* erst 1 Meldung, trotzdem ist der Balken für 3 Tage grün.], w: 75%)
= 2 Konfigurieren: #st("geht halb")
#shot("2a-befehle", [Wohnung, Reiter „Wartung“: Befehle mit Verlauf. „Logs abrufen“ scheitert nur am Simulator.], w: 85%)
= 3 Update: #st("geht halb")
#shot("3a-rollout", [Seite „Updates“: Rollout läuft, Gerät wartet; oben der Hinweis „abgeschaltet“.], w: 85%)
#shot("3b-rohfehler", [*Fehler:* „Rollout starten“ ohne gespeicherten Sollzustand, das ist die ganze Seite.], w: 75%)
= 4 Ausfall: #st("geht halb")
#shot("4a-ausfall", [Übersicht 6 Minuten nach der letzten Meldung. Das funktioniert.], w: 90%)
#shot("4b-alarm-netzkarte", [Wohnung im Ausfall: Alarm „offen“ ohne Hinweis, dass die Mail scheiterte; darunter „meldet sich“.], w: 85%)
#shot("4c-befehl", [Befehl während des Ausfalls: verständlicher Hinweis.], w: 55%)
= 5 Entfernen: #st("geht halb")
#shot("5a-ausbau", [„Basisstation austauschen“ vor dem Bestätigen. Danach ist der Zugang gesperrt (geprüft), eine Erfolgsmeldung fehlt.], w: 80%)
#shot("5b-fehlalarm", [*Fehler,* Übersicht: Gerät ausgebaut und Wohnung „Außer Betrieb“, trotzdem neuer Alarm (unten, 21:22 Uhr).], w: 85%)
#shot("5c-bearbeiten", [„Wohnung bearbeiten“: nur Zustand ändern, kein Entfernen.], w: 70%)
= Dunkel und Handy
#shot("6a-dunkel", [Übersicht im Ausfall, dunkles Design: lesbar.], w: 85%)
#shot("6b-schmal", [Dieselbe Übersicht am Handy (390 px): nichts läuft über.], w: 38%)
