# Digitaler Bilderrahmen — Anleitung

Ein eigenständiger digitaler Bilderrahmen für den Raspberry Pi. Er lädt Fotos
direkt aus deinen geteilten Alben (Synology Photos, Google Photos, Immich,
iCloud, Nextcloud, Amazon Photos) und
zeigt sie als Vollbild-Diashow.

> English documentation: see [README.md](README.md).

## Was du brauchst

- **Raspberry Pi Zero 2 W** oder neuer (das Image ist 64-Bit/arm64).
- microSD-Karte (mind. 8 GB) und ein Kartenlesegerät.
- Display mit HDMI (optional mit Touch für Wischen/Einstellungen).
- Ein WLAN und mindestens ein geteiltes Fotoalbum.

## Schritt für Schritt

Nach dem Flashen brauchst du weder Tastatur noch Touchscreen noch Computer –
alles Weitere geht mit dem Handy. (Die Bilder zeigen die englische Oberfläche;
im ersten Schritt am Handy wählst du Deutsch.)

### 1. Image flashen

1. **`mimir-hdmi`** von der
   [Releases-Seite](https://github.com/rwkaspar/mimir/releases) herunterladen
   (für ein E-Paper-Panel dessen **`mimir-eink-…`**-Image, Tabelle in
   [docs/EINK.md](docs/EINK.md)). Falsches Image erwischt? Das richtige neu
   flashen – umstellen lässt sich ein Image nicht.
2. Im [Raspberry Pi Imager](https://www.raspberrypi.com/software/):
   *Gerät wählen* → dein Pi, *OS wählen* → *Eigenes Image* → die `.img.xz`,
   *SD-Karte wählen*.
3. Im Anpassungsdialog kannst du das **WLAN** eintragen (dann entfällt
   Schritt 3), die **Zeitzone** wählen (sonst nimmt der Rahmen Europe/Berlin)
   und ein eigenes SSH-Passwort oder einen Schlüssel setzen – oder alles
   lassen, der Rahmen fragt selbst nach dem WLAN.

### 2. Einschalten

Karte in den Pi, Bildschirm und Strom anschließen. Das mimir-Logo zeichnet
sich, während der Rahmen startet; der allererste Start dauert ein paar Minuten.

<p align="center"><img src="docs/guide/01-boot.png" width="480" alt="Das mimir-Logo beim Start"></p>

### 3. Mit dem WLAN verbinden

Ohne bekanntes WLAN öffnet der Rahmen ein eigenes, **mimir-Setup**, und zeigt
einen Code dafür. Mit der Handykamera scannen: Das Handy verbindet sich, die
WLAN-Seite öffnet sich von selbst. Dort das Heim-WLAN wählen und sein Passwort
eingeben.

<table>
<tr>
<td><img src="docs/guide/02-frame-wifi.png" width="520" alt="Rahmen: Code scannen, um ins WLAN mimir-Setup zu kommen"></td>
<td><img src="docs/guide/03-phone-wifi.png" width="220" alt="Handy: Heim-WLAN wählen"></td>
</tr>
<tr><td align="center"><sub>am Rahmen</sub></td><td align="center"><sub>am Handy</sub></td></tr>
</table>

### 4. Einrichtung am Handy öffnen

Der Rahmen geht ins Heim-WLAN und zeigt einen neuen Code. Handy wieder ins
Heim-WLAN, Code scannen: Die Einrichtung öffnet sich – Sprache, wie der Rahmen
hängt (quer oder hochkant), wie lange ein Bild bleibt, und ein Test, wie der
Bildschirm nachts ausgeht.

<table>
<tr>
<td><img src="docs/guide/04-frame-phone.png" width="400" alt="Rahmen: Code scannen, um die Einrichtung am Handy zu öffnen"></td>
<td><img src="docs/guide/05-wizard-language.png" width="170" alt="Handy: Sprache wählen"></td>
<td><img src="docs/guide/06-wizard-orientation.png" width="170" alt="Handy: quer oder hochkant"></td>
</tr>
<tr><td align="center"><sub>am Rahmen</sub></td><td align="center" colspan="2"><sub>am Handy</sub></td></tr>
</table>

Mit Touchscreen geht es alternativ über **„Hier am Rahmen weitermachen“**.

### 5. Alben hinzufügen

Im Fotodienst für ein Album einen **Freigabe-Link** erstellen und in mimir
einfügen – mimir erkennt den Dienst am Link: **Synology Photos**,
**Google Photos**, **Immich**, **iCloud**, **Nextcloud** oder **Amazon Photos**.

<p align="center"><img src="docs/guide/07-phone-album.png" width="300" alt="Handy: Freigabe-Link einfügen, mimir erkennt den Dienst"></p>

Der Rahmen lädt die Bilder und bereitet sie für seinen Bildschirm auf; die
ersten erscheinen nach wenigen Minuten, ein großes Album füllt sich in den
nächsten Nächten auf (Videos werden aufbereitet, während der Rahmen schläft).
Bis das erste eigene Foto da ist, zeigt der Rahmen seine vier Beispielbilder;
dann treten sie zur Seite. Sie bleiben auf der Karte und kommen von selbst
wieder, wenn das letzte Album entfernt wird.

### 6. Fertig

<p align="center"><img src="docs/guide/08-slideshow.jpg" width="720" alt="Diashow mit Uhr, Datum und Karte des Aufnahmeorts"></p>

Alle Einstellungen gibt es danach auch am Handy: denselben QR-Code scannen oder
`http://mimir.local/` öffnen. Nach jedem Einschalten zeigt der Rahmen den Code
30 Sekunden lang – so kommt auch ein weiteres Handy im Haushalt an die
Einstellungen: Rahmen aus- und einschalten, Code scannen.

**NFC-Tag:** Einen NFC-Sticker mit der Adresse `http://mimir.local/` beschreiben
(z. B. mit der App „NFC Tools“) und in den Rahmen kleben. Ein Handy, das den
Rahmen eingerichtet oder einmal seinen QR-Code gescannt hat, öffnet damit
direkt die Einstellungen. Jedes andere Handy (etwa von Gästen) landet auf der
Projektseite: Dort steht, was Mimir ist, und für den Besitzer mit neuem Handy,
wie er den Code bekommt. Vom Rahmen selbst geht dabei nichts mit. Der Sticker kann vor der Einrichtung beschrieben werden. Ältere
Android-Handys finden `mimir.local` nicht; mit zwei Rahmen im Netz heißt der
zweite `mimir-2.local`.

<table>
<tr>
<td align="center"><img src="docs/guide/09-phone-settings.png" width="230" alt="Handy: Anzeige-Einstellungen"></td>
<td align="center"><img src="docs/guide/10-phone-pictures.jpg" width="230" alt="Handy: Bilder auswählen"></td>
</tr>
<tr><td align="center"><sub>Einstellungen</sub></td><td align="center"><sub>Bilder auswählen</sub></td></tr>
</table>

**E-Ink-Rahmen** (stromsparend, mit Akku): das Image für dein Panel nehmen,
weiter in [docs/EINK.md](docs/EINK.md).

**Zugang:** Benutzer `frame`, Passwort `photoframe`. SSH ist an – jeder in
deinem Heimnetz, der das Passwort kennt, kann sich anmelden. Deshalb bietet die
Einrichtung im letzten Schritt an, es zu ändern (später: Handy-Einstellungen →
*Mehr*, oder `passwd`). Solange der Rahmen seinen eigenen Hotspot
`mimir-Setup` aufspannt, geht das aus Sicherheitsgründen nicht. Der Rahmen ist
unter `mimir.local` erreichbar, auf allen Geräten, die mDNS können (iPhone,
Mac, die meisten Android- und Windows-Geräte).

## Bedienung

- **Diashow:** läuft automatisch; jedes Bild kommt einmal, bevor sich eins
  wiederholt. Mit **Wischen** nach links/rechts oder **Tippen** auf die linke
  bzw. rechte Hälfte manuell zurück- und weiterblättern.
- **Einstellungen:** die **Ecke oben rechts** ca. 1,5 Sekunden gedrückt halten.
- **Ausrichtung:** in den Einstellungen zwischen **Horizontal** und
  **Vertikal** umschalten (bei Vertikal dreht sich die Oberfläche mit).
- **Helligkeit:** Regler in den Einstellungen — steuert die echte
  Display-Helligkeit. „Auto" nutzt (falls vorhanden) den Umgebungslichtsensor.
- **Uhr:** optionale Uhr-Einblendung (Position und Größe wählbar).
- **Wann und wo:** optional das Aufnahmedatum und eine kleine Karte des
  Landes mit Punkt, darunter Ort und Länderkennung.
- **Schlafzeiten:** pro Wochentag einstellbar. Im Schlaf schaltet der Rahmen
  das Display aus, holt Updates und synchronisiert Fotos (inkl. Videos).
  Antippen weckt ihn.
  Wird der Rahmen während der Schlafenszeit eingesteckt, bleibt er fünf
  Minuten an und zeigt den QR-Code zu den Einstellungen – so kommst du immer
  an die Schlafzeiten, auch wenn sie zu großzügig eingestellt sind.
- **Was läuft worauf?** Boards und Displays, auf denen Mimir schon lief, stehen
  in [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) – trag deins gern ein.

## Fotos & Videos

- Unterstützte Quellen: **Synology Photos**, **Google Photos**, **Immich**,
  **iCloud**, **Nextcloud**, **Amazon Photos** (jeweils geteilte Alben /
  Freigabe-Links).
- Was im Album gelöscht wird, verschwindet auch vom Rahmen. Ein Album, das
  sich gerade nicht lesen lässt (kein WLAN, Server aus), gilt nicht als leer:
  seine Fotos bleiben. Ist ein Album plötzlich leer oder nur noch halb so groß,
  glaubt mimir das erst, wenn der nächste Abgleich dasselbe sieht.
- Fotos werden auf dem Pi passend zur Ausrichtung aufbereitet; Querformate im
  Hochformat (und umgekehrt) bekommen einen weichen Unschärfe-Hintergrund.
- **Videos** werden unterstützt und während der Schlafphase aufbereitet
  (spart Ressourcen im laufenden Betrieb).

## Fehlerbehebung

- **Kein Bild / nur Platzhalter:** Es sind noch keine Alben konfiguriert —
  Einstellungen öffnen und ein geteiltes Album hinzufügen.
- **Kein WLAN:** Mit dem Hotspot `mimir-Setup` verbinden und WLAN im
  Browser-Portal eintragen. Verliert der Rahmen sein bekanntes WLAN, verbindet
  er sich nach einer Minute selbst neu.
- **Rahmen fliegt immer wieder aus dem WLAN:** Bei ASUS-Routern ist das meist
  der *Roaming-Assistent* (Drahtlos → Professionell), der Geräte unter einem
  Signalpegel (Standard −70 dBm) hinauswirft – die kleine Antenne des Pi Zero
  hinter dem Bildschirm liegt oft genau dort. Mit nur einem Router ausschalten,
  mit Mesh-Knoten tiefer stellen (etwa −80 dBm).
- **Touch reagiert nicht:** USB-Kabel des Touchscreens kurz ab- und wieder
  anstecken.
- **Status prüfen** (per SSH):
  ```bash
  systemctl status photo_frame_server photo_frame_slideshow
  ```

## Updates

Der Rahmen aktualisiert sich beim Start, während der Schlafphase und nachts
um 4 Uhr automatisch aus GitHub – ein Rahmen aus einem Release-Image auf das
neueste **Release** (ein `-rc`-Image auch auf neuere Release-Kandidaten), nie
auf eine ältere oder unveröffentlichte Version. Danach starten die Dienste mit
dem neuen Stand neu; schläft der Rahmen gerade, erst nach dem Aufwachen.
Welchem Kanal er folgt, steht in `~/digital_photo_frame/.mimir-channel`
(`release`, `prerelease` oder `main`; ohne die Datei: `main`). Manuell:

```bash
bash ~/digital_photo_frame/scripts/deploy_update.sh
```
