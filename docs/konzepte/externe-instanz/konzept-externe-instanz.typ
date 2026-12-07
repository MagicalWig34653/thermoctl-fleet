// Kurzkonzept externe thermoctl-Instanz: Registrierung, Backups, Umzug aufs Gateway.
// PDF bauen: typst compile konzept-externe-instanz.typ (im selben Ordner).
#set document(title: "Kurzkonzept: externe thermoctl-Instanz, Backups und Umzug aufs Gateway")
#set page(paper: "a4", margin: (x: 1.8cm, y: 1.7cm),
  footer: context [#set text(8pt, fill: gray); thermoctl-fleet · Karte 6ADE9278 · Fassung 6 · Stand 5.12.2026, 09:19 #h(1fr) #counter(page).display("1 / 1", both: true)])
#set text(lang: "de", size: 9.5pt, font: ("Helvetica Neue", "Helvetica", "Arial"))
#set par(justify: false, leading: 0.55em)
#show heading.where(level: 1): set text(17pt)
#show heading.where(level: 2): it => block(above: 1.1em, below: 0.6em, text(12pt, fill: rgb("#1f4e79"), it.body))
#show link: set text(fill: rgb("#1f5fa8"))
#set table(stroke: 0.5pt + rgb("#b8c0c8"), inset: 5pt)
#let kopf(..xs) = xs.pos().map(x => text(weight: "bold", x))
#let kasten(c, body) = block(fill: c, inset: 9pt, radius: 4pt, width: 100%, body)
#let blau = rgb("#eef4fb")
#let gelb = rgb("#fdf5e2")
#let gruen = rgb("#e6f4e7")
#let bild(pfad, unterschrift, breite: 100%) = figure(
  block(stroke: 0.5pt + rgb("#b8c0c8"), radius: 3pt, clip: true, image(pfad, width: breite)),
  caption: text(8.5pt, unterschrift))
#let skizze(pfad, unterschrift) = figure(image(pfad, width: 100%), caption: text(8.5pt, unterschrift))
// Freistehende Abbildungen schweben an den Seitenanfang oder -fuß, damit keine halb leeren Seiten entstehen.
#let bildf(pfad, unterschrift, breite: 100%) = figure(placement: auto,
  block(stroke: 0.5pt + rgb("#b8c0c8"), radius: 3pt, clip: true, image(pfad, width: breite)),
  caption: text(8.5pt, unterschrift))
#show figure: set block(breakable: false)
#show table: it => block(breakable: false, it)

= Externe thermoctl-Instanz: Registrieren, sichern, aufs Gateway umziehen

#text(fill: gray)[Kurzkonzept für Fleet · 5.12.2026 · Karte 6ADE9278 (Lino 1.12.) · Grundlage: Hardwarekonzept 4366C90C (CM5 mit 64 GB eMMC, bestellt), Fleet-Spezifikation Abschnitt 6 und 15, Fleet-Konzept 30.11.]

#kasten(blau)[
*Linos Auftrag (1.12.):* „In Fleet soll man eine externe thermoctl-Instanz registrieren können, z. B. eine, die als Home-Assistant-Add-on läuft. Fleet macht davon Backups, damit man möglichst problemlos auf ein Hardware-Gateway umziehen kann.“

*Kurzantwort:* Registrierung und verschlüsselte Backups sind auf der Fleet-Seite schon gebaut. Es fehlen vier Teile: die *Kopplung mit Adresse und Code* im Add-on mit dem Herunterladen des Backup-Schlüssels, die *Freigabe* im Add-on, eine *Prüfung des Backups* ohne Umzug und der *Umzug selbst*. Der Umzug bekommt einen eigenen Assistenten ab der Instanz. Schlüsselweitergabe und Einspielen darin sind die des vorhandenen Gerätetauschs aus Spezifikation 15.3. Übertragbar sind Räume, Zeitpläne, Gerätezuordnung, Konten, Matter-Bridge und MQTT-Themen, aus SQLite und aus MariaDB. Zigbee2MQTT kommt nur mit, wenn es im selben System läuft. Läuft es getrennt (wie beim HA-Add-on), sagt das Add-on das deutlich, und die Geräte werden am Gateway neu gekoppelt, mit einer Checkliste je Raum.

*Fassung 6 (5.12.):* Lino hat im Review 0418F826 für alle sechs Bildschirme *Variante B* gewählt. B ist jetzt der Hauptweg: Kopplung mit *Adresse und Code* zum Abtippen, *ein Schalter* „Fleet darf überwachen und sichern“, „Backup prüfen“ *im Add-on*, ein *eigener Umzugsassistent* ab der Instanz, das *Notfallblatt* als Schlüssel im Umzug und der Umzugsbericht als *eine Liste, Offenes zuerst*. Die bisherigen Empfehlungen A stehen nur noch im Abschnitt Varianten, mit dem, was B dafür kostet. B ändert zwei frühere Antworten: Frage 1 (Link) und Frage 3 (Prüfung im Browser), siehe Entscheidungen. Offen ist nichts. Einzelne Zeilen kann Lino im Review-Chat auf A zurückstellen.
]

#skizze("bilder/ueberblick.svg", [*Überblick:* Wer sieht was. Hier prüfen: Ist klar, dass Fleet nur Chiffrat und Zahlen bekommt und der Schlüssel beim Besitzer bleibt?])

== Was es schon gibt (gebaut am 2.12., auf `main`)

#table(columns: (3.2cm, 1fr, 2.6cm),
  ..kopf[Baustein][Verhalten][Beleg],
  [Registrieren], [Fleet erzeugt einen Kopplungscode (`XXXX-XXXX-XXXX`, 24 Stunden, einmal gültig, nur als Hash gespeichert). Die Instanz tauscht ihn ausgehend gegen einen Zugangstoken. Das funktioniert hinter NAT, ohne Portfreigabe. Der Besitzer tippt Adresse und Code im Add-on ab (Variante B), am Protokoll ändert sich nichts.], [`/v1/external/pair`, Migration 0021],
  [Status], [Version, Plattform (Home Assistant oder eigenständig), Zustand (in Ordnung, eingeschränkt, Störung) und die *Zahl* der Räume. Keine Raumnamen, keine Temperaturen. Andere Felder lehnt Fleet ab.], [`/v1/external/status`],
  [Backups], [Die Instanz lädt mit `age` verschlüsselte Dateien hoch. Klartext lehnt Fleet ab. Aufbewahrung 14 täglich und 8 wöchentlich. „Backup jetzt anfordern“ setzt nur einen Merker, den die Instanz abfragen und auch ignorieren darf.], [`/v1/external/backups`, Migration 0022],
  [Trennen], [Beide Seiten können trennen. Dabei löscht Fleet alle Backups dieser Instanz.], [`/v1/external/unpair`],
  [Keine Befehle], [Fleet schickt der Instanz nichts. Die Liste der Befehle bleibt unverändert.], [`CommandType`],
)

#bildf("bilder/ist-extern-1280-light-ausschnitt.png", [*Ist, Fleet am Desktop (echte Seite, Ausschnitt):* „Externe Instanzen“ mit erfundenen Demodaten, die Versionsnummern (2.4.2) weichen deshalb von den Mockups ab. Hier prüfen: Reichen Version, Zustand, Räume (Zahl) und Backup-Spalte als Überblick?])

#grid(columns: (1fr, 2fr), gutter: 12pt,
  bild("bilder/ist-extern-390-dark-ausschnitt.png", [*Ist, Fleet am Handy, dunkel:* „Externe Instanzen“ oberer Ausschnitt mit der Liste der registrierten Instanzen; das Formular „Instanz registrieren“ folgt auf der Seite darunter und ist hier nicht zu sehen. Hier prüfen: Sieht man am Handy zuerst, welche Instanzen es gibt und ob ihre Backups aktuell sind?]),
  [
    == Rechte: Die Instanz bleibt beim Besitzer
    Der *Besitzer* betreibt die Instanz, zum Beispiel in seinem Home Assistant. Der *Fleet-Nutzer* (Vermieter, im Pilot Lino) sieht sie in Fleet. Fleet bekommt nur, was der Besitzer im Add-on freigibt.

    - Der *Backup-Schlüssel* entsteht in der Instanz und bleibt dort und beim Besitzer. Er lädt ihn als *Notfallblatt* (PDF mit QR-Code, im Umzug gescannt) und als *Schlüsseldatei* (Ersatz) herunter (Frage 1). Fleet bekommt ihn nie. Ohne ihn ist jedes Backup wertlos, auch für Fleet (Spezifikation 15.1).
    - *Trennen* geht jederzeit von beiden Seiten. Danach sind Zugang und Backups in Fleet gelöscht. Die Instanz läuft unverändert weiter.
    - Fleet kann die Instanz nicht steuern, nicht aktualisieren und keine Einstellung ändern. Es gibt keinen Befehl dafür, und es kommt keiner hinzu.
  ],
)

#table(columns: (4.2cm, 1fr, 1fr),
  ..kopf[Freigabe im Add-on][Ohne Freigabe][Mit Freigabe],
  [*Mit Fleet verbinden* (Adresse und Code abtippen)], [Keine Verbindung, Fleet weiß nichts von der Instanz.], [Verbunden. Fleet bekommt noch nichts und zeigt „nicht freigegeben“.],
  [*Fleet darf überwachen und sichern*\ (ein Schalter, aus, bis der Besitzer einschaltet)], [Kein Status, keine Backups. Der Knopf „Backup jetzt“ in Fleet bleibt wirkungslos, Fleet sagt das.], [Status alle 5 Minuten (Version, Zustand, Zahl der Räume), täglich ein verschlüsseltes Backup und eins vor jedem Versionswechsel, „Backup jetzt“ nach spätestens 5 Minuten. Einschalten erst, wenn der Schlüssel gesichert ist.],
  [*Umzug* (Notfallblatt scannen)], [Kein Gateway kann ein Backup lesen.], [Genau ein Gateway entschlüsselt genau ein Backup.],
)

== Kopplung mit Adresse und Code, Schlüssel (Frage 1 und Review 5.12.)

Lino: „Vielleicht kann man das so machen, dass der Mieter einfach einen Link bekommt, den er bei der thermoctl Instanz einträgt. Darüber handelt die Instanz dann alles selber aus. Der Mieter kann dann den Backupschlüssel in Form einer Zertifikatsdatei, PDF oder irgendwas anderes runter laden.“ Im Review 0418F826 hat Lino für die Kopplung selbst Variante B gewählt: Adresse und Code abtippen statt Link einfügen. Der Rest seiner Antwort bleibt: Die Instanz handelt alles selbst aus und erzeugt den Schlüssel, der Besitzer lädt ihn herunter. Daraus folgt der Ablauf:

+ Fleet zeigt nach „Instanz registrieren“ *Adresse und Kopplungscode* (`7KQ4-MX2P-R9TD`) zum Kopieren, Mailen oder Ausdrucken. Der Code gilt weiter 24 Stunden und nur einmal, Fleet speichert nur seinen Hash. Das ist der gebaute Weg.
+ Der Besitzer tippt beides im Add-on ab und drückt „Mit Fleet verbinden“. Das Feld prüft Länge und Zeichen, bevor etwas gesendet wird. Die Instanz holt sich den Zugangstoken (gebauter Weg) und *erzeugt ihren Backup-Schlüssel selbst*.
+ Direkt danach lädt der Besitzer das *Notfallblatt* und als Ersatz die *Schlüsseldatei* herunter und bestätigt, dass er das Blatt ausgedruckt oder außerhalb der HA-Installation gespeichert hat. Erst dann lässt sich der Schalter „Fleet darf überwachen und sichern“ einschalten. Fehlt der Schlüssel, wäre jedes Backup nutzlos.
+ Die Instanz behält den Schlüssel, damit der Besitzer ihn jederzeit erneut herunterladen kann. Er liegt damit nur auf seinem eigenen System und bei ihm, nie in Fleet (Grundsatz 3).

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m6b-koppeln-code-390-light.png", [*Mockup, Add-on am Handy, hell, noch nicht verbunden (Variante B, gewählt):* Adresse von Fleet und Kopplungscode abtippen, Knopf „Mit Fleet verbinden“. Hier prüfen: Weiß man beim ersten Öffnen, woher Adresse und Code kommen?]),
  bild("bilder/m7-gesichert-390-light.png", [*Mockup, Add-on am Handy, hell, direkt nach dem Verbinden:* Notfallblatt zuerst, Schlüsseldatei als Ersatz, Häkchen „ausgedruckt oder außerhalb gespeichert“, der eine Schalter bleibt bis dahin gesperrt. Hier prüfen: Ist klar, warum der Schlüssel vor dem Einschalten gesichert sein muss?]),
  bild("bilder/m7-gesichert-390-dark.png", [*Mockup, Add-on am Handy, dunkel, dieselbe Ansicht:* freigebendes Häkchenfeld mit Rahmen, gesperrter Schalter mit „Aus“. Hier prüfen: Ist der gesperrte Schalter im Dunkeln als gesperrt zu erkennen?]),
)

#bild("bilder/m10-fleet-code-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, direkt nach „Instanz registrieren“ (Ausschnitt):* Adresse und Kopplungscode mit Gültigkeit, „Code kopieren“, „Per E-Mail senden“, „Als PDF drucken“; darunter die Liste mit denselben Spalten wie die echte Seite (Version und Räume, letzte Meldung, Backup, „Trennen“), „Wartet auf Kopplung“ gelb und „Code abgelaufen“ mit „Neuen Code erzeugen“. Hier prüfen: Weiß der Vermieter, was er dem Besitzer geben muss und was bei einem abgelaufenen Code zu tun ist?])

*Wenn die Kopplung scheitert:* Das Add-on sendet und ändert dann nichts und zeigt, wie es weitergeht. Ein abgelaufener oder schon benutzter Code führt zum Vermieter, der in Fleet mit einem Klick einen neuen erzeugt. Ist Fleet nicht erreichbar, bleibt der Code gültig, denn er wird erst bei Erfolg verbraucht, und „Erneut versuchen“ genügt. Fehlt ein Zeichen oder passt eins nicht, sagt das Feld das, bevor etwas gesendet wird.

*Was sich an der Fleet-Liste ändert:* Spalten, Farben, „Trennen“ und der Zustand „Code abgelaufen“ bleiben wie auf der echten Seite. Neu sind nur „Neuen Code erzeugen“ bei einem abgelaufenen Code sowie „Per E-Mail senden“ und „Als PDF drucken“ nach dem Registrieren. Der Untertitel der Seite sagt heute noch „Die Flotte ändert an der Instanz nichts.“ Er wird dabei auf „Fleet“ angeglichen, damit Fleet-Seite und Add-on dasselbe Wort verwenden.

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m9-koppeln-fehler-390-light.png", [*Mockup, Add-on am Handy, hell, Kopplung gescheitert:* Code abgelaufen oder benutzt, Fleet nicht erreichbar, Code unvollständig, jeweils mit Weg weiter. Hier prüfen: Weiß man in jedem Fall, ob etwas passiert ist und was jetzt zu tun ist?]),
  bild("bilder/m9-koppeln-fehler-390-dark.png", [*Mockup, Add-on am Handy, dunkel, dieselben drei Fehlerfälle:* rotes und gelbes Feld mit Rahmen, Knöpfe mit hellem Rand. Hier prüfen: Bleiben Meldung und Knopf im Dunkeln klar zu erkennen?]),
  bild("bilder/m10-fleet-code-390-light.png", [*Mockup, Fleet am Handy, hell, Adresse und Code:* dieselbe Ansicht wie oben in 390 px, „Code kopieren“ als erster Knopf. Hier prüfen: Lässt sich der Code am Handy ohne Umweg weitergeben?]),
)

== Add-on: Fleet-Verbindung und Freigaben (Mockup)

Eine neue Seite in den Einstellungen des thermoctl-Add-ons. Sie ist die einzige Stelle, an der der Besitzer Fleet etwas erlaubt. Der Schalter zeigt „An“ oder „Aus“ auch als Text.

#bildf("bilder/m1b-addon-ein-schalter-1280-light-ausschnitt.png", [*Mockup, Add-on am Desktop, hell, verbunden (Variante B, gewählt, Ausschnitt):* ein Schalter „Fleet darf diese Steuerung überwachen und sichern“, „Das sieht Fleet“ und „Das sieht Fleet nie“, Backup-Schlüssel zum erneuten Herunterladen, Hinweis „Zigbee2MQTT läuft getrennt“. Hier prüfen: Ist klar, was der eine Schalter alles einschaltet?])

#grid(columns: (1fr, 2fr), gutter: 12pt,
  bild("bilder/m1b-addon-ein-schalter-390-dark-ausschnitt.png", [*Mockup, Add-on am Handy, dunkel, verbunden (oberer Ausschnitt):* Verbindungsstatus und der eine Schalter mit „An“. Hier prüfen: Ist der Schalter im Dunkeln klar als „An“ zu erkennen?]),
  [
    *Was der eine Schalter bedeutet (Variante B):* Status, Backups und „Backup jetzt“ gehen nur zusammen an oder aus. Status ohne Backups gibt es nicht mehr. Wer Fleet nichts senden will, schaltet aus; Fleet zeigt die Instanz dann als „nicht freigegeben“, die Verbindung bleibt, und Trennen geht weiter jederzeit.

    Der Schalter ist gesperrt, bis der Besitzer bestätigt hat, dass das Notfallblatt gesichert ist. Damit verlässt kein Backup die Instanz, das niemand öffnen kann.
  ],
)

== Backups: Inhalt, Takt, Aufbewahrung, Prüfung

- *Inhalt:* derselbe Datenpunkt, den thermoctl schon vor Gateway-Updates erstellt (`thermoctl datenpunkt erstellen`): Datenbank als geprüfte Kopie und der Speicher der Matter-Bridge. Das Add-on packt den Datenpunkt, verschlüsselt ihn mit dem öffentlichen Teil des Besitzerschlüssels und lädt ihn hoch. Es gibt *kein zweites Backupformat*.
- *Zigbee2MQTT (entschieden 4.12.):* Läuft es im selben System wie thermoctl, kommt sein Ordner mit (Gerätetabelle, `coordinator_backup.json`, `configuration.yaml`). Läuft es getrennt, etwa als eigenes HA-Add-on, kommt es *nicht* mit. Add-on, Fleet und „Backup prüfen“ zeigen dann „Zigbee2MQTT nicht im Backup, läuft getrennt“, mit dem Rat, es mit dem HA-Backup zu sichern.
- *MariaDB (entschieden 4.12.: gleich mit):* Bei einer Instanz mit MariaDB erstellt der Datenpunkt wie heute einen konsistenten Dump (`mariadb-dump --single-transaction`). Das Gateway nutzt SQLite. Beim Einspielen überträgt es die Tabellen bei gleicher Migrationsrevision in eine frische SQLite-Datenbank, vergleicht die Zeilenzahlen je Tabelle und prüft mit `integrity_check`. Erst danach migriert es auf seine Version. Weicht etwas ab, bricht es ab und das Gateway bleibt leer.
- *Add-on-Einstellungen:* Die Felder ohne Geheimnis (MQTT-Thema, Präfix, Matter-Port, MCP-Modus) kommen als kleine Datei mit ins Backup. Passwörter und Tokens (Meross, MQTT, MCP, `secret_key`) kommen *nicht* mit. Sie werden am Gateway neu eingetragen.
- *Takt:* täglich zu einer zufälligen Minute in der Nacht, auf Knopfdruck aus Fleet (wenn freigegeben) und beim Start mit neuer Version, *bevor* die Datenbank migriert wird.
- *Aufbewahrung:* 14 täglich und 8 wöchentlich je Instanz (gebaut). Ab 36 Stunden ohne Backup zeigt Fleet „Backup überfällig“ (gebaut).
- *Prüfen ohne Umzug (Frage 3, geändert 5.12. durch Variante B):* „Backup prüfen“ im Add-on. Die Instanz holt ihr letztes Backup mit ihrem Zugangstoken von Fleet zurück, öffnet es mit dem eigenen Schlüssel, prüft Manifest, Prüfsummen und die Datenbankkopie und zeigt das Ergebnis. Der Besitzer wählt keine Datei, nichts verlässt die Instanz. Fleet bekommt nur „geprüft am …“ und erinnert nach 90 Tagen.
- *Grenze der Prüfung:* Sie zeigt nicht, ob Notfallblatt und Schlüsseldatei des Besitzers noch passen. Deshalb tragen Add-on und Notfallblatt dieselbe kurze *Kennung* des Schlüssels (z. B. `HAZ-7Q2M`, aus dem öffentlichen Teil abgeleitet), die der Besitzer vergleicht. Passt das Blatt beim Umzug doch nicht, bricht der Schritt „Schlüssel“ ab, bevor am Gateway etwas geschieht.

#bildf("bilder/m2b-pruefen-addon-1280-light-ausschnitt.png", [*Mockup, Add-on am Desktop, hell (Variante B, gewählt, Ausschnitt):* „Letztes Backup prüfen“ ohne Dateiwahl, Ergebnis mit „Zigbee2MQTT nicht enthalten“ und der Hinweis, dass das Notfallblatt dabei nicht geprüft wird, mit der Kennung zum Vergleich. Hier prüfen: Ist der Hinweis deutlich genug, und reicht der Vergleich der Kennung?])

== Umzug aufs Hardware-Gateway

#skizze("bilder/umzug.svg", [*Ablauf:* sechs Schritte, neu sind nur der Assistent ab der Instanz und der Umzugsbericht. Hier prüfen: Ist die Reihenfolge Backup, anhalten, Ziel, Schlüssel, Einspielen, Nacharbeit schlüssig?])

Das neue Gateway (CM5) wird wie jedes andere eingerichtet: Image schreiben, einstecken, in Fleet der Wohnung zuordnen (Spezifikation 15.3), noch ohne Daten. Den Umzug startet man an der Instanz (Variante B): „Auf ein Gateway umziehen“ öffnet einen *eigenen Assistenten* mit vier Schritten: Ziel-Gateway (nur Gateways ohne Betriebsdaten), Vorprüfung, Schlüssel, fertig. In der Vorprüfung prüft Fleet:

#table(columns: (4cm, 1fr, 4.4cm),
  ..kopf[Prüfung][Warum][Wenn sie scheitert],
  [Backup vorhanden und jünger als 24 h], [Sonst fehlen die letzten Änderungen.], [„Backup jetzt anfordern“ anbieten.],
  [Instanz meldet sich nicht mehr], [Zwei thermoctl dürfen nicht dieselbe Heizung schalten.], [Warnung „Instanz läuft noch. Erst im Add-on anhalten.“ Weiter nur mit Bestätigung.],
  [Version Instanz ≤ Version Gateway], [Migrationen laufen nur vorwärts.], [„Erst das Gateway aktualisieren.“],
  [Datenbankart bekannt (SQLite oder MariaDB)], [MariaDB wird beim Einspielen in SQLite übertragen.], [Abbruch mit Grund, Gateway bleibt leer.],
  [Gateway hat noch keine Betriebsdaten], [Der Wiederherstellungsweg schreibt nur in ein leeres Gateway (15.3).], [Abbruch, kein Überschreiben.],
)

Im Schritt „Schlüssel“ scannt der Besitzer sein *Notfallblatt* mit der Kamera oder tippt die Vierergruppen ab; „Kein Notfallblatt zur Hand?“ öffnet die Wahl der Schlüsseldatei. Im Pilot ist das Lino selbst (Frage 6). Der Browser liest den Schlüssel, verschlüsselt ihn für genau dieses Gateway, und Fleet leitet nur weiter (wie bei jedem Gerätetausch). Das Gateway entschlüsselt, legt die Daten über das kleine Wiederherstellungsprogramm neben dem Watchdog ab, migriert die Datenbank auf seine Version und schreibt den *Umzugsbericht*.

*Damit der zweite Einstieg kein zweiter Sicherheitspfad wird:* Der Assistent ist nur eine eigene Oberfläche. Darunter nutzt er dieselbe Schlüsselweitergabe und dasselbe Wiederherstellungsprogramm wie der Gerätetausch, und die Prüfungen erzwingt weiter das Gateway (Grundsatz 5). Neu zu lesen sind der Assistent, die Gateway-Auswahl und ihre Fehlerfälle (U4). Am neuen Gateway zeigt „Daten übernehmen“ einen Hinweis auf den Assistenten, damit niemand dort vergeblich sucht.

#bildf("bilder/m3b-umzug-eigen-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, eigener Umzugsweg, Schritt 1 „Ziel-Gateway“ (Variante B, gewählt, Ausschnitt):* Assistent ab der Instanz, nur leere Gateways wählbar. Schritt 2 zeigt die Prüfungen aus der Tabelle oben mit der Warnung „Die Instanz läuft noch“ wie im Bild der Variante A. Hier prüfen: Ist klar, dass nur ein Gateway ohne Daten in Frage kommt?])

#bildf("bilder/m8b-schluessel-qr-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, Schritt 3 „Schlüssel“ (Variante B, gewählt, Ausschnitt):* Notfallblatt mit der Kamera scannen oder abtippen, letzte Gruppe als Prüfsumme, Link „Kein Notfallblatt zur Hand? Schlüsseldatei wählen“. Hier prüfen: Ist klar, dass Fleet den Schlüssel nicht lesen kann und was ohne Blatt zu tun ist?])

#bildf("bilder/m8b-schluessel-qr-1280-dark-ausschnitt.png", [*Mockup, Fleet am Desktop, dunkel, dieselbe Ansicht (Ausschnitt):* Kamerafeld, Eingabe und gesperrter Knopf im dunklen Farbschema. Hier prüfen: Sind Kamerafeld und gesperrter Knopf im Dunkeln zu unterscheiden?])

== Was mitkommt und was nicht

#table(columns: (3.6cm, 2.9cm, 1fr), column-gutter: 2pt,
  ..kopf[Teil][Ergebnis][Was am Gateway passiert],
  [Räume, Zeitpläne, Sollwerte, Abwesenheiten, Historie], [#text(fill: rgb("#2e7d32"))[*übernommen*]], [Unverändert aus der Datenbank.],
  [Gerätezuordnung (Messstelle, Aktor, Taster je Raum)], [#text(fill: rgb("#2e7d32"))[*übernommen*]], [Unverändert. Geräte aus einem *externen* Zigbee2MQTT werden zu Geräten des lokalen Zigbee2MQTT umgestellt.],
  [Konten und Passwörter], [#text(fill: rgb("#2e7d32"))[*übernommen*]], [Anmelden wie bisher.],
  [Passkeys], [#text(fill: rgb("#a07800"))[*neu anlegen*]], [Passkeys gelten nur für die alte Adresse (z. B. die von Home Assistant). Anmeldung mit Passwort, Passkey dann neu.],
  [Matter-Bridge (Apple Home, Google, HA)], [#text(fill: rgb("#2e7d32"))[*übernommen*]], [Speicher der Bridge zieht mit. Die Kopplungen bleiben, wenn das Gateway im selben Heimnetz hängt. Am Muster zu prüfen.],
  [MQTT-Themen und Präfix], [#text(fill: rgb("#2e7d32"))[*übernommen*]], [Aus der Einstellungsdatei im Backup.],
  [MQTT-Broker (Adresse, Konto)], [#text(fill: rgb("#a07800"))[*angepasst*]], [Statt `core-mosquitto` aus Home Assistant der lokale Broker des Gateways mit eigener Zugriffsliste.],
  [Passwörter und Tokens der Add-on-Optionen], [#text(fill: rgb("#a07800"))[*neu eintragen*]], [Meross-Login, Webhook-Token, MCP-Token. Der Bericht listet, welche fehlen.],
  [Zigbee-Kopplung], [#text(fill: rgb("#a07800"))[*je nach Fall*]], [Siehe Bild unten. Beim HA-Add-on ist Zigbee2MQTT nicht im Backup: Fall D, neu koppeln mit Checkliste.],
  [Geräte, die nur Home Assistant kennt], [#text(fill: rgb("#b23b3b"))[*nicht übertragbar*]], [Ein Gateway ohne Home Assistant erreicht sie nicht. Der Bericht nennt Raum und Rolle. Lösung: Gerät an Zigbee oder Matter des Gateways anlernen.],
)

#skizze("bilder/zigbee.svg", [*Zigbee-Fälle A bis D:* was mit gekoppelten Geräten passiert, je nach Stick und Backup. Hier prüfen: Ist Fall D (HA-Add-on, Zigbee2MQTT getrennt) als Normalfall erkennbar?])

Fall D ist beim HA-Add-on der Normalfall, weil Zigbee2MQTT dort getrennt läuft und nicht mitgesichert wird (Entscheidung 4.12.). Grundlage für B und C: Zigbee2MQTT überträgt ein Netz aus `coordinator_backup.json` nur auf einen Stick derselben Treiberfamilie (Z-Stack zu Z-Stack, ember zu ember). Zwischen den Familien hilft nur Neukoppeln. Der Dongle Max am Gateway ist ein EFR32MG24 (ember). Quellen: #link("https://github.com/Koenkk/zigbee2mqtt/discussions/26716")[Zigbee2MQTT, Diskussion 26716], #link("https://smarthomescene.com/guides/how-to-migrate-your-zigbee-network-to-a-new-coordinator/")[SmartHomeScene, Koordinator wechseln], #link("https://support.smlight.tech/supportcenter/public/en/blog/z2m_backup_wrong")[SMLIGHT, „backup not for EmberZNet“].

== Umzugsbericht und Zigbee-Checkliste (Mockup)

Der Bericht steht am Gateway und in Fleet an der Wohnung. Raumnamen zeigt nur die thermoctl-Oberfläche des Gateways, in Fleet stehen nur Zahlen („9 von 14 Geräten wieder da“). Gewählt ist Variante B: *eine Liste, Offenes zuerst*, der Raum steht vor jedem Punkt, Erledigtes ist eingeklappt. Ein Tipp auf einen Punkt zeigt den Handgriff für das Gerät („Obere Taste 5 Sekunden halten“). „Bitte anpassen“ (z. B. Meross-Anmeldung) und „Nicht übertragbar“ stehen in derselben Liste, mit gelbem bzw. rotem Zeichen.

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m4b-bericht-offen-zuerst-390-light.png", [*Mockup, Bericht am Handy, hell (Variante B, gewählt):* „8 Punkte offen“, eine Liste mit Raum vor jedem Punkt, „Kopplung öffnen (60 s)“, Erledigtes eingeklappt. Hier prüfen: Findet man beim Rundgang das nächste Gerät schnell genug?]),
  bild("bilder/m4b-bericht-offen-zuerst-390-dark.png", [*Mockup, Bericht am Handy, dunkel, dieselbe Liste:* offene, gelbe und rote Zeichen im dunklen Farbschema. Hier prüfen: Sind die drei Zeichen im Dunkeln zu unterscheiden?]),
  [
*Anleitung Fall C und D (neu koppeln), wie sie die Liste führt:*
+ Am Gateway „Kopplung öffnen“ (60 Sekunden, nutzt den vorhandenen Befehl `kopplung oeffnen`).
+ Raum für Raum: Gerät zurücksetzen (je Modell steht die Taste und Dauer dabei, z. B. Aqara W100: Taste 5 Sekunden).
+ Das Gerät erscheint als neu. Ein Tipp auf seine Zeile in der Liste ordnet es Raum und Rolle aus thermoctl zu. Die Zeile wird grün. Ist der Zigbee2MQTT-Ordner im Backup (Fall C), hängt das Gateway Name und Raum anhand der IEEE-Adresse selbst wieder an (Ziel, am Muster zu prüfen).
+ Fehlt ein Gerät nach drei Versuchen: Funkreichweite prüfen, ggf. Router-Gerät näher setzen.
  ],
)


#pagebreak(weak: true)
== Zustände, die die Oberflächen zeigen müssen

#bild(breite: 85%, "bilder/m5-zustaende-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell:* sechs Zustände, jeder mit nächstem Schritt: noch kein Backup, Gateway spielt ein, Schlüssel passt nicht, Instanz neuer als Gateway, Backup überfällig, ohne Rechte (mit „Lino um das Recht bitten“). Hier prüfen: Ist jeder Zustand ohne Erklärung verständlich, und hat jeder einen Weg weiter?])

#bild(breite: 85%, "bilder/m5-zustaende-1280-dark-ausschnitt.png", [*Mockup, Fleet am Desktop, dunkel:* dieselben sechs Zustände im dunklen Farbschema, die Knöpfe auf den roten Fehlerkästen mit hellem Rand. Hier prüfen: Bleiben Rot und Gelb im Dunkeln lesbar, und heben sich die Knöpfe vom roten Kasten ab?])

== Varianten: Was gewählt ist und was es kostet

Lino hat am 5.12. im Review 0418F826 für alle sechs Zeilen Variante B gewählt („Variante B gewählt: B: Alternativen (S. 17–18)“). Die rechte Spalte nennt, was dafür wegfällt und wie das Konzept damit umgeht. Einzelne Zeilen lassen sich im Review-Chat auf A zurückstellen.

#table(columns: (2.6cm, 1fr, 1fr, 1.3fr),
  ..kopf[Bildschirm][B (gewählt, oben gezeigt)][A (nicht gewählt, unten gezeigt)][Was B kostet, wie das Konzept damit umgeht],
  [Kopplung im Add-on], [Adresse und 12-stelligen Code abtippen], [Kopplungslink einfügen], [Zwei Felder statt eines, Tippfehler möglich. Das Feld prüft Länge und Zeichen vor dem Senden. Weicht vom Link aus Frage 1 ab, der Review-Entscheid geht vor.],
  [Freigaben], [ein Schalter für alles], [drei einzelne Schalter], [Status ohne Backups geht nicht mehr. Der Schalter ist bis zum gesicherten Schlüssel gesperrt.],
  [Backup prüfen], [im Add-on mit dem Schlüssel der Instanz], [in Fleet mit der Schlüsseldatei], [Prüft nicht, ob das Notfallblatt passt. Dafür Kennung zum Vergleich, und der Scan im Umzug bricht ab, bevor etwas geschieht. Ersetzt die Prüfung im Browser aus Frage 3.],
  [Umzug starten], [eigener Assistent ab der Instanz], [als Quelle im Gerätetausch (15.3)], [Zweite Oberfläche, mehr Aufwand in U4. Schlüsselweitergabe und Einspielen bleiben gemeinsam, siehe nächste Tabelle.],
  [Schlüssel im Umzug], [Notfallblatt scannen oder abtippen], [Schlüsseldatei wählen], [Kamera oder 13 Vierergruppen statt eines Klicks. Die Datei bleibt als Link „Kein Notfallblatt zur Hand?“ erreichbar.],
  [Umzugsbericht], [eine Liste, Offenes zuerst], [Checkliste nach Räumen], [Beim Rundgang Raum für Raum sucht man in der Liste. Deshalb steht der Raum vor jedem Punkt.],
)

#table(columns: (2.6cm, 1fr, 1fr),
  ..kopf[][Eigener Umzugsweg ab der Instanz (B, gewählt)][Umzug als Quelle im Gerätetausch (A)],
  [Bedienung], [Einstieg dort, wo man an die Instanz denkt. Der Assistent fragt nur Ziel, Vorprüfung und Schlüssel.], [Ein Weg für jedes neue Gateway: einrichten, Quelle wählen, Schlüssel.],
  [Sicherheit], [Eigene Oberfläche, darunter dieselbe Schlüsselweitergabe und dasselbe Wiederherstellungsprogramm aus 15.3. Neu zu lesen: Assistent, Gateway-Auswahl, Fehlerfälle (Grundsatz 4 und 5).], [Nutzt nur die gelesene und geprüfte Schlüsselweitergabe, kein neuer Code an der empfindlichsten Stelle.],
  [Aufwand], [Assistent, Gateway-Auswahl und eigene Fehlerfälle zusätzlich zu Vorprüfungen und Bericht (U4, U5).], [Nur die Quelle, die Vorprüfungen und der Bericht.],
  [Nachteil], [Zweiter Einstieg neben dem Gerätetausch. Abhilfe: Hinweis unter „Daten übernehmen“ am neuen Gateway.], [Man startet am Gateway, nicht an der Instanz.],
)

*Die nicht gewählten Varianten A zum Vergleich:*

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m6-koppeln-390-light.png", [*Variante A (nicht gewählt), Add-on am Handy, hell:* Kopplungslink einfügen. Hier prüfen: Soll die Kopplung doch auf den Link zurück?]),
  bild("bilder/m1-addon-390-dark-ausschnitt.png", [*Variante A (nicht gewählt), Add-on am Handy, dunkel (Ausschnitt):* drei Freigaben einzeln. Hier prüfen: Wird Status ohne Backups doch gebraucht?]),
  bild("bilder/m4-bericht-390-light-ausschnitt.png", [*Variante A (nicht gewählt), Bericht am Handy, hell (Ausschnitt):* Checkliste nach Räumen mit Handgriff je Gerät. Hier prüfen: Wäre die Gliederung nach Räumen beim Rundgang doch besser?]),
)

#bildf("bilder/m2-pruefen-1280-light-ausschnitt.png", [*Variante A (nicht gewählt), Fleet am Desktop, hell (Ausschnitt):* „Backup prüfen“ im Browser mit der Schlüsseldatei. Hier prüfen: Soll die Prüfung doch die Datei des Besitzers einbeziehen?])

#bildf("bilder/m3-quelle-1280-light-ausschnitt.png", [*Variante A (nicht gewählt), Fleet am Desktop, hell (Ausschnitt):* Umzug als Quelle im Gerätetausch mit Vorprüfung und Warnung „Die Instanz läuft noch“; dieselbe Warnung zeigt Schritt 2 des gewählten Assistenten. Hier prüfen: Soll der Umzug doch im Gerätetausch starten?])

#bildf("bilder/m8-schluessel-1280-light-ausschnitt.png", [*Variante A (nicht gewählt), Fleet am Desktop, hell (Ausschnitt):* Schlüsseldatei wählen. Hier prüfen: Soll die Datei doch der Hauptweg im Umzug sein?])

== Entscheidungen (Fragen auf der Karte)

#table(columns: (0.7cm, 5.2cm, 1fr),
  ..kopf[Nr.][Frage][Stand],
  [1], [Wem gehört der Backup-Schlüssel einer externen Instanz?], [*Entschieden 4.12. (Lino), angepasst 5.12.:* Der Link aus der Antwort ist durch Variante B ersetzt (Review 0418F826): Adresse und Code abtippen. Es bleibt: Die Instanz handelt alles selbst aus, der Schlüssel entsteht in der Instanz, der Besitzer lädt Notfallblatt und Schlüsseldatei herunter. Siehe Abschnitt Kopplung.],
  [2], [Wie kommen die Zigbee2MQTT-Daten ins Backup?], [*Entschieden 4.12. (Lino):* „Wenn z2m auf dem Gateway läuft, dann mit sichern. Wenn es getrennt läuft (z.b. HA Addon oder ganz anders), dann nicht mit sichern aber drauf hinweisen.“],
  [3], [Wie wird „Wiederherstellen testen“ nachgewiesen?], [*Entschieden 4.12. (Lino), angepasst 5.12.:* Durch Variante B (Review 0418F826) prüft das Add-on mit dem Schlüssel der Instanz, Erinnerung alle 90 Tage. Die Prüfung im Browser mit der Schlüsseldatei entfällt. Siehe Abschnitt Backups.],
  [4], [Instanzen mit MariaDB: Umzug unterstützen?], [*Entschieden 4.12. (Lino):* MariaDB gleich mit. Übertragung in SQLite beim Einspielen, siehe Abschnitt Backups.],
  [5], [Räume in Fleet: nur Zahl oder auch Namen?], [*Entschieden 4.12. (Lino):* Nur die Zahl, wie gebaut. Namen können Mieterdaten enthalten.],
  [6], [Wo gibt der Besitzer beim Umzug den Schlüssel ein?], [*Entschieden 4.12. (Lino):* „Bis jetzt gibt es nur mich als Betreiber und Pilot Nutzer. Die Mieter bekommen später gleich das Gerät.“ Kein eigener Weg für fremde Besitzer nötig.],
  [7], [Varianten A oder B der sechs neuen Bildschirme?], [*Entschieden 5.12. (Lino, Review 0418F826):* „Variante B gewählt: B: Alternativen (S. 17–18)“. Siehe Abschnitt Varianten.],
)

Offen für Lino ist nichts. Gilt Variante B. Einzelne Zeilen kann er im Review-Chat auf A zurückstellen.

== Umsetzung danach (je eine Karte)

#table(columns: (0.7cm, 1fr, 3.2cm),
  ..kopf[Nr.][Inhalt][Repo],
  [U1], [Add-on-Seite „Fleet-Verbindung“: Adresse und Code abtippen mit Prüfung vor dem Senden, Schlüssel in der Instanz erzeugen, Notfallblatt (mit Kennung) und Schlüsseldatei herunterladen, ein Schalter „überwachen und sichern“, gesperrt bis zum gesicherten Schlüssel, trennen. In Fleet: Adresse und Code mit „Per E-Mail senden“ und „Als PDF drucken“, „Neuen Code erzeugen“ in der Liste, Untertitel „Fleet“ statt „Flotte“.], [thermoctl, thermoctl-addon, thermoctl-fleet],
  [U2], [Backup im Add-on: Datenpunkt packen, mit `age` verschlüsseln, hochladen (täglich, vor Migration, auf Anfrage). Zigbee2MQTT nur bei gleichem System, sonst Hinweis. SQLite und MariaDB.], [thermoctl, thermoctl-addon],
  [U3], [„Backup prüfen“ im Add-on: eigenes letztes Backup mit dem Zugangstoken von Fleet holen, mit dem Schlüssel der Instanz öffnen und prüfen, Kennung des Schlüssels im Add-on, Meldung „geprüft am“ an Fleet (ein Zeitstempel im Status, keine Mieterdaten), Erinnerung nach 90 Tagen.], [thermoctl, thermoctl-addon, thermoctl-fleet],
  [U4], [Eigener Umzugsassistent ab der Instanz: Ziel-Gateway (nur ohne Betriebsdaten), Vorprüfungen, Notfallblatt scannen oder abtippen (Datei als Rückfall), Schlüsselweitergabe und Einspielen über die bestehenden Wege des Gerätetauschs, Übertragung MariaDB nach SQLite, Hinweis unter „Daten übernehmen“, Zustand „Ohne Rechte“. Sicherheitsrelevant (Grundsatz 4 und 5), Lesen in der Hauptsitzung.], [thermoctl-fleet],
  [U5], [Umzugsbericht als eine Liste, Offenes zuerst, Raum vor jedem Punkt, Handgriff je Gerät auf Tipp, Zahlen in Fleet an der Wohnung.], [thermoctl, thermoctl-fleet],
  [U6], [Labortest am gelieferten CM5: Umzug von einem HA-Add-on mit SQLite und mit MariaDB, Fall D und Fall A, Notfallblatt per Kamera und abgetippt, falsches Blatt bricht ab.], [Labor],
)

== Leitplanken, die gleich bleiben

- Keine neue Befehlsart, kein Rückkanal zur Instanz (Grundsatz 1). Der Merker „Backup jetzt“ ist kein Befehl. Die Kopplung mit Code ist der gebaute Weg. Den Abruf des eigenen Backups für „Backup prüfen“ startet die Instanz, er ist kein Befehl.
- Kein privater Schlüssel in Fleet (Grundsatz 3): Der Backup-Schlüssel entsteht in der Instanz, liegt dort und beim Besitzer. Kein Klartext von Mieterdaten in Fleet (Grundsatz 4).
- Die Prüfungen vor dem Einspielen erzwingt das Gateway (Agent und Wiederherstellungsprogramm), nicht die Fleet-Oberfläche (Grundsatz 5). Ein Gateway mit Betriebsdaten wird nie überschrieben.
- Kein Deploy und keine Änderung an einem Gerät durch dieses Konzept.
