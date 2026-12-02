"""The frame must find its way back from the setup hotspot to a Wi-Fi it knows.

2 Dec: Robert's frame dropped off his network in the evening and kept showing
"Wi-Fi: off" after every reconnect. Reading the code turned up three things,
each guarded here:

  * the hotspot profile was on autoconnect with priority 100, so
    NetworkManager brought the hotspot up at every boot instead of the home
    Wi-Fi;
  * the server opened the hotspot the instant Wi-Fi was not up at start, and
    nothing ever tried the home Wi-Fi again;
  * the network name came from `iwgetid`, which is not on every image.
"""
import types

import pytest

from frame import wifi


class Nm:
    """A pretend NetworkManager, driven through subprocess.run."""

    def __init__(self):
        self.profiles = {'Zuhause': '802-11-wireless'}
        self.active = None            # connection name on wlan0
        self.home_in_reach = True
        self.stations = False
        self.have_iwgetid = False
        self.calls = []

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        out, rc = '', 0
        if cmd[0] == 'iwgetid':
            if not self.have_iwgetid:
                raise FileNotFoundError('iwgetid')
            out = (self.active or '') + '\n'
        elif cmd[:2] == ['iw', 'dev']:
            out = 'Station aa:bb (on wlan0)\n' if self.stations else ''
        elif cmd[0] == 'nmcli':
            a = [c for c in cmd[1:] if not c.startswith('-') and c not in (
                'DEVICE,TYPE,STATE,CONNECTION', 'NAME,TYPE', 'ACTIVE,SSID')]
            if a[:1] == ['device'] and len(a) == 1:
                state = 'connected' if self.active else 'disconnected'
                out = 'wlan0:wifi:%s:%s\n' % (state, self.active or '')
            elif a[:2] == ['connection', 'show']:
                out = ''.join('%s:%s\n' % kv for kv in self.profiles.items())
            elif a[:2] == ['device', 'wifi'] and len(a) == 2:
                out = 'no:Nachbar\n' + ('yes:%s\n' % self.active if self.active else '')
            elif a[:2] == ['connection', 'add']:
                self.profiles[cmd[cmd.index('con-name') + 1]] = '802-11-wireless'
            elif a[:2] == ['connection', 'modify']:
                self.modified = cmd
            elif a[:2] == ['connection', 'up']:
                self.active = a[2]
            elif a[:2] == ['connection', 'down']:
                self.active = None
            elif a[:2] == ['connection', 'delete']:
                if self.profiles.pop(a[2], None) and self.active == a[2]:
                    self.active = None
            elif a[:2] == ['device', 'disconnect']:
                self.active = None
            elif a[:2] == ['device', 'connect']:
                if self.home_in_reach:
                    self.active = 'Zuhause'
                else:
                    rc = 4
        return types.SimpleNamespace(stdout=out, stderr='', returncode=rc)


@pytest.fixture
def nm(monkeypatch):
    n = Nm()
    monkeypatch.setattr(wifi.subprocess, 'run', n.run)
    monkeypatch.setattr(wifi.time, 'sleep', lambda s: None)
    return n


def test_the_hotspot_profile_is_never_on_autoconnect(nm):
    m = wifi.WiFiManager()
    assert m.start_hotspot() is True
    args = nm.modified
    assert args[args.index('connection.autoconnect') + 1] == 'no'
    assert 'connection.autoconnect-priority' not in args


def test_a_frame_that_knows_a_wifi_waits_for_it_at_start(nm):
    m = wifi.WiFiManager()
    ticks = []

    def sleep(s):
        ticks.append(s)
        if len(ticks) == 4:
            nm.active = 'Zuhause'          # the router answers after 12 s
    assert m.wait_for_wifi(sleep=sleep) is True and len(ticks) == 4
    nm.active = None
    ticks.clear()
    assert m.wait_for_wifi(seconds=9, sleep=ticks.append) is False
    assert len(ticks) == 3
    # First run: no network known -> no waiting, straight to the hotspot.
    nm.profiles.clear()
    ticks.clear()
    assert m.wait_for_wifi(sleep=ticks.append) is False and ticks == []
    # The hotspot's own profile is not "a known network".
    nm.profiles = {wifi.HOTSPOT_CON_NAME: '802-11-wireless', 'hotspot': '802-11-wireless',
                   'Kabel': '802-3-ethernet'}
    assert m.saved_networks() == []


def test_from_the_idle_hotspot_back_to_the_known_wifi(nm):
    m = wifi.WiFiManager()
    m.start_hotspot()
    assert nm.active == wifi.HOTSPOT_CON_NAME and m.check_connectivity() is False
    assert m.try_rejoin() is True
    assert m.mode == 'normal' and nm.active == 'Zuhause'
    assert wifi.HOTSPOT_CON_NAME not in nm.profiles
    st = m.get_status()
    assert st['connected'] is True and st['ssid'] == 'Zuhause'   # without iwgetid


def test_the_hotspot_is_not_pulled_away_under_someone_using_it(nm):
    m = wifi.WiFiManager()
    m.start_hotspot()
    nm.stations = True
    assert m.try_rejoin() is False
    assert m.mode == 'hotspot' and nm.active == wifi.HOTSPOT_CON_NAME


def test_wifi_still_gone_means_hotspot_again(nm):
    m = wifi.WiFiManager()
    m.start_hotspot()
    nm.home_in_reach = False
    assert m.try_rejoin() is False
    assert m.mode == 'hotspot' and nm.active == wifi.HOTSPOT_CON_NAME
    # A frame that knows no network stays on the hotspot untouched.
    nm.profiles = {wifi.HOTSPOT_CON_NAME: '802-11-wireless'}
    before = len(nm.calls)
    assert m.try_rejoin() is False
    assert not any(c[:3] == ['nmcli', 'connection', 'down'] for c in nm.calls[before:])


def test_status_says_not_connected_when_it_is_not(nm):
    m = wifi.WiFiManager()
    st = m.get_status()
    assert st['connected'] is False and st['ssid'] == ''
    nm.active = 'Zuhause'
    nm.have_iwgetid = True
    assert m.get_status()['ssid'] == 'Zuhause'
