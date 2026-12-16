"""WiFi management: connectivity check, hotspot fallback, captive portal support."""

import logging
import os
import socket
import struct
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

HOTSPOT_SSID = 'mimir-Setup'
HOTSPOT_PASSWORD = 'photoframe'
HOTSPOT_CON_NAME = 'PhotoFrame-Hotspot'
# Hotspot profiles (ours and the first-boot helper's): never "a known network".
HOTSPOT_PROFILES = (HOTSPOT_CON_NAME, 'hotspot', 'Hotspot', 'PhotoFrame-Setup')
# The frame's address on its own hotspot (NetworkManager's "shared" mode).
HOTSPOT_GATEWAY = '10.42.0.1'
# Where the captive DNS answers. Not 5353: that is mDNS (avahi).
CAPTIVE_DNS_PORT = 5300


def captive_dns_answer(query: bytes, ip: str = HOTSPOT_GATEWAY):
    """The answer to a DNS query on the setup hotspot: every name is the
    frame. A phone that lost the setup page then gets it back from any page
    it opens (like the Wi-Fi at an airport), and its "sign in to network"
    check finds the frame. A records get the frame's address, any other type
    an empty answer (no IPv6 here). None for what is not a query."""
    if len(query) < 17 or query[2] & 0x80:          # too short, or a response
        return None
    pos = 12
    while pos < len(query) and query[pos] != 0:
        if query[pos] & 0xC0:                       # no pointers in a question
            return None
        pos += query[pos] + 1
    if pos + 5 > len(query):
        return None
    qtype = struct.unpack('>H', query[pos + 1:pos + 3])[0]
    question = query[12:pos + 5]
    rd = query[2] & 0x01
    flags = bytes([0x84 | rd, 0x80])                # response, authoritative
    if qtype == 1:                                  # A
        answer = (b'\xc0\x0c' + struct.pack('>HHIH', 1, 1, 30, 4)
                  + socket.inet_aton(ip))
        return query[:2] + flags + struct.pack('>HHHH', 1, 1, 0, 0) + question + answer
    return query[:2] + flags + struct.pack('>HHHH', 1, 0, 0, 0) + question


_dns_started = False


def _start_captive_dns():
    """Run the captive DNS once, for the life of the server; it only gets
    queries while the hotspot's redirect (see start_hotspot) is in place."""
    global _dns_started
    if _dns_started:
        return
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('', CAPTIVE_DNS_PORT))
    except OSError as e:
        logger.warning(f"Captive DNS not started: {e}")
        return
    _dns_started = True

    def serve():
        while True:
            try:
                data, addr = sock.recvfrom(512)
                reply = captive_dns_answer(data)
                if reply:
                    sock.sendto(reply, addr)
            except Exception:
                pass
    threading.Thread(target=serve, daemon=True, name='captive-dns').start()


def _captive_rules(action):
    """Add (-A) or delete (-D) the hotspot's redirects: web pages on port 80
    to the frame's server, and name lookups to the captive DNS."""
    rules = [
        ['-p', 'tcp', '--dport', '80', '-j', 'REDIRECT', '--to-port', '8080'],
        ['-p', 'udp', '--dport', '53', '-j', 'REDIRECT',
         '--to-port', str(CAPTIVE_DNS_PORT)],
    ]
    for rule in rules:
        subprocess.run(['sudo', 'iptables', '-t', 'nat', action, 'PREROUTING',
                        '-i', 'wlan0'] + rule, capture_output=True, timeout=5)


def current_ssid():
    """The Wi-Fi network wlan0 is on ('' if none). `iwgetid` is not part of
    every image (the menu then said "Wi-Fi: off" on a connected frame), so
    NetworkManager is asked when it is missing or silent."""
    try:
        r = subprocess.run(['iwgetid', '-r'], capture_output=True, text=True,
                           timeout=5)
        if r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    try:
        r = subprocess.run(['nmcli', '-t', '-f', 'ACTIVE,SSID', 'device', 'wifi'],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            if line.startswith('yes:'):
                return line[4:].replace('\\:', ':').strip()
    except Exception:
        pass
    return ''


class WiFiManager:
    """Manages WiFi connectivity and hotspot fallback."""

    def __init__(self):
        self.mode = 'normal'  # 'normal' or 'hotspot'
        self._lock = threading.Lock()
        self._rejoin_stop = threading.Event()

    # --- finding the way back from the hotspot ---
    #
    # The hotspot is for setting the frame up. A frame that already knows a
    # Wi-Fi must not stay on it: one missed connection at start-up (router
    # still booting, weak signal) used to leave the frame off the network
    # until somebody reconnected it by hand — and with the hotspot profile on
    # autoconnect it came back as a hotspot after every reboot, too.

    START_WAIT_SECONDS = 60      # give a known Wi-Fi this long at start-up
    REJOIN_EVERY_SECONDS = 300   # on the hotspot: look for the known Wi-Fi

    def saved_networks(self):
        """Names of the Wi-Fi profiles NetworkManager knows, hotspots aside."""
        try:
            r = subprocess.run(['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'],
                               capture_output=True, text=True, timeout=10)
        except Exception:
            return []
        names = []
        for line in r.stdout.splitlines():
            name, _, kind = line.rpartition(':')
            name = name.replace('\\:', ':')
            if kind == '802-11-wireless' and name and name not in HOTSPOT_PROFILES:
                names.append(name)
        return names

    def wait_for_wifi(self, seconds=None, sleep=time.sleep):
        """At start-up: True as soon as the frame is on a Wi-Fi. A frame that
        knows a network gets `seconds` for it; one that knows none (first
        run) does not wait."""
        if self.check_connectivity():
            return True
        if not self.saved_networks():
            return False
        seconds = self.START_WAIT_SECONDS if seconds is None else seconds
        logger.info("Wi-Fi not up yet; waiting up to %d s for a known network", seconds)
        waited = 0
        while waited < seconds:
            sleep(3)
            waited += 3
            if self.check_connectivity():
                logger.info("Wi-Fi came up after %d s", waited)
                return True
        return False

    def hotspot_clients(self):
        """True if somebody is on the hotspot right now (do not pull it away
        under them), None if that cannot be told."""
        try:
            r = subprocess.run(['iw', 'dev', 'wlan0', 'station', 'dump'],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return 'Station' in r.stdout
        except Exception:
            pass
        try:
            r = subprocess.run(['ip', 'neigh', 'show', 'dev', 'wlan0'],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return any(w in r.stdout for w in ('REACHABLE', 'DELAY', 'STALE'))
        except Exception:
            pass
        return None

    def try_rejoin(self, sleep=time.sleep):
        """On the hotspot with a known Wi-Fi: leave the hotspot and let
        NetworkManager connect. Back to the hotspot if that does not work.
        True when the frame is on its Wi-Fi afterwards."""
        if self.mode != 'hotspot' or not self.saved_networks():
            return False
        if self.hotspot_clients() is not False:
            return False                      # in use, or unknown: leave it
        logger.info("Hotspot idle and a Wi-Fi is known: trying to rejoin it")
        self.stop_hotspot()
        subprocess.run(['nmcli', 'device', 'connect', 'wlan0'],
                       capture_output=True, timeout=60)
        for _ in range(10):
            if self.check_connectivity():
                logger.info("Back on Wi-Fi %s", current_ssid() or '(unnamed)')
                return True
            sleep(3)
        logger.info("Known Wi-Fi still not reachable; hotspot again")
        self.start_hotspot()
        return False

    def start_rejoin_watch(self, on_connected=None):
        """Background: while on the hotspot, look for the known Wi-Fi every
        few minutes."""
        def loop():
            while not self._rejoin_stop.wait(self.REJOIN_EVERY_SECONDS):
                try:
                    if self.try_rejoin() and on_connected:
                        on_connected()
                except Exception as e:
                    logger.warning("Wi-Fi rejoin attempt failed: %s", e)
        threading.Thread(target=loop, daemon=True, name='wifi-rejoin').start()

    def check_connectivity(self):
        """Check if wlan0 has a working non-hotspot WiFi connection."""
        try:
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'DEVICE,TYPE,STATE,CONNECTION', 'device'],
                capture_output=True, text=True, timeout=10)
            for line in result.stdout.strip().split('\n'):
                parts = line.split(':')
                if len(parts) >= 4 and parts[0] == 'wlan0' and parts[2] == 'connected':
                    if parts[3] != HOTSPOT_CON_NAME:
                        return True
            return False
        except Exception as e:
            logger.error(f"Connectivity check failed: {e}")
            return False

    def start_hotspot(self):
        """Start WiFi hotspot with captive portal redirect.

        Returns True on success, False otherwise.
        """
        with self._lock:
            if self.mode == 'hotspot':
                return True
            logger.info(f"Starting hotspot: {HOTSPOT_SSID}")
            try:
                # Remove any leftover hotspot connection from a previous attempt
                # — otherwise re-creating `con-name` fails ("already exists") and
                # the hotspot never comes up, so reconfigure silently reverts.
                subprocess.run(
                    ['nmcli', 'connection', 'delete', HOTSPOT_CON_NAME],
                    capture_output=True, timeout=10)

                # Regulatory domain: unset => world/00 => brcmfmac AP restricts
                # channels. Force it (overridable via WIFI_COUNTRY).
                country = (os.environ.get('WIFI_COUNTRY') or '').strip().upper()
                if not (len(country) == 2 and country.isalpha()):
                    country = 'DE'
                subprocess.run(['rfkill', 'unblock', 'wifi'],
                               capture_output=True, timeout=10)
                subprocess.run(['iw', 'reg', 'set', country],
                               capture_output=True, timeout=10)

                # Disconnect any existing WiFi first
                subprocess.run(
                    ['nmcli', 'device', 'disconnect', 'wlan0'],
                    capture_output=True, timeout=10)
                time.sleep(1)

                # Build the AP by hand so we can DISABLE PMF (802-11w). Modern
                # Androids negotiate PMF, but the brcmfmac AP firmware mishandles
                # it and the WPA2 4-way handshake silently fails (phone shows
                # "saved", never connects). pmf=1 => disabled. Also force 2.4GHz
                # + a fixed channel and turn power-save off (the radio otherwise
                # naps and misses client association frames).
                subprocess.run(
                    ['nmcli', 'connection', 'add', 'type', 'wifi',
                     'ifname', 'wlan0', 'con-name', HOTSPOT_CON_NAME,
                     'autoconnect', 'no', 'ssid', HOTSPOT_SSID],
                    capture_output=True, timeout=10)
                subprocess.run(
                    ['nmcli', 'connection', 'modify', HOTSPOT_CON_NAME,
                     '802-11-wireless.mode', 'ap',
                     '802-11-wireless.band', 'bg',
                     '802-11-wireless.channel', '6',
                     '802-11-wireless.powersave', '2',
                     'ipv4.method', 'shared',
                     '802-11-wireless-security.key-mgmt', 'wpa-psk',
                     '802-11-wireless-security.psk', HOTSPOT_PASSWORD,
                     '802-11-wireless-security.proto', 'rsn',
                     '802-11-wireless-security.pairwise', 'ccmp',
                     '802-11-wireless-security.group', 'ccmp',
                     '802-11-wireless-security.pmf', '1',
                     # Never on autoconnect: with it (and a high priority)
                     # NetworkManager brought the hotspot up at every boot
                     # INSTEAD of the home Wi-Fi. `device disconnect` above
                     # already keeps wlan0 from hopping back by itself.
                     'connection.autoconnect', 'no'],
                    capture_output=True, timeout=10)
                result = subprocess.run(
                    ['nmcli', 'connection', 'up', HOTSPOT_CON_NAME],
                    capture_output=True, text=True, timeout=20)
                if result.returncode != 0:
                    logger.error(f"Hotspot start failed: {result.stderr.strip()}")
                    # Don't leave wlan0 stranded (disconnected + no autoconnect).
                    # Reconnect it so the frame stays reachable on its network.
                    subprocess.run(['nmcli', 'device', 'connect', 'wlan0'],
                                   capture_output=True, timeout=15)
                    return False
                subprocess.run(['iw', 'dev', 'wlan0', 'set', 'power_save', 'off'],
                               capture_output=True, timeout=10)

                # Captive portal: every name points at the frame, and web
                # pages on port 80 go to its server (which sends a phone on
                # the hotspot to the Wi-Fi page).
                _start_captive_dns()
                _captive_rules('-D')          # none twice after a restart
                _captive_rules('-A')

                self.mode = 'hotspot'
                logger.info("Hotspot started successfully")
                return True
            except Exception as e:
                logger.error(f"Failed to start hotspot: {e}")
                return False

    def stop_hotspot(self):
        """Tear down hotspot and iptables rule."""
        with self._lock:
            if self.mode != 'hotspot':
                return
            logger.info("Stopping hotspot")
            try:
                _captive_rules('-D')
                # Bring down and delete hotspot connection
                subprocess.run(
                    ['nmcli', 'connection', 'down', HOTSPOT_CON_NAME],
                    capture_output=True, timeout=10)
                subprocess.run(
                    ['nmcli', 'connection', 'delete', HOTSPOT_CON_NAME],
                    capture_output=True, timeout=10)
                self.mode = 'normal'
                logger.info("Hotspot stopped")
            except Exception as e:
                logger.error(f"Failed to stop hotspot: {e}")

    def scan_networks(self):
        """Scan for available WiFi networks. Returns list of dicts."""
        try:
            # Trigger rescan
            subprocess.run(
                ['nmcli', 'device', 'wifi', 'rescan'],
                capture_output=True, timeout=15)
            time.sleep(2)
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list'],
                capture_output=True, text=True, timeout=10)
            networks = []
            seen = set()
            for line in result.stdout.strip().split('\n'):
                if not line:
                    continue
                # nmcli -t uses : as separator; SSID may contain escaped colons
                parts = line.split(':')
                if len(parts) < 3:
                    continue
                ssid = parts[0].replace('\\:', ':')
                if not ssid or ssid in seen:
                    continue
                seen.add(ssid)
                signal = 0
                try:
                    signal = int(parts[1])
                except ValueError:
                    pass
                security = parts[2] if len(parts) > 2 else ''
                networks.append({
                    'ssid': ssid,
                    'signal': signal,
                    'security': security,
                    'secured': bool(security and security != '--'),
                })
            # Sort by signal strength descending
            networks.sort(key=lambda n: n['signal'], reverse=True)
            return networks
        except Exception as e:
            logger.error(f"WiFi scan failed: {e}")
            return []

    def profile_for(self, ssid):
        """Name of the saved profile for the Wi-Fi `ssid` ('' if none)."""
        for name in self.saved_networks():
            try:
                r = subprocess.run(
                    ['nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', name],
                    capture_output=True, text=True, timeout=10)
            except Exception:
                continue
            if r.stdout.strip() == ssid:
                return name
        return ''

    def _join(self, ssid, password):
        """Ask NetworkManager to join `ssid`. Returns the last nmcli result.

        `nmcli device wifi connect` reads the network's security from the
        scan list. Seconds after the hotspot went down that list is stale,
        and nmcli gave up with "802-11-wireless-security.key-mgmt: property
        is missing" — on Robert's frame every reconnect from the menu failed
        that way. So: a network the frame already knows is simply brought up
        from its profile; a new one is tried the usual way after a fresh
        scan, and if nmcli still cannot tell the security, the profile is
        written out by hand (WPA2/WPA3-mixed personal).
        """
        def run(cmd, timeout=45):
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

        profile = self.profile_for(ssid)
        if profile and not password:
            return run(['nmcli', 'connection', 'up', profile])
        subprocess.run(['nmcli', 'device', 'wifi', 'rescan'],
                       capture_output=True, timeout=15)
        time.sleep(3)
        cmd = ['nmcli', 'device', 'wifi', 'connect', ssid]
        if password:
            cmd += ['password', password]
        result = run(cmd)
        if result.returncode == 0 or not password:
            return result
        logger.warning("nmcli connect failed (%s); writing the profile by hand",
                       result.stderr.strip())
        for stale in {profile, ssid} - {''}:
            subprocess.run(['nmcli', 'connection', 'delete', stale],
                           capture_output=True, timeout=10)
        added = run(['nmcli', 'connection', 'add', 'type', 'wifi', 'ifname', 'wlan0',
                     'con-name', ssid, 'ssid', ssid,
                     '802-11-wireless-security.key-mgmt', 'wpa-psk',
                     '802-11-wireless-security.psk', password], timeout=15)
        if added.returncode != 0:
            return added
        up = run(['nmcli', 'connection', 'up', ssid])
        if up.returncode != 0:      # wrong password etc.: do not keep the profile
            subprocess.run(['nmcli', 'connection', 'delete', ssid],
                           capture_output=True, timeout=10)
        return up

    def connect_to_network(self, ssid, password=''):
        """Stop hotspot, connect to network, verify. Restart hotspot on failure.

        Returns (success: bool, message: str).
        This is meant to be called from a background thread.
        """
        logger.info(f"Attempting to connect to: {ssid}")
        was_hotspot = self.mode == 'hotspot'

        # Stop hotspot if active
        if was_hotspot:
            self.stop_hotspot()
            time.sleep(2)
        else:
            # A hotspot profile left behind by an earlier run must not win
            # against the network we are about to join.
            subprocess.run(['nmcli', 'connection', 'delete', HOTSPOT_CON_NAME],
                           capture_output=True, timeout=10)

        try:
            result = self._join(ssid, password)

            if result.returncode != 0:
                logger.warning(f"nmcli connect failed: {result.stderr}")
                if was_hotspot:
                    self.start_hotspot()
                return False, result.stderr.strip() or 'Connection failed'

            # Verify connectivity (wait for DHCP — slow on a weak link)
            for attempt in range(20):
                time.sleep(2)
                if self.check_connectivity():
                    logger.info(f"Connected to {ssid} successfully")
                    self.mode = 'normal'
                    return True, 'Connected'

            # Connection established but no IP / connectivity
            logger.warning(f"Connected to {ssid} but no connectivity")
            if was_hotspot:
                subprocess.run(
                    ['nmcli', 'connection', 'down', ssid],
                    capture_output=True, timeout=10)
                self.start_hotspot()
            return False, 'Connected but no internet access'

        except Exception as e:
            logger.error(f"Connect error: {e}")
            if was_hotspot:
                self.start_hotspot()
            return False, str(e)

    def get_status(self):
        """Return current WiFi status."""
        status = {
            'mode': self.mode,
            'connected': False,
            'ssid': '',
            'ip': '',
            'hotspot_ssid': HOTSPOT_SSID,
            'hotspot_password': HOTSPOT_PASSWORD,
        }
        try:
            if self.mode == 'normal':
                status['connected'] = self.check_connectivity()
                status['ssid'] = current_ssid() if status['connected'] else ''
                result = subprocess.run(
                    ['hostname', '-I'], capture_output=True, text=True, timeout=5)
                ips = result.stdout.strip().split()
                status['ip'] = ips[0] if ips else ''
        except Exception:
            pass
        return status
