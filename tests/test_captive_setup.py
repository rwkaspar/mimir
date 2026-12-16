"""Setting up the Wi-Fi from a phone (December 2026): a thumb aiming at
"show password" hit "Connect", the hotspot went away, and the setup page
could not be found again. Now every page opened on the hotspot leads back to
it, as on the Wi-Fi at an airport, and a slip no longer sends the password."""
import socket
import struct
from pathlib import Path

from frame.wifi import captive_dns_answer, HOTSPOT_GATEWAY


def _query(name, qtype=1, tx=b'\x12\x34'):
    q = b''.join(bytes([len(p)]) + p.encode() for p in name.split('.')) + b'\x00'
    return tx + b'\x01\x00' + struct.pack('>HHHH', 1, 0, 0, 0) + q + struct.pack('>HH', qtype, 1)


def test_every_name_on_the_hotspot_is_the_frame():
    for name in ('connectivitycheck.gstatic.com', 'captive.apple.com', 'example.org'):
        r = captive_dns_answer(_query(name))
        assert r[:2] == b'\x12\x34' and r[2] & 0x80           # our answer
        assert struct.unpack('>H', r[6:8])[0] == 1             # one record
        assert r[-4:] == socket.inet_aton(HOTSPOT_GATEWAY)


def test_other_record_types_get_an_empty_answer():
    r = captive_dns_answer(_query('example.org', qtype=28))    # AAAA
    assert r[2] & 0x80 and struct.unpack('>H', r[6:8])[0] == 0
    assert r.endswith(struct.pack('>HH', 28, 1))


def test_what_is_not_a_query_gets_nothing():
    assert captive_dns_answer(b'') is None
    assert captive_dns_answer(b'\x00' * 11) is None
    resp = bytearray(_query('example.org'))
    resp[2] |= 0x80
    assert captive_dns_answer(bytes(resp)) is None


def test_the_hotspot_sends_names_and_web_pages_to_the_frame(monkeypatch):
    from frame import wifi
    calls = []
    monkeypatch.setattr(wifi.subprocess, 'run', lambda cmd, **k: calls.append(cmd))
    wifi._captive_rules('-A')
    joined = [' '.join(c) for c in calls]
    assert any('--dport 80' in c and '--to-port 8080' in c for c in joined)
    assert any('udp --dport 53' in c and '--to-port %d' % wifi.CAPTIVE_DNS_PORT in c
               for c in joined)
    assert wifi.CAPTIVE_DNS_PORT != 5353                       # mDNS lives there


def test_a_slip_does_not_send_the_password_and_the_way_back_is_told():
    page = (Path(__file__).parent.parent / 'viewer' / 'setup.html').read_text()
    assert 'password.length < 8' in page
    assert 'margin-bottom: 28px' in page                       # away from Connect
    assert 'mimir-Setup' in page                               # how to get back


# --------------------------------------------------------------------------
# First boot: a fresh card runs scripts/wifi_setup_server.py, not the frame

def _first_boot_server():
    import importlib.util
    path = Path(__file__).parent.parent / 'scripts' / 'wifi_setup_server.py'
    spec = importlib.util.spec_from_file_location('wifi_setup_server', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_first_boot_joins_the_way_the_frame_does(monkeypatch):
    """Its own join failed on the stale scan list right after the hotspot
    went down: the frame stayed a hotspot."""
    import subprocess
    srv = _first_boot_server()
    joined = []

    class Mgr:
        def _join(self, ssid, password, hidden=False):
            joined.append((ssid, password))
            return subprocess.CompletedProcess([], 0, '', '')
    monkeypatch.setattr(srv, 'MANAGER', Mgr())
    monkeypatch.setattr(srv, 'stop_hotspot', lambda: None)
    monkeypatch.setattr(srv, 'has_internet', lambda: True)
    monkeypatch.setattr(srv, 'delete_hotspot_profile', lambda: None)
    monkeypatch.setattr(srv.time, 'sleep', lambda s: None)
    assert srv.connect_wifi('<HEIM>', 'geheim123') == (True, 'Connected')
    assert joined == [('<HEIM>', 'geheim123')]


def test_first_boot_answers_where_the_frame_will(monkeypatch):
    srv = _first_boot_server()
    assert 8080 in srv.PORTS and 80 in srv.PORTS
    assert srv.CAPTIVE_DNS_PORT != 5353
    sent = []

    class H:
        def send_response(self, code): sent.append(code)
        def send_header(self, k, v): sent.append(k)
        def end_headers(self): sent.append('end')
    srv.SetupHandler._redirect(H(), '/setup')
    assert sent[0] == 302 and sent[-1] == 'end'               # not left hanging
    assert sent.count('end') == 1                              # and ended once


def test_showing_the_password_keeps_the_field_as_it_was():
    page = (Path(__file__).parent.parent / 'viewer' / 'setup.html').read_text()
    assert 'input#wifi-password' in page
