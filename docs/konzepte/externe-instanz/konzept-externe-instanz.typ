// Kurzkonzept externe thermoctl-Instanz: Registrierung, Backups, Umzug aufs Gateway.
// PDF bauen: typst compile konzept-externe-instanz.typ (im selben Ordner).
#set document(title: "Kurzkonzept: externe thermoctl-Instanz, Backups und Umzug aufs Gateway")
#set page(paper: "a4", margin: (x: 1.8cm, y: 1.7cm),
  footer: context [#set text(8pt, fill: gray); thermoctl-fleet · Karte 6ADE9278 · Fassung 5.1 · Stand 5.12.2026, 06:34 #h(1fr) #counter(page).display("1 / 1", both: true)])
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

*Kurzantwort:* Registrierung und verschlüsselte Backups sind auf der Fleet-Seite schon gebaut. Es fehlen vier Teile: die *Kopplung per Link* im Add-on mit dem Herunterladen des Backup-Schlüssels, die *Freigaben* im Add-on, eine *Prüfung des Backups* ohne Umzug und der *Umzug selbst*. Der Umzug baut keinen neuen Weg, sondern nutzt den vorhandenen Gerätetausch aus Spezifikation 15.3 mit einer zweiten Datenquelle. Übertragbar sind Räume, Zeitpläne, Gerätezuordnung, Konten, Matter-Bridge und MQTT-Themen, aus SQLite und aus MariaDB. Zigbee2MQTT kommt nur mit, wenn es im selben System läuft. Läuft es getrennt (wie beim HA-Add-on), sagt das Add-on das deutlich, und die Geräte werden am Gateway neu gekoppelt, mit einer Checkliste je Raum.

*Fassung 5.1 (5.12.):* Alle sechs Fragen sind entschieden. Eingearbeitet ist Linos Antwort zu Frage 1: Der Besitzer bekommt einen *Link*, fügt ihn in der Instanz ein, die Instanz handelt den Rest selbst aus, und er lädt seinen Backup-Schlüssel als *Datei und Notfallblatt (PDF)* herunter. Neu seit Fassung 4: die Fleet-Ansicht mit dem Kopplungslink, die Fehlerfälle der Kopplung im Add-on, kontrastreiche Häkchenfelder und durchgehend „Fleet“ statt „Flotte“ im Add-on. Fassung 5 gleicht die Liste in der Fleet-Ansicht an die echte Seite an und korrigiert Bildunterschriften und Demodaten, Fassung 5.1 vereinheitlicht die Versionsnummer der Beispielinstanz. Zu jedem neuen Bildschirm gibt es eine Variante B mit Empfehlung (Abschnitt Varianten). Zu entscheiden hat Lino nur, ob er bei einer Empfehlung A lieber B möchte.
]

#skizze("bilder/ueberblick.svg", [*Überblick:* Wer sieht was. Hier prüfen: Ist klar, dass Fleet nur Chiffrat und Zahlen bekommt und der Schlüssel beim Besitzer bleibt?])

== Was es schon gibt (gebaut am 2.12., auf `main`)

#table(columns: (3.2cm, 1fr, 2.6cm),
  ..kopf[Baustein][Verhalten][Beleg],
  [Registrieren], [Fleet erzeugt einen Kopplungscode (`XXXX-XXXX-XXXX`, 24 Stunden, einmal gültig, nur als Hash gespeichert). Die Instanz tauscht ihn ausgehend gegen einen Zugangstoken. Das funktioniert hinter NAT, ohne Portfreigabe. Der Link aus Frage 1 verpackt nur Adresse und Code, am Protokoll ändert sich nichts.], [`/v1/external/pair`, Migration 0021],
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

    - Der *Backup-Schlüssel* entsteht in der Instanz und bleibt dort und beim Besitzer. Er lädt ihn als *Schlüsseldatei* und als *Notfallblatt* (PDF mit QR-Code) herunter (Frage 1). Fleet bekommt ihn nie. Ohne ihn ist jedes Backup wertlos, auch für Fleet (Spezifikation 15.1).
    - *Trennen* geht jederzeit von beiden Seiten. Danach sind Zugang und Backups in Fleet gelöscht. Die Instanz läuft unverändert weiter.
    - Fleet kann die Instanz nicht steuern, nicht aktualisieren und keine Einstellung ändern. Es gibt keinen Befehl dafür, und es kommt keiner hinzu.
  ],
)

#table(columns: (4.2cm, 1fr, 1fr),
  ..kopf[Freigabe im Add-on][Ohne Freigabe][Mit Freigabe],
  [*Mit Fleet verbinden* (Link einfügen)], [Keine Verbindung, Fleet weiß nichts von der Instanz.], [Status alle 5 Minuten: Version, Zustand, Zahl der Räume.],
  [*Backups an Fleet senden*\ (aus, bis der Besitzer einschaltet)], [Backups bleiben lokal. Fleet zeigt „Backups nicht freigegeben“.], [Täglich ein verschlüsseltes Backup, dazu vor jedem Versionswechsel. Einschalten erst, wenn der Schlüssel gesichert ist.],
  [*Anfragen „Backup jetzt“ beantworten*], [Der Knopf in Fleet bleibt wirkungslos, Fleet sagt das.], [Die Instanz lädt nach spätestens 5 Minuten ein Backup hoch.],
  [*Umzug* (Schlüsseldatei wählen)], [Kein Gateway kann ein Backup lesen.], [Genau ein Gateway entschlüsselt genau ein Backup.],
)

== Kopplung per Link und Schlüssel (Frage 1, entschieden 4.12.)

Lino: „Vielleicht kann man das so machen, dass der Mieter einfach einen Link bekommt, den er bei der thermoctl Instanz einträgt. Darüber handelt die Instanz dann alles selber aus. Der Mieter kann dann den Backupschlüssel in Form einer Zertifikatsdatei, PDF oder irgendwas anderes runter laden.“ Daraus folgt der Ablauf:

+ Fleet zeigt nach „Instanz registrieren“ einen *Kopplungslink* (`https://fleet…/koppeln#7KQ4-MX2P-R9TD`) zum Kopieren, Mailen oder Ausdrucken. Der Code steht hinter `#`, er landet so in keinem Server-Protokoll. Er gilt weiter 24 Stunden und nur einmal.
+ Der Besitzer fügt den Link im Add-on ein und drückt „Mit Fleet verbinden“. Die Instanz liest Adresse und Code aus dem Link, holt sich den Zugangstoken (gebauter Weg) und *erzeugt ihren Backup-Schlüssel selbst*.
+ Direkt danach lädt der Besitzer *Schlüsseldatei* und *Notfallblatt* herunter und bestätigt, dass er sie außerhalb der HA-Installation gespeichert hat. Erst dann lässt sich „Backups senden“ einschalten. Fehlt der Schlüssel, wäre jedes Backup nutzlos.
+ Die Instanz behält den Schlüssel, damit der Besitzer ihn jederzeit erneut herunterladen kann. Er liegt damit nur auf seinem eigenen System und bei ihm, nie in Fleet (Grundsatz 3).

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m6-koppeln-390-light.png", [*Mockup, Add-on am Handy, hell, noch nicht verbunden (Variante A, Empfehlung):* Kopplungslink einfügen, Prüfung von Adresse und Gültigkeit, Knopf „Mit Fleet verbinden“. Hier prüfen: Weiß man beim ersten Öffnen, woher der Link kommt und was nach dem Verbinden folgt?]),
  bild("bilder/m7-gesichert-390-dark.png", [*Mockup, Add-on am Handy, dunkel, direkt nach dem Verbinden:* Schlüsseldatei und Notfallblatt herunterladen, Häkchen „außerhalb gespeichert“, „Backups senden“ bleibt bis dahin gesperrt. Hier prüfen: Ist klar, warum der Schlüssel vor dem ersten Backup gesichert sein muss?]),
  bild("bilder/m6b-koppeln-code-390-light.png", [*Variante B, Add-on am Handy, hell:* Adresse von Fleet und Kopplungscode abtippen. Hier prüfen: Wäre das als Hauptweg zumutbar, oder reicht es als Rückfall?]),
)

#bild("bilder/m10-fleet-link-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, direkt nach „Instanz registrieren“ (Ausschnitt):* Kopplungslink mit Gültigkeit, „Link kopieren“, „Per E-Mail senden“, „Als PDF drucken“, Code nur zum Abtippen; darunter die Liste mit denselben Spalten wie die echte Seite (Version und Räume, letzte Meldung, Backup, „Trennen“), „Wartet auf Kopplung“ gelb mit „Link anzeigen“ und „Link abgelaufen“ mit „Neuen Link erzeugen“. Hier prüfen: Weiß der Vermieter, was er dem Besitzer geben muss und was bei einem abgelaufenen Link zu tun ist?])

*Wenn die Kopplung scheitert:* Das Add-on sendet und ändert dann nichts und zeigt, wie es weitergeht. Ein abgelaufener oder schon benutzter Link führt zum Vermieter, der in Fleet mit einem Klick einen neuen erzeugt. Ist Fleet nicht erreichbar, bleibt der Link gültig, und „Erneut versuchen“ genügt. Fehlt der Code im Link, sagt das Feld genau das und bietet das Abtippen an.

*Was sich an der Fleet-Liste ändert:* Spalten, Farben und „Trennen“ bleiben wie auf der echten Seite. Neu sind nur „Link anzeigen“ bei „Wartet auf Kopplung“ und „Neuen Link erzeugen“ bei einem abgelaufenen Link; der Zustand „Code abgelaufen“ heißt dann „Link abgelaufen“. Der Untertitel der Seite sagt heute noch „Die Flotte ändert an der Instanz nichts.“ Er wird dabei auf „Fleet“ angeglichen, damit Fleet-Seite und Add-on dasselbe Wort verwenden.

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m9-koppeln-fehler-390-light.png", [*Mockup, Add-on am Handy, hell, Kopplung gescheitert:* Link abgelaufen oder benutzt, Fleet nicht erreichbar, Link unvollständig, jeweils mit Knopf. Hier prüfen: Weiß man in jedem Fall, ob etwas passiert ist und was jetzt zu tun ist?]),
  bild("bilder/m9-koppeln-fehler-390-dark.png", [*Mockup, Add-on am Handy, dunkel, dieselben drei Fehlerfälle:* rotes und gelbes Feld mit Rahmen, Knöpfe mit hellem Rand. Hier prüfen: Bleiben Meldung und Knopf im Dunkeln klar zu erkennen?]),
  bild("bilder/m10-fleet-link-390-light.png", [*Mockup, Fleet am Handy, hell, Kopplungslink:* dieselbe Ansicht wie oben in 390 px, „Link kopieren“ als erster Knopf. Hier prüfen: Lässt sich der Link am Handy ohne Umweg weitergeben?]),
)

== Add-on: Fleet-Verbindung und Freigaben (Mockup)

Eine neue Seite in den Einstellungen des thermoctl-Add-ons. Sie ist die einzige Stelle, an der der Besitzer Fleet etwas erlaubt. Jeder Schalter zeigt „An“ oder „Aus“ auch als Text.

#bildf("bilder/m1-addon-1280-light-ausschnitt.png", [*Mockup, Add-on am Desktop, hell, verbunden (Variante A, Empfehlung, Ausschnitt):* drei Freigaben einzeln, „Das sieht Fleet“ und „Das sieht Fleet nie“, Backup-Schlüssel zum erneuten Herunterladen, Hinweis „Zigbee2MQTT läuft getrennt“. Hier prüfen: Sind die drei Schalter verständlich, und ist „Backups senden“ zu Recht aus, bis man ihn einschaltet?])

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m1-addon-390-dark-ausschnitt.png", [*Mockup, Add-on am Handy, dunkel, verbunden (oberer Ausschnitt):* Verbindungsstatus und die drei Freigaben mit „An“/„Aus“. Hier prüfen: Ist der Schalter im Zustand „Aus“ im Dunkeln klar zu erkennen?]),
  bild("bilder/m1b-addon-ein-schalter-390-light.png", [*Variante B, Add-on am Handy, hell:* ein einziger Schalter „Fleet darf überwachen und sichern“. Hier prüfen: Wäre ein Schalter einfacher genug, um auf die Wahl je Freigabe zu verzichten?]),
)

== Backups: Inhalt, Takt, Aufbewahrung, Prüfung

- *Inhalt:* derselbe Datenpunkt, den thermoctl schon vor Gateway-Updates erstellt (`thermoctl datenpunkt erstellen`): Datenbank als geprüfte Kopie und der Speicher der Matter-Bridge. Das Add-on packt den Datenpunkt, verschlüsselt ihn mit dem öffentlichen Teil des Besitzerschlüssels und lädt ihn hoch. Es gibt *kein zweites Backupformat*.
- *Zigbee2MQTT (entschieden 4.12.):* Läuft es im selben System wie thermoctl, kommt sein Ordner mit (Gerätetabelle, `coordinator_backup.json`, `configuration.yaml`). Läuft es getrennt, etwa als eigenes HA-Add-on, kommt es *nicht* mit. Add-on, Fleet und „Backup prüfen“ zeigen dann „Zigbee2MQTT nicht im Backup, läuft getrennt“, mit dem Rat, es mit dem HA-Backup zu sichern.
- *MariaDB (entschieden 4.12.: gleich mit):* Bei einer Instanz mit MariaDB erstellt der Datenpunkt wie heute einen konsistenten Dump (`mariadb-dump --single-transaction`). Das Gateway nutzt SQLite. Beim Einspielen überträgt es die Tabellen bei gleicher Migrationsrevision in eine frische SQLite-Datenbank, vergleicht die Zeilenzahlen je Tabelle und prüft mit `integrity_check`. Erst danach migriert es auf seine Version. Weicht etwas ab, bricht es ab und das Gateway bleibt leer.
- *Add-on-Einstellungen:* Die Felder ohne Geheimnis (MQTT-Thema, Präfix, Matter-Port, MCP-Modus) kommen als kleine Datei mit ins Backup. Passwörter und Tokens (Meross, MQTT, MCP, `secret_key`) kommen *nicht* mit. Sie werden am Gateway neu eingetragen.
- *Takt:* täglich zu einer zufälligen Minute in der Nacht, auf Knopfdruck aus Fleet (wenn freigegeben) und beim Start mit neuer Version, *bevor* die Datenbank migriert wird.
- *Aufbewahrung:* 14 täglich und 8 wöchentlich je Instanz (gebaut). Ab 36 Stunden ohne Backup zeigt Fleet „Backup überfällig“ (gebaut).
- *Prüfen ohne Umzug (entschieden 4.12.):* „Backup prüfen“ in Fleet. Der Besitzer wählt seine *Schlüsseldatei*. Der Browser lädt das Chiffrat, entschlüsselt es *lokal*, prüft Manifest, Prüfsummen und die Datenbankkopie und zeigt das Ergebnis. Datei und Inhalt verlassen den Browser nicht. Fleet merkt sich nur „geprüft am …“ und erinnert nach 90 Tagen. Das Prüfskript liefert Fleet aus. Dass es unverändert ist, prüft nicht der Nutzer: Es gehört zum signierten Release und wird im Labortest U6 einmal gegengeprüft. Die Oberfläche zeigt keine Prüfsumme.

#bildf("bilder/m2-pruefen-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell (Variante A, Empfehlung, Ausschnitt):* „Backup prüfen“ mit Schlüsseldatei, Ergebnis mit „Zigbee2MQTT nicht enthalten“, Liste der Backups mit Spalte „Geprüft“. Hier prüfen: Ist klar, dass die Datei im Browser bleibt, und reicht das Ergebnis als Nachweis „Wiederherstellen klappt“?])

== Umzug aufs Hardware-Gateway

#skizze("bilder/umzug.svg", [*Ablauf:* sechs Schritte, neu sind nur die Quelle „externe Instanz“ und der Umzugsbericht. Hier prüfen: Ist die Reihenfolge Backup, anhalten, Quelle, Schlüssel, Einspielen, Nacharbeit schlüssig?])

Das neue Gateway (CM5) wird wie jedes andere eingerichtet: Image schreiben, einstecken, in Fleet zuordnen (Spezifikation 15.3). Neu ist im Schritt „Daten übernehmen“ die Quelle *externe Instanz*. Fleet prüft vorher:

#table(columns: (4cm, 1fr, 4.4cm),
  ..kopf[Prüfung][Warum][Wenn sie scheitert],
  [Backup vorhanden und jünger als 24 h], [Sonst fehlen die letzten Änderungen.], [„Backup jetzt anfordern“ anbieten.],
  [Instanz meldet sich nicht mehr], [Zwei thermoctl dürfen nicht dieselbe Heizung schalten.], [Warnung „Instanz läuft noch. Erst im Add-on anhalten.“ Weiter nur mit Bestätigung.],
  [Version Instanz ≤ Version Gateway], [Migrationen laufen nur vorwärts.], [„Erst das Gateway aktualisieren.“],
  [Datenbankart bekannt (SQLite oder MariaDB)], [MariaDB wird beim Einspielen in SQLite übertragen.], [Abbruch mit Grund, Gateway bleibt leer.],
  [Gateway hat noch keine Betriebsdaten], [Der Wiederherstellungsweg schreibt nur in ein leeres Gateway (15.3).], [Abbruch, kein Überschreiben.],
)

Im Schritt „Schlüssel“ wählt der Besitzer seine *Schlüsseldatei*. Im Pilot ist das Lino selbst (Frage 6). Der Browser liest die Datei, verschlüsselt den Schlüssel für genau dieses Gateway, und Fleet leitet nur weiter (wie bei jedem Gerätetausch). Das Gateway entschlüsselt, legt die Daten über das kleine Wiederherstellungsprogramm neben dem Watchdog ab, migriert die Datenbank auf seine Version und schreibt den *Umzugsbericht*.

#bildf("bilder/m3-quelle-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, Schritt 3 „Daten übernehmen“ (Variante A, Empfehlung, Ausschnitt):* drei Quellen, Vorprüfung, Warnung „Die Instanz läuft noch“ mit Häkchen. Hier prüfen: Sind die drei Quellen eindeutig, und stoppt die Warnung rechtzeitig?])

#bildf("bilder/m8-schluessel-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell, Schritt 4 „Schlüssel“ (Variante A, Empfehlung, Ausschnitt):* Schlüsseldatei gewählt und als passend erkannt, „Schlüssel an dieses Gateway senden“, was danach passiert. Hier prüfen: Ist klar, welche Datei gemeint ist und dass Fleet den Schlüssel nicht lesen kann?])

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

Der Bericht steht am Gateway und in Fleet an der Wohnung. Raumnamen zeigt nur die thermoctl-Oberfläche des Gateways, in Fleet stehen nur Zahlen („9 von 14 Geräten wieder da“).

#bild("bilder/m4-bericht-1280-light-ausschnitt.png", [*Mockup, thermoctl am Gateway, Desktop, hell (Variante A, Empfehlung, Ausschnitt):* Kopf mit „8 Punkte offen“, Fortschritt der Neukopplung für Fall D, „Kopplung öffnen (60 s)“ und die Checkliste nach Räumen mit Handgriff je Gerät. „Bitte anpassen“ und „Nicht übertragbar“ folgen darunter und stehen auch in Variante B darunter. Hier prüfen: Weiß man ohne Vorwissen, was als Nächstes zu tun ist?])

#grid(columns: (1fr, 1fr, 1fr), gutter: 10pt,
  bild("bilder/m4-bericht-390-light-ausschnitt.png", [*Mockup, Bericht am Handy, hell (oberer Ausschnitt):* Checkliste beim Gang durch die Wohnung. Hier prüfen: Reicht der Handgriff je Gerät („Obere Taste 5 Sekunden halten“), um ohne Anleitung neu zu koppeln?]),
  bild("bilder/m4b-bericht-offen-zuerst-390-light.png", [*Variante B, Bericht am Handy, hell:* eine Liste, Offenes zuerst, Erledigtes eingeklappt. Hier prüfen: Wäre die flache Liste beim Rundgang besser als die Gliederung nach Räumen?]),
  [
*Anleitung Fall C und D (neu koppeln), wie sie die Checkliste führt:*
+ Am Gateway „Kopplung öffnen“ (60 Sekunden, nutzt den vorhandenen Befehl `kopplung oeffnen`).
+ Raum für Raum: Gerät zurücksetzen (je Modell steht die Taste und Dauer dabei, z. B. Aqara W100: Taste 5 Sekunden).
+ Das Gerät erscheint als neu. Ein Tipp auf seine Zeile in der Checkliste ordnet es Raum und Rolle aus thermoctl zu. Die Zeile wird grün. Ist der Zigbee2MQTT-Ordner im Backup (Fall C), hängt das Gateway Name und Raum anhand der IEEE-Adresse selbst wieder an (Ziel, am Muster zu prüfen).
+ Fehlt ein Gerät nach drei Versuchen: Funkreichweite prüfen, ggf. Router-Gerät näher setzen.
  ],
)


#pagebreak(weak: true)
== Zustände, die die Oberflächen zeigen müssen

#bild(breite: 85%, "bilder/m5-zustaende-1280-light-ausschnitt.png", [*Mockup, Fleet am Desktop, hell:* sechs Zustände, jeder mit nächstem Schritt: noch kein Backup, Gateway spielt ein, Schlüssel passt nicht, Instanz neuer als Gateway, Backup überfällig, ohne Rechte (mit „Lino um das Recht bitten“). Hier prüfen: Ist jeder Zustand ohne Erklärung verständlich, und hat jeder einen Weg weiter?])

#bild(breite: 85%, "bilder/m5-zustaende-1280-dark-ausschnitt.png", [*Mockup, Fleet am Desktop, dunkel:* dieselben sechs Zustände im dunklen Farbschema, die Knöpfe auf den roten Fehlerkästen mit hellem Rand. Hier prüfen: Bleiben Rot und Gelb im Dunkeln lesbar, und heben sich die Knöpfe vom roten Kasten ab?])

== Varianten: Was gezeigt ist und was die Alternative wäre

#table(columns: (3.2cm, 1fr, 1fr, 1fr),
  ..kopf[Bildschirm][A (Empfehlung, oben gezeigt)][B (Alternative)][Warum A],
  [Kopplung im Add-on], [Kopplungslink einfügen (Abschnitt Kopplung)], [Adresse und 12-stelligen Code abtippen (Abschnitt Kopplung)], [Linos Wunsch aus Frage 1. Einfügen statt Abtippen, ein Feld statt zwei. B bleibt als Rückfall, wenn nur ein Ausdruck da ist.],
  [Freigaben], [drei einzelne Schalter], [ein Schalter für alles (Abb. oben)], [Der Besitzer soll Status zeigen können, ohne Backups zu senden. B wäre einfacher, nimmt ihm aber diese Wahl.],
  [Backup prüfen], [in Fleet mit der Schlüsseldatei], [im Add-on mit dem Schlüssel der Instanz (Abb. unten)], [Nur A prüft die Datei, die der Besitzer beim Umzug wirklich braucht. B bestätigt bloß, dass die Instanz sich selbst lesen kann.],
  [Umzug starten], [als Quelle im Gerätetausch (15.3)], [eigener Assistent ab „Externe Instanzen“ (Abb. unten)], [Siehe nächste Tabelle: ein Weg statt zwei.],
  [Schlüssel im Umzug], [Schlüsseldatei wählen], [Notfallblatt scannen oder abtippen (Abb. unten)], [Datei ist ein Schritt ohne Tippfehler. B bleibt als Link „Keine Datei zur Hand?“ erreichbar.],
  [Umzugsbericht], [Checkliste nach Räumen], [eine Liste, Offenes zuerst (Abb. oben)], [Beim Rundgang geht man Raum für Raum. B passt besser, wenn nur wenige Punkte offen sind.],
)

#table(columns: (3.2cm, 1fr, 1fr),
  ..kopf[][Umzug als Quelle im Gerätetausch (Empfehlung)][Eigener Umzugsweg ab der Instanz],
  [Bedienung], [Ein Weg für jedes neue Gateway: einrichten, Quelle wählen, Schlüssel. Wer einmal ein Gerät getauscht hat, kennt ihn.], [Zweiter Einstieg mit eigenem Assistenten. Zwei Wege mit ähnlichem, aber nicht gleichem Verhalten.],
  [Sicherheit], [Nutzt die gelesene und geprüfte Schlüsselweitergabe und das Wiederherstellungsprogramm aus 15.3. Kein neuer Code an der empfindlichsten Stelle.], [Zweiter Pfad für Schlüssel und Einspielen, muss eigens gelesen und getestet werden (Grundsatz 4 und 5).],
  [Aufwand], [Nur die Quelle, die Vorprüfungen und der Bericht sind neu (U4, U5).], [Zusätzlich Assistent, Gateway-Auswahl, eigene Fehlerfälle.],
  [Nachteil], [Man startet am Gateway, nicht an der Instanz. Abhilfe: Auf der Instanzseite steht ein Link „Auf ein Gateway umziehen“, der in die Einrichtung führt.], [Einstieg dort, wo man an die Instanz denkt.],
)

#bildf("bilder/m8b-schluessel-qr-1280-light-ausschnitt.png", [*Variante B, Fleet am Desktop, Schritt „Schlüssel“, hell (Ausschnitt):* Notfallblatt mit der Kamera scannen oder abtippen. Hier prüfen: Taugt das als Rückfall, wenn die Datei fehlt?])

#bildf("bilder/m3b-umzug-eigen-1280-light-ausschnitt.png", [*Variante B, Fleet am Desktop, eigener Umzugsweg, hell (Ausschnitt):* Assistent ab der Instanz mit Wahl des Ziel-Gateways. Hier prüfen: Wiegt der bequemere Einstieg den zweiten Weg auf?])

#bildf("bilder/m2b-pruefen-addon-1280-light-ausschnitt.png", [*Variante B, Add-on am Desktop, hell (Ausschnitt):* „Backup prüfen“ im Add-on ohne Dateiwahl, mit dem Hinweis, dass die heruntergeladene Datei dabei nicht geprüft wird. Hier prüfen: Ist der Hinweis deutlich genug, dass B weniger beweist als A?], breite: 100%)

== Entscheidungen (Fragen auf der Karte)

#table(columns: (0.7cm, 5.2cm, 1fr),
  ..kopf[Nr.][Frage][Stand],
  [1], [Wem gehört der Backup-Schlüssel einer externen Instanz?], [*Entschieden 4.12. (Lino):* Der Besitzer bekommt einen Link, trägt ihn in der Instanz ein, die Instanz handelt alles selbst aus, und er lädt den Backup-Schlüssel als Datei oder PDF herunter. Umsetzung: Schlüssel entsteht in der Instanz, Schlüsseldatei und Notfallblatt, siehe Abschnitt Kopplung.],
  [2], [Wie kommen die Zigbee2MQTT-Daten ins Backup?], [*Entschieden 4.12. (Lino):* „Wenn z2m auf dem Gateway läuft, dann mit sichern. Wenn es getrennt läuft (z.b. HA Addon oder ganz anders), dann nicht mit sichern aber drauf hinweisen.“],
  [3], [Wie wird „Wiederherstellen testen“ nachgewiesen?], [*Entschieden 4.12. (Lino):* „Backup prüfen“ im Browser, Schlüssel bleibt lokal, Erinnerung alle 90 Tage.],
  [4], [Instanzen mit MariaDB: Umzug unterstützen?], [*Entschieden 4.12. (Lino):* MariaDB gleich mit. Übertragung in SQLite beim Einspielen, siehe Abschnitt Backups.],
  [5], [Räume in Fleet: nur Zahl oder auch Namen?], [*Entschieden 4.12. (Lino):* Nur die Zahl, wie gebaut. Namen können Mieterdaten enthalten.],
  [6], [Wo gibt der Besitzer beim Umzug den Schlüssel ein?], [*Entschieden 4.12. (Lino):* „Bis jetzt gibt es nur mich als Betreiber und Pilot Nutzer. Die Mieter bekommen später gleich das Gerät.“ Kein eigener Weg für fremde Besitzer nötig.],
)

Offen für Lino ist nichts. Die Varianten B sind Alternativen zum Vergleich, die Empfehlung A gilt, solange er nichts anderes sagt.

== Umsetzung danach (je eine Karte)

#table(columns: (0.7cm, 1fr, 3.2cm),
  ..kopf[Nr.][Inhalt][Repo],
  [U1], [Add-on-Seite „Fleet-Verbindung“: Kopplungslink einfügen (Code als Rückfall), Schlüssel in der Instanz erzeugen, Schlüsseldatei und Notfallblatt herunterladen, drei Freigaben, Status senden, trennen. In Fleet: Kopplungslink statt nur Code anzeigen, „Link anzeigen“ und „Neuen Link erzeugen“ in der Liste, Untertitel „Fleet“ statt „Flotte“.], [thermoctl, thermoctl-addon, thermoctl-fleet],
  [U2], [Backup im Add-on: Datenpunkt packen, mit `age` verschlüsseln, hochladen (täglich, vor Migration, auf Anfrage). Zigbee2MQTT nur bei gleichem System, sonst Hinweis. SQLite und MariaDB.], [thermoctl, thermoctl-addon],
  [U3], [„Backup prüfen“ im Browser mit Schlüsseldatei, Merker „geprüft am“, Erinnerung nach 90 Tagen, Zustand „Ohne Rechte“ mit Bitte an den Administrator.], [thermoctl-fleet],
  [U4], [Umzugsquelle „externe Instanz“ im Gerätetausch: Vorprüfungen, Schlüsseldatei lesen und weitergeben, Einspielen über das bestehende Wiederherstellungsprogramm, Übertragung MariaDB nach SQLite. Sicherheitsrelevant (Grundsatz 4 und 5), Lesen in der Hauptsitzung.], [thermoctl-fleet],
  [U5], [Umzugsbericht und Zigbee-Checkliste am Gateway, Zahlen in Fleet an der Wohnung.], [thermoctl, thermoctl-fleet],
  [U6], [Labortest am gelieferten CM5: Umzug von einem HA-Add-on mit SQLite und mit MariaDB, Fall D und Fall A, Prüfskript gegen das Release gegenprüfen.], [Labor],
)

== Leitplanken, die gleich bleiben

- Keine neue Befehlsart, kein Rückkanal zur Instanz (Grundsatz 1). Der Merker „Backup jetzt“ ist kein Befehl. Der Kopplungslink ändert das Protokoll nicht.
- Kein privater Schlüssel in Fleet (Grundsatz 3): Der Backup-Schlüssel entsteht in der Instanz, liegt dort und beim Besitzer. Kein Klartext von Mieterdaten in Fleet (Grundsatz 4).
- Die Prüfungen vor dem Einspielen erzwingt das Gateway (Agent und Wiederherstellungsprogramm), nicht die Fleet-Oberfläche (Grundsatz 5). Ein Gateway mit Betriebsdaten wird nie überschrieben.
- Kein Deploy und keine Änderung an einem Gerät durch dieses Konzept.
