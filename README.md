<div align="center">

# 🖼️ mimir

**A self-contained digital photo frame for the Raspberry Pi Zero 2 W.**

Pull photos straight from Synology Photos, Google Photos, Immich, iCloud, Nextcloud and Amazon Photos, process them
on-device, and show them full-screen with smooth fades — no NAS, no cloud
middleman, no browser.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform: Raspberry Pi](https://img.shields.io/badge/Platform-Raspberry%20Pi%20Zero%202%20W-c51a4a.svg)](https://www.raspberrypi.com/)
[![Flash & go](https://img.shields.io/badge/Setup-Flash%20%26%20go-brightgreen.svg)](#setup-guide)

<img src="docs/guide/08-slideshow.jpg" width="720" alt="A mimir frame: a photo of a mountain lake, a small map of Italy with a dot where it was taken, the date and town, and the clock">

**[Setup guide with pictures →](#setup-guide)**

</div>

---

## Why mimir?

Most "smart" frames want a subscription and route your family photos through
someone else's cloud. mimir doesn't. Each frame is a tiny appliance that talks
**directly** to your own photo albums, keeps a local copy, and renders it itself.
Flash the image, point it at a shared album, hang it on the wall.

- 🔌 **Self-contained** — all syncing and image processing happens on the Pi. No NAS plugin, no server, no account.
- 🖥️ **Native renderer** — photos *and* videos play through a direct GStreamer/DRM pipeline (`frame.slideshow`). No Chromium — which the Zero 2 W can't drive anyway — so it stays light and seamless, even for looping video.
- 👆 **On-device settings** — a full touch menu drawn straight to the framebuffer. No app, no second screen needed.
- 📱 **Phone remote** — scan a QR code to manage albums and trigger a sync from your phone.
- 🌙 **Smart sleep** — scheduled quiet hours plus a one-tap "sleep for N hours" timer that always wakes itself.
- 🔁 **Hands-off** — auto-updates on boot, re-syncs during sleep, and self-heals the display and touch input.

## Setup guide

From a blank SD card to photos on the wall — no keyboard, no touchscreen and
no computer needed after flashing: everything is done with your phone.

> 🇩🇪 Die Anleitung auf Deutsch: [ANLEITUNG.md](ANLEITUNG.md).

**You need:** a Raspberry Pi Zero 2 W (or newer), a microSD card (8 GB or
more), a screen with HDMI, a phone, and a shared album in one of the
supported photo services.

### 1. Flash the image

1. Download **`mimir-hdmi`** from the
   [Releases page](https://github.com/rwkaspar/mimir/releases) (for an
   e-paper panel take its **`mimir-eink-…`** image — see [docs/EINK.md](docs/EINK.md)).
2. Open [Raspberry Pi Imager](https://www.raspberrypi.com/software/):
   *Choose device* → your Pi, *Choose OS* → *Use custom* → the `.img.xz`
   you downloaded, *Choose storage* → the SD card.
3. Imager offers to customise the image. You can enter your **Wi-Fi** there
   (then step 3 is skipped), your **time zone** (otherwise the frame uses
   Europe/Berlin) and your own SSH password or key — or leave everything as it
   is; the frame asks for the Wi-Fi itself.

### 2. Switch it on

Put the card into the Pi, connect the screen and power. The mimir logo draws
itself while the frame starts; the very first start takes a few minutes.

<p align="center"><img src="docs/guide/01-boot.png" width="480" alt="The mimir logo on the screen while the frame starts"></p>

### 3. Connect it to your Wi-Fi

Without a known Wi-Fi the frame opens its own network, **mimir-Setup**, and
shows a code for it. Scan it with the phone's camera: the phone joins that
network and the Wi-Fi page opens by itself. Pick your home Wi-Fi and enter
its password.

<table>
<tr>
<td><img src="docs/guide/02-frame-wifi.png" width="520" alt="Frame: scan the code to join the Wi-Fi mimir-Setup"></td>
<td><img src="docs/guide/03-phone-wifi.png" width="220" alt="Phone: choose your home Wi-Fi"></td>
</tr>
<tr><td align="center"><sub>on the frame</sub></td><td align="center"><sub>on the phone</sub></td></tr>
</table>

### 4. Open the setup on your phone

The frame joins your Wi-Fi and shows a new code. Put the phone back on your
home Wi-Fi and scan it: the setup opens — language, how the frame hangs
(landscape or portrait), how long each photo stays, and a test of how the
screen is switched off at night.

<table>
<tr>
<td><img src="docs/guide/04-frame-phone.png" width="400" alt="Frame: scan the code to open the setup on the phone"></td>
<td><img src="docs/guide/05-wizard-language.png" width="170" alt="Phone: choose the language"></td>
<td><img src="docs/guide/06-wizard-orientation.png" width="170" alt="Phone: landscape or portrait"></td>
</tr>
<tr><td align="center"><sub>on the frame</sub></td><td align="center" colspan="2"><sub>on the phone</sub></td></tr>
</table>

Got a touchscreen? **“Continue here on the frame”** does the same on the frame itself.

### 5. Add your albums

In your photo service, create a **share link** for an album and paste it
into mimir. It recognises the service from the link:

| Service | Link looks like |
|---|---|
| Synology Photos | `https://…/mo/sharing/AbCdEf` (also over Tailscale) |
| Google Photos | `https://photos.app.goo.gl/…` |
| Immich | `https://…/share/…` |
| iCloud | `https://www.icloud.com/sharedalbum/#…` or `https://share.icloud.com/photos/…` |
| Nextcloud | `https://…/s/…` |
| Amazon Photos | `https://www.amazon.de/photos/share/…` |

<p align="center"><img src="docs/guide/07-phone-album.png" width="300" alt="Phone: paste the album's share link — mimir recognises Google Photos"></p>

The frame downloads the pictures and prepares them for its screen; the first
photos appear within minutes, a large album fills in over the next nights
(videos are prepared while the frame sleeps). Until the first of your photos
is there, the frame shows its four sample pictures; then they step aside. They
stay on the card and come back by themselves when you remove the last album.

### 6. Done

<p align="center"><img src="docs/guide/08-slideshow.jpg" width="720" alt="The slideshow with clock, date and a map of where the photo was taken"></p>

- **Swipe** left or right, or **tap** the left or right half, to go back
  and forth.
- Optional: a **clock**, the **date** a photo was taken and **where** — a
  small map of the country with a dot, the town and the country code.
- Every photo is shown once before any comes again.
- At night the screen goes off; the frame updates itself to the newest
  release and fetches new photos then.

### Later: everything from the phone

Scan the code again (or open `http://mimir.local/`) to change albums,
display, clock and sleep times, or to **take single pictures out of the
slideshow**. On a frame without a touchscreen the code appears for 30 seconds
every time it is switched on.

<table>
<tr>
<td align="center"><img src="docs/guide/09-phone-settings.png" width="230" alt="Phone: display settings — orientation, interval, brightness, clock, date and place"></td>
<td align="center"><img src="docs/guide/10-phone-pictures.jpg" width="230" alt="Phone: choose which pictures are in the slideshow"></td>
</tr>
<tr><td align="center"><sub>settings</sub></td><td align="center"><sub>choose pictures</sub></td></tr>
</table>

**Login**: user `frame`, password `photoframe`. SSH is on, so anyone on your
home network who knows that password can log in: the setup wizard asks you to
change it in its last step (later: phone settings → *More*, or `passwd`). For
safety this is refused while the frame runs its own `mimir-Setup` hotspot. The
frame is at `mimir.local` on every phone or computer that knows mDNS (iPhone,
Mac, most Android and Windows devices).

The guide's pictures are drawn by the real code (`scripts/guide_shots.py`).

## The touch menu

The entire settings UI is rendered natively on the frame — open it any time by
**holding the top-right corner for ~1.5 s**.

| Settings menu | Clock & date overlay |
|:---:|:---:|
| ![Settings menu](docs/screenshots/settings-menu.png) | ![Clock and date](docs/screenshots/clock.png) |
| **Sleep timer** | **Phone remote (QR)** |
| ![Sleep timer](docs/screenshots/sleep-timer.png) | ![Remote QR](docs/screenshots/remote-qr.png) |

Each menu row shows its current state inline (Wi-Fi, orientation, sleep window,
interval, album count), so the whole frame reads at a glance.

## How it works

```
Photo sources
  ├── Synology Photos  (share links, direct or via Tailscale)
  ├── Google Photos    (public shared-album URLs)
  └── Immich           (share links)
        │
        ▼
Raspberry Pi Zero 2 W
  ├── frame.sync      ── downloads new photos/videos, drops deleted ones,
  │                      processes to the active orientation (blur-fill backgrounds),
  │                      transcodes videos during sleep so live playback stays smooth
  ├── frame.server    ── HTTP :8080 — phone remote, setup wizard, sleep/sync API,
  │                      WiFi-hotspot fallback with captive portal
  └── frame.slideshow ── owns the display directly (DRM/kmssink + framebuffer):
                         full-screen photos with fade transitions, gapless video
                         loops, and the native touch settings menu
```

## Features

**Photos & sources**
- **Multi-source sync** — Synology Photos, Google Photos, Immich, iCloud, Nextcloud and Amazon Photos shared albums, all at once; paste a share link and mimir recognises the service.
- **Smart fill** — matching-orientation shots crop to fill; the rest get a blurred, dimmed fill background instead of black bars.
- **HEIC support** — iPhone photos handled natively via `pillow-heif`.
- **Video support** — clips are transcoded on-device and looped seamlessly alongside photos.
- **Stale cleanup** — anything removed from the source album is deleted locally too. An album that cannot be read (no Wi-Fi, server down, a listing cut short) is not taken as empty: its photos stay. An album that suddenly comes back empty or at less than half its size is believed only when the next sync sees the same.
- **Single-orientation library** — keeps the full library only for the active orientation; the other side holds a few shipped sample defaults, so the SD card isn't wasted on photos you can't see. Rotating re-syncs the new orientation automatically.

**Display & interaction**
- **Native slideshow** — direct hardware video decode and rendering; no browser.
- **On-device touch UI** — WiFi, display, orientation, sleep, slideshow, albums, system info and power, all drawn to the framebuffer.
- **Clock & date overlay** — optional, with size and corner position, drawn over photos and videos.
- **Where and when** — optional caption: the date a photo was taken and a small map of the country with a dot, the town and the country code. Synology and Immich hand over date, place and town. Google gives the date, and the place where the album shares the location. Other sources: what the photo file itself says. Where only the GPS position is known (Google, phone clips), the frame looks up the town at OpenStreetMap (Nominatim): the position is rounded to about 1 km before it leaves the frame, each such spot is asked once and remembered, at most one question a second, and the frame names itself only as "mimir" with this project's address. Turn it off in the settings ("Look up town names at OpenStreetMap").
- **Swipe or tap** — page back and forth by hand; every photo is shown once before any repeats.
- **Phone remote** (`/remote`) — add/remove albums and run "Sync Now" from a QR code.
- **Auto resolution detection** — reads the panel size from the framebuffer.
- **Bilingual** — English and German (i18n).

**Operation**
- **Sleep schedule** — per-weekday quiet hours that stop the slideshow (frees RAM) and switch off the backlight.
- **Sleep timer** — "Jetzt schlafen" picks a duration (30 min / 1 / 2 / 4 h, or until the next scheduled wake) and the frame reliably wakes itself — no dependence on a wake tap.
- **Configurable backlight control** — DDC/CI, DPMS, brightness, or black-only fallback, with verify-and-retry so it actually goes dark on flaky panels.
- **WiFi hotspot fallback** — brings up a `mimir-Setup` hotspot with a captive portal when there's no known network.
- **Reception in the setup** — the setup wizard shows how well the frame itself hears its Wi-Fi (good / fair / weak / very weak, in dBm), live, with advice where it is weak; the hotspot page warns before joining a network the frame barely hears.
- **WiFi watch** — if the frame loses its Wi-Fi and NetworkManager stops trying, mimir reconnects it itself after a minute, then every few minutes (at most every 10).
- **Auto-update** — at boot and every night: a frame from a release image moves to the newest release (an `-rc` image also to newer release candidates), never to unreleased code; the services restart with the new code (after the wake, never in the middle of the night's sleep).
- **First-time setup wizard** — language, orientation, frame settings, sleep test, albums, done.

## Requirements

### Hardware
- Raspberry Pi Zero 2 W (or any newer Pi).
- **LCD frame:** a display with HDMI input (tested: ANMITE 14" 1920×1200).
  A touchscreen is **optional** — it adds the on-device menu, but the whole
  setup and every setting also work from a phone.
- **E-ink frame:** an SPI e-paper panel (Waveshare or Pimoroni Inky) and, for
  battery use, a PiSugar. See [docs/EINK.md](docs/EINK.md).

Which boards and displays people have actually run mimir on — and which sleep
method their monitor obeys — is collected in
[docs/COMPATIBILITY.md](docs/COMPATIBILITY.md). Please add yours.

### Software
- Raspberry Pi OS Trixie (Debian 13), 64-bit.
- Python 3.11+.
- GStreamer + `python3-gi` for the native slideshow/video pipeline.
- `ddcutil` for backlight control; Tailscale (optional) for Synology access over VPN.

*(All of this is pre-baked into the ready-made image — see Option A.)*

## Installing from source

Flashing the ready-made image (**Option A**, the [setup guide](#setup-guide))
is the easiest path. Use Option B/C only if you want to build from source.

### Option A — Flash the ready-made image (recommended)

See the [setup guide](#setup-guide) above. Each image is built for one
display, so the wizard does not ask which one the frame has. An e-ink image
only asks for the battery board; an e-ink frame shows one still picture at a
time (no videos, no clock, no night sleep). See [docs/EINK.md](docs/EINK.md).
Installs from source (options B and C) are asked **screen (HDMI)** or
**e-ink** in the wizard instead.

- **Target:** 64-bit (arm64), **Raspberry Pi Zero 2 W or newer**.

### Option B — Prepare an SD card from source

Works on **Windows**, **macOS**, and **Linux** — no ext4 access needed.

1. **Flash** Raspberry Pi OS with [Pi Imager](https://www.raspberrypi.com/software/):
   - User: `frame_user` (set a password you'll remember)
   - SSH: enabled
   - WiFi: enter your network (or skip — the frame creates a setup hotspot)

2. **Re-insert** the SD card so the boot partition (FAT32) mounts.

3. **Run the prepare script:**

   **Windows** (no git required):
   1. Download [`prepare_sd.bat`](https://raw.githubusercontent.com/rwkaspar/mimir/main/scripts/prepare_sd.bat) (right-click → Save as)
   2. Open a terminal where you saved the file
   3. Run:
      ```cmd
      prepare_sd.bat F:
      ```
      Replace `F:` with the drive letter of the boot partition.
      The script downloads everything from GitHub automatically.

   **Linux / macOS:**
   ```bash
   git clone https://github.com/rwkaspar/mimir.git digital_photo_frame
   cd digital_photo_frame
   bash scripts/prepare_sd.sh
   ```
   The script auto-detects the boot partition. Pass the path manually if needed:
   ```bash
   bash scripts/prepare_sd.sh /media/$USER/bootfs
   ```

4. **Eject** the SD card and insert it into the Pi.

5. **Wait for 3 boots** (~10 minutes total):
   - **Boot 1:** Pi Imager settings apply (user, WiFi, SSH), then the bootstrap script copies the repo to the home directory and reboots.
   - **Boot 2:** Full setup runs (packages, Python venv, systemd services) and reboots.
   - **Boot 3:** The photo frame starts — the setup wizard appears on screen.

6. **Monitor progress** (optional):
   ```bash
   ssh frame_user@<pi-ip> journalctl -fu photo-frame-firstboot
   ```

### Option C — Manual setup on the Pi

```bash
git clone https://github.com/rwkaspar/mimir.git digital_photo_frame
cd digital_photo_frame
sudo bash scripts/setup_pi.sh
```

### Updating an existing frame

```bash
bash ~/digital_photo_frame/scripts/deploy_update.sh
```

> A frame installed from git (Options B and C) follows `main`: it runs
> `git reset --hard origin/main` at boot and every night, so pushing to `main`
> is enough to deploy — a hand-copied file on the Pi gets overwritten.
>
> A frame from a release image follows releases instead. Its update channel is
> in `~/digital_photo_frame/.mimir-channel`, written when the image was built:
> `release` (image from a `vX.Y.Z` tag: newer releases only), `prerelease`
> (image from `vX.Y.Z-rcN`: newer release candidates and releases) or `main`.
> It never moves to an older version. Change `channel=` there to switch.

## Configuration

Edit `config_frame.yaml`, or configure via the setup wizard / phone remote:

```yaml
setup_complete: false  # Set to true after the wizard completes

frame:
  name: "living-room"
  orientation: "horizontal"  # or "vertical"

synology:
  share_urls:
    - "https://100.101.43.67:5443/mo/sharing/AbCdEfG"  # Tailscale IP works directly
  share_passphrases:
    - "your-passphrase"

google_photos:
  share_urls:
    - "https://photos.app.goo.gl/yourAlbumLink"

immich:
  share_urls: []
  share_passphrases: []

photos:
  base_dir: "/srv/frame/photos"
  quality: 85
  blur_radius: 40
  blur_darken: 0.6
  horizontal: { width: 1920, height: 1200 }
  vertical:   { width: 1200, height: 1920 }

slideshow:
  interval: 10
  fade_duration: 1.0

energy_save:
  method: "ddcci"  # ddcci | dpms | brightness | black_only
```

### Services

```bash
sudo systemctl enable --now photo_frame_server photo_frame_slideshow
```

- `photo_frame_server` — the HTTP API, remote UI and setup wizard (`:8080`).
- `photo_frame_slideshow` — the native renderer that owns the display (LCD).
- `photo_frame_eink` — the wake-draw-sleep cycle of the e-ink variant; enabled
  *instead of* the slideshow when `variant: eink`.

Sync runs on demand ("Sync Now" in the menu or phone remote) and automatically
during sleep, when more RAM and CPU are free.

## The phone remote (`/remote`)

Open `http://mimir.local/` with the frame's access token — easiest by
scanning a QR code: the one on the setup screen, or **Zugang / QR** in the
menu of a touch frame. Everything the on-device menu offers is here too, so a
frame without a touchscreen loses nothing:

Every frame shows that QR code for a minute every time it is switched on
(e-ink: when switched on by hand, for a few minutes) — unplug, plug in, scan.
That is how another phone gets to the settings later.
`frame.remote_qr_on_boot: always | never` (LCD) and
`eink.remote_qr: true | false` control it.

**An NFC tag on the frame.** Write `http://mimir.local/` to an NFC sticker —
before the frame is set up, the address is the same for every frame. A phone
that set the frame up or scanned its QR code once opens the settings with it;
any other phone (a guest's) goes on to the project page, which says what
Mimir is and, for the owner with a new phone, how to get the code. Nothing of
the frame goes along. How it works: the
setup and the QR codes use the frame's IP (many Androids cannot look up
`.local` names); once the page sees that `mimir.local` answers and is this
very frame (`/api/frame-id`), it moves there, and the server gives the phone
a cookie for the name that lasts (about 400 days, renewed on every visit;
Safari wipes what a page stores itself after 7 days). Port 80 leads to the
server through a NAT rule the server sets at start; `:8080` keeps working.
Older Androids cannot use the tag; a second frame on the network is
`mimir-2.local`.

A frame that is switched on **during its sleep hours** stays awake for five
minutes and shows the same QR code for that time, touchscreen or not — then
the schedule puts it to sleep. So a frame whose sleep hours were set too
generously can always be reached: unplug, plug in, scan.

- **Frame** — orientation, photo interval, brightness, clock (LCD); time and
  number of pictures per day, date overlay, “new picture now” (e-ink).
- **Choose pictures** (`/library`) — every picture on the frame as a grid,
  newest first. Tap one to take it out of the slideshow or put it back; the
  frame skips it from the next picture change on. The file stays on the frame
  and in your album. (If nothing is ticked, the frame shows everything.)
- **Sleep** — night schedule and “screen off for …” (LCD).
- **System** — change Wi-Fi, restart, switch off.

- **Synology Photos** — add/remove albums with share URL + passphrase.
- **Google Photos** — add/remove shared-album URLs (no auth needed).
- **Immich** — add/remove shared-album links.
- Album names are resolved and listed alphabetically.
- Changes persist to `config_frame.yaml`; **Sync Now** runs an immediate sync.

## Sleep mode

Sleep stops the slideshow (freeing RAM) and blanks the panel:

1. Stops `photo_frame_slideshow` and fills the framebuffer black (HDMI stays
   active — no blue "no signal" screen).
2. Switches off the backlight via the configured method, with verify + retry:
   - `ddcci` — DDC/CI power standby (`ddcutil setvcp d6 4/1`)
   - `dpms` — Wayland DPMS (`wlopm --off/--on`)
   - `brightness` — DDC/CI brightness to 0 (`ddcutil setvcp 10 0/100`)
   - `black_only` — framebuffer only, no backlight control (fallback)
3. Runs a photo sync and transcodes any pending videos (idle CPU during sleep).
4. Wakes on schedule, on a sleep-timer expiry, or via the API/Home Assistant —
   and the wake is verified and self-healing, so a panel that drops off the bus
   overnight is brought back automatically rather than staying black.

The setup wizard tests each backlight method so you can pick the one your monitor
actually obeys.

### Only while someone is home (Home Assistant)

With the MQTT bridge on, Home Assistant gets a **Someone home** switch next to
Power. Off puts the frame to sleep until it is switched on again; on wakes it,
unless it is the frame's sleep time. The broker keeps the last command
(retained), so a restarted frame knows it at once. A tap on the panel while
nobody is home keeps it awake for 30 minutes. If the bridge cannot reach the
broker, the frame forgets "nobody home" at its next restart and shows pictures
again rather than staying dark.

An automation that follows the people in the house:

```yaml
automation:
  - alias: "Mimir only while someone is home"
    triggers:
      - trigger: numeric_state     # nobody home for 10 minutes
        entity_id: zone.home
        below: 1
        for: "00:10:00"
      - trigger: numeric_state     # someone back: at once
        entity_id: zone.home
        above: 0
    actions:
      - action: >-
          switch.turn_{{ 'on' if states('zone.home') | int(0) > 0 else 'off' }}
        target:
          entity_id: switch.mimir_mimir_someone_home
```

`zone.home` counts the people at home. The 10 minutes keep a phone that drops
off the Wi-Fi for a moment from sending the frame to sleep and back. Check the
switch's entity ID in Home Assistant; it follows the frame's name. Without MQTT, a `rest_command` can
`POST /api/presence` with `{"home": true}` or `{"home": false}` and the frame's
access token. That call is not repeated after a restart of the frame.

## Project structure

```
digital_photo_frame/
├── frame/                      # Python package
│   ├── server.py               # HTTP server + handler factory
│   ├── routes.py               # All HTTP endpoints
│   ├── config.py               # AppState (config + shared state)
│   ├── slideshow.py            # Native renderer (DRM/kmssink + framebuffer)
│   ├── setup_screen.py         # "Set me up with your phone" screen (LCD + e-ink)
│   ├── eink_cycle.py           # E-ink variant: wake → draw one picture → sleep
│   ├── display/eink.py         # E-paper backends (Waveshare, Inky, simulator) + dithering
│   ├── power/pisugar.py        # Battery + RTC wake alarm (PiSugar)
│   ├── native_ui.py            # On-device touch settings menu
│   ├── native_video.py         # Seamless GStreamer video loop
│   ├── video.py                # Video transcode / rotation pipeline
│   ├── energy.py               # Sleep schedule, sleep timer, backlight, wake-heal
│   ├── sync.py                 # Multi-source sync engine (single-orientation model)
│   ├── processing.py           # Blur-fill photo processing
│   ├── database.py             # SQLite photo-state DB
│   ├── wifi.py                 # WiFi hotspot fallback
│   ├── mqtt_client.py          # Home Assistant / MQTT control
│   └── clients/                # synology.py · google_photos.py · immich.py
├── viewer/
│   ├── remote.html             # Phone remote config UI
│   ├── setup.html              # WiFi captive-portal page
│   └── wizard.html             # First-time setup wizard
├── systemd/                    # Unit files (server, slideshow, update, …)
├── scripts/                    # prepare_sd.* · setup_pi.sh · setup_eink.sh · deploy_update.sh · update.sh
├── tests/                      # pytest suite (no hardware needed)
├── docs/                       # EINK.md, CONNECT.md, screenshots, monetization notes
└── config_frame.yaml           # Per-frame configuration
```

## Boot flow

```
network-online.target
  → photo_frame_update.service    (scripts/update.sh: move to the channel's
                                   newest version + pip install, fail-ok;
                                   again daily at 04:00 via the timer)
    → photo_frame_server.service  (frame.server, HTTP :8080)
        IF no WiFi            → hotspot "mimir-Setup" + captive portal
        IF setup_complete=false → setup wizard (opened from a phone)
    → photo_frame_slideshow.service  (LCD: frame.slideshow owns the display)
        IF setup_complete=false → QR screen: join hotspot → open wizard
      or
    → photo_frame_eink.service       (e-ink: draw one picture, arm RTC, power off)
```

## Troubleshooting

**Sync not working**
```bash
curl http://localhost:8080/sync/status            # status
journalctl -u photo_frame_server -n 50            # logs
curl -X POST http://localhost:8080/sync/trigger   # manual sync
```

**Blue "no signal" during sleep** — try another backlight method:
```bash
sudo ddcutil setvcp d6 4   ;  sudo ddcutil setvcp d6 1    # DDC/CI standby / wake
wlopm --off '*'            ;  wlopm --on '*'               # DPMS
sudo ddcutil setvcp 10 0   ;  sudo ddcutil setvcp 10 80    # brightness
```

**Screen stays black after the night / backlight stays on in sleep**

The backlight is switched over DDC/CI with `sudo ddcutil`. If the frame user
has no password-less sudo rule for ddcutil's *real* path, those calls fail
unattended and only work for a few minutes after someone ran `sudo` by hand —
which looks exactly like a flaky panel. The server log then says
`ddcutil cannot run: sudo refused it`. Check and fix:
```bash
sudo -k; sudo -n ddcutil getvcp d6     # must print the power mode, not ask for a password
echo "frame ALL=(ALL) NOPASSWD: $(command -v ddcutil)" | sudo tee /etc/sudoers.d/photo-frame-ddcutil
sudo chmod 440 /etc/sudoers.d/photo-frame-ddcutil && sudo visudo -c
```
(Frames set up before November 2026 have the wrong path `/usr/sbin/ddcutil` in
`/etc/sudoers.d/photo-frame`; `setup_pi.sh` now resolves the real one.)

**Frame keeps dropping off the Wi-Fi**

Look for `CTRL-EVENT-DISCONNECTED … reason=3` in `journalctl -b`: the router
sends the frame away. On ASUS routers that is usually the *Roaming Assistant*
(Wireless → Professional), which disconnects devices below a signal level
(default −70 dBm) — the small antenna of a Pi Zero behind a screen is often
right there. With a single router, switch it off; with mesh nodes, set it lower
(around −80 dBm). `iw dev wlan0 link` shows the frame's signal.

**No photos displaying**
```bash
ls /srv/frame/photos/horizontal/ | wc -l
ls /srv/frame/photos/vertical/   | wc -l
grep orientation config_frame.yaml
sudo systemctl restart photo_frame_slideshow
```

## Tests

```bash
scripts/test.sh                          # the whole suite in Docker, as CI runs it
scripts/test.sh --frame frame@mimir.local   # …then the read-only test on a real frame
```

The suite needs no Pi: the e-ink cycle runs against a simulated panel, a fake
PiSugar and a fake frame server; every screen setting is drawn and checked;
the phone pages run in a real mobile browser. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

mimir is free and open source under the **GNU Affero General Public License v3.0**
(AGPL-3.0) — see [`LICENSE`](LICENSE). You can self-host it freely; if you offer
it to others over a network, you must make your changes available under the same
license.

Contributions are accepted under the [Contributor License Agreement](CLA.md),
which lets the project also offer commercial/OEM licenses in the future. See
[`docs/MONETIZATION.md`](docs/MONETIZATION.md) for the licensing & sustainability
strategy.

## Building the image (maintainers)

A GitHub Actions workflow builds a 64-bit Raspberry Pi OS image with the photo
frame pre-installed, so you can flash it straight from Raspberry Pi Imager
instead of running the SD-prep scripts.

- **Target:** arm64 only, Raspberry Pi Zero 2 W and newer.
- **Build:** push a `vX.Y.Z` tag (the image is attached to the GitHub release),
  or trigger *Build Pi image* manually under the Actions tab.
- **What it bakes:** all apt dependencies pre-installed (so first boot is fast),
  the app on the boot partition, and a first-boot service that runs the normal
  `photo_frame_bootstrap.sh` → `setup_pi.sh` provisioning (venv, services, config).
- **Flashing:** open the `.img.xz` in Raspberry Pi Imager; its WiFi / SSH / locale
  customization still applies. The appliance user is `frame` (password
  `photoframe`, SSH on; the wizard offers to change it). Configure albums via the
  on-screen wizard / hotspot captive portal on first boot.
- **Updates:** the ref the image is built from sets its update channel
  (`.mimir-channel`): a `vX.Y.Z` tag → `release`, `vX.Y.Z-rcN` → `prerelease`,
  a manual build from a branch → `main`. Other tag shapes fail the build.

The build definition lives in `.github/workflows/build-image.yml` and the pi-gen
stage in `imaging/stage-photoframe/`.
