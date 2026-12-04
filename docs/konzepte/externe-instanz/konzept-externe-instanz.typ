// Kurzkonzept externe thermoctl-Instanz: Registrierung, Backups, Umzug aufs Gateway.
// PDF bauen: typst compile konzept-externe-instanz.typ (im selben Ordner).
#set document(title: "Kurzkonzept: externe thermoctl-Instanz, Backups und Umzug aufs Gateway")
#set page(paper: "a4", margin: (x: 1.8cm, y: 1.7cm),
  footer: context [#set text(8pt, fill: gray); thermoctl-fleet · Karte 6ADE9278 · Fassung 2 · Stand 4.12.2026, 17:40 #h(1fr) #counter(page).display("1 / 1", both: true)])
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
#show figure: set block(breakable: false)
#show table: it => block(breakable: false, it)

= Externe thermoctl-Instanz: Registrieren, sichern, aufs Gateway umziehen

#text(fill: gray)[Kurzkonzept für Fleet · 4.12.2026 · Karte 6ADE9278 (Lino 1.12.) · Grundlage: Hardwarekonzept 4366C90C (CM5 mit 64 GB eMMC, bestellt), Fleet-Spezifikation Abschnitt 6 und 15, Fleet-Konzept 30.11.]

#kasten(blau)[
*Linos Auftrag (1.12.):* „In Fleet soll man eine externe thermoctl-Instanz registrieren können, z. B. eine, die als Home-Assistant-Add-on läuft. Fleet macht davon Backups, damit man möglichst problemlos auf ein Hardware-Gateway umziehen kann.“

*Kurzantwort:* Registrierung und verschlüsselte Backups sind auf der Fleet-Seite schon gebaut (Schritt 1 und 2, auf `main`). Es fehlen drei Teile: die *Add-on-Seite* (koppeln, Freigaben, Backup hochladen), eine *Prüfung des Backups* ohne Umzug und der *Umzug selbst*. Der Umzug baut keinen neuen Weg, sondern nutzt den vorhandenen Gerätetausch aus Spezifikation 15.3 mit einer zweiten Datenquelle. Übertragbar sind Räume, Zeitpläne, Gerätezuordnung, Konten, Matter-Bridge und MQTT-Themen, aus SQLite und aus MariaDB. Zigbee2MQTT kommt nur mit, wenn es im selben System läuft. Läuft es getrennt (wie beim HA-Add-on), sagt das Add-on das deutlich, und die Geräte werden am Gateway neu gekoppelt, mit einer Checkliste je Raum.

*Fassung 2 (17:40):* Lino hat am 4.12. fünf der sechs Fragen beantwortet (Abschnitt Entscheidungen). Offen ist nur noch Frage 1 (wem der Backup-Schlüssel gehört). Danach folgt die Umsetzung als eigene Karten U1 bis U6.
]

#figure(image("bilder/ueberblick.svg", width: 100%))

== Was es schon gibt (gebaut am 2.12., auf `main`)

#table(columns: (3.2cm, 1fr, 2.6cm),
  ..kopf[Baustein][Verhalten][Beleg],
  [Registrieren], [Fleet erzeugt einen Kopplungscode (`XXXX-XXXX-XXXX`, 24 Stunden, einmal gültig, nur als Hash gespeichert). Die Instanz tauscht ihn ausgehend gegen einen Zugangstoken. Das funktioniert hinter NAT, ohne Portfreigabe.], [`/v1/external/pair`, Migration 0021],
  [Status], [Version, Plattform (Home Assistant oder eigenständig), Zustand (in Ordnung, eingeschränkt, Störung) und die *Zahl* der Räume. Keine Raumnamen, keine Temperaturen. Andere Felder lehnt Fleet ab.], [`/v1/external/status`],
  [Backups], [Die Instanz lädt mit `age` verschlüsselte Dateien hoch. Klartext lehnt Fleet ab. Aufbewahrung 14 täglich und 8 wöchentlich. „Backup jetzt anfordern“ setzt nur einen Merker, den die Instanz abfragen und auch ignorieren darf.], [`/v1/external/backups`, Migration 0022],
  [Trennen], [Beide Seiten können trennen. Dabei löscht Fleet alle Backups dieser Instanz.], [`/v1/external/unpair`],
  [Keine Befehle], [Fleet schickt der Instanz nichts. Die Liste der Befehle bleibt unverändert.], [`CommandType`],
)

#grid(columns: (2.2fr, 1fr), gutter: 10pt,
  bild("bilder/ist-extern-1280-light.png", [*Ist, Fleet am Desktop:* Seite „Externe Instanzen“ mit erfundenen Demodaten (Versionsnummern daher abweichend). Hier prüfen: Reichen Version, Zustand, Räume (Zahl) und Backup-Spalte als Überblick?]),
  bild("bilder/ist-extern-390-dark-ausschnitt.png", [*Ist, Handy, dunkel:* dieselbe Seite, 390 px breit (oberer Ausschnitt).]),
)

== Rechte: Die Instanz bleibt beim Besitzer

Der *Besitzer* betreibt die Instanz, zum Beispiel in seinem Home Assistant. Der *Fleet-Nutzer* (Vermieter, Lino) sieht sie in Fleet. Fleet bekommt nur, was der Besitzer im Add-on freigibt.

#table(columns: (4.2cm, 1fr, 1fr),
  ..kopf[Freigabe im Add-on][Ohne Freigabe][Mit Freigabe],
  [*Mit Fleet verbinden* (Code eintragen)], [Keine Verbindung, Fleet weiß nichts von der Instanz.], [Status alle 5 Minuten: Version, Zustand, Zahl der Räume.],
  [*Backups an Fleet senden*\ (aus, bis der Besitzer einschaltet)], [Backups bleiben lokal. Fleet zeigt „Backups nicht freigegeben“.], [Täglich ein verschlüsseltes Backup, dazu vor jedem Versionswechsel.],
  [*Anfragen „Backup jetzt“ beantworten*], [Der Knopf in Fleet bleibt wirkungslos, Fleet sagt das.], [Die Instanz lädt nach spätestens 5 Minuten ein Backup hoch.],
  [*Umzug* (Schlüssel eingeben)], [Kein Gateway kann ein Backup lesen.], [Genau ein Gateway entschlüsselt genau ein Backup.],
)

- Der *Backup-Schlüssel* entsteht im Add-on und wird dem Besitzer einmal angezeigt (Ausdruck, Passwortmanager). Das Add-on behält nur den öffentlichen Teil. Ohne den Schlüssel ist jedes Backup wertlos, auch für Fleet. Das ist gewollt (Spezifikation 15.1).
- *Trennen* geht jederzeit von beiden Seiten. Danach sind Zugang und Backups in Fleet gelöscht. Die Instanz läuft unverändert weiter.
- Fleet kann die Instanz nicht steuern, nicht aktualisieren und keine Einstellung ändern. Es gibt keinen Befehl dafür, und es kommt keiner hinzu.

== Add-on: Fleet-Verbindung und Freigaben (Mockup)

Eine neue Seite in den Einstellungen des thermoctl-Add-ons. Sie ist die einzige Stelle, an der der Besitzer Fleet etwas erlaubt.

#grid(columns: (2.2fr, 1fr), gutter: 10pt,
  bild("bilder/m1-addon-1280-light.png", [*Mockup, Add-on am Desktop:* Code eintragen, Freigaben einzeln schalten, sehen, was Fleet bekommt. Hier prüfen: Sind die drei Schalter verständlich, und ist „Backups senden“ zu Recht aus, bis man ihn einschaltet?]),
  bild("bilder/m1-addon-390-dark-ausschnitt.png", [*Handy, dunkel:* dieselbe Seite (oberer Ausschnitt).]),
)

== Backups: Inhalt, Takt, Aufbewahrung, Prüfung

- *Inhalt:* derselbe Datenpunkt, den thermoctl schon vor Gateway-Updates erstellt (`thermoctl datenpunkt erstellen`): Datenbank als geprüfte Kopie und der Speicher der Matter-Bridge. Das Add-on packt den Datenpunkt, verschlüsselt ihn mit dem öffentlichen Schlüssel des Besitzers und lädt ihn hoch. Es gibt *kein zweites Backupformat*.
- *Zigbee2MQTT (entschieden 4.12.):* Läuft es im selben System wie thermoctl, kommt sein Ordner mit (Gerätetabelle, `coordinator_backup.json`, `configuration.yaml`). Läuft es getrennt, etwa als eigenes HA-Add-on, kommt es *nicht* mit. Add-on, Fleet und „Backup prüfen“ zeigen dann „Zigbee2MQTT nicht im Backup, läuft getrennt“, mit dem Rat, es mit dem HA-Backup zu sichern.
- *MariaDB (entschieden 4.12.: gleich mit):* Bei einer Instanz mit MariaDB erstellt der Datenpunkt wie heute einen konsistenten Dump (`mariadb-dump --single-transaction`). Das Gateway nutzt SQLite. Beim Einspielen überträgt es die Tabellen bei gleicher Migrationsrevision in eine frische SQLite-Datenbank, vergleicht die Zeilenzahlen je Tabelle und prüft mit `integrity_check`. Erst danach migriert es auf seine Version. Weicht etwas ab, bricht es ab und das Gateway bleibt leer. Fleet sieht davon nur „aus MariaDB übernommen“.
- *Add-on-Einstellungen:* Die Felder ohne Geheimnis (MQTT-Thema, Präfix, Matter-Port, MCP-Modus) kommen als kleine Datei mit ins Backup. Passwörter und Tokens (Meross, MQTT, MCP, `secret_key`) kommen *nicht* mit. Sie werden am Gateway neu eingetragen.
- *Takt:* täglich zu einer zufälligen Minute in der Nacht, auf Knopfdruck aus Fleet (wenn freigegeben) und beim Start mit neuer Version, *bevor* die Datenbank migriert wird. So gibt es immer einen Stand vor dem Update.
- *Aufbewahrung:* 14 täglich und 8 wöchentlich je Instanz (gebaut). Ab 36 Stunden ohne Backup zeigt Fleet „Backup überfällig“ (gebaut).
- *Prüfen ohne Umzug (neu):* „Backup prüfen“ in Fleet. Der Besitzer gibt seinen Schlüssel im Browser ein. Der Browser lädt das Chiffrat, entschlüsselt es *lokal*, prüft Manifest, Prüfsummen und die Datenbankkopie und zeigt das Ergebnis, etwa „6 Räume, 4 Zeitpläne, 14 Geräte, Zigbee2MQTT nicht enthalten (läuft getrennt)“. Schlüssel und Inhalt verlassen den Browser nicht. Fleet merkt sich nur „geprüft am …“ und erinnert nach 90 Tagen. Grenze wie in 15.3: Das Prüfskript liefert Fleet aus. Ein übernommener Server könnte es verändern. Die Seite zeigt deshalb die sha256 des Skripts.

#bild("bilder/m2-pruefen-1280-light.png", [*Mockup, Fleet:* Backups einer Instanz mit „Backup prüfen“. Hier prüfen: Ist klar, dass der Schlüssel im Browser bleibt, und reicht das Ergebnis als Nachweis „Wiederherstellen klappt“?], breite: 92%)

== Umzug aufs Hardware-Gateway

#figure(image("bilder/umzug.svg", width: 100%))

Das neue Gateway (CM5) wird wie jedes andere eingerichtet: Image schreiben, einstecken, in Fleet zuordnen (Spezifikation 15.3). Neu ist im Schritt „Daten übernehmen“ die Quelle *externe Instanz*. Fleet prüft vorher:

#table(columns: (4cm, 1fr, 4.4cm),
  ..kopf[Prüfung][Warum][Wenn sie scheitert],
  [Backup vorhanden und jünger als 24 h], [Sonst fehlen die letzten Änderungen.], [„Backup jetzt anfordern“ anbieten.],
  [Instanz meldet sich nicht mehr], [Zwei thermoctl dürfen nicht dieselbe Heizung schalten.], [Warnung „Instanz läuft noch. Erst im Add-on anhalten.“ Weiter nur mit Bestätigung.],
  [Version Instanz ≤ Version Gateway], [Migrationen laufen nur vorwärts.], [„Erst das Gateway aktualisieren.“],
  [Datenbankart bekannt (SQLite oder MariaDB)], [MariaDB wird beim Einspielen in SQLite übertragen.], [Abbruch mit Grund, Gateway bleibt leer.],
  [Gateway hat noch keine Betriebsdaten], [Der Wiederherstellungsweg schreibt nur in ein leeres Gateway (15.3).], [Abbruch, kein Überschreiben.],
)

Danach gibt der Besitzer seinen Schlüssel im Browser ein. Im Pilot ist das Lino selbst: Er ist einziger Betreiber und Pilotnutzer, Mieter bekommen später gleich ein Gateway (entschieden 4.12., Frage 6). Der Browser verschlüsselt ihn für genau dieses Gateway. Fleet leitet nur weiter (wie bei jedem Gerätetausch). Das Gateway entschlüsselt, legt die Daten über das kleine Wiederherstellungsprogramm neben dem Watchdog ab, migriert die Datenbank auf seine Version und schreibt den *Umzugsbericht*.

#bild("bilder/m3-quelle-1280-light.png", [*Mockup, Fleet:* Gateway einrichten, Schritt „Daten übernehmen“ mit der neuen Quelle. Hier prüfen: Sind die drei Quellen eindeutig, und stoppt die Warnung „Instanz läuft noch“ rechtzeitig?], breite: 92%)

== Was mitkommt und was nicht

#table(columns: (3.6cm, 2.2cm, 1fr),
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

#figure(image("bilder/zigbee.svg", width: 100%))

Fall D ist beim HA-Add-on der Normalfall, weil Zigbee2MQTT dort getrennt läuft und nicht mitgesichert wird (Entscheidung 4.12.). Grundlage für B und C: Zigbee2MQTT überträgt ein Netz aus `coordinator_backup.json` nur auf einen Stick derselben Treiberfamilie (Z-Stack zu Z-Stack, ember zu ember). Zwischen den Familien hilft nur Neukoppeln. Ein inoffizieller Weg über zigpy-cli wird nicht eingeplant. Der Dongle Max am Gateway ist ein EFR32MG24 (ember). Quellen: #link("https://github.com/Koenkk/zigbee2mqtt/discussions/26716")[Zigbee2MQTT, Diskussion 26716], #link("https://smarthomescene.com/guides/how-to-migrate-your-zigbee-network-to-a-new-coordinator/")[SmartHomeScene, Koordinator wechseln], #link("https://support.smlight.tech/supportcenter/public/en/blog/z2m_backup_wrong")[SMLIGHT, „backup not for EmberZNet“].

#colbreak()
== Umzugsbericht und Zigbee-Checkliste (Mockup)

Der Bericht steht am Gateway und in Fleet an der Wohnung. Er zeigt *keine* Raumnamen in Fleet, nur in der thermoctl-Oberfläche des Gateways. In Fleet stehen nur Zahlen („9 von 14 Geräten wieder da“).

#grid(columns: (2.2fr, 1fr), gutter: 10pt,
  bild("bilder/m4-bericht-1280-light.png", [*Mockup, thermoctl am Gateway:* Umzugsbericht mit Checkliste für Fall D (Zigbee2MQTT lief getrennt). Hier prüfen: Weiß man ohne Vorwissen, was als Nächstes zu tun ist?]),
  bild("bilder/m4-bericht-390-light-ausschnitt.png", [*Handy, hell:* Checkliste beim Gang durch die Wohnung (oberer Ausschnitt).]),
)

*Anleitung Fall C und D (neu koppeln), wie sie die Checkliste führt:*
+ Am Gateway „Kopplung öffnen“ (60 Sekunden, nutzt den vorhandenen Befehl `kopplung oeffnen`).
+ Raum für Raum: Gerät zurücksetzen (je Modell steht die Taste und Dauer dabei, z. B. Aqara W100: Taste 5 Sekunden).
+ Das Gerät erscheint als neu. Ein Tipp auf seine Zeile in der Checkliste ordnet es Raum und Rolle aus thermoctl zu. Die Zeile wird grün. Ist der Zigbee2MQTT-Ordner im Backup (Fall C), hängt das Gateway Name und Raum anhand der IEEE-Adresse selbst wieder an (Ziel, am Muster zu prüfen).
+ Fehlt ein Gerät nach drei Versuchen: Funkreichweite prüfen, ggf. Router-Gerät näher setzen.

== Zustände, die die Oberflächen zeigen müssen

#bild("bilder/m5-zustaende-1280-light.png", [*Mockup, Fleet, hell:* leer, Laden, Fehler, überfällig und ohne Rechte. Hier prüfen: Ist jeder Zustand ohne Erklärung verständlich?], breite: 88%)
#bild("bilder/m5-zustaende-1280-dark.png", [*Dasselbe dunkel.* Hier prüfen: Bleiben Rot und Gelb im Dunkeln gut lesbar?], breite: 88%)

#pagebreak()
== Entscheidungen (Fragen auf der Karte)

#table(columns: (0.7cm, 5.2cm, 1fr),
  ..kopf[Nr.][Frage][Stand],
  [1], [Wem gehört der Backup-Schlüssel einer externen Instanz?], [*Offen.* Empfehlung: Besitzer erzeugt eigenen Schlüssel im Add-on · Alternative: Vermieter-Schlüssel wie bei den Basisstationen],
  [2], [Wie kommen die Zigbee2MQTT-Daten ins Backup?], [*Entschieden 4.12. (Lino):* „Wenn z2m auf dem Gateway läuft, dann mit sichern. Wenn es getrennt läuft (z.b. HA Addon oder ganz anders), dann nicht mit sichern aber drauf hinweisen.“],
  [3], [Wie wird „Wiederherstellen testen“ nachgewiesen?], [*Entschieden 4.12. (Lino):* „Backup prüfen“ im Browser, Schlüssel bleibt lokal, Erinnerung alle 90 Tage.],
  [4], [Instanzen mit MariaDB: Umzug unterstützen?], [*Entschieden 4.12. (Lino):* MariaDB gleich mit. Übertragung in SQLite beim Einspielen, siehe Abschnitt Backups.],
  [5], [Räume in Fleet: nur Zahl oder auch Namen?], [*Entschieden 4.12. (Lino):* Nur die Zahl, wie gebaut. Namen können Mieterdaten enthalten.],
  [6], [Wo gibt der Besitzer beim Umzug den Schlüssel ein?], [*Entschieden 4.12. (Lino):* „Bis jetzt gibt es nur mich als Betreiber und Pilot Nutzer. Die Mieter bekommen später gleich das Gerät.“ Kein eigener Weg für fremde Besitzer nötig.],
)

== Umsetzung danach (je eine Karte, erst nach Linos Entscheidung)

#table(columns: (0.7cm, 1fr, 3.2cm),
  ..kopf[Nr.][Inhalt][Repo],
  [U1], [Add-on-Seite „Fleet-Verbindung“: Code eintragen, drei Freigaben, Schlüssel erzeugen und einmal anzeigen, Status senden, trennen.], [thermoctl, thermoctl-addon],
  [U2], [Backup im Add-on: Datenpunkt packen, mit `age` verschlüsseln, hochladen (täglich, vor Migration, auf Anfrage). Zigbee2MQTT nur bei gleichem System, sonst Hinweis. SQLite und MariaDB.], [thermoctl, thermoctl-addon],
  [U3], [„Backup prüfen“ im Browser, Merker „geprüft am“, Erinnerung nach 90 Tagen.], [thermoctl-fleet],
  [U4], [Umzugsquelle „externe Instanz“ im Gerätetausch: Vorprüfungen, Schlüsselweitergabe, Einspielen über das bestehende Wiederherstellungsprogramm, Übertragung MariaDB nach SQLite. Sicherheitsrelevant (Grundsatz 4 und 5), Lesen in der Hauptsitzung.], [thermoctl-fleet],
  [U5], [Umzugsbericht und Zigbee-Checkliste am Gateway, Zahlen in Fleet an der Wohnung.], [thermoctl, thermoctl-fleet],
  [U6], [Labortest am gelieferten CM5: Umzug von einem HA-Add-on mit SQLite und mit MariaDB, Fall D (Zigbee2MQTT getrennt) und Fall A (Stick und Zigbee2MQTT-Ordner ziehen mit).], [Labor],
)

== Leitplanken, die gleich bleiben

- Keine neue Befehlsart, kein Rückkanal zur Instanz (Grundsatz 1). Der Merker „Backup jetzt“ ist kein Befehl.
- Kein privater Schlüssel in Fleet (Grundsatz 3). Kein Klartext von Mieterdaten in Fleet (Grundsatz 4).
- Die Prüfungen vor dem Einspielen erzwingt das Gateway (Agent und Wiederherstellungsprogramm), nicht die Fleet-Oberfläche (Grundsatz 5). Ein Gateway mit Betriebsdaten wird nie überschrieben.
- Kein Deploy und keine Änderung an einem Gerät durch dieses Konzept.
