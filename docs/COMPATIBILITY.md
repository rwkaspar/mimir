# What works on what

Two tables, kept by everyone who runs mimir:

1. **[Players](#players)** — the board that runs mimir (Raspberry Pi, Banana Pi, …).
2. **[Displays](#displays)** — what it shows the pictures on (monitor, TV, e-paper panel).

A row is one person's report from one real device. If yours is missing, or you
see something different, please add it — that is what these tables are for.

## How to add your device

- **Easiest:** open a
  [compatibility report](https://github.com/rwkaspar/mimir/issues/new?template=compatibility.yml).
  It asks the questions below; a maintainer copies the answers into the table.
- **Or** edit this file and open a pull request. One row per device, newest
  mimir version you tried. Put your GitHub name in the last column.

Say what you **saw**, not what should work. "Not tried" is a useful answer;
please leave a cell at ❔ rather than guessing.

| Mark | Meaning |
|---|---|
| ✅ | works |
| ⚠️ | works with a limit — say which in the notes |
| ❌ | does not work |
| ❔ | not tried yet |
| – | does not apply |

The mimir version is the short commit id the phone remote shows next to the
frame's name (or the name of the image you flashed).

## Players

| Board | RAM | Install | Photos | Video 1080p | Video 4K | E-paper (SPI) | mimir | Notes | Reported by |
|---|---|---|---|---|---|---|---|---|---|
| Raspberry Pi Zero 2 W | 512 MB | ✅ source | ✅ | ✅ | ❔ | ❔ | 0.5.0-rc5 | Plays 1080p30 H.264 through the hardware decoder at about 6 % of one core. A 4K clip is never played as 4K: the sync converts every video to the panel's resolution while the frame sleeps. How long that takes for a 4K clip has not been measured. The ready-made `mimir-hdmi` image (rc5) was set up from a fresh card on this board: Wi-Fi, wizard, portrait, a 3410-item Synology album. | @rwkaspar |
| Raspberry Pi 3 B / 3 B+ / 3 A+ | 0.5–1 GB | ❔ image | ❔ | ❔ | ❔ | ❔ | – | Same chip family as the Zero 2 W; nobody has reported yet. | – |
| Raspberry Pi 4 | 1–8 GB | ❔ image | ❔ | ❔ | ❔ | ❔ | – | Not reported yet. | – |
| Raspberry Pi 5 | 2–16 GB | ❔ image | ❔ | ❔ | ❔ | ❔ | – | Not reported yet. Open question: the Pi 5 has no H.264 hardware decoder, and mimir's video path asks for one (`v4l2h264dec`). | – |
| Raspberry Pi Zero W / Pi 1 / Pi 2 | ≤ 1 GB | ❌ image | ❔ | ❔ | ❔ | ❔ | – | The images are 64-bit; these boards are 32-bit only. An install from source has not been tried. | – |
| Banana Pi, Orange Pi, other ARM boards | | – | ❔ | ❔ | ❔ | ❔ | – | No image. Install from source on Debian/Armbian (README, option C) — nobody has reported yet. | – |
| RISC-V boards (e.g. VisionFive 2) | | – | ❔ | ❔ | ❔ | ❔ | – | No image. Not tried. | – |

Column help:

- **Install** — `image` (flashed a ready-made image) or `source` (README option B or C), with a mark for whether it went through.
- **Video 1080p / 4K** — a clip of that size *as uploaded to the album*. Say whether it plays smoothly and how long the conversion took, if you noticed.
- **E-paper (SPI)** — whether an e-paper panel runs on this board (which one goes in the displays table).

## Displays

| Display | Kind | Resolution | Connected via | Sleep method | Brightness | Touch | Player | mimir | Notes | Reported by |
|---|---|---|---|---|---|---|---|---|---|---|
| ANMITE 14" portable touch monitor | Monitor | 1920×1200 | HDMI + USB (touch) | ✅ `ddcci` | ✅ DDC/CI | ⚠️ | Pi Zero 2 W | 0.5.0-rc1 | `dpms` shows a blue "no signal" screen instead of going dark, so mimir keeps the HDMI signal up, paints the screen black and sends DDC/CI standby. Standby also cuts the touch USB: a tap cannot wake the frame, the schedule or the phone does. The DDC bus drops commands now and then — mimir checks and repeats them. | @rwkaspar |
| Waveshare 7.3" Spectra 6 (E) | E-paper, 6 colours | 800×480 | SPI | – | – | – | – | – | Image `mimir-eink-7in3e` is built, but nobody has run it on a panel yet. | – |
| Waveshare 7.3" ACeP (F) | E-paper, 7 colours | 800×480 | SPI | – | – | – | – | – | Image `mimir-eink-7in3f`, not run on a panel yet. | – |
| Waveshare 5.65" ACeP (F) | E-paper, 7 colours | 600×448 | SPI | – | – | – | – | – | Image `mimir-eink-5in65f`, not run on a panel yet. | – |
| Waveshare 4.01" ACeP (F) | E-paper, 7 colours | 640×400 | SPI | – | – | – | – | – | Image `mimir-eink-4in01f`, not run on a panel yet. | – |
| Waveshare 7.5" V2 | E-paper, black/white | 800×480 | SPI | – | – | – | – | – | Image `mimir-eink-7in5-v2`, not run on a panel yet. | – |
| Waveshare 7.5" B V2 | E-paper, black/white/red | 800×480 | SPI | – | – | – | – | – | Image `mimir-eink-7in5b-v2`, not run on a panel yet. | – |
| Pimoroni Inky Impression | E-paper, colour | several | SPI | – | – | – | – | – | Image `mimir-eink-inky`, not run on a panel yet. | – |
| *Your TV* | TV | | HDMI | ❔ | ❔ | – | | | No TV has been reported yet. | – |

Column help:

- **Sleep method** — which of the sleep methods really makes
  the screen dark **and** brings it back. The setup wizard lets you try each one:
  - `ddcci` — DDC/CI standby. Darkest and lowest power, if the monitor obeys.
  - `dpms` — the usual "display off" signal. Some monitors answer with a "no signal" screen.
  - `brightness` — backlight to 0 over DDC/CI. The panel stays on, only dark.
  - `black_only` — a black picture, backlight stays on. Always works, saves the least.

  Name the one that works and, in the notes, what the others did.
- **Brightness** — whether the brightness slider changes the backlight.
- **Touch** — whether the on-screen menu reacts (hold the top-right corner).
- **Player** — the board you ran it with; some problems belong to the pair, not to the display.
- E-paper panels hold their picture without power, so sleep method and brightness do not apply (–).
