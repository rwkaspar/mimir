"""How well the frame hears its Wi-Fi, for the setup: read live from the
kernel, judged by what a Pi Zero needs (no radio needed here)."""
from frame import wifi

PROC = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   42.  -68.  -256        0      0      0  22082      0        0
"""


def test_the_level_comes_from_the_kernel(tmp_path):
    p = tmp_path / 'wireless'
    p.write_text(PROC)
    assert wifi.link_dbm(str(p)) == -68
    p.write_text(PROC.splitlines()[0] + '\n' + PROC.splitlines()[1] + '\n')
    assert wifi.link_dbm(str(p)) is None                  # not connected
    assert wifi.link_dbm(str(tmp_path / 'none')) is None


def test_the_judgement_fits_a_pi_zero():
    # Robert's frame: -64..-72 dBm for days without a break
    assert [wifi.signal_quality(d) for d in (-55, -64, -72, -78, -85, None)] == \
        ['good', 'good', 'fair', 'weak', 'bad', None]


def test_the_status_carries_the_reception(monkeypatch):
    m = wifi.WiFiManager.__new__(wifi.WiFiManager)
    m.mode = 'normal'
    monkeypatch.setattr(m, 'join_failed', lambda: False, raising=False)
    monkeypatch.setattr(m, 'check_connectivity', lambda: True, raising=False)
    monkeypatch.setattr(wifi, 'current_ssid', lambda: 'Home')
    monkeypatch.setattr(wifi, 'link_dbm', lambda: -79)
    st = m.get_status()
    assert (st['signal_dbm'], st['signal']) == (-79, 'weak')
