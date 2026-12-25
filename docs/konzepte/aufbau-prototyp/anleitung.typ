// Aufbau-Anleitung für den ersten thermoctl-Prototypen (Karten 522A13B8, E66885D2).
// PDF bauen: typst compile anleitung.typ (im selben Ordner).
// tests/test_aufbau_anleitung.py führt die Befehle aus den ```sh-Blöcken gegen den Code aus.
#set document(title: "thermoctl-Prototyp: zusammenbauen und erstmals starten")
#set page(paper: "a4", margin: (x: 1.7cm, y: 1.5cm),
  footer: context [#set text(8pt, fill: gray); thermoctl-fleet · Karte E66885D2 · Abbild v0.12.0 · Stand 25.12.2026 #h(1fr) #counter(page).display("1 / 1", both: true)])
#set text(lang: "de", size: 10pt, font: "Helvetica Neue", fallback: false)
#set par(justify: false, leading: 0.55em)
#show table: it => block(breakable: false, it)
#show raw: set text(font: "Menlo", size: 8.2pt)
#show raw.where(block: true): it => block(fill: rgb("#f2f4f6"), inset: 7pt, radius: 3pt, width: 100%, breakable: false, it)
#show heading.where(level: 1): set text(16pt)
#show heading.where(level: 2): it => block(above: 1.1em, below: 0.7em, sticky: true, text(12.5pt, fill: rgb("#1f4e79"), it.body))
#show heading.where(level: 3): it => block(above: 0.9em, below: 0.5em, sticky: true, text(10.5pt, it.body))
#set table(stroke: 0.5pt + rgb("#b8c0c8"), inset: 4.5pt)
#let kopf(..xs) = table.header(..xs.pos().map(x => text(weight: "bold", x)))
#let kasten(c, body) = block(fill: c, inset: 8pt, radius: 4pt, width: 100%, breakable: false, body)
#let rot = rgb("#fdeaea")
#let gelb = rgb("#fdf5e2")
#let gruen = rgb("#e6f4e7")
#let erfolg(body) = kasten(gruen)[*Geschafft, wenn:* #body]
#let k = box(width: 8pt, height: 8pt, stroke: 0.7pt)
#let linie = box(width: 1fr, stroke: (bottom: 0.5pt), height: 9pt)

= thermoctl-Prototyp: zusammenbauen und erstmals starten
CM5 auf dem Waveshare CM5-IO-WIRELESS-BASE · für Lino, ab 28.12. · Reihenfolge von oben nach unten

#kasten(rot)[*Diese Fassung gilt für das Abbild v0.12.0. Alle früheren Fassungen sind überholt* (auch die mit Schritt 6c), ebenso der Hinweis „Zertifikat sichern“. Ist das Modul noch mit v0.5.0 beschrieben: ab Schritt 3 neu machen, es wird überschrieben. Den Ordner `~/thermoctl-aufbau` vorher löschen; deine Schlüssel in `~/.ssh` bleiben.]

#kasten(gelb)[
*So läuft es:* In Fleet die Basisstation vorbereiten (Schritt 3d), das Abbild auf den Speicher schreiben, einschalten. Das Gateway meldet sich selbst bei Fleet. Du liest am Gerät einen kurzen Bestätigungscode ab und tippst ihn in Fleet ein. Danach ist es online.

*Was noch nicht geht:* *Neue Versionen spielt Fleet noch nicht auf*, dafür schreibst du das Abbild neu. *WLAN ist abgeschaltet*, das Gateway braucht das Netzwerkkabel. Antenne trotzdem montieren.
]

== Vorher: Fleet auf v0.12.0 bringen

Die Seite „Basisstation vorbereiten“ der älteren Fleet-Fassungen verlangt noch einen Fingerabdruck des Zertifikats. Deshalb zuerst den Fleet-Server aktualisieren (Weg in der Release-Notiz zu v0.12.0). In Fleet muss unter *Einstellungen > Adresse und Proxy* die öffentliche `https://`-Adresse stehen.

== Bereitlegen

#table(columns: (auto, 1fr, 1.15fr),
  kopf[da?][Teil][Hinweis],
  k, [Raspberry Pi CM5, Aufdruck *CM5102064*], [Das ist das Modul mit 64 GB eingebautem Speicher (eMMC). Prüfen in Schritt 1.],
  k, [Waveshare CM5-IO-WIRELESS-BASE mit Gehäuse], [Schrauben und Schraubendreher liegen laut Waveshare bei.],
  k, [Kühler CM5-FAN-3007-B-5V], [Kommt auf das Modul.],
  k, [Antennenkit Raspberry Pi (WLAN/Bluetooth)], [Kurzes Kabel mit winzigem Stecker plus Stabantenne.],
  k, [Knopfzelle CR1220], [Hält die Uhr ohne Strom.],
  k, [*USB-C-auf-USB-C-Kabel mit Datenleitungen*], [*Nicht bestellt.* Bestellt war auch kein USB-A-auf-USB-C. Das USB-C-auf-USB-C-Ladekabel eines iPhone (ab 15), iPad oder MacBook überträgt Daten und reicht. *Ein MagSafe-Kabel passt nicht ans Board.* Reine Ladekabel ohne Datenleitungen gehen auch nicht.],
  k, [Mac mit freiem USB-C-Anschluss, Internet, `brew` und `gh`], [Andere USB-Festplatten vorher abziehen, damit du nicht die falsche überschreibst.],
  k, [Netzwerkkabel zum Router], [*Pflicht:* Darüber meldet sich das Gateway bei Fleet.],
  k, [Stift, Ausdruck der letzten Seite, Umschlag], [Für den Notschlüssel.],
  k, [Zugang zu Fleet im Browser], [Für Schritt 3d und Schritt 9.],
  k, [Nur für Messung M1: USB-Seriell-Adapter *3,3 V* mit zwei Steckkabeln], [Nicht Teil der Bestellung. Ohne Adapter: M1 nur halb (Aufdruck ablesen).],
  k, [Nur für Messung M2: USB-Hub oder USB-C-Strommessgerät, 12-V-Netzteil, Elektrofachkraft], [Fehlt etwas davon: M2 weglassen.],
)

*Brauchst du nicht:* einen Boot-Jumper (dieses Board hat dafür einen kleinen Schalter *BOOT*), das 12-V-Netzteil (nur für Messung M2), den Sonoff Dongle Max, die LTE-Antenne und ein LTE-Modul (nicht bestellt).

*Fehlt noch für später:* USB-A-auf-USB-C-Kabel (Dongle), Hutschienen-Clip, 12-V-Leitung mit Aderendhülsen, zwei Löcher 6,5 mm im Gehäuse für die Antennen, und falls du keine hast: USB-Seriell-Adapter 3,3 V (M1), USB-Hub oder USB-C-Strommessgerät (M2).

#kasten(rot)[
*Strom, bitte lesen*
- Beim Einrichten versorgt *nur das USB-C-Kabel vom Mac* das Board. Kein Netzteil an DC-Buchse oder Klemmen.
- *Nie 12 V und USB-C zum Mac gleichzeitig.* Waveshare sagt nicht, ob das sicher ist, und im Schaltplan gibt es einen Weg, auf dem das Board selbst 5 V auf den USB-C-Anschluss legen kann. Der Mac-Anschluss könnte Schaden nehmen.
- DC-Buchse und DC-Schraubklemme nie gleichzeitig benutzen (Waveshare).
- *Das 12-V-Netzteil (230 V) schließt nur eine Elektrofachkraft an.*
]

== Übersicht: wo was ist

#figure(image("platine.svg", width: 92%, alt: "Platine von oben: TYPE-C und Schalter BOOT oben links, Batteriehalter links, Platz fürs CM5 rechts mit Antennenbuchse rechts unten, darunter die Buchse FAN, Klemmen unten"), caption: [Die offene Platine von oben, Buchsen hinten. Eigene Skizze, nicht maßstäblich; Lage der Teile nach dem Bauteilbild von Waveshare (`docs.waveshare.com/CM5-IO-WIRELESS-BASE`). Der Aufdruck auf deiner Platine gilt.])

== Schritt 1: Prüfen, dass es das richtige Modul ist

Die Nummer *CM5102064* steht auf der Schachtel. Auf dem Modul selbst findest du oben, in einer Ecke, ein kleines Feld *MEMORY / eMMC*: Dort muss die Markierung bei *2G* (Arbeitsspeicher) und bei *64G* (eMMC) sitzen.

#table(columns: (auto, auto, auto, auto),
  kopf[CM5][1][02][064],
  [Compute Module 5], [1 = mit WLAN], [2 GB Arbeitsspeicher], [64 GB eMMC],
)

Steht am Ende *000* (zum Beispiel CM5102000), ist es die „Lite“ ohne Speicher. Dann hier aufhören und Bescheid geben. Die letzte Probe kommt in Schritt 4: Nur ein Modul mit eMMC taucht am Mac als Platte auf.

== Schritt 2: Modul, Antenne, Kühler, Batterie

Strom ist ab. Vorher einmal an die Heizung oder anderes geerdetes Metall fassen. Gehäuse aufschrauben und vor dem Zumachen ein Foto machen.

#figure(image("stecken.svg", width: 100%, alt: "Antennenkabel ans Modul, Modul auf die zwei Steckerleisten, darauf Wärmeleitpad und Kühler"), caption: [Ablauf von links nach rechts, nicht maßstäblich. Antennenbuchse und Funk-Kappe rechts unten, beim Funk-Zeichen ((•.])

+ *Antennenkabel zuerst:* den winzigen runden Stecker senkrecht auf die Buchse am Modul drücken, bis er klickt. Später kommt man schlecht heran.
+ *Modul stecken:* Richtung beachten. Die Modulseite mit der Antennenbuchse und der silbernen Funk-Kappe (FCC, CE) zeigt zum Funk-Zeichen *((•* am rechten Rand des Umrisses, also zur Buchse FAN. Falsch herum passen die Löcher auch, das kann das Modul zerstören. Die vier Löcher liegen über den vier Löchern des Umrisses, nichts steht über. Auf beiden Steckerleisten gleichmäßig drücken, bis es flach sitzt. Nicht verkanten. Waveshare beschreibt die Richtung nicht in Worten, sie folgt aus dem Platinenaufdruck. Siehst du kein Funk-Zeichen oder bist du unsicher: nicht einschalten, Foto schicken.
+ *Kühler:* Wärmeleitpad zwischen Kühler und Modul, festschrauben, Lüfterstecker in die 4-polige Buchse *FAN*.
+ *Batterie* CR1220 in den Halter (Plus-Seite wie am Halter markiert).
+ Das andere Ende des Antennenkabels (SMA, mit Gewinde) nach außen führen und die Stabantenne aufschrauben. Ohne Bohrung erst einmal einfach aus der offenen Seite hängen lassen.
+ Den Schalter *BOOT* auf der Platine suchen. Gehäuse noch offen lassen, bis er bedient ist.

#erfolg[Modul liegt flach und fest, Antenne klickt am Modul, Lüfterkabel steckt, nichts Metallisches liegt lose im Gehäuse.]

== Schritt 3: Den Mac vorbereiten

Alle Befehle im Programm *Terminal*, alle im selben Fenster, in dieser Reihenfolge.

=== 3a Werkzeuge

```sh
brew install rpiboot e2fsprogs age python@3.13 gh
mkdir -p ~/thermoctl-aufbau && cd ~/thermoctl-aufbau
git clone https://github.com/MagicalWig34653/thermoctl-fleet
git -C thermoctl-fleet checkout v0.12.0
```

Dann das Flash-Programm einrichten:

```sh
cd ~/thermoctl-aufbau/thermoctl-fleet
python3.13 -m venv .venv && .venv/bin/pip install .
```

Ist `gh` noch nicht angemeldet: `gh auth login`.

#erfolg[`which rpiboot` zeigt einen Pfad, und `pip` endet mit „Successfully installed“.]

=== 3b Abbild herunterladen

Eine Zeile, die mit `\` endet, geht in der nächsten weiter: alle zusammen kopieren.

Das Abbild hängt am Release *v0.12.0* auf GitHub (Raspberry-Pi-Abbild und Prüfsummen). Der Befehl `git … checkout v0.12.0` aus 3a holt das Flash-Programm vom selben Stand; den Hinweis „detached HEAD“ kannst du ignorieren.

```sh
gh release download v0.12.0 \
  --repo MagicalWig34653/thermoctl-fleet \
  --pattern '*lite.img.xz' --pattern SHA256SUMS \
  --dir ~/thermoctl-aufbau/abbild
cd ~/thermoctl-aufbau/abbild
grep lite SHA256SUMS | shasum -a 256 -c
IMG="$(ls ~/thermoctl-aufbau/abbild/*.img.xz)"
```

#erfolg[`shasum` meldet hinter dem Dateinamen `OK`. Steht dort etwas anderes, die Datei löschen und neu laden.]

=== 3c Techniker-Schlüssel anlegen (einmalig)

Damit meldest du dich später per SSH an. Die *CA* ist der Stempel, mit dem du deinen eigenen Schlüssel beglaubigst. Nur ihr öffentlicher Teil (`.pub`) kommt auf das Gerät. Beide Fragen nach einem Passwort mit einem Passwort beantworten und im Passwortmanager ablegen.

```sh
ssh-keygen -t ed25519 -f ~/.ssh/thermoctl-technician-ca \
  -C thermoctl-technician-ca
ssh-keygen -t ed25519 -f ~/.ssh/thermoctl-techniker -C thermoctl-techniker
ssh-keygen -s ~/.ssh/thermoctl-technician-ca -I lino -n techniker -V +8h \
  ~/.ssh/thermoctl-techniker.pub
```

Gibt es die Dateien schon, nicht überschreiben (Frage mit `n` beantworten), nur den dritten Befehl (die letzten zwei Zeilen) ausführen. Die Beglaubigung gilt 8 Stunden; ist sie abgelaufen, den dritten Befehl erneut.

#erfolg[Der dritte Befehl meldet `Signed user key`, und es gibt jetzt die Datei `~/.ssh/thermoctl-techniker-cert.pub`.]

=== 3d In Fleet vorbereiten

Im Browser in Fleet, Menü *Einrichtung*:

+ Gibt es noch keine: unter *Objekte & Wohnungen* erst *Liegenschaft anlegen*, dann *Wohnung anlegen*.
+ Unter *Basisstationen* auf *Gerät registrieren* und die neue Basisstation eintragen.
+ Bei dieser Basisstation auf *Vorbereiten*, dann *Registrierungscode erzeugen*. Der Code wird *nur einmal* gezeigt und gilt 24 Stunden. Die Seite offen lassen.

Adresse und Code im Terminal eintragen (deine Werte statt der Beispiele):

```sh
FLEET=https://fleet.example.invalid
CODE=dein-code-aus-fleet
echo "$FLEET $CODE"
```

Das Zertifikat des Servers prüft das Gateway selbst, da ist nichts einzutragen.

#erfolg[Es erscheinen zwei Werte: die Adresse von Fleet und der Code.]

=== 3e Zwei Schlüssel für die Sicherung (einmalig)

Das Gateway sichert täglich verschlüsselt zu Fleet. Lesen kannst es nur du, mit einem dieser zwei Schlüssel: einer für den Alltag, einer als Reserve. Ohne beide lehnt das Gateway Sicherungen ab.

```sh
age-keygen -o ~/.ssh/thermoctl-sicherung.key
age-keygen -o ~/.ssh/thermoctl-sicherung-reserve.key
BACKUP="$(age-keygen -y ~/.ssh/thermoctl-sicherung.key)"
RESERVE="$(age-keygen -y ~/.ssh/thermoctl-sicherung-reserve.key)"
echo "$BACKUP $RESERVE"
```

Gibt es die Dateien schon, nur die letzten drei Zeilen ausführen. Den Reserveschlüssel danach auf einen USB-Stick legen, den Alltagsschlüssel in den Passwortmanager.

#erfolg[Es erscheinen zwei verschiedene Werte, beide beginnen mit `age1`.]

== Schritt 4: Den eingebauten Speicher am Mac sichtbar machen

#figure(image("flashen.svg", width: 100%, alt: "Mac mit rpiboot, USB-C-Datenkabel zum Board an TYPE-C, Schalter BOOT auf ON"), caption: [Für Schritt 4 bis 6 genau so verkabeln. Sonst nichts anstecken (Waveshare: sonst reicht der Strom nicht).])

+ USB-C-Kabel ist am Board *noch nicht* eingesteckt.
+ Schalter *BOOT* auf *ON* (das ist der nRPIBOOT-Jumper anderer Boards).
+ Im Terminal starten, das Mac-Passwort eingeben. Das Programm wartet:

```sh
sudo rpiboot \
  -d "$(brew --prefix rpiboot)/share/rpiboot/mass-storage-gadget64"
```

#block(breakable: false)[
4. Jetzt das USB-C-Kabel in die Buchse *TYPE-C* stecken. Es laufen Textzeilen durch, dann endet das Programm.
5. Meldet macOS „Das eingelegte Medium war nicht lesbar“: auf *Ignorieren* klicken (nicht auf Initialisieren).
6. Nach etwa 10 Sekunden:
]

```sh
diskutil list external physical
```

#erfolg[Es gibt eine neue Platte mit rund *64 GB* (macOS zeigt je nach Zählweise etwa 62 bis 64 GB). Merke dir ihren Namen, zum Beispiel `/dev/disk4`. Das ist die eMMC. Taucht keine auf: Kabel ziehen, Schalter BOOT prüfen, `rpiboot` neu starten, anderes Kabel probieren.]

== Schritt 5: Abbild schreiben und Notschlüssel notieren

#kasten(rot)[*Alles auf der gewählten Platte wird gelöscht.* Nimm die Nummer der 64-GB-Platte aus Schritt 4, keine andere. Lege den Ausdruck der letzten Seite bereit: Der Notschlüssel wird *nur einmal* angezeigt.]

Im selben Terminalfenster wie Schritt 3 (sonst die Zeilen mit `IMG=`, `FLEET=`, `CODE=`, `BACKUP=` und `RESERVE=` wiederholen). `diskN` durch deine Nummer ersetzen:

```sh
DISK=/dev/diskN
cd ~/thermoctl-aufbau/thermoctl-fleet
.venv/bin/python -m tools.flash_image flash \
  --image "$IMG" --disk "$DISK" \
  --fleet-address "$FLEET" \
  --registration-code "$CODE" \
  --backup-recipient "$BACKUP" --backup-recipient "$RESERVE"
```

Zur Bestätigung den Plattennamen genau abtippen (`/dev/diskN`), dann fragt `sudo` nach dem Mac-Passwort. Schreiben und Zurücklesen dauern mehrere Minuten.

WLAN-Daten brauchst du nicht mitzugeben (WLAN ist in diesem Abbild abgeschaltet). Meldet das Programm `Operation not permitted`: in den Systemeinstellungen unter Datenschutz & Sicherheit dem Terminal „Festplattenvollzugriff“ geben und Terminal neu öffnen.

#erfolg[Es erscheinen `verification OK` und `done, boot partition at /Volumes/bootfs`, darunter der Notschlüssel aus sechs Vierergruppen. *Sofort auf den Ausdruck schreiben*, mit Bindestrichen. Terminal danach nicht weitergeben.]

== Schritt 6: Antenne einschalten und Techniker-CA hinterlegen

Beides passiert, solange die eMMC noch am Mac hängt, *vor dem ersten Start*.

*6a Externe Antenne.* Ohne diese Zeile benutzt das Modul später seine winzige eingebaute Antenne.

```sh
printf 'dtparam=ant2\n' >> /Volumes/bootfs/config.txt
tail -n 4 /Volumes/bootfs/config.txt
```

*6b Öffentlichen CA-Schlüssel auf das Gerät.* Das Flash-Programm kann das noch nicht, und macOS kann das Systemlaufwerk (Linux-Format) nicht selbst öffnen. `debugfs` aus `e2fsprogs` legt genau diese eine Datei ab.

```sh
DEBUGFS=/opt/homebrew/opt/e2fsprogs/sbin/debugfs
CA=$HOME/.ssh/thermoctl-technician-ca.pub
diskutil unmountDisk "$DISK"
sudo $DEBUGFS -w -R "write $CA /etc/ssh/thermoctl-technician-ca.pub" "$DISK"s2
sudo $DEBUGFS -R "stat /etc/ssh/thermoctl-technician-ca.pub" "$DISK"s2
diskutil eject "$DISK"
```

#erfolg[Bei 6a steht `dtparam=ant2` als letzte Zeile. Bei 6b zeigt `stat`: `Mode: 0644`, `User: 0`, `Group: 0`. `eject` meldet „ejected“.]

Danach: USB-C-Kabel ziehen, Schalter *BOOT zurück auf OFF* (entspricht „Jumper entfernen“), Gehäuse schließen.

== Schritt 7: Erster Start über USB-C

+ Netzwerkkabel zum Router in *ETH*.
+ USB-C-Kabel vom Mac in *TYPE-C*. Das Board startet. Es startet beim ersten Mal von selbst neu (Speicher vergrößern): *5 Minuten warten.*
+ Der Mac erkennt ein neues Netzwerkgerät („thermoctl Gateway (Technikerzugang)“) und bekommt seine Adresse *von selbst* (aus dem Netz `172.30.7.0/28`, also `172.30.7.2` bis `172.30.7.14`). Du stellst nichts ein. Dein Internet am Mac läuft weiter wie vorher.
+ Prüfen:

```sh
ping -c 3 172.30.7.1
```

#erfolg[Drei Antworten, `0.0% packet loss`. Die Status-LED *STAT* leuchtet oder blinkt, der Lüfter darf anlaufen.]

Keine Antwort? In Systemeinstellungen > Netzwerk das Gerät öffnen > Details > TCP/IP: IPv4 muss auf *DHCP* stehen (nicht „Manuell“).

Kommt nach 10 Minuten nichts: Kabel ziehen, 10 Sekunden warten, neu stecken. Steht BOOT wirklich auf OFF? Die Netzwerkbuchse ETH nimmt absichtlich keine Anmeldung an, such das Gerät dort also nicht.

== Schritt 8: Anmelden

*Weg 1, SSH (mit dem Schlüssel aus 3c):*

```sh
ssh -i ~/.ssh/thermoctl-techniker techniker@172.30.7.1
```

Beim ersten Mal die Frage nach dem Fingerabdruck mit `yes` beantworten.

*Weg 2, Konsole (mit dem Notschlüssel, geht auch ohne Netzwerk).* Diesen Weg *einmal testen*, damit du weißt, dass der Notschlüssel auf dem Blatt stimmt.

```sh
ls /dev/cu.usbmodem*
```

Den angezeigten Namen statt `NAME` einsetzen. Stehen mehrere da, andere Adapter abziehen und `ls` wiederholen.

```sh
screen /dev/cu.usbmodemNAME 115200
```

Einmal Enter drücken. Benutzer `techniker`, Passwort = Notschlüssel samt Bindestrichen (beim Tippen unsichtbar). Konsole verlassen: im Menü erst `q` (Abmelden), dann `Ctrl-A`, `K`, `y`.

#erfolg[Nach der Anmeldung erscheint ein nummeriertes Menü (Status, Netzwerk, …). Beide Wege führen in dasselbe Menü.]

== Schritt 9: In Fleet bestätigen

+ Im Menü am Gerät `5` (View logs), dann `4` (Fleet registration) wählen. Dort steht hinter „verification code“ ein Code wie `ABCD-1234`. Steht er noch nicht da: eine Minute warten und noch einmal wählen.
+ In Fleet unter *Einrichtung > Basisstationen* auf *Geräteregistrierungen bestätigen*. Dort steht das Gateway.
+ Wohnung wählen, den Code eintippen, als Grund zum Beispiel „Erstinstallation“, dann *Bestätigen und zuweisen*.

#erfolg[Nach etwa zwei Minuten steht auf der Seite der Wohnung in Fleet bei *Letzter Kontakt* „vor < 1 Min.“. Am Gerät ist nichts weiter zu tun, auch nicht nach einem Neustart.]

== Schritt 10: thermoctl auf dem Gateway einrichten

Fleet zeigt nach Schritt 9 noch „Heizungssteuerung nicht erreichbar“. Das ist richtig: thermoctl läuft schon, wartet aber auf seinen ersten Benutzer.

+ Im Menü am Gerät `5` (View logs), dann `5` (Heating controller). Die Zeile mit „Einmal-Token“ enthält den Code am Ende. Er gilt 60 Minuten. Ist er abgelaufen: im Hauptmenü `4` (Restart services), `5`, eine Minute warten, dann den neuen ablesen.
+ Am Mac ein *zweites* Terminalfenster öffnen und offen lassen (es erscheint dasselbe Menü):

```sh
ssh -L 8000:127.0.0.1:8000 -i ~/.ssh/thermoctl-techniker \
  techniker@172.30.7.1
```

3. Im Browser am Mac `http://127.0.0.1:8000` öffnen. Benutzer, Passwort und Zeitzone (`Europe/Berlin`) wählen, den Code eintragen, abschließen.

#text(weight: "bold")[Warum http und nicht https?] Das ist hier richtig. thermoctl ist auf dem Gateway nur für das Gerät selbst geöffnet, nicht für WLAN oder Netzwerkbuchse. Deine Anmeldung läuft verschlüsselt durch die SSH-Verbindung über das USB-C-Kabel. Darum sind die „sicheren Cookies“ (`THERMOCTL_SECURE_COOKIES`) ausgeschaltet. Bitte nicht einschalten: Safari ließe die Anmeldung dann nicht zu. Die Warnung dazu im vollständigen Protokoll ist auf dem Gateway normal.

#erfolg[Du bist in thermoctl angemeldet. Spätestens nach etwa 12 Minuten verschwindet in Fleet „Heizungssteuerung nicht erreichbar“ von selbst.]

== Schritt 11: Grundprüfung

Im Menü am Gerät `1` (Status) wählen und die Werte mit dieser Tabelle vergleichen.

#table(columns: (1.1fr, 1.5fr, 1fr),
  kopf[Was][So ist es richtig][Dein Ergebnis],
  [Ping auf 172.30.7.1], [3 von 3], [],
  [SSH-Anmeldung], [Menü erscheint], [],
  [USB-C access], [`ssh techniker@172.30.7.1 (DHCP: active)`], [],
  [Agent-Abbild (desired und proven)], [beginnt mit `sha256:f46446eb0815`], [],
  [Konsole mit Notschlüssel], [Menü erscheint], [],
  [Disk (Zeile `/`)], [Größe ungefähr 55 bis 60 GB], [],
  [Temperature], [unter 70 C], [],
  [Addresses], [`tcgadget0` mit 172.30.7.1 und `eth0` mit einer Adresse], [],
  [Time sync], [`active`], [],
  [Agent container], [läuft (`Up …`)], [],
  [Watchdog], [`active`], [],
)

*WLAN:* steht im Status als nicht verbunden oder nicht verfügbar. Das ist richtig so.

*Zum Ausprobieren in Fleet* (Seite der Wohnung): einen Statusbericht anfordern, Protokolle abrufen, den Agent neu starten. Netzwerkkabel ziehen: Nach einiger Zeit meldet Fleet das Gateway als ausgefallen und nimmt den Alarm zurück, wenn das Kabel wieder steckt.

Ausschalten: im Menü `8` (Power off), auf die Rückfrage `yes` eintippen, 20 Sekunden warten, dann Kabel ziehen.

== Messen und notieren (offene Punkte am Muster)

Beide Punkte stehen im Projekt als offen. Zum Einrichten nicht nötig. *M2 nur, wenn eine Elektrofachkraft das 12-V-Netzteil angeschlossen hat.*

=== M1: Liegt die serielle Konsole (UART) auf einer der sechs GPIO-Klemmen?

Vorwissen aus Aufdruck und Schaltplan: Die Klemmen heißen *27, 26, 22, 18, 17, 7*. Die serielle Konsole (GPIO 14 und 15) geht laut Schaltplan auf Steckbrücken auf der Platine, nicht auf die Klemmen. Erwartung: *nein*.

+ Aufdruck an den Klemmen auf deinem Board ablesen: #linie
+ Nur mit einem 3,3-V-USB-Seriell-Adapter (nie 5 V, das zerstört das Modul): GND an die Klemme *−* links neben der 27, Adapter-Eingang nacheinander an jede der sechs Klemmen, `screen` mit 115200, Board neu starten. Erscheint irgendwo Starttext? #linie

Ergebnis (Datum, ja/nein, welche Klemme): #linie

=== M2: Was passiert, wenn 12 V und USB-C gleichzeitig anliegen?

*Nicht direkt am Mac messen.* Zwischen Board und Mac gehört ein billiger USB-Hub oder ein USB-C-Strommessgerät, damit im schlimmsten Fall nicht der Mac Schaden nimmt. Hast du keins: weglassen und als offen notieren.

#table(columns: (1.7fr, 1fr),
  kopf[Ablauf][Beobachtet],
  [1. Nur 12 V an die Klemmen *DC 7–36 V* (Plus an *+*). Startet das Board? STAT?], [],
  [2. USB-C über Hub oder Messgerät dazustecken. Läuft es weiter? Wird etwas warm? Meldet der Mac etwas?], [],
  [3. Strommessgerät: Spannung und Richtung des Stroms am USB-C], [],
  [4. Erscheint das Netzwerkgerät, antwortet `ping -c 3 172.30.7.1`?], [],
  [5. 12 V abschalten, USB-C bleibt: läuft das Board weiter oder startet es neu?], [],
)

Bei Hitze, Geruch oder Fehlermeldung des Mac sofort beide Stecker ziehen. Ergebnis (Datum, Fazit): #linie

== Wenn etwas klemmt

#table(columns: (1fr, 2fr),
  kopf[Problem][Was tun],
  [`rpiboot` wartet ewig], [BOOT auf ON? Kabel mit Datenleitungen? Kabel erst *nach* dem Start von `rpiboot` einstecken.],
  [Platte erscheint, Flash-Programm lehnt sie ab], [Im Ordner `thermoctl-fleet`: \ `.venv/bin/python -m tools.flash_image list-disks` \ zeigt, welche Namen erlaubt sind (nur externe Platten).],
  [Kein Netzwerkgerät am Mac, auch nach 10 Minuten], [Schritt 4 wiederholen (BOOT ON, `rpiboot`). In `/Volumes/bootfs/config.txt` die Zeile `dtoverlay=dwc2,dr_mode=host` unter `[cm5]` mit `#` davor abschalten, auswerfen, BOOT OFF. Und Bescheid geben.],
  [SSH: `REMOTE HOST IDENTIFICATION HAS CHANGED` nach neuem Schreiben], [Normal, das Gerät hat neue Schlüssel: `ssh-keygen -R 172.30.7.1`, dann neu anmelden.],
  [SSH: `Permission denied`], [Schritt 6b prüfen (Schritt 4 wiederholen, dann `stat`). Beglaubigung abgelaufen? Dritten Befehl aus 3c erneut.],
  [Fleet zeigt kein Gerät zum Bestätigen], [Netzwerkkabel steckt? Im Menü `5`, dann `4`: Dort steht der Grund. „not prepared in Fleet“: Adresse oder Code fehlten beim Schreiben. Code älter als 24 Stunden: in Fleet einen neuen erzeugen und Schritt 4 bis 6 wiederholen. Das Gateway versucht es sonst von selbst weiter.],
  [Gateway neu beschrieben, war schon in Fleet], [In Fleet bei der Wohnung *Gerät ausbauen/tauschen* wählen (Ziel „Im Lager“), dann *Vorbereiten*, „Gerät wurde zurückgesetzt“ ankreuzen und mit dem neuen Code ab Schritt 4.],
  [Neu beschrieben, *bevor* du in Fleet bestätigt hast], [Unter *Einrichtung > Basisstationen* den Gerätezustand auf „Defekt“ setzen, dann im Filter „Defekt“ auf „Im Lager“. Danach *Vorbereiten* mit Haken bei „Gerät wurde zurückgesetzt“.],
  [Konsole: Passwort falsch], [Bindestriche mittippen. Sonst Schritt 4 bis 6 wiederholen, das gibt einen neuen Notschlüssel.],
  [Alles neu aufsetzen], [In Fleet neuen Code holen (Zeile „Gateway neu beschrieben“), dann Schritt 4 bis 6 wiederholen. Du kannst nichts kaputtmachen, was ein neues Schreiben nicht behebt.],
)

== Was nur das echte Gerät zeigt

Die virtuellen Maschinen können diese Punkte nicht belegen. Am echten CM5 lief bisher nur das alte Abbild *v0.5.0*; mit *v0.12.0* ist dort noch nichts geprüft. Hake ab, was klappt, und notiere Abweichungen.

#table(columns: (1.5fr, 1.4fr, auto, auto),
  kopf[Was du prüfst][Stand mit v0.5.0][Schritt][ok?],
  [Modul sitzt richtig, Kühler läuft, Temperatur, STAT-LED], [Gerät startete, 45 °C], [2, 7, 11], k,
  [Strom nur über USB-C reicht], [Start gelang über einen Hub], [7], k,
  [Antenne: Wirkung der Einstellung (WLAN ist noch abgeschaltet)], [nicht geprüft], [6], [später],
  [`rpiboot` mit BOOT-Schalter und Kabel, 64 GB Speicher], [ging], [4], k,
  [Abbild am Mac schreiben (Rechte, Festplattenvollzugriff, `debugfs`)], [ging], [5, 6], k,
  [Mac erkennt das USB-C-Netzwerk, SSH und Menü], [erst nach Korrektur von Hand; im Abbild behoben], [7, 8], k,
  [Serielle Konsole am Mac mit Notschlüssel], [nicht geprüft], [8], k,
  [Netzwerkbuchse bekommt eine Adresse, Firewall im echten Netz], [nicht geprüft], [9, 11], k,
  [Uhr stimmt beim Start ohne Netz (Batterie)], [ohne Netz nicht geprüft], [11], k,
  [M1: serielle Konsole an den Klemmen; M2: 12 V und USB-C zugleich], [offen], [Messen], k,
)

== Woher die Angaben stammen
#[
#set text(8.5pt)
#show raw: set text(7.2pt)

- Modulnummern, Antennen-Einstellung: Raspberry Pi, „Compute Module 5 datasheet“, Abschnitte 6.2 und 2.1.
- `rpiboot` auf dem Mac und beim CM5: `github.com/raspberrypi/usbboot`, README („macOS“, „Compute Module 5“); Paket `rpiboot` aus Homebrew, auf diesem Mac installiert.
- Feld MEMORY/eMMC und Lage der Antennenbuchse am Modul: dasselbe Datenblatt, Abbildungen 1 und 4. Einbaurichtung: daraus und aus dem Funk-Zeichen auf der Platine abgeleitet.
- Lage der Teile, BOOT-Schalter, TYPE-C, Strom-Warnungen: `docs.waveshare.com/CM5-IO-WIRELESS-BASE`. Klemmen und UART: Aufdruck und Schaltplan im Waveshare-Repository.
- Flashen, Notschlüssel, Zugang, Menü: Projekt thermoctl-fleet, `tools/flash_image.py`, `image/common/technician/`, `image/common/console/`.
- In virtuellen Maschinen mit dem Abbild aus dem Release v0.12.0 durchgespielt: Schreiben, erster Start, Anmeldung bei Fleet, Bestätigen, Lebenszeichen, Wartungsbefehle, Ausfallalarm, Neustart ohne Netz, neu beschreiben (`tools/cm5_e2e/`).
- Am echten CM5 gesehen (13.12. und 23.12., Abbild v0.5.0): siehe „Was nur das echte Gerät zeigt“.
]

#pagebreak()
== Notschlüssel-Blatt (ausdrucken, ausfüllen, versiegelt ins Gehäuse)

#block(stroke: (dash: "dashed", thickness: 1pt), inset: 16pt, width: 100%)[
  #text(14pt, weight: "bold")[thermoctl Gateway · Notschlüssel]

  Gilt nur für dieses eine Gerät und nur an der USB-C- oder seriellen Konsole. Nach jedem neuen Schreiben gilt ein neuer Schlüssel.

  Benutzer: *techniker*

  #v(6pt)
  #grid(columns: (1fr, auto, 1fr, auto, 1fr, auto, 1fr, auto, 1fr, auto, 1fr), column-gutter: 4pt, align: horizon,
    ..range(11).map(i => if calc.odd(i) [–] else { box(width: 100%, height: 34pt, stroke: 0.8pt) }))
  #v(6pt)

  Zeichen genau abschreiben (Kleinbuchstaben und Ziffern).

  #v(8pt)
  Modul (Aufdruck): #linie
  #v(6pt)
  Geschrieben am: #linie
  #v(6pt)
  Von: #linie
]

Blatt falten, in den Umschlag, zukleben, über die Klebestelle unterschreiben, ins Gehäuse. Kein Foto davon machen.
