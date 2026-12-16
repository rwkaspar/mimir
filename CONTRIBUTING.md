# Contributing to mimir

Thanks for your interest in improving mimir! This project is open source under
the [AGPL-3.0](LICENSE).

## Contributor License Agreement

By contributing you agree to the [Contributor License Agreement](CLA.md). It
lets the project offer commercial/OEM licenses in the future while staying fully
open source today.

**How to signal agreement:**

1. Sign off your commits — `git commit -s` adds a
   `Signed-off-by: Your Name <you@example.com>` line.
2. In your first pull request, confirm: *"I have read and agree to the CLA."*

Maintainers record contributors in [`CONTRIBUTORS.md`](CONTRIBUTORS.md).

## Development

- The app targets **Raspberry Pi (Zero 2 W and newer)** on Raspberry Pi OS
  (Trixie). Develop against real Pi hardware — behaviour that depends on the
  GPU, display stack (labwc/Chromium/Wayland), DDC/CI backlight, Wi-Fi, or
  boot/Plymouth does **not** reproduce faithfully on an x86 machine or an
  emulator.
- Python backend lives in `frame/`, the viewer in `viewer/`, provisioning in
  `scripts/` and `imaging/`.
- **Deploy caveat:** a frame installed from git (no `.mimir-channel`) runs
  `git reset --hard origin/main` at every boot and every night (see
  `scripts/update.sh`). To test real changes on a frame, commit and push, then
  run `scripts/deploy_update.sh` on the Pi — an `scp`'d file is reverted on the
  next auto-update. Frames from release images follow tags instead
  (`release` / `prerelease` channel) and never see `main`.

## Tests

```
scripts/test.sh                    # everything, in Docker (needs only Docker)
scripts/test.sh tests/browser      # pytest arguments pass through
```

Run it before every push; CI runs the same thing. Four layers, each there
because its kind of mistake has reached a real frame:

| Layer | What it catches |
|---|---|
| `tests/test_*.py` (unit) | logic: schedule, e-ink cycle, picture selection, setup screen at every panel size |
| `tests/test_guards.py` (reads the source) | a `sudo` command without a sudoers rule in `setup_pi.sh`; state kept in `/tmp` (gone after a power cut); a page calling an address the server does not route; a text without both languages; a page script reusing a name the browser owns |
| `tests/test_http.py` (real server, as a phone on the LAN) | anything readable or writable without the access token; routes that crash; both ways of rotating rebuild the boot logo |
| `tests/browser/` (real mobile Chromium) | script errors, failed requests, pictures that do not load, raw text keys, pages wider than the screen; tapping through the pictures page |
| `tests/test_screen_layout.py` (every screen setting) | clock and caption colliding or leaving the screen, a cut date or country code — for portrait and landscape, the clock in every corner at every size (or off), and hard places (very wide, very tall, tiny countries, long town names) |

The pictures of the setup guide in the README (`docs/guide/`) are drawn by
the real code; after changing a screen or page, redraw them and look:
`docker run --rm -v "$PWD":/repo -w /repo mimir-test-full python scripts/guide_shots.py`.

The browser tests save a screenshot of every page to `tests/browser/shots/`
(CI: the `page-screenshots` artifact). **Look at them** — a green run says the
page works, not that it looks right.

`KNOWN_SUDO_GAPS` and `TMP_OK` in `tests/test_guards.py` are the two places
where an exception to a rule is written down with its reason. Adding a line
there is a decision, not a way to get the run green.

After deploying to a frame, run the suite **and** the read-only device test
on the frame in one go:

```
scripts/test.sh --frame frame@mimir.local
```

On the frame this runs `scripts/frame_test.py`: the health check below, then
with the frame's own pictures, CPU and memory — a picture is ready in time
(render and overlay budgets), pictures with GPS data get the map and country
code, tap / swipe / corner hold are told apart, the clock plane over videos
can be drawn, enough memory is left. It never writes the screen or the config.

The health check alone:

```
ssh frame@mimir.local python3 digital_photo_frame/scripts/frame_check.py
```

It only reads (GET requests to the local server, systemd, the journal, sudo's
rule list): right commit checked out, services restarted since the code
changed, every page answers, every picture has a thumbnail, the night schedule
is in the config, every sudo rule the code needs is installed on *this*
device, the boot logo matches the orientation, no errors in the log.

## Pull requests

- Keep changes focused; describe what and why.
- Match the existing style (no large unrelated reformatting).
- Note how you tested — ideally on a real Pi.

## Reporting issues

Open a GitHub issue with: what you expected, what happened, your Pi model and OS
version, and relevant logs (`journalctl -u photo_frame_server` /
`photo_frame_cage`).
