"""Nobody home (Home Assistant presence): the frame sleeps like at night.

Wanted by the owner (Dec 2026): Mimir shows pictures only while one of the
family is at home according to Home Assistant.
"""
import io
import json
import time

import yaml

from frame.energy import EnergySaveManager


class App:
    def __init__(self, path):
        self.config_path = str(path)
        self.config = yaml.safe_load(open(path)) or {}
        self.syncer = None


def make(tmp_path, monkeypatch, schedule_enabled=True, night=False):
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.dump({'energy_save': {'schedule': {
        'enabled': schedule_enabled, 'off_time': '23:00', 'on_time': '07:00'}}}))
    monkeypatch.setattr(EnergySaveManager, 'SCHEDULE_FILE', str(tmp_path / 'none.json'))
    monkeypatch.setattr(EnergySaveManager, '_uptime', lambda self: 86400.0)
    es = EnergySaveManager(App(path))
    clock = {'night': night}
    monkeypatch.setattr(es, '_in_off_period', lambda: clock['night'])
    calls = []

    def fake_set_sleep(sleep):
        calls.append(sleep)
        if sleep and not es.sleeping:
            es.sleeping = True
        elif not sleep and es.sleeping:
            es.sleeping = False
            es._manual_sleep = False
    monkeypatch.setattr(es, '_set_sleep', fake_set_sleep)
    # set_away/wake_display work off-thread; run that inline for the test.
    import frame.energy as energy

    class Inline:
        def __init__(self, target=None, daemon=None, **kw):
            self.target = target

        def start(self):
            self.target()

        def is_alive(self):
            return False
    monkeypatch.setattr(energy.threading, 'Thread', Inline)

    class Timer:                      # a sleep timer that only fires by hand
        def __init__(self, seconds, fn):
            self.fn, self.daemon = fn, True

        def start(self):
            pass

        def cancel(self):
            pass
    monkeypatch.setattr(energy.threading, 'Timer', Timer)
    return es, calls, clock


def test_nobody_home_puts_the_frame_to_sleep_by_day(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.set_away(True)
    assert calls == [True] and es.sleeping
    assert es._wake_hint is None, 'the splash must not promise a time'
    assert es.get_schedule()['away'] is True


def test_coming_home_by_day_wakes_it(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.set_away(True)
    es.set_away(False)
    assert calls == [True, False] and not es.sleeping


def test_coming_home_also_ends_a_sleep_now_from_before_leaving(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.sleep_now()
    assert es.sleeping and es._manual_sleep
    es.set_away(True)
    es.set_away(False)
    assert not es.sleeping


def test_coming_home_at_night_leaves_it_asleep(tmp_path, monkeypatch):
    es, calls, clock = make(tmp_path, monkeypatch)
    es.set_away(True)
    clock['night'] = True
    es.set_away(False)
    assert calls == [True] and es.sleeping


def test_the_morning_does_not_wake_an_empty_home(tmp_path, monkeypatch):
    es, calls, clock = make(tmp_path, monkeypatch, night=True)
    es._check()                       # 23:00: the schedule sleeps
    es.set_away(True)                 # left during the night
    clock['night'] = False            # 07:00
    es._check()
    assert calls == [True] and es.sleeping
    es.set_away(False)                # back at noon
    assert calls == [True, False] and not es.sleeping


def test_presence_works_without_a_sleep_schedule(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch, schedule_enabled=False)
    es.set_away(True)
    assert es.sleeping
    es.set_away(False)
    assert not es.sleeping


def test_a_guest_who_taps_the_panel_gets_half_an_hour(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.set_away(True)
    es.wake_display()                 # touch, web or HA "on"
    assert not es.sleeping
    es._check()
    assert not es.sleeping, 'went straight back to sleep'
    assert es.boot_grace_left() > es.AWAY_WAKE_HOLD_SECONDS - 5
    es._awake_until = time.time() - 1  # half an hour later
    es._check()
    assert es.sleeping


def test_the_sleep_timer_wake_holds_nothing(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.set_away(True)
    es._timed_wake()
    assert es.boot_grace_left() == 0


def test_a_restart_forgets_away_so_a_lost_home_assistant_never_keeps_it_dark(
        tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    es.set_away(True)
    again = EnergySaveManager(App(tmp_path / 'config.yaml'))
    assert again.away is False
    assert 'away' not in yaml.safe_load(open(tmp_path / 'config.yaml'))['energy_save']


# --- Home Assistant over MQTT -----------------------------------------------

class Client:
    def __init__(self):
        self.sent = {}

    def publish(self, topic, payload, retain=False):
        self.sent[topic] = (payload, retain)


class Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload.encode()


def bridge(es):
    from frame.mqtt_client import MqttBridge

    class A:
        config = {'mqtt': {'host': 'broker', 'device_id': 'mimir'}}
        energy_save = es
        syncer = None
        sysinfo_cache = None
    b = MqttBridge(A())
    b._client = Client()
    return b


def test_home_assistant_gets_a_retained_someone_home_switch(tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    b = bridge(es)
    b._publish_discovery()
    payload, retained = b._client.sent['homeassistant/switch/mimir/presence/config']
    cfg = json.loads(payload)
    assert retained and cfg['retain'] is True, \
        'without retain a restarted frame would not hear "nobody home" again'
    assert cfg['command_topic'] == 'mimir/mimir/presence/set'


def test_the_switch_drives_the_frame_and_reports_back(tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    b = bridge(es)
    b._on_message(None, None, Msg('mimir/mimir/presence/set', 'OFF'))
    assert es.away and es.sleeping
    assert b._client.sent['mimir/mimir/presence/state'] == ('OFF', True)
    b._on_message(None, None, Msg('mimir/mimir/presence/set', 'ON'))
    assert not es.away and not es.sleeping
    assert b._client.sent['mimir/mimir/presence/state'] == ('ON', True)


# --- Home Assistant without MQTT (rest_command) -----------------------------

def post_presence(es, body):
    from frame.routes import PhotoFrameHandler
    h = object.__new__(PhotoFrameHandler)

    class A:
        energy_save = es
    h.app = A()
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    h.headers = {'Content-Length': str(len(raw))}
    h.rfile = io.BytesIO(raw)
    out = {}
    h._json_response = lambda data, status=200: out.update(data=data, status=status)
    h.handle_presence()
    return out


def test_the_http_presence_call(tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    assert post_presence(es, {'home': False})['status'] == 200 and es.sleeping
    assert post_presence(es, {'home': True})['status'] == 200 and not es.sleeping
    assert post_presence(es, {'home': 'no'})['status'] == 400
    assert post_presence(es, b'not json')['status'] == 400
    assert not es.away


# --- found in the rc4 review --------------------------------------------------

def test_coming_home_cancels_the_timer_of_a_sleep_now(tmp_path, monkeypatch):
    """"Screen off for 4 h" at 19:00, out and back at 20:00: the 23:00 timer
    lit the panel in the night."""
    es, calls, _ = make(tmp_path, monkeypatch)
    es.sleep_now(wake_after_minutes=240)
    assert es._wake_timer is not None
    es.set_away(True)
    es.set_away(False)
    assert es._wake_timer is None and not es.sleeping


def test_a_sleep_timer_does_not_flash_an_empty_home(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.sleep_now(wake_after_minutes=60)
    es.set_away(True)
    es._timed_wake()
    assert es.sleeping and calls == [True]
    assert not es._manual_sleep, 'presence takes the sleep over'
    es.set_away(False)
    assert not es.sleeping


def test_a_sleep_timer_running_into_the_night_stays_asleep(tmp_path, monkeypatch):
    es, calls, clock = make(tmp_path, monkeypatch)
    es.sleep_now(wake_after_minutes=60)
    clock['night'] = True
    es._timed_wake()
    assert es.sleeping and calls == [True]
    clock['night'] = False            # 07:00: the schedule wakes it
    es._check()
    assert not es.sleeping


def test_the_power_on_qr_screen_is_only_for_the_schedule(tmp_path, monkeypatch):
    """It says "back on at 07:00" - wrong by day when nobody is home."""
    es, _, _ = make(tmp_path, monkeypatch)
    monkeypatch.setattr(EnergySaveManager, '_uptime', lambda self: 30.0)
    es.away = True
    assert es.sleep_due_in() == 0


def test_an_eink_frame_ignores_presence(tmp_path, monkeypatch):
    es, calls, _ = make(tmp_path, monkeypatch)
    es.app.config['variant'] = 'eink'
    es.set_away(True)
    assert not es.away and calls == []


def test_an_empty_or_odd_mqtt_message_changes_nothing(tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    b = bridge(es)
    for payload in ('', 'unknown', 'away'):
        b._on_message(None, None, Msg('mimir/mimir/presence/set', payload))
        assert not es.away
    b._on_message(None, None, Msg('mimir/mimir/presence/set', 'off'))
    assert es.away


def test_an_eink_frame_gets_no_presence_switch(tmp_path, monkeypatch):
    es, _, _ = make(tmp_path, monkeypatch)
    b = bridge(es)
    b.app.config = {'variant': 'eink'}
    b._publish_discovery()
    assert 'homeassistant/switch/mimir/presence/config' not in b._client.sent
