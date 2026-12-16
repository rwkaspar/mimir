#!/usr/bin/env python3
"""Minimal WiFi setup server for first-boot (stdlib only, no pip packages).

Starts a hotspot, serves setup.html, handles WiFi scan/connect via nmcli.
Exits when internet connectivity is established (WiFi configured or Ethernet).
Must run as root.
"""

import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

HOTSPOT_SSID = "mimir-Setup"
HOTSPOT_PASSWORD = "photoframe"
PORT = 80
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
                        CAPTIVE_DNS_PORT)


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
    # Clear any stale hotspot profile first. Otherwise `nmcli device wifi
    # hotspot` can reuse an existing "Hotspot" connection (e.g. left over with
    # the previous SSID) instead of broadcasting the SSID we show on screen and
    # in the QR — then the phone looks for a network that isn't on the air and
    # the join fails, manually and via QR.
    # Set the WiFi regulatory domain: without a country the domain is world/00
    # and the brcmfmac AP (Pi Zero 2 W) restricts channels, so force it.
    run_cmd(["rfkill", "unblock", "wifi"], timeout=10)
    run_cmd(["iw", "reg", "set", _wifi_country()], timeout=10)
    time.sleep(1)
    for stale in ("hotspot", "Hotspot", "PhotoFrame-Setup"):
        run_cmd(["nmcli", "connection", "delete", stale], timeout=10)
    # Build the AP by hand so we can DISABLE PMF (802-11w). Modern Androids
    # negotiate PMF, but the brcmfmac AP firmware mishandles it and the WPA2
    # 4-way handshake silently fails (phone shows "saved", never connects).
    # pmf=1 => disabled. Also force 2.4GHz + a fixed channel and turn off
    # power-save (the radio naps and misses association frames otherwise).
    run_cmd(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
             "con-name", "hotspot", "autoconnect", "no", "ssid", HOTSPOT_SSID],
            timeout=10)
    run_cmd(["nmcli", "connection", "modify", "hotspot",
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
    run_cmd(["nmcli", "connection", "up", "hotspot"], timeout=20)
    run_cmd(["iw", "dev", "wlan0", "set", "power_save", "off"], timeout=10)
    # Ground-truth log: what SSID is actually being broadcast now?
    ssid, _ = run_cmd(["nmcli", "-g", "802-11-wireless.ssid",
                       "connection", "show", "hotspot"])
    active, _ = run_cmd(["nmcli", "-t", "-f", "NAME,DEVICE,STATE",
                         "connection", "show", "--active"])
    log(f"[wifi-setup] Hotspot up: broadcasting SSID={ssid!r} (expected {HOTSPOT_SSID!r})")
    log(f"[wifi-setup] active connections: {active!r}")
    # Captive portal: redirect all HTTP to us (phones try external URLs)
    run_cmd(["iptables", "-t", "nat", "-A", "PREROUTING",
             "-p", "tcp", "--dport", "80", "-j", "REDIRECT", "--to-port", str(PORT)])


def stop_hotspot():
    run_cmd(["iptables", "-t", "nat", "-F", "PREROUTING"])  # clears both HTTP + DNS redirects
    out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show", "--active"])
    for line in out.split("\n"):
        if "hotspot" in line.lower() or HOTSPOT_SSID in line:
            name = line.split(":")[0]
            run_cmd(["nmcli", "connection", "down", name])
            break


def scan_wifi():
    run_cmd(["nmcli", "device", "wifi", "rescan"])
    time.sleep(2)
    out, _ = run_cmd(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list"])
    networks = []
    seen = set()
    for line in out.split("\n"):
        parts = line.split(":")
        if len(parts) >= 3:
            ssid = parts[0].strip()
            if not ssid or ssid in seen or ssid == HOTSPOT_SSID:
                continue
            seen.add(ssid)
            try:
                signal = int(parts[1])
            except ValueError:
                signal = 0
            networks.append({"ssid": ssid, "signal": signal, "secured": bool(parts[2].strip())})
    networks.sort(key=lambda x: -x["signal"])
    return networks


def connect_wifi(ssid, password):
    stop_hotspot()
    time.sleep(2)
    try:
        result = WiFiManager()._join(ssid, password)
        rc, out = result.returncode, (result.stderr or result.stdout or "").strip()
    except Exception as e:
        rc, out = 1, str(e)
    if rc != 0:
        log(f"[wifi-setup] nmcli connect failed: {out}")
        start_hotspot()
        _captive_redirects()
        return False, out
    # nmcli returned success — wait for actual internet connectivity
    log(f"[wifi-setup] nmcli connected to {ssid}, verifying internet...")
    for i in range(15):
        time.sleep(2)
        if has_internet():
            log(f"[wifi-setup] Internet verified after {i+1} attempts")
            delete_hotspot_profile()
            return True, "Connected"
    # Associated but no internet (bad password, no DHCP, etc.)
    log(f"[wifi-setup] No internet after connecting to {ssid}, restarting hotspot")
    run_cmd(["nmcli", "connection", "down", ssid], timeout=10)
    start_hotspot()
    _captive_redirects()
    return False, "Connected to WiFi but no internet"


def delete_hotspot_profile():
    """Remove the hotspot connection profile from NetworkManager."""
    out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
    for line in out.split("\n"):
        if "hotspot" in line.lower() or HOTSPOT_SSID in line:
            name = line.split(":")[0]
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
            # Respond before disconnecting hotspot
            self._send_json({"ok": True, "message": "Connecting..."})
            threading.Thread(target=self._bg_connect,
                             args=(body.get("ssid", ""), body.get("password", "")),
                             daemon=True).start()
        else:
            self.send_error(404)

    def _bg_connect(self, ssid, password):
        try:
            with open("/dev/tty1", "w") as tty:
                tty.write(f"\n\n    Connecting to {ssid}...\n")
        except Exception:
            pass
        ok, msg = connect_wifi(ssid, password)
        if ok:
            log(f"[wifi-setup] Connected to {ssid}! Exiting.")
            try:
                with open("/dev/tty1", "w") as tty:
                    tty.write(f"\n    Connected! Continuing setup...\n")
            except Exception:
                pass
            time.sleep(1)
            os._exit(0)
        else:
            log(f"[wifi-setup] Failed: {msg}")
            gateway_ip = get_gateway_ip()
            update_tty_display(gateway_ip)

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

    def _send_json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(data))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()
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


def _captive_redirects():
    """Names (DNS) to the captive DNS. start_hotspot() sets the web one; both
    are flushed by stop_hotspot()."""
    run_cmd(["iptables", "-t", "nat", "-A", "PREROUTING",
             "-p", "udp", "--dport", "53", "-j", "REDIRECT",
             "--to-port", str(CAPTIVE_DNS_PORT)])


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


def update_tty_display(gateway_ip):
    """Render a tidy WiFi-setup screen (with a scannable QR) on tty1."""
    qr = wifi_qr_block()
    qr_block = ""
    if qr:
        # Indent the QR so it sits under the box; it already carries its own
        # quiet-zone margin from qrencode (-m 2).
        qr_block = "\n".join("        " + ln
                             for ln in qr.rstrip("\n").split("\n")) + "\n\n"

    w = 42
    def mid(s=""):
        return "   │" + s.center(w) + "│"
    box = "\n".join([
        "   ┌" + "─" * w + "┐",
        mid(), mid("m i m i r"), mid("WLAN-Einrichtung"), mid(),
        "   └" + "─" * w + "┘",
    ])

    screen = (
        "\033[2J\033[H\n"            # clear screen + cursor home
        + box + "\n\n\n"
        "   1   QR-Code mit der Handy-Kamera scannen,\n"
        "       um dich mit dem Einrichtungs-WLAN zu\n"
        "       verbinden:\n\n"
        + qr_block +
        f"       manuell:   WLAN       {HOTSPOT_SSID}\n"
        f"                  Passwort   {HOTSPOT_PASSWORD}\n\n\n"
        "   2   Die Einrichtungsseite öffnet sich dann\n"
        "       von selbst. Falls nicht, im Browser:\n\n"
        f"                  http://{gateway_ip}\n\n\n"
        "   3   Dein Heim-WLAN auswählen – danach läuft\n"
        "       die Einrichtung automatisch weiter.\n"
    )
    try:
        with open("/dev/tty1", "w") as tty:
            tty.write(screen)
    except Exception as e:
        log(f"[wifi-setup] Could not write to tty1: {e}")


def log(msg):
    """Print and flush immediately (stdout may be piped through tee)."""
    print(msg, flush=True)


def main():
    log(f"[wifi-setup] Starting hotspot '{HOTSPOT_SSID}' (password: {HOTSPOT_PASSWORD})")
    start_hotspot()
    time.sleep(2)  # let hotspot interface come up

    gateway_ip = get_gateway_ip()
    log(f"[wifi-setup] Gateway IP: {gateway_ip}")

    # Show IP on Pi's display
    update_tty_display(gateway_ip)

    # Captive portal DNS: every name is the frame. Not on 5353, where avahi
    # (mDNS) already listens. dnsmasq stays: it hands out the addresses.
    threading.Thread(target=captive_dns_server, args=(gateway_ip, CAPTIVE_DNS_PORT),
                     daemon=True).start()
    _captive_redirects()

    threading.Thread(target=connectivity_watcher, daemon=True).start()

    servers = [http.server.ThreadingHTTPServer(("", p), SetupHandler) for p in PORTS]
    for extra in servers[1:]:
        threading.Thread(target=extra.serve_forever, daemon=True).start()
    log(f"[wifi-setup] Serving setup page on ports {PORTS}")
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_hotspot()


if __name__ == "__main__":
    main()
