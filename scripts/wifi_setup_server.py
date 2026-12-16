#!/usr/bin/env python3
"""Minimal WiFi setup server for first-boot (stdlib only, no pip packages).

Starts a hotspot, serves setup.html, handles WiFi scan/connect via nmcli.
Exits when internet connectivity is established (WiFi configured or Ethernet).
Must run as root.
"""

import http.server
import json
import os
import re
import socket
import struct
import subprocess
import sys
import textwrap
import threading
import time

HOTSPOT_SSID = "mimir-Setup"
HOTSPOT_PASSWORD = "photoframe"
# The frame's own server answers on 8080 later; the same address must work
# on first boot too (December 2026: the setup was told 10.42.0.1:8080, and
# nothing answered there).
PORTS = (80, 8080)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPT_DIR)
VIEWER_DIR = os.path.join(REPO_DIR, "viewer")

# Joining a Wi-Fi and the captive DNS are the frame's own (frame/wifi.py,
# standard library only): this first-boot copy had kept a join that failed
# on a stale scan list, long after the frame's was fixed.
sys.path.insert(0, REPO_DIR)
from frame.wifi import (WiFiManager, captive_dns_answer,  # noqa: E402
                        CAPTIVE_DNS_PORT, HOTSPOT_PROFILES, nmcli_fields,
                        _captive_rules)
# The panel's texts, both languages (the frame shows the same steps later).
from frame.setup_screen import TEXT as SCREEN_TEXT  # noqa: E402

# Our hotspot's profile. Only names in frame.wifi.HOTSPOT_PROFILES are ever
# taken down or deleted here: matching anything that contained "hotspot"
# deleted a customer's own "Galaxy Hotspot" profile.
HOTSPOT_PROFILE = "hotspot"
assert HOTSPOT_PROFILE in HOTSPOT_PROFILES

# One manager for the whole run: it keeps the networks seen before the
# hotspot went up (the radio cannot scan as an access point).
MANAGER = WiFiManager()
# One join at a time: a second tap on "Connect" must not take the hotspot
# down under the first.
_join_lock = threading.Lock()


def run_cmd(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.returncode
    except Exception as e:
        return str(e), 1


def has_internet():
    _, rc = run_cmd(["ping", "-c", "1", "-W", "3", "8.8.8.8"], timeout=5)
    if rc == 0:
        return True
    # Some networks do not answer pings: NetworkManager's own check counts.
    out, rc = run_cmd(["nmcli", "networking", "connectivity", "check"], timeout=15)
    return rc == 0 and out.strip() == "full"


def get_gateway_ip():
    """Get the Pi's IP on the hotspot interface (usually 10.42.0.1)."""
    out, _ = run_cmd(["ip", "-4", "-o", "addr", "show"])
    for line in out.split("\n"):
        # Look for 10.42.x.x (nmcli hotspot default range)
        parts = line.split()
        for p in parts:
            if p.startswith("10.42."):
                return p.split("/")[0]
    return "10.42.0.1"  # fallback


def _wifi_country():
    """ISO country for the WiFi regulatory domain. Overridable via the
    WIFI_COUNTRY env var; defaults to DE."""
    c = (os.environ.get("WIFI_COUNTRY") or "").strip().upper()
    return c if len(c) == 2 and c.isalpha() else "DE"


def start_hotspot():
    """Bring the setup hotspot up. True when it is on the air: the QR on the
    screen is only worth showing then (rc2 showed it for a network that did
    not exist when NetworkManager refused the profile)."""
    # Set the WiFi regulatory domain: without a country the domain is world/00
    # and the brcmfmac AP (Pi Zero 2 W) restricts channels, so force it.
    run_cmd(["rfkill", "unblock", "wifi"], timeout=10)
    run_cmd(["iw", "reg", "set", _wifi_country()], timeout=10)
    # Look around first, while the radio can still scan (see MANAGER). Right
    # after the unblock wlan0 may still be "unavailable" and a scan finds
    # nothing — and once the hotspot is up it cannot scan any more.
    for _ in range(15):
        out, _rc = run_cmd(["nmcli", "-t", "-f", "DEVICE,STATE", "device"], timeout=10)
        if any(l.startswith("wlan0:") and "unavailable" not in l
               for l in out.splitlines()):
            break
        time.sleep(1)
    for attempt in range(2):
        try:
            if MANAGER.scan_networks():
                break
        except Exception as e:
            log(f"[wifi-setup] scan before the hotspot failed: {e}")
        time.sleep(3)
    time.sleep(1)
    # Clear any stale hotspot profile first. Otherwise NetworkManager can
    # reuse an existing one (e.g. left over with the previous SSID) instead of
    # broadcasting the SSID we show on screen and in the QR — then the phone
    # looks for a network that isn't on the air and the join fails. Exact
    # names only.
    for stale in HOTSPOT_PROFILES:
        run_cmd(["nmcli", "connection", "delete", stale], timeout=10)
    # Build the AP by hand so we can DISABLE PMF (802-11w). Modern Androids
    # negotiate PMF, but the brcmfmac AP firmware mishandles it and the WPA2
    # 4-way handshake silently fails (phone shows "saved", never connects).
    # pmf=1 => disabled. Also force 2.4GHz + a fixed channel and turn off
    # power-save (the radio naps and misses association frames otherwise).
    run_cmd(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
             "con-name", HOTSPOT_PROFILE, "autoconnect", "no", "ssid", HOTSPOT_SSID],
            timeout=10)
    run_cmd(["nmcli", "connection", "modify", HOTSPOT_PROFILE,
             "802-11-wireless.mode", "ap",
             "802-11-wireless.band", "bg",
             "802-11-wireless.channel", "6",
             "802-11-wireless.powersave", "2",
             "ipv4.method", "shared",
             "802-11-wireless-security.key-mgmt", "wpa-psk",
             "802-11-wireless-security.psk", HOTSPOT_PASSWORD,
             "802-11-wireless-security.proto", "rsn",
             "802-11-wireless-security.pairwise", "ccmp",
             "802-11-wireless-security.group", "ccmp",
             "802-11-wireless-security.pmf", "1"], timeout=10)
    out, rc = run_cmd(["nmcli", "connection", "up", HOTSPOT_PROFILE], timeout=30)
    if rc != 0:
        log(f"[wifi-setup] Hotspot did not start: {out!r}")
        return False
    run_cmd(["iw", "dev", "wlan0", "set", "power_save", "off"], timeout=10)
    # Ground-truth log: what SSID is actually being broadcast now?
    ssid, _ = run_cmd(["nmcli", "-g", "802-11-wireless.ssid",
                       "connection", "show", HOTSPOT_PROFILE])
    active, _ = run_cmd(["nmcli", "-t", "-f", "NAME,DEVICE,STATE",
                         "connection", "show", "--active"])
    log(f"[wifi-setup] Hotspot up: broadcasting SSID={ssid!r} (expected {HOTSPOT_SSID!r})")
    log(f"[wifi-setup] active connections: {active!r}")
    # Captive portal: web pages on port 80 and every name lookup to us — the
    # frame's own rules (frame.wifi), so stop_hotspot can remove exactly them.
    _captive_rules("-D")
    _captive_rules("-A")
    return True


HOTSPOT_TRIES = 3
HOTSPOT_RETRY_SECONDS = 30


def ensure_hotspot(failed=""):
    """Bring the hotspot up, and keep trying until it is: a frame without it
    cannot be set up. Meanwhile the screen says so instead of a QR code for
    a network that is not there. Exits when the internet turns up (a cable).
    `failed`: the Wi-Fi a join just failed on, for the screen."""
    while True:
        for attempt in range(1, HOTSPOT_TRIES + 1):
            if start_hotspot():
                time.sleep(2)  # let the hotspot interface come up
                update_tty_display(get_gateway_ip(), failed=failed)
                return True
            log(f"[wifi-setup] Hotspot attempt {attempt}/{HOTSPOT_TRIES} failed")
            time.sleep(5)
        tty_no_hotspot()
        if has_internet():
            log("[wifi-setup] Internet detected, exiting.")
            os._exit(0)
        time.sleep(HOTSPOT_RETRY_SECONDS)


def _hotspot_names(out):
    """Our hotspot profiles among `nmcli -t -f NAME,...` lines, exact names."""
    names = []
    for line in out.split("\n"):
        name = nmcli_fields(line)[0] if line else ""
        if name in HOTSPOT_PROFILES and name not in names:
            names.append(name)
    return names


def stop_hotspot():
    # Only our own redirects: flushing PREROUTING took everybody else's
    # rules (Docker, a VPN) with it.
    _captive_rules("-D")
    out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show", "--active"])
    for name in _hotspot_names(out):
        run_cmd(["nmcli", "connection", "down", name])


def scan_wifi():
    """The frame's own scan: names with ':' or '\\' intact, our hotspot left
    out, and what was seen before the hotspot went up kept."""
    return MANAGER.scan_networks()


def connect_wifi(ssid, password, hidden=False):
    """Leave the hotspot and join `ssid`. True once the internet answers.
    On failure the hotspot is NOT brought back here: the caller does that
    (ensure_hotspot) and tells the screen."""
    stop_hotspot()
    time.sleep(2)
    try:
        result = MANAGER._join(ssid, password, hidden)
        rc, out = result.returncode, (result.stderr or result.stdout or "").strip()
    except Exception as e:
        rc, out = 1, str(e)
    if rc != 0:
        log(f"[wifi-setup] nmcli connect failed: {out}")
        return False, out
    # nmcli returned success — wait for actual internet connectivity
    log(f"[wifi-setup] nmcli connected to {ssid}, verifying internet...")
    for i in range(15):
        time.sleep(2)
        if has_internet():
            log(f"[wifi-setup] Internet verified after {i+1} attempts")
            delete_hotspot_profile()
            return True, "Connected"
    # Associated but no internet (no DHCP, no way out, ...)
    log(f"[wifi-setup] No internet after connecting to {ssid}, restarting hotspot")
    run_cmd(["nmcli", "connection", "down", ssid], timeout=10)
    return False, "Connected to WiFi but no internet"


def delete_hotspot_profile():
    """Remove our hotspot profiles from NetworkManager (exact names only)."""
    out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
    for name in _hotspot_names(out):
        run_cmd(["nmcli", "connection", "delete", name])
        log(f"[wifi-setup] Deleted hotspot profile: {name}")


class SetupHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log(f"[wifi-setup] {args[0]}")

    def do_GET(self):
        # Captive portal detection URLs + main page all serve setup.html
        if self.path in ("/", "/setup", "/setup.html",
                         "/generate_204", "/hotspot-detect.html",
                         "/connecttest.txt", "/ncsi.txt"):
            self._serve_file("setup.html", "text/html")
        else:
            self._redirect("/setup")

    def do_POST(self):
        if self.path == "/api/wifi/scan":
            self._send_json({"networks": scan_wifi()})
        elif self.path == "/api/wifi/connect":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            ssid = str(body.get("ssid") or "")
            if not ssid:
                self._send_json({"ok": False, "message": "SSID required"}, 400)
                return
            if not _join_lock.acquire(blocking=False):
                self._send_json({"ok": False, "message": "busy"}, 409)
                return
            # Respond before disconnecting hotspot
            self._send_json({"ok": True, "message": "Connecting..."})
            threading.Thread(target=self._bg_connect,
                             args=(ssid, str(body.get("password") or ""),
                                   bool(body.get("hidden"))),
                             daemon=True).start()
        else:
            self.send_error(404)

    def _bg_connect(self, ssid, password, hidden=False):
        try:
            try:
                with open("/dev/tty1", "w") as tty:
                    tty.write(f"\n\n    {_tx()['tty_joining'].format(ssid=ssid)}\n")
            except Exception:
                pass
            ok, msg = connect_wifi(ssid, password, hidden)
            if ok:
                log(f"[wifi-setup] Connected to {ssid}! Exiting.")
                try:
                    with open("/dev/tty1", "w") as tty:
                        tty.write(f"\n    {_tx()['tty_joined']}\n")
                except Exception:
                    pass
                time.sleep(1)
                os._exit(0)
            log(f"[wifi-setup] Failed: {msg}")
            # Back on the air, and the screen says what happened: the phone
            # page cannot (the phone was on the hotspot that just went away).
            ensure_hotspot(failed=ssid)
        finally:
            _join_lock.release()

    def _serve_file(self, filename, content_type):
        path = os.path.join(VIEWER_DIR, filename)
        try:
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", len(data))
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_error(404)

    def _send_json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(data))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        # Exactly once: a second call wrote a stray blank line into the next
        # response on a kept-alive connection.
        self.end_headers()


def captive_dns_server(gateway_ip, port=CAPTIVE_DNS_PORT):
    """Answer every DNS query on the hotspot with the frame (see
    frame.wifi.captive_dns_answer): the phone's "sign in to network" check
    and any web page then reach the setup page."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", port))
    except OSError as e:
        log(f"[wifi-setup] DNS server failed to bind port {port}: {e}")
        return
    log(f"[wifi-setup] DNS server on port {port}, resolving all to {gateway_ip}")
    while True:
        try:
            data, addr = sock.recvfrom(512)
            reply = captive_dns_answer(data, gateway_ip)
            if reply:
                sock.sendto(reply, addr)
        except Exception:
            pass


def connectivity_watcher():
    """Exit if internet appears (e.g. Ethernet plugged in)."""
    while True:
        time.sleep(10)
        if has_internet():
            log("[wifi-setup] Internet detected, exiting.")
            stop_hotspot()
            os._exit(0)


def _wifi_qr_escape(s):
    """Escape SSID/password for the WIFI: QR payload (MECARD-style)."""
    for ch in ("\\", ";", ",", ":", '"'):
        s = s.replace(ch, "\\" + ch)
    return s


def wifi_qr_block():
    """Return a terminal QR code (ANSI/UTF-8) that joins the setup hotspot,
    or None if qrencode is unavailable (e.g. not installed yet)."""
    payload = "WIFI:S:%s;T:WPA;P:%s;;" % (
        _wifi_qr_escape(HOTSPOT_SSID), _wifi_qr_escape(HOTSPOT_PASSWORD))
    out, rc = run_cmd(["qrencode", "-t", "ANSIUTF8", "-m", "2", payload], timeout=10)
    if rc != 0 or not out.strip():
        return None
    return out


def tty_lang():
    """The frame's language for the screen: `language:` from its config, the
    boot partition's mimir.yaml or the image defaults; German otherwise
    (the panel does the same: frame/setup_screen.py)."""
    for path in (os.path.join(REPO_DIR, "config_frame.yaml"),
                 "/boot/firmware/mimir.yaml", "/etc/mimir/image.yaml"):
        try:
            with open(path) as f:
                m = re.search(r"^\s*language:\s*[\"']?([a-z]{2})", f.read(), re.M)
        except OSError:
            continue
        if m and m.group(1) in SCREEN_TEXT:
            return m.group(1)
    return "de"


def _tx(lang=None):
    return SCREEN_TEXT.get(lang or tty_lang(), SCREEN_TEXT["de"])


def _tty_box(title):
    w = 42

    def mid(s=""):
        return "   │" + s.center(w) + "│"
    return "\n".join([
        "   ┌" + "─" * w + "┐",
        mid(), mid("m i m i r"), mid(title[:w]), mid(),
        "   └" + "─" * w + "┘",
    ])


def _tty_para(text, first="       ", rest="       "):
    return "\n".join(textwrap.wrap(text, 44, initial_indent=first,
                                   subsequent_indent=rest)) + "\n"


def tty_screen(gateway_ip, failed="", lang=None, qr=None):
    """The Wi-Fi setup screen for tty1, in the frame's language: the same
    steps as the panel shows later. `failed`: a join to this Wi-Fi just
    failed: say so first (rc2 just showed the QR again, and the setup
    seemed to have swallowed the password)."""
    tx = _tx(lang)
    info = {"ssid": HOTSPOT_SSID, "password": HOTSPOT_PASSWORD,
            "url": f"http://{gateway_ip}", "failed": failed}
    title = tx["wifi_failed_title"] if failed else tx["tty_title"]
    out = "\033[2J\033[H\n" + _tty_box(title) + "\n\n"
    if failed:
        out += _tty_para(tx["wifi_failed_lead"].format(**info), "   ", "   ") + "\n"
    steps = [s.format(**info) for s in tx["wifi_steps"]]
    out += _tty_para(steps[0], "   1   ") + "\n"
    if qr:
        # Indent the QR; it carries its own quiet zone from qrencode (-m 2).
        out += "\n".join("        " + ln for ln in qr.rstrip("\n").split("\n")) + "\n\n"
    out += _tty_para(tx["wifi_manual"].format(**info)) + "\n"
    out += _tty_para(steps[1], "   2   ") + "\n"
    out += _tty_para(steps[2], "   3   ")
    return out


def _tty_write(text):
    try:
        with open("/dev/tty1", "w") as tty:
            tty.write(text)
    except Exception as e:
        log(f"[wifi-setup] Could not write to tty1: {e}")


def update_tty_display(gateway_ip, failed=""):
    """Render a tidy WiFi-setup screen (with a scannable QR) on tty1."""
    _tty_write(tty_screen(gateway_ip, failed=failed, qr=wifi_qr_block()))


def tty_no_hotspot(lang=None):
    """The hotspot would not start: no QR for a network that is not there."""
    tx = _tx(lang)
    text = "\033[2J\033[H\n" + _tty_box(tx["hotspot_down_title"]) + "\n\n"
    for line in tx["hotspot_down"]:
        text += _tty_para(line, "   ", "   ") + "\n"
    _tty_write(text)


def log(msg):
    """Print and flush immediately (stdout may be piped through tee)."""
    print(msg, flush=True)


def main():
    log(f"[wifi-setup] Starting hotspot '{HOTSPOT_SSID}' (password: {HOTSPOT_PASSWORD})")
    # Captive portal DNS: every name is the frame. Not on 5353, where avahi
    # (mDNS) already listens. dnsmasq stays: it hands out the addresses.
    threading.Thread(target=captive_dns_server,
                     args=(get_gateway_ip(), CAPTIVE_DNS_PORT), daemon=True).start()
    threading.Thread(target=connectivity_watcher, daemon=True).start()

    # The web server before the hotspot: if a port cannot be had, this exits
    # with an error now (setup_pi.sh logs it and starts us again) instead of
    # showing a QR for a page that never answers.
    servers = [http.server.ThreadingHTTPServer(("", p), SetupHandler) for p in PORTS]
    for srv in servers:
        srv.daemon_threads = True
    for extra in servers[1:]:
        threading.Thread(target=extra.serve_forever, daemon=True).start()
    log(f"[wifi-setup] Serving setup page on ports {PORTS}")

    ensure_hotspot()
    log(f"[wifi-setup] Gateway IP: {get_gateway_ip()}")
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_hotspot()


if __name__ == "__main__":
    main()
