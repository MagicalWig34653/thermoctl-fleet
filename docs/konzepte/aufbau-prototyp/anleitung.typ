// Aufbau-Anleitung für den ersten thermoctl-Prototypen (Karte 522A13B8).
// PDF bauen: typst compile anleitung.typ (im selben Ordner).
// tests/test_aufbau_anleitung.py führt die Befehle aus den ```sh-Blöcken gegen den Code aus.
#set document(title: "thermoctl-Prototyp: zusammenbauen und erstmals starten")
#set page(paper: "a4", margin: (x: 1.7cm, y: 1.5cm),
  footer: context [#set text(8pt, fill: gray); thermoctl-fleet · Karte 522A13B8 · Stand 23.12.2026 #h(1fr) #counter(page).display("1 / 1", both: true)])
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
CM5 auf dem Waveshare CM5-IO-WIRELESS-BASE · für Lino, 8.12. abends · Reihenfolge von oben nach unten

#kasten(rot)[*Neu am 23.12.: Schritt 6c ist Pflicht.* Mit dem Abbild v0.5.0 erscheint sonst kein Gerät am Mac (so am 13.12. passiert). Ist das Modul schon beschrieben: Schritte 4, 6b und 6c wiederholen, nicht neu schreiben.]

#kasten(rot)[*Neue Fassung vom 8.12., die vom 7.12. ist überholt* (nicht mehr benutzen). Neu: Der Mac holt sich seine Adresse jetzt selbst, das Gerät heißt `172.30.7.1` (Netz `172.30.7.0/28`), und es gibt ein neues Abbild. Hast du nach der alten Fassung schon etwas heruntergeladen oder geschrieben: ab Schritt 3 neu machen. Den Ordner `~/thermoctl-aufbau` vorher löschen; deine Schlüssel in `~/.ssh` bleiben.]

#kasten(gelb)[
*Was heute Abend geht:* zusammenbauen, System auf den Speicher schreiben, starten, per USB-Kabel anmelden, Grundprüfung.

*Was noch nicht geht:* thermoctl und der Fleet-Agent laufen auf diesem Abbild noch nicht, weil es die beiden Programmpakete (Container) nicht mitbringt. Das ist ein bekannter offener Punkt im Projekt, kein Fehler von dir. Fleet zeigt das Gerät deshalb noch nicht an. Auch *WLAN ist in diesem Abbild abgeschaltet*: Antenne montieren ja, WLAN testen nein.
]

== Heute Abend bereitlegen

#table(columns: (auto, 1fr, 1.15fr),
  kopf[da?][Teil][Hinweis],
  k, [Raspberry Pi CM5, Aufdruck *CM5102064*], [Das ist das Modul mit 64 GB eingebautem Speicher (eMMC). Prüfen in Schritt 1.],
  k, [Waveshare CM5-IO-WIRELESS-BASE mit Gehäuse], [Schrauben und Schraubendreher liegen laut Waveshare bei.],
  k, [Kühler CM5-FAN-3007-B-5V], [Kommt auf das Modul.],
  k, [Antennenkit Raspberry Pi (WLAN/Bluetooth)], [Kurzes Kabel mit winzigem Stecker plus Stabantenne.],
  k, [Knopfzelle CR1220], [Hält die Uhr ohne Strom.],
  k, [*USB-C-auf-USB-C-Kabel mit Datenleitungen*], [*Nicht bestellt.* Bestellt war auch kein USB-A-auf-USB-C. Das USB-C-auf-USB-C-Ladekabel eines iPhone (ab 15), iPad oder MacBook überträgt Daten und reicht. *Ein MagSafe-Kabel passt nicht ans Board.* Reine Ladekabel ohne Datenleitungen gehen auch nicht.],
  k, [Mac mit freiem USB-C-Anschluss, Internet, `brew` und `gh`], [Andere USB-Festplatten vorher abziehen, damit du nicht die falsche überschreibst.],
  k, [Netzwerkkabel zum Router], [Für Internet und Uhrzeit beim ersten Start, nicht Pflicht.],
  k, [Stift, Ausdruck der letzten Seite, Umschlag], [Für den Notschlüssel.],
  k, [Optional: Fleet-Adresse, Zertifikats-Fingerabdruck, Registrierungscode], [Ohne diese Werte nimmst du die Platzhalter aus Schritt 3.],
  k, [Nur für Messung M1: USB-Seriell-Adapter *3,3 V* mit zwei Steckkabeln], [Nicht Teil der Bestellung. Ohne Adapter: M1 nur halb (Aufdruck ablesen).],
  k, [Nur für Messung M2: USB-Hub oder USB-C-Strommessgerät, 12-V-Netzteil, Elektrofachkraft], [Fehlt etwas davon: M2 weglassen.],
)

*Brauchst du nicht:* einen Boot-Jumper (dieses Board hat dafür einen kleinen Schalter *BOOT*), das 12-V-Netzteil (nur für Messung M2), den Sonoff Dongle Max, die LTE-Antenne und ein LTE-Modul (nicht bestellt).

*Fehlt noch für später:* USB-A-auf-USB-C-Kabel (Dongle), Hutschienen-Clip, 12-V-Leitung mit Aderendhülsen, zwei Löcher 6,5 mm im Gehäuse für die Antennen, und falls du keine hast: USB-Seriell-Adapter 3,3 V (M1), USB-Hub oder USB-C-Strommessgerät (M2).

#kasten(rot)[
*Strom, bitte lesen*
- Heute Abend versorgt *nur das USB-C-Kabel vom Mac* das Board. Kein Netzteil an DC-Buchse oder Klemmen.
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
+ Das andere Ende des Antennenkabels (SMA, mit Gewinde) nach außen führen und die Stabantenne aufschrauben. Ohne Bohrung heute einfach aus der offenen Seite hängen lassen.
+ Den Schalter *BOOT* auf der Platine suchen. Gehäuse noch offen lassen, bis er bedient ist.

#erfolg[Modul liegt flach und fest, Antenne klickt am Modul, Lüfterkabel steckt, nichts Metallisches liegt lose im Gehäuse.]

== Schritt 3: Den Mac vorbereiten

Alle Befehle im Programm *Terminal*, alle im selben Fenster, in dieser Reihenfolge.

=== 3a Werkzeuge

Eine Zeile, die mit `\` endet, geht in der nächsten weiter: beide zusammen kopieren.

```sh
brew install libusb pkgconf e2fsprogs python@3.13 gh
mkdir -p ~/thermoctl-aufbau && cd ~/thermoctl-aufbau
git clone https://github.com/MagicalWig34653/thermoctl-fleet
git -C thermoctl-fleet checkout v0.5.0
git clone --recurse-submodules --shallow-submodules --depth=1 \
  https://github.com/raspberrypi/usbboot
```

Dann `rpiboot` bauen:

```sh
cd ~/thermoctl-aufbau/usbboot && make INSTALL_PREFIX=/usr/local
```

Dann das Flash-Programm einrichten:

```sh
cd ~/thermoctl-aufbau/thermoctl-fleet
python3.13 -m venv .venv && .venv/bin/pip install .
```

*Bricht `make` ab,* hilft einer der zwei Wege aus der Raspberry-Pi-Anleitung. Danach den `make`-Block wiederholen und weitermachen.

Fehler „`libusb.h` nicht gefunden“:

```sh
export PKG_CONFIG_PATH="$(brew --prefix libusb)/lib/pkgconfig"
```

Fehler mit „`found architecture 'x86_64', required architecture 'arm64'`“ (eine alte Intel-Fassung von libusb liegt im Weg): libusb selbst bauen.

```sh
cd ~/thermoctl-aufbau
curl -OL \
https://github.com/libusb/libusb/releases/download/v1.0.27/libusb-1.0.27.tar.bz2
tar -xf libusb-1.0.27.tar.bz2 && cd libusb-1.0.27
./configure && make && make check
sudo make INSTALL_PREFIX=/usr/local install
```

Ist `gh` noch nicht angemeldet: `gh auth login`.

#erfolg[In `~/thermoctl-aufbau/usbboot` liegt eine Datei `rpiboot`, und `pip` endet mit „Successfully installed“.]

=== 3b Abbild herunterladen

Das Abbild für heute hängt am Release *v0.5.0* auf GitHub (Raspberry-Pi-Abbild und Prüfsummen). Ein Lauf-Artefakt wäre nach 3 Tagen weg. Der Befehl `git … checkout v0.5.0` aus 3a holt das Flash-Programm vom selben Stand; den Hinweis „detached HEAD“ kannst du ignorieren.

```sh
gh release download v0.5.0 \
  --repo MagicalWig34653/thermoctl-fleet \
  --pattern '*lite.img.xz' --pattern SHA256SUMS \
  --dir ~/thermoctl-aufbau/abbild
cd ~/thermoctl-aufbau/abbild
grep lite SHA256SUMS | shasum -a 256 -c
IMG="$(ls ~/thermoctl-aufbau/abbild/*.img.xz)"
```

#erfolg[`shasum` meldet hinter dem Dateinamen `OK`. Und `cat SHA256SUMS` zeigt in der Zeile mit `lite` genau diese Prüfsumme (sonst ist es ein anderes Abbild): \ #text(8pt)[`40c358db4d600abb235fe2faf0883602f76ba76cf84dee05414da63b912084e8`]]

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

=== 3d Fleet-Werte

Ohne Fleet-Server nimmst du diese Platzhalter. Das Gerät meldet sich dann nirgends an, alles andere funktioniert.

```sh
FLEET=https://fleet.example.invalid
FP=sha256:0000000000000000000000000000000000000000000000000000000000000000
CODE=ohne-fleet
```

Mit echtem Fleet-Server: `FLEET` ist seine `https://`-Adresse, `CODE` kommt aus Fleet (Inventar: „Gerät registrieren“, dann bei diesem Gerät unter „Basisstation vorbereiten“ auf „Registrierungscode erzeugen“; er wird nur einmal angezeigt), `FP` aus dieser Zeile (Servername statt `fleet.meine-domain.de`), davor `sha256:` setzen:

```sh
openssl s_client -connect fleet.meine-domain.de:443 </dev/null 2>/dev/null \
  | openssl x509 -noout -fingerprint -sha256 \
  | cut -d= -f2 | tr -d ':' | tr 'A-F' 'a-f'
```

Kontrolle, mit Platzhaltern wie mit echten Werten:

```sh
echo "$FLEET $FP $CODE"
```

#erfolg[Es erscheinen drei Werte: die Adresse, `sha256:` mit 64 Zeichen dahinter und der Code. Nichts fehlt.]

== Schritt 4: Den eingebauten Speicher am Mac sichtbar machen

#figure(image("flashen.svg", width: 100%, alt: "Mac mit rpiboot, USB-C-Datenkabel zum Board an TYPE-C, Schalter BOOT auf ON"), caption: [Für Schritt 4 bis 6 genau so verkabeln. Sonst nichts anstecken (Waveshare: sonst reicht der Strom nicht).])

+ USB-C-Kabel ist am Board *noch nicht* eingesteckt.
+ Schalter *BOOT* auf *ON* (das ist der nRPIBOOT-Jumper anderer Boards).
+ Im Terminal starten, das Mac-Passwort eingeben. Das Programm wartet:

```sh
cd ~/thermoctl-aufbau/usbboot && sudo ./rpiboot -d mass-storage-gadget64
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

Im selben Terminalfenster wie Schritt 3 (sonst die Zeilen mit `IMG=`, `FLEET=`, `FP=`, `CODE=` wiederholen). `diskN` durch deine Nummer ersetzen:

```sh
DISK=/dev/diskN
cd ~/thermoctl-aufbau/thermoctl-fleet
.venv/bin/python -m tools.flash_image flash \
  --image "$IMG" --disk "$DISK" \
  --fleet-address "$FLEET" \
  --certificate-fingerprint "$FP" \
  --registration-code "$CODE"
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
```

#erfolg[Bei 6a steht `dtparam=ant2` als letzte Zeile. Bei 6b zeigt `stat`: `Mode: 0644`, `User: 0`, `Group: 0`.]

*6c Zwei Fehler im Abbild v0.5.0 beheben.* Ohne das bleibt die USB-Verbindung aus, und der erste Start wartet auf einen Bildschirm, den es nicht gibt. Im selben Terminal-Fenster wie 6b ausführen.

```sh
GADGET=$HOME/thermoctl-aufbau/gadget.sh
sudo $DEBUGFS -R \
  "dump /usr/local/bin/thermoctl-usb-gadget $GADGET" "$DISK"s2
perl -pi -e 's/echo ".IFACE" >/echo "tcgadget%d" >/' "$GADGET"
sudo $DEBUGFS -w -R \
  "rm /usr/local/bin/thermoctl-usb-gadget" "$DISK"s2
sudo $DEBUGFS -w -R \
  "write $GADGET /usr/local/bin/thermoctl-usb-gadget" "$DISK"s2
sudo $DEBUGFS -w -R \
  "sif /usr/local/bin/thermoctl-usb-gadget mode 0100755" "$DISK"s2
sudo $DEBUGFS -w -R \
  "rm /etc/systemd/system/multi-user.target.wants/userconfig.service" "$DISK"s2
sudo $DEBUGFS -w -R \
  "symlink /etc/systemd/system/userconfig.service /dev/null" "$DISK"s2
sudo $DEBUGFS -R "cat /usr/local/bin/thermoctl-usb-gadget" "$DISK"s2 \
  | grep ifname
diskutil eject "$DISK"
```

#erfolg[Die vorletzte Zeile zeigt unter anderem `echo "tcgadget%d"`. `eject` meldet „ejected“. Die Zeile `rm: File not found` wäre ein Fehler: dann ist es ein anderes Abbild.]

Danach: USB-C-Kabel ziehen, Schalter *BOOT zurück auf OFF* (entspricht „Jumper entfernen“), Gehäuse schließen.

== Schritt 7: Erster Start über USB-C

+ Netzwerkkabel zum Router in *ETH* (wenn vorhanden).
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

== Schritt 9: Grundprüfung (Smoke-Check)

Im Menü `1` (Status) wählen und die Werte mit dieser Tabelle vergleichen.

#table(columns: (1.1fr, 1.5fr, 1fr),
  kopf[Was][So ist es richtig][Dein Ergebnis],
  [Ping auf 172.30.7.1], [3 von 3], [],
  [SSH-Anmeldung], [Menü erscheint], [],
  [USB-C access], [`ssh techniker@172.30.7.1 (DHCP: active)`], [],
  [Agent-Abbild (desired und proven)], [beginnt mit `sha256:3d24d907`], [],
  [Konsole mit Notschlüssel], [Menü erscheint], [],
  [Disk (Zeile `/`)], [Größe ungefähr 55 bis 60 GB], [],
  [Temperature], [unter 70 C], [],
  [Addresses], [`tcgadget0` mit 172.30.7.1; mit Netzwerkkabel auch `eth0` mit Adresse], [],
  [Time sync], [`active` (Uhrzeit stimmt nur mit Netzwerk oder Batterie)], [],
  [Agent container], [*leer oder „not available“ ist heute normal* (siehe Seite 1)], [],
  [Watchdog], [notieren, ohne Container kann er nichts starten], [],
)

*WLAN:* steht im Status als nicht verbunden oder nicht verfügbar. Das ist heute richtig so.

Ausschalten: im Menü `8` (Power off), auf die Rückfrage `yes` eintippen, 20 Sekunden warten, dann Kabel ziehen.

== Messen und notieren (offene Punkte am Muster)

Beide Punkte stehen im Projekt als offen. Heute reicht M1. *M2 nur, wenn eine Elektrofachkraft das 12-V-Netzteil angeschlossen hat.*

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
  [Konsole: Passwort falsch], [Bindestriche mittippen. Sonst Schritt 4 bis 6 wiederholen, das gibt einen neuen Notschlüssel.],
  [Alles neu aufsetzen], [Schritt 4 bis 6 wiederholen. Du kannst nichts kaputtmachen, was ein neues Schreiben nicht behebt.],
)

== Woher die Angaben stammen
#[
#set text(8.5pt)
#show raw: set text(7.2pt)

- Modulnummern, Antennen-Einstellung: Raspberry Pi, „Compute Module 5 datasheet“, Abschnitte 6.2 und 2.1.
- `rpiboot` auf dem Mac und beim CM5: `github.com/raspberrypi/usbboot`, README („macOS“, „Compute Module 5“). Auf diesem Rechner *nicht probegebaut*.
- Feld MEMORY/eMMC und Lage der Antennenbuchse am Modul: dasselbe Datenblatt, Abbildungen 1 und 4. Einbaurichtung: daraus und aus dem Funk-Zeichen auf der Platine abgeleitet.
- Lage der Teile, BOOT-Schalter, TYPE-C, Strom-Warnungen: `docs.waveshare.com/CM5-IO-WIRELESS-BASE`. Klemmen und UART: Aufdruck und Schaltplan im Waveshare-Repository.
- Flashen, Notschlüssel, Zugang, Menü: Projekt thermoctl-fleet, `tools/flash_image.py`, `image/common/technician/`, `image/common/console/`.
- Am fertigen Abbild (als Datei) geprüft: Prüfsumme, Bootpartition `bootfs`, Schritt 6b, USB-Konsole eingeschaltet, WLAN aus, Netz `172.30.7.0/28` mit DHCP, Agent-Stand.
- Noch nie an echter Hardware ausprobiert: der ganze Ablauf. Notiere, wo er von der Wirklichkeit abweicht.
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
