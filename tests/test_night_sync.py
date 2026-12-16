"""When the frame syncs, and what it may do while the panel is on.

The owner's decision (Dec 2026): the wizard proposes a night sleep from
23:00 to 07:00, new pictures and videos arrive at night, and the panel is
never switched off in the day to convert a video. Before:

- a frame without a schedule converted videos in the day, and a Pi Zero
  stopped the slideshow for it: the panel stayed dark for the whole sync
- a sync ran only on "Start", an album change, a button or at night: a
  power cut during the first sync left half the pictures until the night,
  and a frame without a schedule never synced by itself again
"""
import json
import urllib.request
from pathlib import Path

import pytest
import yaml

from harness import start_frame

REPO = Path(__file__).resolve().parent.parent


def post(frame, path, data=None):
    req = urllib.request.Request(frame.url(path), data=json.dumps(data or {}).encode(),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


@pytest.fixture
def new_frame(tmp_path):
    # A fresh frame: setup not done, no schedule stored yet.
    f = start_frame(tmp_path, setup_complete=False, videos=0,
                    extra={'energy_save': {'method': 'ddcci'}})
    yield f
    f.stop()


def test_the_wizard_proposes_a_night_from_eleven_to_seven(new_frame):
    page = (REPO / 'viewer' / 'wizard.html').read_text()
    assert 'id="wiz-sleep-enabled" checked' in page
    assert 'id="wiz-sleep-off" value="23:00"' in page
    assert 'id="wiz-sleep-on" value="07:00"' in page
    # A finish without a schedule in the request gets the proposal too.
    assert post(new_frame, '/api/wizard/complete')['ok']
    cfg = new_frame.config()
    assert cfg['setup_complete'] is True
    sched = cfg['energy_save']['schedule']
    assert (sched['enabled'], sched['off_time'], sched['on_time']) == (True, '23:00', '07:00')
    assert cfg['energy_save']['method'] == 'ddcci'
    # Set up at 23:30: it shows pictures first.
    assert new_frame.app.energy_save.boot_grace_left() >= 590


def test_the_owner_may_change_or_switch_off_the_proposal(new_frame):
    assert post(new_frame, '/api/wizard/complete',
                {'schedule': {'enabled': False, 'off_time': '22:30', 'on_time': '6:15'}})['ok']
    sched = new_frame.config()['energy_save']['schedule']
    assert (sched['enabled'], sched['off_time'], sched['on_time']) == (False, '22:30', '06:15')
    assert new_frame.app.energy_save.enabled is False


def test_a_frame_in_use_keeps_its_schedule(tmp_path):
    # Set up long ago without a schedule: nothing changes on update.
    f = start_frame(tmp_path, setup_complete=True, videos=0,
                    extra={'energy_save': {'method': 'dpms'}})
    try:
        assert f.app.energy_save.enabled is False
        assert 'schedule' not in f.config()['energy_save']
    finally:
        f.stop()
    # A stored schedule survives running the wizard again.
    f = start_frame(tmp_path / 'b', setup_complete=False, videos=0)
    try:
        before = f.config()['energy_save']['schedule']
        assert post(f, '/api/wizard/complete')['ok']
        assert f.config()['energy_save']['schedule'] == before
    finally:
        f.stop()


@pytest.fixture
def board(monkeypatch):
    from frame import hardware

    def set_mb(mb):
        monkeypatch.setattr(hardware, 'total_memory_mb', lambda: mb)
    return set_mb


class Energy:
    enabled = False
    sleeping = False


def app_state(tmp_path, cfg):
    from frame.config import AppState
    p = tmp_path / 'config_frame.yaml'
    p.write_text(yaml.safe_dump(cfg))
    return AppState(str(p))


def test_a_zero_converts_videos_only_while_it_sleeps(tmp_path, board, monkeypatch):
    from frame.sync import PhotoSyncer
    app = app_state(tmp_path, {'setup_complete': True})
    app.energy_save = Energy()
    board(415)
    assert app._should_transcode_videos_inline() is False       # no schedule: wait
    board(4096)
    assert app._should_transcode_videos_inline() is True        # a Pi 4 may
    app.energy_save.enabled = True
    assert app._should_transcode_videos_inline() is False       # the night does it

    # Whoever asks: a Zero with the panel on does not convert.
    board(415)
    monkeypatch.setattr(PhotoSyncer, '_sync_worker', lambda self: None)
    s = PhotoSyncer({})
    s.run_sync(allow_videos=True)
    assert s._allow_videos is False
    s._running = False
    s.run_sync(allow_videos=True, full_power=True)              # asleep: yes
    assert s._allow_videos is True


def test_the_sync_never_stops_the_slideshow():
    src = (REPO / 'frame' / 'sync.py').read_text()
    assert 'systemctl' not in src and 'DISPLAY_SERVICE' not in src
    from frame.hardware import transcode_profile
    assert 'stop_cage' not in transcode_profile(False)


class FakeSyncer:
    def __init__(self, last=None, running=False):
        self.status = {'running': running, 'last_sync': last}

    def get_status(self):
        return dict(self.status)


ALBUM = {'synology': {'share_urls': ['https://nas.example/mo/sharing/abc'],
                      'share_passphrases': ['']}}


def test_a_sync_after_start_up_and_once_a_day_without_a_schedule(tmp_path):
    app = app_state(tmp_path, dict(ALBUM, setup_complete=True))
    app.energy_save = Energy()
    app.syncer = FakeSyncer()
    now = 1_800_000_000
    assert app._auto_sync_due(None, now)                     # power cut mid-sync: go on
    assert not app._auto_sync_due(now, now + 3600)
    assert app._auto_sync_due(now, now + 24 * 3600)          # once a day
    app.syncer = FakeSyncer(last=now - 600)
    assert not app._auto_sync_due(None, now)                 # "Start" just synced
    app.syncer = FakeSyncer(running=True)
    assert not app._auto_sync_due(None, now)
    # With a schedule the night's sync is the daily one.
    app.syncer = FakeSyncer()
    app.energy_save.enabled = True
    assert app._auto_sync_due(None, now)
    assert not app._auto_sync_due(now, now + 3 * 24 * 3600)
    app.energy_save.sleeping = True
    assert not app._auto_sync_due(None, now)


@pytest.mark.parametrize('cfg', [
    {'setup_complete': False},                              # the wizard runs
    {'setup_complete': True, 'synology': {'share_urls': []}},   # no album
    {'setup_complete': True, 'variant': 'eink'},            # its cycle syncs
])
def test_no_auto_sync_when_there_is_nothing_to_do(tmp_path, cfg):
    cfg = dict(cfg)
    if 'synology' not in cfg:
        cfg.update(ALBUM)
    app = app_state(tmp_path, cfg)
    app.energy_save = Energy()
    app.syncer = FakeSyncer()
    assert not app._auto_sync_due(None, 1_800_000_000)


def test_the_auto_sync_starts_with_the_syncer(tmp_path, monkeypatch):
    from frame.config import AppState
    from frame import sync
    started = []
    monkeypatch.setattr(AppState, '_auto_sync_loop', lambda self: started.append(1))
    app = app_state(tmp_path, {'setup_complete': True})
    app.init_syncer()
    app._auto_sync_thread.join(5)
    app.init_syncer()                                        # back on Wi-Fi: not twice
    assert started == [1]
    assert isinstance(app.syncer, sync.PhotoSyncer)


def test_the_nights_sync_takes_over_from_a_day_sync(monkeypatch):
    """Going to sleep while a day sync runs (one after power-on, a button):
    the night's sync, with videos, follows it instead of being skipped."""
    from frame.sync import PhotoSyncer
    s = PhotoSyncer({})
    s._running, s._full_power = True, False
    s.run_sync(allow_videos=True, full_power=True)
    assert s._stop_event.is_set() and s._restart_requested
    assert s._restart_args == (True, True)
    # Woken before it ran: what follows is a day sync.
    s.stop()
    assert s._restart_args == (None, False)
