"""Wi-Fi onboarding for any customer (rc3, December 2026).

In a real test a fresh rc2 card came up as "mimir-Setup"; the phone joined,
but neither http://10.42.0.1 nor :8080 answered (Android sent the typed
address out over mobile data), and earlier the setup page took the home
Wi-Fi password while the frame stayed a hotspot without saying why. Reading
both setup paths (first boot: scripts/wifi_setup_server.py; an installed
frame: frame/wifi.py + routes + server) turned up the rest guarded here:
empty network lists on the hotspot, names with ':' cut in two, a customer's
"Galaxy Hotspot" profile deleted, wrong-password profiles left on
autoconnect, a wired frame taken for offline. (The threaded web server:
test_threaded_server.py; setup_pi.sh's internet check:
test_setup_internet_check.py.)
"""
import importlib.util
import json
import subprocess
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from frame import setup_screen, wifi

REPO = Path(__file__).resolve().parent.parent
SETUP_HTML = (REPO / 'viewer' / 'setup.html').read_text()


def first_boot_server():
    path = REPO / 'scripts' / 'wifi_setup_server.py'
    spec = importlib.util.spec_from_file_location('wifi_setup_server', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def done(out='', rc=0, err=''):
    return types.SimpleNamespace(stdout=out, stderr=err, returncode=rc)


class Nm:
    """A pretend NetworkManager for the join and the scan."""

    def __init__(self):
        self.calls = []
        self.devices = []              # 'wlan0:wifi:connected:Name' lines
        self.profiles = {}             # name -> type
        self.wifi_list = ''            # `device wifi list` output (terse)
        self.ap_mode = False           # radio is an access point: no scan
        self.connect_rc = 0            # `device wifi connect`
        self.up = {}                   # profile -> rc or an exception
        self.key_mgmt = {}             # profile -> key-mgmt it was added with
        self.device_error = None       # `device` raises this (NM too slow)

    def run(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[0] != 'nmcli':
            return done()
        a = [c for c in cmd[1:] if c not in ('-t', '-g', '-f') and c not in (
            'DEVICE,TYPE,STATE,CONNECTION', 'NAME,TYPE', 'SSID,SIGNAL,SECURITY',
            '802-11-wireless.ssid', 'ACTIVE,SSID')]
        if a == ['device']:
            if self.device_error:
                raise self.device_error
            return done(''.join(d + '\n' for d in self.devices))
        if a == ['connection', 'show']:
            return done(''.join('%s:%s\n' % kv for kv in self.profiles.items()))
        if a[:2] == ['connection', 'show']:
            return done(a[2] + '\n')
        if a == ['device', 'wifi', 'list']:
            return done('' if self.ap_mode else self.wifi_list)
        if a[:3] == ['device', 'wifi', 'connect']:
            if self.connect_rc == 0:
                self.profiles[a[3]] = '802-11-wireless'
            return done(rc=self.connect_rc, err='' if self.connect_rc == 0 else 'failed')
        if a[:2] == ['connection', 'add']:
            name = cmd[cmd.index('con-name') + 1]
            self.profiles[name] = '802-11-wireless'
            if '802-11-wireless-security.key-mgmt' in cmd:
                self.key_mgmt[name] = cmd[cmd.index('802-11-wireless-security.key-mgmt') + 1]
            return done()
        if a[:2] == ['connection', 'up']:
            r = self.up.get(a[2], 0)
            if callable(r):
                r = r(self, a[2])
            if isinstance(r, Exception):
                raise r
            return done(rc=r, err='' if r == 0 else 'Secrets were required')
        if a[:2] == ['connection', 'delete']:
            self.profiles.pop(a[2], None)
        return done()

    def ran(self, *words):
        return [c for c in self.calls if c[:len(words)] == list(words)]


@pytest.fixture
def nm(monkeypatch):
    n = Nm()
    monkeypatch.setattr(wifi.subprocess, 'run', n.run)
    monkeypatch.setattr(wifi.time, 'sleep', lambda s: None)
    # The kernel's word on the link: none here (a test machine's own wlan0
    # must not count).
    monkeypatch.setattr(wifi, 'WLAN_OPERSTATE', '/nonexistent/operstate')
    return n


# --------------------------------------------------------------------------
# 1. Android sends a typed 10.42.0.1 over mobile data: say how around it

def test_the_panel_says_how_to_reach_the_page_with_mobile_data_on():
    de = ' '.join(setup_screen.TEXT['de']['wifi_steps'])
    en = ' '.join(setup_screen.TEXT['en']['wifi_steps'])
    assert '„Im Netzwerk anmelden“' in de and 'mobile Daten ausschalten' in de
    assert '“Sign in to network”' in en and 'mobile data off' in en
    assert '{url}' in de and '{url}' in en                 # then the address


def test_the_first_boot_screen_says_it_too_in_the_frames_language():
    srv = first_boot_server()
    de = ' '.join(srv.tty_screen('10.42.0.1', lang='de').split())
    en = ' '.join(srv.tty_screen('10.42.0.1', lang='en').split())
    assert 'Im Netzwerk anmelden' in de and 'mobile Daten' in de
    assert 'Sign in to network' in en and 'mobile data' in en
    for screen in (de, en):
        assert 'http://10.42.0.1' in screen and 'mimir-Setup' in screen
        assert 'photoframe' in screen


def test_the_first_boot_screen_reads_the_language_from_the_config(tmp_path, monkeypatch):
    srv = first_boot_server()
    monkeypatch.setattr(srv, 'REPO_DIR', str(tmp_path))
    (tmp_path / 'config_frame.yaml').write_text('frame:\n  language: en\n')
    assert srv.tty_lang() == 'en'
    (tmp_path / 'config_frame.yaml').write_text('frame:\n  language: xx\n')
    assert srv.tty_lang() == 'de'


def test_the_setup_page_says_it_in_both_languages():
    assert 'Sign in to network' in SETUP_HTML and 'mobile data off' in SETUP_HTML
    assert 'Im Netzwerk anmelden' in SETUP_HTML and 'mobile Daten ausschalten' in SETUP_HTML


# --------------------------------------------------------------------------
# 2. The list is scanned before the hotspot and kept; any name can be typed

def test_the_hotspot_scans_first_and_the_list_survives_ap_mode(nm):
    nm.wifi_list = 'Zuhause:70:WPA2\nNachbar:40:WPA2\nmimir-Setup:99:WPA2\n'
    m = wifi.WiFiManager()
    assert m.start_hotspot() is True
    calls = [' '.join(c) for c in nm.calls]
    listed = next(i for i, c in enumerate(calls) if 'wifi list' in c)
    up = next(i for i, c in enumerate(calls) if c == 'nmcli connection up ' + wifi.HOTSPOT_CON_NAME)
    assert listed < up                                     # scanned before the AP
    nm.ap_mode = True                                      # the radio cannot scan now
    names = [n['ssid'] for n in m.scan_networks()]
    assert names == ['Zuhause', 'Nachbar']                 # kept, our own left out
    nm.ap_mode = False
    nm.wifi_list = 'Gast:90:\nZuhause:20:WPA2\n'           # a fresh scan adds/updates
    nets = {n['ssid']: n for n in m.scan_networks()}
    assert set(nets) == {'Gast', 'Zuhause', 'Nachbar'}
    assert nets['Zuhause']['signal'] == 20 and nets['Gast']['secured'] is False


def test_the_first_boot_server_keeps_the_list_and_leaves_out_its_own_hotspot(nm):
    srv = first_boot_server()
    nm.wifi_list = 'Zuhause:70:WPA2\nmimir-Setup:99:WPA2\n'
    assert [n['ssid'] for n in srv.scan_wifi()] == ['Zuhause']
    nm.ap_mode = True
    assert [n['ssid'] for n in srv.scan_wifi()] == ['Zuhause']


def test_the_first_boot_hotspot_scans_before_it_goes_up(monkeypatch):
    srv = first_boot_server()
    order = []
    monkeypatch.setattr(srv.MANAGER, 'scan_networks', lambda: order.append('scan') or [])
    monkeypatch.setattr(srv, 'run_cmd', lambda cmd, timeout=30: (
        order.append(' '.join(cmd)) or ('', 0)))
    monkeypatch.setattr(srv, '_captive_rules', lambda a: None)
    monkeypatch.setattr(srv.time, 'sleep', lambda s: None)
    assert srv.start_hotspot() is True
    # The radio is unblocked first (a blocked radio finds nothing), then the
    # scan, and only then does it become the access point.
    assert order.index('rfkill unblock wifi') < order.index('scan')
    assert order.index('scan') < order.index('nmcli connection up hotspot')


def test_a_network_can_be_typed_by_hand():
    assert "other_network: 'Other network\\u2026'" in SETUP_HTML
    assert "other_network: 'Anderes Netzwerk\\u2026'" in SETUP_HTML
    assert 'id="wifi-ssid"' in SETUP_HTML and 'hidden: manual' in SETUP_HTML


def test_a_hidden_network_is_joined_as_one(nm):
    nm.connect_rc = 1                                     # not broadcast: not found
    m = wifi.WiFiManager()
    assert m._join('Versteckt', 'geheim123', hidden=True).returncode == 0
    connect = nm.ran('nmcli', 'device', 'wifi', 'connect')[0]
    assert connect[-2:] == ['hidden', 'yes']
    add = nm.ran('nmcli', 'connection', 'add')[0]
    assert add[add.index('802-11-wireless.hidden') + 1] == 'yes'


# --------------------------------------------------------------------------
# 3. One join at a time (the web server is threaded: test_threaded_server.py)


def test_one_join_at_a_time(nm):
    m = wifi.WiFiManager()
    entered, go = threading.Event(), threading.Event()

    def slow_join(ssid, password, hidden=False):
        entered.set()
        go.wait(5)
        return done(rc=1)
    m._join = slow_join
    t = threading.Thread(target=m.connect_to_network, args=('A', 'geheim123'))
    t.start()
    entered.wait(5)
    assert m.joining() is True
    assert m.connect_to_network('B', 'geheim123') == (False, 'busy')
    go.set()
    t.join(5)
    assert m.joining() is False


def test_a_second_connect_tap_is_turned_away(tmp_path):
    from harness import start_frame
    f = start_frame(tmp_path, setup_complete=False, wifi_mode='hotspot')
    try:
        f.app.wifi_manager.busy = True
        req = urllib.request.Request(
            f.url('/api/wifi/connect', token=False), method='POST',
            data=json.dumps({'ssid': 'X', 'password': 'geheim123'}).encode())
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 409
        assert f.app.wifi_manager.joins == []
    finally:
        f.stop()





# --------------------------------------------------------------------------
# 4. Names with ':' or '\' stay whole

def test_nmcli_fields_split_only_on_unescaped_colons():
    assert wifi.nmcli_fields(r'Tom\:Home:80:WPA2') == ['Tom:Home', '80', 'WPA2']
    assert wifi.nmcli_fields(r'back\\slash:5:') == ['back\\slash', '5', '']
    assert wifi.nmcli_fields(r'end\\:1:x') == ['end\\', '1', 'x']
    assert wifi.nmcli_unescape(r'a\:b\\c') == 'a:b\\c'


def test_the_scan_keeps_such_names_whole(nm):
    nm.wifi_list = 'Tom\\:Home:80:WPA2\nC\\:\\\\Net:60:WPA2 WPA3\n'
    names = [n['ssid'] for n in wifi.WiFiManager().scan_networks()]
    assert names == ['Tom:Home', 'C:\\Net']


def test_the_frame_reads_such_names_everywhere(nm):
    m = wifi.WiFiManager()
    nm.profiles = {'Tom\\:Home': '802-11-wireless'}
    assert m.saved_networks() == ['Tom:Home']
    nm.devices = ['wlan0:wifi:connected:Tom\\:Home']
    assert m.check_connectivity() is True


def test_the_setup_page_builds_no_handlers_from_names():
    assert 'selectNetwork(\\\'' not in SETUP_HTML
    assert "onclick=\"selectNetwork" not in SETUP_HTML
    assert 'data-i="' in SETUP_HTML
    assert ".replace(/'/g, '&#39;')" in SETUP_HTML            # escapeHtml covers '


# --------------------------------------------------------------------------
# 5. A failed join is told: on the panel, the console and the page

def test_after_a_failed_join_the_status_names_the_network(nm):
    m = wifi.WiFiManager()
    m.start_hotspot()
    nm.connect_rc = 1
    nm.up = {'Zuhause': 4}                                 # wrong password
    ok, _ = m.connect_to_network('Zuhause', 'falsch123')
    assert ok is False and m.mode == 'hotspot'
    assert m.get_status()['join_failed'] == 'Zuhause'
    m.last_join['at'] -= m.JOIN_FAILED_SHOWN_SECONDS + 1    # an old story
    assert m.get_status()['join_failed'] == ''


def test_the_panel_says_the_join_failed(monkeypatch):
    seen = []
    real = setup_screen.wrap
    monkeypatch.setattr(setup_screen, 'wrap',
                        lambda d, text, f, w: seen.append(text) or real(d, text, f, w))
    for lang, title in (('de', 'Das hat nicht geklappt'), ('en', 'That did not work')):
        for stage in ('wifi', 'wifi_lost'):
            seen.clear()
            setup_screen.render((800, 480), stage, None,
                                {'failed': 'Zuhause'}, lang=lang)
            assert title in seen
            assert any('Zuhause' in s for s in seen)
            assert any('mimir-Setup' in s for s in seen)   # how to try again
    seen.clear()
    setup_screen.render((800, 480), 'wifi', None, {}, lang='de')
    assert 'Das hat nicht geklappt' not in seen


def test_the_first_boot_server_brings_the_hotspot_back_and_says_why(monkeypatch):
    srv = first_boot_server()
    shown = []
    monkeypatch.setattr(srv, 'connect_wifi', lambda s, p, h=False: (False, 'Secrets were required'))
    monkeypatch.setattr(srv, 'ensure_hotspot', lambda failed='': shown.append(failed))
    monkeypatch.setattr(srv, 'open', lambda *a, **k: (_ for _ in ()).throw(OSError()),
                        raising=False)
    srv._join_lock.acquire()
    srv.SetupHandler._bg_connect(None, 'Zuhause', 'falsch123')
    assert shown == ['Zuhause']
    assert not srv._join_lock.locked()                     # the next try may start
    de = ' '.join(srv.tty_screen('10.42.0.1', failed='Zuhause', lang='de').split())
    assert 'Das hat nicht geklappt' in de and 'Zuhause' in de and 'Passwort falsch' in de
    en = ' '.join(srv.tty_screen('10.42.0.1', failed='Zuhause', lang='en').split())
    assert 'That did not work' in en and 'wrong password' in en


def test_the_setup_page_does_not_claim_success():
    assert 'Connected! The frame' not in SETUP_HTML and 'Verbunden! Der' not in SETUP_HTML
    assert '2\\u20133 Minuten' in SETUP_HTML and '2\\u20133 minutes' in SETUP_HTML
    assert "t('trying')" in SETUP_HTML
    # and what a returning mimir-Setup means
    assert 'shows up again, it did not work' in SETUP_HTML
    assert 'wieder auf, hat es nicht geklappt' in SETUP_HTML


# --------------------------------------------------------------------------
# 6. No wrong-password profile stays behind; slow DHCP, WPA3 and open nets

def test_a_timed_out_activation_leaves_no_profile(nm):
    nm.connect_rc = 1
    nm.up = {'Zuhause': subprocess.TimeoutExpired(['nmcli'], 90)}
    m = wifi.WiFiManager()
    r = m._join('Zuhause', 'geheim123')
    assert r.returncode != 0 and 'geheim123' not in (r.stderr + str(r.args))
    assert 'Zuhause' not in nm.profiles
    downs = nm.ran('nmcli', 'connection', 'down', 'Zuhause')
    assert downs                                           # the activation stopped too
    assert m.JOIN_TIMEOUT_SECONDS >= 90


def test_any_error_after_the_profile_was_added_removes_it(nm):
    nm.connect_rc = 1
    nm.up = {'Zuhause': OSError('nmcli vanished')}
    wifi.WiFiManager()._join('Zuhause', 'geheim123')
    assert 'Zuhause' not in nm.profiles


def test_wpa3_only_routers_get_a_second_try_with_sae(nm):
    nm.connect_rc = 1
    nm.up = {'Zuhause': lambda n, name: 0 if n.key_mgmt.get(name) == 'sae' else 4}
    r = wifi.WiFiManager()._join('Zuhause', 'geheim123')
    assert r.returncode == 0 and nm.key_mgmt['Zuhause'] == 'sae'
    adds = nm.ran('nmcli', 'connection', 'add')
    assert [a[a.index('802-11-wireless-security.key-mgmt') + 1] for a in adds] == ['wpa-psk', 'sae']


def test_an_open_network_falls_back_to_a_profile_by_hand(nm):
    nm.connect_rc = 1
    r = wifi.WiFiManager()._join('Café', '')
    assert r.returncode == 0
    add = nm.ran('nmcli', 'connection', 'add')[0]
    assert 'ssid' in add and add[add.index('ssid') + 1] == 'Café'
    assert '802-11-wireless-security.key-mgmt' not in add


# --------------------------------------------------------------------------
# 7. Our hotspot by its exact name only; only our own iptables rules

def test_first_boot_leaves_other_hotspot_profiles_alone(monkeypatch):
    srv = first_boot_server()
    ran = []
    out = {('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'):
           'Galaxy Hotspot:802-11-wireless\nhotspot:802-11-wireless\n',
           ('nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'):
           'Galaxy Hotspot:802-11-wireless\nMein\\:Hotspot:802-11-wireless\n'
           'hotspot:802-11-wireless\nPhotoFrame-Hotspot:802-11-wireless\n'}

    def run_cmd(cmd, timeout=30):
        ran.append(cmd)
        return out.get(tuple(cmd), ''), 0
    monkeypatch.setattr(srv, 'run_cmd', run_cmd)
    iptables = []
    monkeypatch.setattr(wifi.subprocess, 'run', lambda cmd, **k: iptables.append(cmd))
    srv.stop_hotspot()
    srv.delete_hotspot_profile()
    downs = [c[-1] for c in ran if c[:3] == ['nmcli', 'connection', 'down']]
    deletes = [c[-1] for c in ran if c[:3] == ['nmcli', 'connection', 'delete']]
    assert downs == ['hotspot']
    assert sorted(deletes) == ['PhotoFrame-Hotspot', 'hotspot']
    assert iptables and all('-D' in c and '-F' not in c for c in iptables)
    assert all('PREROUTING' in c for c in iptables)


def test_first_boot_deletes_stale_hotspots_by_exact_name(monkeypatch):
    srv = first_boot_server()
    ran = []
    monkeypatch.setattr(srv, 'run_cmd', lambda cmd, timeout=30: ran.append(cmd) or ('', 0))
    monkeypatch.setattr(srv.MANAGER, 'scan_networks', lambda: [])
    monkeypatch.setattr(srv, '_captive_rules', lambda a: None)
    monkeypatch.setattr(srv.time, 'sleep', lambda s: None)
    srv.start_hotspot()
    deleted = {c[-1] for c in ran if c[:3] == ['nmcli', 'connection', 'delete']}
    assert deleted == set(wifi.HOTSPOT_PROFILES)
    assert not any('-F' in c for c in ran)


# --------------------------------------------------------------------------
# 9. First boot: no QR for a hotspot that is not there; keep trying

def test_start_hotspot_reports_failure(monkeypatch):
    srv = first_boot_server()

    def run_cmd(cmd, timeout=30):
        return ('Error: no device', 4) if cmd[:3] == ['nmcli', 'connection', 'up'] else ('', 0)
    monkeypatch.setattr(srv, 'run_cmd', run_cmd)
    monkeypatch.setattr(srv.MANAGER, 'scan_networks', lambda: [])
    rules = []
    monkeypatch.setattr(srv, '_captive_rules', rules.append)
    monkeypatch.setattr(srv.time, 'sleep', lambda s: None)
    assert srv.start_hotspot() is False
    assert rules == []                                      # no portal for nothing


def test_ensure_hotspot_keeps_trying_and_shows_no_qr_meanwhile(monkeypatch):
    srv = first_boot_server()
    results = iter([False] * 4 + [True])
    screens = []
    monkeypatch.setattr(srv, 'start_hotspot', lambda: next(results))
    monkeypatch.setattr(srv, 'tty_no_hotspot', lambda: screens.append('down'))
    monkeypatch.setattr(srv, 'update_tty_display',
                        lambda ip, failed='': screens.append(('qr', failed)))
    monkeypatch.setattr(srv, 'has_internet', lambda: False)
    monkeypatch.setattr(srv, 'get_gateway_ip', lambda: '10.42.0.1')
    monkeypatch.setattr(srv.time, 'sleep', lambda s: None)
    assert srv.ensure_hotspot(failed='X') is True
    assert screens == ['down', ('qr', 'X')]                # QR only once it is up


def test_no_hotspot_screen_in_both_languages():
    for lang in ('de', 'en'):
        tx = setup_screen.TEXT[lang]
        assert tx['hotspot_down_title'] and len(tx['hotspot_down']) == 2


# --------------------------------------------------------------------------
# 11. The redirect ends its headers exactly once

def test_the_redirect_ends_its_headers_once():
    srv = first_boot_server()
    sent = []

    class H:
        def send_response(self, code): sent.append(code)
        def send_header(self, k, v): sent.append(k)
        def end_headers(self): sent.append('end')
    srv.SetupHandler._redirect(H(), '/setup')
    assert sent[0] == 302 and sent.count('end') == 1 and sent[-1] == 'end'


# --------------------------------------------------------------------------
# 12. A cable counts

def test_a_wired_frame_is_online_and_starts_no_hotspot(nm):
    m = wifi.WiFiManager()
    nm.devices = ['eth0:ethernet:connected:Wired connection 1',
                  'wlan0:wifi:disconnected:', 'lo:loopback:connected (externally):lo']
    assert m.check_connectivity() is True
    assert m.check_connectivity(wifi_only=True) is False
    assert m.wait_for_wifi(sleep=lambda s: None) is True
    nm.devices = ['wlan0:wifi:connected:' + wifi.HOTSPOT_CON_NAME,
                  'lo:loopback:connected (externally):lo']
    assert m.check_connectivity() is False                 # our hotspot is not a network
    nm.devices = ['wlan0:wifi:connected:hotspot']           # nor the first-boot one
    assert m.check_connectivity() is False


# --------------------------------------------------------------------------
# 13. The hotspot stays while a phone was on it lately

def test_the_hotspot_stays_for_a_phone_seen_minutes_ago(nm, monkeypatch):
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    m.start_hotspot()
    m._client_seen = time.monotonic() - 5 * 60              # left 5 min ago
    assert m.try_rejoin() is False and m.mode == 'hotspot'
    m._client_seen = time.monotonic() - 11 * 60
    nm.devices = ['wlan0:wifi:connected:Zuhause']           # rejoin works
    assert m.try_rejoin() is True and m.mode == 'normal'


def test_seeing_a_phone_is_remembered(nm, monkeypatch):
    m = wifi.WiFiManager()
    monkeypatch.setattr(m, '_probe_clients', lambda: True)
    assert m.client_seen_recently() is False
    m.hotspot_clients()
    assert m.client_seen_recently() is True


def test_a_join_from_the_page_counts_as_a_phone_on_the_hotspot(nm):
    m = wifi.WiFiManager()
    m.start_hotspot()
    m._join = lambda s, p, h=False: done(rc=1)
    m.connect_to_network('Zuhause', 'falsch123')
    assert m.client_seen_recently() is True


# --------------------------------------------------------------------------
# 14. The way on after the hotspot: the LAN address, never <host>.local

def test_continue_url_uses_the_lan_address(tmp_path):
    from harness import start_frame
    f = start_frame(tmp_path, setup_complete=False, wifi_mode='hotspot')
    try:
        def access(ips):
            f.app.sysinfo_cache = types.SimpleNamespace(get=lambda: {'ips': ips})
            with urllib.request.urlopen(f.url('/api/access', token=False), timeout=5) as r:
                return json.loads(r.read())
        a = access(['192.168.1.50'])
        assert a['continue_url'] == 'http://192.168.1.50:8080/wizard?token=' + f.token
        assert '.local' not in a['continue_url'] and a['hostname']
        # On the hotspot the frame's next address is not known yet: no link
        # rather than one to the hotspot (the panel's QR is the way on).
        assert access(['10.42.0.1'])['continue_url'] is None
    finally:
        f.stop()


# --------------------------------------------------------------------------
# 10. localStorage can throw

def test_storage_is_only_touched_inside_try():
    for line in SETUP_HTML.splitlines():
        if 'localStorage' in line and not line.strip().startswith('//'):
            assert 'try {' in line, line


# --------------------------------------------------------------------------
# Review of rc3: a typo must not cost the owner the Wi-Fi the frame knew

def test_a_failed_join_keeps_the_profile_the_frame_already_had(nm):
    nm.profiles = {'preconfigured': '802-11-wireless'}
    nm.connect_rc = 1
    nm.up = {'Zuhause': 4}
    m = wifi.WiFiManager()
    m.profile_for = lambda ssid: 'preconfigured'
    r = m._join('Zuhause', 'vertippt1')
    assert r.returncode != 0
    assert 'preconfigured' in nm.profiles                  # the owner's stays
    assert not nm.ran('nmcli', 'connection', 'delete', 'preconfigured')


def test_a_profile_by_the_same_name_is_not_overwritten(nm):
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.connect_rc = 1
    nm.up = {'Zuhause (mimir)': 0}
    m = wifi.WiFiManager()
    m.profile_for = lambda ssid: 'Zuhause'
    r = m._join('Zuhause', 'geheim123')
    assert r.returncode == 0 and 'Zuhause' in nm.profiles
    add = nm.ran('nmcli', 'connection', 'add')[0]
    assert add[add.index('con-name') + 1] == 'Zuhause (mimir)'


def test_a_hotspot_that_did_not_come_back_is_tried_again(nm, monkeypatch):
    m = wifi.WiFiManager()
    tries = []
    monkeypatch.setattr(m, 'start_hotspot', lambda: tries.append(1) or len(tries) > 1)
    m._back_to_hotspot()
    assert m._hotspot_wanted                               # first start failed
    m._back_to_hotspot()
    assert not m._hotspot_wanted and len(tries) == 2


# --------------------------------------------------------------------------
# Back on the home Wi-Fi after NetworkManager gave up

def test_a_frame_that_lost_its_wifi_asks_for_it_again(nm):
    """18 Dec 2026: the router dropped the frame and refused it for a minute;
    NetworkManager gave up ("no-secrets") and nothing tried again for two
    hours."""
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.devices = ['wlan0:wifi:disconnected:']
    assert m.keep_wifi(now=0) is False                    # just noticed
    assert m.keep_wifi(now=30) is False                   # give NM its minute
    assert m.keep_wifi(now=61) is True
    assert nm.ran('nmcli', 'connection', 'up', 'Zuhause')
    assert m.keep_wifi(now=100) is False                  # next one later
    assert m.keep_wifi(now=182) is True                   # 2 min after
    assert m.keep_wifi(now=421) is False
    assert m.keep_wifi(now=423) is True                   # 4 min after
    nm.devices = ['wlan0:wifi:connected:Zuhause']
    assert m.keep_wifi(now=500) is False                  # back: all reset
    nm.devices = ['wlan0:wifi:disconnected:']
    m.keep_wifi(now=1000)
    assert m.keep_wifi(now=1061) is True                  # a minute again


def test_the_retries_settle_at_ten_minutes(nm):
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.devices = ['wlan0:wifi:disconnected:']
    m.keep_wifi(now=0)
    t, kicks = 0, []
    while t < 4 * 3600:
        t += 30
        if m.keep_wifi(now=t):
            kicks.append(t)
    gaps = [b - a for a, b in zip(kicks, kicks[1:])]
    assert max(gaps) <= 630 and gaps[-1] >= 570


def test_online_or_without_a_known_wifi_nothing_is_kicked(nm):
    m = wifi.WiFiManager()
    nm.devices = ['wlan0:wifi:disconnected:']
    for t in range(0, 3600, 30):
        assert m.keep_wifi(now=t) is False                # first run: no profile
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.devices = ['eth0:ethernet:connected:Wired connection 1']
    for t in range(0, 3600, 30):
        assert m.keep_wifi(now=t) is False                # on a cable
    assert not nm.ran('nmcli', 'connection', 'up')


def test_the_wifi_watch_keeps_out_of_a_running_join(nm):
    """A hotspot started from the menu or a join from the setup page must not
    be undone by a reconnect under its feet (rc5 review)."""
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.devices = ['wlan0:wifi:disconnected:']
    m.keep_wifi(now=0)
    with m._join_lock:
        assert m.keep_wifi(now=61) is False
    assert not nm.ran('nmcli', 'connection', 'up')
    assert m.keep_wifi(now=62) is True


def test_a_busy_networkmanager_does_not_cut_a_working_wifi(nm, tmp_path, monkeypatch):
    """23 Dec 2026, 05:32: the night's video conversion kept every core busy,
    `nmcli device` timed out, the timeouts counted as offline, and the watch's
    `connection up` tore down the working connection: 251 s off, then seven
    more false alarms. No answer is no verdict; the kernel has the last word."""
    state = tmp_path / 'operstate'
    state.write_text('up\n')
    monkeypatch.setattr(wifi, 'WLAN_OPERSTATE', str(state))
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.device_error = subprocess.TimeoutExpired(['nmcli'], 10)
    assert m.check_connectivity() is None
    for t in range(0, 1800, 30):
        assert m.keep_wifi(now=t) is False
    assert not nm.ran('nmcli', 'connection', 'up')
    # NetworkManager answers "disconnected" while the kernel still has the
    # link: no kick either.
    nm.device_error = None
    nm.devices = ['wlan0:wifi:disconnected:']
    for t in range(1800, 3600, 30):
        assert m.keep_wifi(now=t) is False
    assert not nm.ran('nmcli', 'connection', 'up')
    # Really gone (kernel agrees): the watch reconnects as before.
    state.write_text('down\n')
    assert any(m.keep_wifi(now=t) for t in range(3600, 4400, 30))
    assert nm.ran('nmcli', 'connection', 'up', 'Zuhause')


def test_no_answer_and_no_link_still_counts_as_lost(nm):
    """NetworkManager hung and the radio down: the watch must still act."""
    m = wifi.WiFiManager()
    nm.profiles = {'Zuhause': '802-11-wireless'}
    nm.device_error = subprocess.TimeoutExpired(['nmcli'], 10)
    m.keep_wifi(now=0)
    assert m.keep_wifi(now=61) is True


def test_port_80_is_led_to_the_server_once(monkeypatch):
    """http://mimir.local/ without :8080: one NAT rule, added only when it is
    not there yet (the server starts often), never bound to the hotspot's
    interface (the hotspot's teardown must not take it away)."""
    import subprocess
    from frame import wifi
    calls, present = [], {'yes': False}

    class R:
        def __init__(self, rc):
            self.returncode, self.stderr = rc, ''

    def run(cmd, **kw):
        calls.append(cmd)
        if '-C' in cmd:
            return R(0 if present['yes'] else 1)
        present['yes'] = True
        return R(0)
    monkeypatch.setattr(subprocess, 'run', run)
    assert wifi.ensure_port80() is True
    assert wifi.ensure_port80() is True
    adds = [c for c in calls if '-A' in c]
    assert len(adds) == 1
    assert adds[0][-8:] == ['-p', 'tcp', '--dport', '80', '-j', 'REDIRECT',
                            '--to-port', '8080']
    assert '-i' not in adds[0] and 'nat' in adds[0] and 'PREROUTING' in adds[0]
