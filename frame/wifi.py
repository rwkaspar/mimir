"""WiFi management: connectivity check, hotspot fallback, captive portal support."""

import logging
import os
import re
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
# The kernel's own word on the Wi-Fi link: 'up' once associated and through
# the handshake. Read straight from sysfs, it answers even when NetworkManager
# is too slow to (23 Dec 2026, see keep_wifi).
WLAN_OPERSTATE = '/sys/class/net/wlan0/operstate'


def wlan_link_up():
    try:
        with open(WLAN_OPERSTATE) as f:
            return f.read().strip() == 'up'
    except OSError:
        return False
# The frame's address on its own hotspot (NetworkManager's "shared" mode).
HOTSPOT_GATEWAY = '10.42.0.1'
# Where the captive DNS answers. Not 5353: that is mDNS (avahi).
CAPTIVE_DNS_PORT = 5300


def nmcli_fields(line):
    """The fields of one line of `nmcli -t` output. nmcli separates them with
    ':' and escapes a ':' or '\\' inside a value with a backslash, so a plain
    split cut a network called "Tom:Home" in two (and then listed "Tom")."""
    fields, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == '\\' and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if c == ':':
            fields.append(''.join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    fields.append(''.join(cur))
    return fields


def nmcli_unescape(value):
    """One value from nmcli's terse output, its backslash escapes undone."""
    return re.sub(r'\\(.)', r'\1', value)


def parse_wifi_list(stdout):
    """Networks from `nmcli -t -f SSID,SIGNAL,SECURITY device wifi list`:
    one entry per name (the strongest), hidden ones and our own setup
    hotspot left out, strongest first."""
    best = {}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = nmcli_fields(line)
        if len(parts) < 3:
            continue
        ssid, security = parts[0], parts[2].strip()
        # The phone is ON mimir-Setup; offering it as "your home Wi-Fi" only
        # leads to a join that cannot work.
        if not ssid or ssid == HOTSPOT_SSID:
            continue
        try:
            signal = int(parts[1])
        except ValueError:
            signal = 0
        if ssid in best and best[ssid]['signal'] >= signal:
            continue
        best[ssid] = {'ssid': ssid, 'signal': signal, 'security': security,
                      'secured': bool(security and security != '--')}
    return sorted(best.values(), key=lambda n: n['signal'], reverse=True)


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
        cmd = ['sudo', 'iptables', '-t', 'nat', action, 'PREROUTING',
               '-i', 'wlan0'] + rule
        # The first-boot helper (scripts/wifi_setup_server.py) runs as root
        # and uses these same rules; root needs no sudo.
        if hasattr(os, 'geteuid') and os.geteuid() == 0:
            cmd = cmd[1:]
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
        except Exception as e:
            logger.warning("iptables %s failed: %s", action, e)


# Port 80 on every network: `http://mimir.local/` (an NFC tag on the frame, a
# bookmark) needs no `:8080`. The server keeps running unprivileged on 8080;
# like the hotspot's redirect this is a NAT rule, set with the sudo rule the
# hotspot already has, so frames that update get it without a new image.
# Not bound to an interface, so it is not the hotspot's (`-i wlan0`) rule and
# the hotspot's teardown leaves it alone. Connections from the frame itself
# do not pass PREROUTING: localhost:8080 stays as it is.
PORT80_RULE = ['-p', 'tcp', '--dport', '80', '-j', 'REDIRECT',
               '--to-port', '8080']


def ensure_port80():
    """Add the port-80 rule unless it is there (the server starts often; a
    rule per start would pile up). True when it is in place."""
    base = ['sudo', 'iptables', '-t', 'nat']
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        base = base[1:]
    try:
        if subprocess.run(base + ['-C', 'PREROUTING'] + PORT80_RULE,
                          capture_output=True, timeout=5).returncode == 0:
            return True
        r = subprocess.run(base + ['-A', 'PREROUTING'] + PORT80_RULE,
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            logger.info("Port 80 now leads to the server (http://mimir.local/)")
            return True
        logger.warning("Port 80 redirect not set: %s",
                       (r.stderr or '').strip()[:200])
    except Exception as e:
        logger.warning("Port 80 redirect not set: %s", e)
    return False


# How well the frame hears its Wi-Fi, for the setup (the owner places the
# frame by it). A Pi Zero's antenna hears some 5-10 dB less than a phone at
# the same spot. Measured on a frame: -64..-72 dBm ran for days without a
# break; below about -75 the joins and big downloads start to fail.
SIGNAL_GOOD = -67
SIGNAL_FAIR = -75
SIGNAL_WEAK = -82


def link_dbm(path='/proc/net/wireless'):
    """The Wi-Fi level right now in dBm, None when not connected. The kernel
    keeps it current; no program to run, no permission needed."""
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if parts and parts[0] == 'wlan0:' and len(parts) > 3:
                    level = float(parts[3].rstrip('.'))
                    return int(level) if -120 < level < 0 else None
    except (OSError, ValueError):
        pass
    return None


def signal_quality(dbm):
    """'good', 'fair', 'weak' or 'bad' for a level in dBm (None: unknown)."""
    if dbm is None:
        return None
    if dbm >= SIGNAL_GOOD:
        return 'good'
    if dbm >= SIGNAL_FAIR:
        return 'fair'
    if dbm >= SIGNAL_WEAK:
        return 'weak'
    return 'bad'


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
            parts = nmcli_fields(line)
            if parts[0] == 'yes' and len(parts) > 1:
                return parts[1].strip()
    except Exception:
        pass
    return ''


class WiFiManager:
    """Manages WiFi connectivity and hotspot fallback."""

    # How long nmcli may take to bring a network up. That includes DHCP; on a
    # weak link or a slow router it took longer than the 45 s we used to
    # allow, and a join that was about to work counted as failed.
    JOIN_TIMEOUT_SECONDS = 90
    # All attempts of one join together (connect, profile by hand, WPA3):
    # the phone waits for the hotspot to come back meanwhile.
    JOIN_BUDGET_SECONDS = 180

    def __init__(self):
        self.mode = 'normal'  # 'normal' or 'hotspot'
        self._lock = threading.Lock()
        self._rejoin_stop = threading.Event()
        # One join at a time. With the threaded web server two taps on
        # "Connect" (or two phones) would each take the hotspot down and run
        # nmcli against the other; the rejoin watch must keep out too.
        self._join_lock = threading.Lock()
        # The networks seen before the hotspot went up (see scan_networks).
        # Scan requests run in parallel now: the list is shared, so locked.
        self._scan_lock = threading.Lock()
        self._scan_cache = []
        # When a phone was last seen on the hotspot (time.monotonic()).
        self._client_seen = None
        # The last join asked for from the setup page, for the panel:
        # {'ssid', 'ok', 'message', 'at'}.
        self.last_join = None
        # Off the home Wi-Fi since (time.monotonic()), and the next kick.
        self._offline_since = None
        self._next_kick = None
        self._kick_gap = self.OFFLINE_RETRY_SECONDS

    # --- finding the way back from the hotspot ---
    #
    # The hotspot is for setting the frame up. A frame that already knows a
    # Wi-Fi must not stay on it: one missed connection at start-up (router
    # still booting, weak signal) used to leave the frame off the network
    # until somebody reconnected it by hand — and with the hotspot profile on
    # autoconnect it came back as a hotspot after every reboot, too.

    START_WAIT_SECONDS = 60      # give a known Wi-Fi this long at start-up
    REJOIN_EVERY_SECONDS = 300   # on the hotspot: look for the known Wi-Fi
    # Look for phones on the hotspot this often, and leave the hotspot alone
    # for this long after one was seen. Checked only at rejoin time, a phone
    # that was switching networks or typing the password again at that moment
    # lost the hotspot under it.
    CLIENT_CHECK_SECONDS = 30
    CLIENT_GRACE_SECONDS = 600

    # --- staying on the home Wi-Fi ---
    #
    # 18 Dec 2026, Robert's frame: the router dropped it, refused the next
    # association attempts for a minute, and NetworkManager gave up for good
    # ("no-secrets": it took the timeouts for a wrong password). Nothing
    # tried again: two hours offline until the plug was pulled, and at 22:00
    # the night sync found no album. Now the frame asks NetworkManager to
    # reconnect itself, first after a minute, then less and less often.
    OFFLINE_RETRY_SECONDS = 60
    OFFLINE_RETRY_MAX_SECONDS = 600

    def saved_networks(self):
        """Names of the Wi-Fi profiles NetworkManager knows, hotspots aside."""
        try:
            r = subprocess.run(['nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'],
                               capture_output=True, text=True, timeout=10)
        except Exception:
            return []
        names = []
        for line in r.stdout.splitlines():
            parts = nmcli_fields(line)
            if len(parts) < 2:
                continue
            name, kind = parts[0], parts[1]
            if kind == '802-11-wireless' and name and name not in HOTSPOT_PROFILES:
                names.append(name)
        return names

    def wait_for_wifi(self, seconds=None, sleep=time.sleep):
        """At start-up: True as soon as the frame is online (Wi-Fi or cable).
        A frame that knows a network gets `seconds` for it; one that knows
        none (first run) does not wait."""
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
        under them), None if that cannot be told. A True is remembered (see
        CLIENT_GRACE_SECONDS)."""
        seen = self._probe_clients()
        if seen:
            self._client_seen = time.monotonic()
        return seen

    def _probe_clients(self):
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

    def client_seen_recently(self):
        """A phone was on the hotspot within CLIENT_GRACE_SECONDS."""
        return (self._client_seen is not None and
                time.monotonic() - self._client_seen < self.CLIENT_GRACE_SECONDS)

    def try_rejoin(self, sleep=time.sleep):
        """On the hotspot with a known Wi-Fi: leave the hotspot and let
        NetworkManager connect. Back to the hotspot if that does not work.
        True when the frame is on its Wi-Fi afterwards."""
        if self.mode != 'hotspot' or not self.saved_networks():
            return False
        if self.hotspot_clients() is not False:
            return False                      # in use, or unknown: leave it
        if self.client_seen_recently():
            logger.info("Hotspot idle, but a phone was on it within %d min: "
                        "keeping it", self.CLIENT_GRACE_SECONDS // 60)
            return False
        if not self._join_lock.acquire(blocking=False):
            return False                      # a join from the setup page runs
        try:
            logger.info("Hotspot idle and a Wi-Fi is known: trying to rejoin it")
            self.stop_hotspot()
            subprocess.run(['nmcli', 'device', 'connect', 'wlan0'],
                           capture_output=True, timeout=60)
            for _ in range(10):
                if self.check_connectivity(wifi_only=True):
                    logger.info("Back on Wi-Fi %s", current_ssid() or '(unnamed)')
                    return True
                sleep(3)
            logger.info("Known Wi-Fi still not reachable; hotspot again")
            self.start_hotspot()
            return False
        finally:
            self._join_lock.release()

    def _back_to_hotspot(self):
        """After a failed join: the hotspot again. If it does not come up, the
        watch keeps trying — the frame was left with neither its Wi-Fi nor a
        hotspot, and nothing tried again until somebody pulled the plug."""
        self._hotspot_wanted = not self.start_hotspot()

    def start_rejoin_watch(self, on_connected=None):
        """Background: while on the hotspot, note phones on it every
        CLIENT_CHECK_SECONDS and look for the known Wi-Fi every
        REJOIN_EVERY_SECONDS."""
        def loop():
            last_try = time.monotonic()
            while not self._rejoin_stop.wait(self.CLIENT_CHECK_SECONDS):
                try:
                    if (getattr(self, '_hotspot_wanted', False) and self.mode != 'hotspot'
                            and not self.joining()):
                        online = self.check_connectivity()
                        if online:
                            self._hotspot_wanted = False
                        elif online is False:    # None: no answer, ask again
                            self._back_to_hotspot()
                    if self.mode != 'hotspot':
                        last_try = time.monotonic()
                        self.keep_wifi()
                        continue
                    self.hotspot_clients()
                    if time.monotonic() - last_try < self.REJOIN_EVERY_SECONDS:
                        continue
                    last_try = time.monotonic()
                    if self.try_rejoin() and on_connected:
                        on_connected()
                except Exception as e:
                    logger.warning("Wi-Fi rejoin attempt failed: %s", e)
        threading.Thread(target=loop, daemon=True, name='wifi-rejoin').start()

    def keep_wifi(self, now=None):
        """Called every CLIENT_CHECK_SECONDS outside the hotspot. Returns True
        if it asked NetworkManager to reconnect."""
        now = time.monotonic() if now is None else now
        if self.joining():
            return False
        online = self.check_connectivity()
        if online is None and wlan_link_up():
            # NetworkManager did not answer in time, but the radio is on its
            # network: nothing to repair. 23 Dec 2026, 05:32: the night's video
            # conversion kept every core busy, `nmcli device` timed out, the
            # timeouts counted as offline, and 107 s later `connection up`
            # tore down the working connection; the new handshake failed once
            # (WRONG_KEY) and the frame was off for 251 s, then seven more
            # false alarms until 05:58.
            return False
        if online:
            if self._offline_since is not None:
                logger.info("Wi-Fi back after %d s", now - self._offline_since)
            self._offline_since = self._next_kick = None
            self._kick_gap = self.OFFLINE_RETRY_SECONDS
            return False
        saved = self.saved_networks()
        if not saved:
            return False                 # nothing to go back to
        if self._offline_since is None:
            self._offline_since = now
            self._next_kick = now + self._kick_gap
            return False
        if now < self._next_kick:
            return False
        if wlan_link_up():
            # NetworkManager calls it down, the kernel calls it up: a
            # `connection up` would only cut a link that works. Ask again later.
            logger.info("Wi-Fi link is up although NetworkManager did not say so; not reconnecting")
            self._next_kick = now + self._kick_gap
            return False
        # Hold the join lock: a hotspot started from the menu, or a join from
        # the setup page, must not be undone by this under its feet.
        if not self._join_lock.acquire(blocking=False):
            return False
        try:
            logger.warning("Wi-Fi lost %d s ago; asking NetworkManager to reconnect",
                           now - self._offline_since)
            for name in saved:
                if self.mode == 'hotspot':
                    break
                try:
                    r = subprocess.run(['nmcli', 'connection', 'up', name],
                                       capture_output=True, text=True, timeout=90)
                    if r.returncode == 0:
                        break
                except Exception as e:
                    logger.warning("Reconnect attempt failed: %s", e)
        finally:
            self._join_lock.release()
        self._kick_gap = min(self._kick_gap * 2, self.OFFLINE_RETRY_MAX_SECONDS)
        self._next_kick = now + self._kick_gap
        return True

    def check_connectivity(self, wifi_only=False):
        """True if the frame is on a network: wlan0 on a Wi-Fi that is not our
        hotspot, or (unless `wifi_only`) a cable. Counting wlan0 alone opened
        the hotspot on a wired frame and left it there. None if NetworkManager
        did not answer: no verdict either way (falsy, so callers that only ask
        "online?" read it as no)."""
        try:
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'DEVICE,TYPE,STATE,CONNECTION', 'device'],
                capture_output=True, text=True, timeout=10)
        except Exception as e:
            logger.warning(f"Connectivity check: no answer from NetworkManager ({e})")
            return None
        for line in (result.stdout or '').splitlines():
            parts = nmcli_fields(line)
            if len(parts) < 4:
                continue
            dev, kind, state, con = parts[:4]
            # "connected (externally)" counts; "connecting (...)" does not.
            if state != 'connected' and not state.startswith('connected '):
                continue
            if dev == 'wlan0' and con not in HOTSPOT_PROFILES:
                return True
            if not wifi_only and kind == 'ethernet':
                return True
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

                # Look around while the radio still can: as an access point
                # it cannot scan, and the setup page's list came up empty.
                self.scan_networks()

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
        """Wi-Fi networks in reach, strongest first (list of dicts).

        While the frame is its own hotspot NetworkManager cannot scan (the
        radio is busy being an access point), and the list it still has runs
        out after about three minutes: the setup page then offered no network
        at all. So what was seen before the hotspot went up (start_hotspot
        scans first) is kept, and a fresh scan only adds to it or updates it.
        """
        fresh = []
        try:
            subprocess.run(
                ['nmcli', 'device', 'wifi', 'rescan'],
                capture_output=True, timeout=15)
            time.sleep(2)
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list'],
                capture_output=True, text=True, timeout=10)
            fresh = parse_wifi_list(result.stdout or '')
        except Exception as e:
            logger.error(f"WiFi scan failed: {e}")
        with self._scan_lock:
            merged = {n['ssid']: n for n in self._scan_cache}
            for n in fresh:
                merged[n['ssid']] = n
            self._scan_cache = sorted(merged.values(), key=lambda n: n['signal'],
                                      reverse=True)
            return [dict(n) for n in self._scan_cache]

    def profile_for(self, ssid):
        """Name of the saved profile for the Wi-Fi `ssid` ('' if none)."""
        for name in self.saved_networks():
            try:
                r = subprocess.run(
                    ['nmcli', '-g', '802-11-wireless.ssid', 'connection', 'show', name],
                    capture_output=True, text=True, timeout=10)
            except Exception:
                continue
            got = r.stdout.strip()
            # -g escapes ':' and '\' like -t does
            if ssid in (got, nmcli_unescape(got)):
                return name
        return ''

    # --- joining a network ---

    def _run(self, cmd, timeout=None):
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout or self.JOIN_TIMEOUT_SECONDS)

    @staticmethod
    def _failed(cmd, e):
        """A failed result for an nmcli call that raised. The message never
        repeats the command: it can hold the Wi-Fi password."""
        if isinstance(e, subprocess.TimeoutExpired):
            msg = 'no answer within %d s' % int(e.timeout or 0)
        else:
            msg = str(e) or e.__class__.__name__
        return subprocess.CompletedProcess(cmd[:3], 1, '', msg)

    def _forget(self, name):
        """Take a profile we made down and delete it. A timeout ends nmcli,
        not the activation it started; and a profile with a wrong password
        stayed behind on autoconnect and was tried again at every boot."""
        for cmd in (['nmcli', 'connection', 'down', name],
                    ['nmcli', 'connection', 'delete', name]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=15)
            except Exception as e:
                logger.warning("%s %s failed: %s", cmd[2], name, e)

    def _add_and_up(self, ssid, settings, name=None):
        """Write a profile `name` (default: the network's name) for `ssid` by
        hand and bring it up. On any failure it is taken down and deleted
        again."""
        name = name or ssid
        add = ['nmcli', 'connection', 'add', 'type', 'wifi', 'ifname', 'wlan0',
               'con-name', name, 'ssid', ssid] + settings
        try:
            added = self._run(add, timeout=15)
        except Exception as e:
            self._forget(name)
            return self._failed(add, e)
        if added.returncode != 0:
            return added
        up = ['nmcli', 'connection', 'up', name]
        try:
            result = self._run(up)
        except Exception as e:
            result = self._failed(up, e)
        if result.returncode != 0:
            self._forget(name)
        return result

    def _join(self, ssid, password, hidden=False):
        """Ask NetworkManager to join `ssid`. Returns the last nmcli result.

        `nmcli device wifi connect` reads the network's security from the
        scan list. Seconds after the hotspot went down that list is stale,
        and nmcli gave up with "802-11-wireless-security.key-mgmt: property
        is missing" — on Robert's frame every reconnect from the menu failed
        that way. So: a network the frame already knows is simply brought up
        from its profile; a new one is tried the usual way after a fresh
        scan, and if that fails the profile is written out by hand: WPA2
        personal, then WPA3 (SAE) for routers that offer nothing else, or
        open. `hidden`: a name typed by hand, which may not be broadcast.
        """
        deadline = time.monotonic() + self.JOIN_BUDGET_SECONDS
        profile = self.profile_for(ssid)
        # Profiles the frame had before this join are the owner's: a failed
        # attempt must not delete them. The frame is often on its hotspot only
        # because the router was off; the page then asks for the password
        # again, and a typo used to delete the working profile ("preconfigured"
        # from Pi Imager) — after that the frame never found its Wi-Fi again.
        known = set(self.saved_networks())
        if profile and not password:
            up = ['nmcli', 'connection', 'up', profile]
            try:
                return self._run(up)
            except Exception as e:
                # The owner's own profile stays; only its activation stops.
                try:
                    subprocess.run(['nmcli', 'connection', 'down', profile],
                                   capture_output=True, timeout=15)
                except Exception:
                    pass
                return self._failed(up, e)
        try:
            subprocess.run(['nmcli', 'device', 'wifi', 'rescan'],
                           capture_output=True, timeout=15)
        except Exception:
            pass
        time.sleep(3)
        cmd = ['nmcli', 'device', 'wifi', 'connect', ssid]
        if password:
            cmd += ['password', password]
        if hidden:
            cmd += ['hidden', 'yes']
        try:
            result = self._run(cmd)
        except Exception as e:
            result = self._failed(cmd, e)
        if result.returncode == 0:
            return result
        logger.warning("nmcli connect failed (%s); writing the profile by hand",
                       result.stderr.strip())
        # Whatever nmcli made in this attempt goes first; the owner's own
        # profiles stay (only their activation is stopped).
        for name in set(self.saved_networks()) - known:
            self._forget(name)
        if profile:
            try:
                subprocess.run(['nmcli', 'connection', 'down', profile],
                               capture_output=True, timeout=15)
            except Exception:
                pass
        # A name of our own when the owner already has a profile by that name.
        name = ssid if ssid not in known else '%s (mimir)' % ssid
        extra = ['802-11-wireless.hidden', 'yes'] if hidden else []
        if not password:
            return self._add_and_up(ssid, extra, name)
        for key_mgmt in ('wpa-psk', 'sae'):
            if time.monotonic() > deadline:
                break
            result = self._add_and_up(ssid, extra + [
                '802-11-wireless-security.key-mgmt', key_mgmt,
                '802-11-wireless-security.psk', password], name)
            if result.returncode == 0:
                return result
            logger.warning("Joining %s with %s failed: %s", ssid, key_mgmt,
                           (result.stderr or '').strip())
        return result

    def joining(self):
        """True while a join is running."""
        return self._join_lock.locked()

    def connect_to_network(self, ssid, password='', hidden=False):
        """Stop hotspot, connect to network, verify. Restart hotspot on failure.

        Returns (success: bool, message: str).
        This is meant to be called from a background thread.
        """
        if not self._join_lock.acquire(blocking=False):
            logger.warning("Join of %s refused: another join is running", ssid)
            return False, 'busy'
        try:
            ok, message = self._connect(ssid, password, hidden)
        finally:
            self._join_lock.release()
        self.last_join = {'ssid': ssid, 'ok': ok, 'message': message,
                          'at': time.time()}
        return ok, message

    def _connect(self, ssid, password, hidden):
        logger.info(f"Attempting to connect to: {ssid}")
        was_hotspot = self.mode == 'hotspot'
        # Whoever asked is on the hotspot and needs it back if this fails:
        # the rejoin watch must not take it away right after.
        if was_hotspot:
            self._client_seen = time.monotonic()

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
            result = self._join(ssid, password, hidden)

            if result.returncode != 0:
                logger.warning(f"nmcli connect failed: {result.stderr}")
                if was_hotspot:
                    self._back_to_hotspot()
                return False, (result.stderr or '').strip() or 'Connection failed'

            # Verify connectivity (wait for DHCP — slow on a weak link). On
            # Wi-Fi: a cable in the frame says nothing about this join.
            for attempt in range(20):
                time.sleep(2)
                if self.check_connectivity(wifi_only=True):
                    logger.info(f"Connected to {ssid} successfully")
                    self.mode = 'normal'
                    return True, 'Connected'

            # Connection established but no IP / connectivity
            logger.warning(f"Connected to {ssid} but no connectivity")
            if was_hotspot:
                subprocess.run(
                    ['nmcli', 'connection', 'down', ssid],
                    capture_output=True, timeout=10)
                self._back_to_hotspot()
            return False, 'Connected but no internet access'

        except Exception as e:
            logger.error(f"Connect error: {e}")
            if was_hotspot:
                self._back_to_hotspot()
            return False, str(e)

    # A failed join is shown on the panel this long (or until the next one).
    JOIN_FAILED_SHOWN_SECONDS = 900

    def join_failed(self):
        """The network the last join from the setup page failed to reach, while
        the frame is back on its hotspot ('' otherwise)."""
        j = self.last_join
        if (self.mode == 'hotspot' and j and not j['ok'] and
                time.time() - j['at'] < self.JOIN_FAILED_SHOWN_SECONDS):
            return j['ssid']
        return ''

    def get_status(self):
        """Return current WiFi status."""
        status = {
            'mode': self.mode,
            'connected': False,
            'ssid': '',
            'ip': '',
            'hotspot_ssid': HOTSPOT_SSID,
            'hotspot_password': HOTSPOT_PASSWORD,
            # The panel says "did not work" with this (frame/setup_screen.py).
            'join_failed': self.join_failed(),
        }
        try:
            if self.mode == 'normal':
                status['connected'] = bool(self.check_connectivity())
                status['ssid'] = current_ssid() if status['connected'] else ''
                if status['ssid']:
                    status['signal_dbm'] = link_dbm()
                    status['signal'] = signal_quality(status['signal_dbm'])
                result = subprocess.run(
                    ['hostname', '-I'], capture_output=True, text=True, timeout=5)
                ips = result.stdout.strip().split()
                status['ip'] = ips[0] if ips else ''
        except Exception:
            pass
        return status
