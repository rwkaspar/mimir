"""The config file and the language.

- A power cut while the config was being written left an empty file (it was
  opened with 'w', which truncates first): the frame forgot its albums,
  its access token, everything.
- The language picked in the wizard or on the phone stayed in that phone's
  browser; the frame's own screens stayed German.
- A request with only the sleep method turned a portrait frame sideways.
"""
import json
import re
import urllib.request
from pathlib import Path

import pytest
import yaml

from harness import start_frame

REPO = Path(__file__).resolve().parent.parent


def test_a_write_cut_short_leaves_the_old_config(tmp_path, monkeypatch):
    from frame import config
    path = tmp_path / 'config_frame.yaml'
    path.write_text(yaml.safe_dump({'synology': {'share_urls': ['https://nas/x']}}))
    path.chmod(0o640)

    def dies_halfway(data, f, **kw):
        f.write('synology:\n')
        raise OSError('power cut')
    monkeypatch.setattr(config.yaml, 'dump', dies_halfway)
    with pytest.raises(OSError):
        config.write_config(path, {'new': 1})
    assert yaml.safe_load(path.read_text()) == {'synology': {'share_urls': ['https://nas/x']}}
    assert [p.name for p in tmp_path.iterdir()] == ['config_frame.yaml']   # no leftovers

    monkeypatch.undo()
    config.write_config(path, {'new': 1})
    assert yaml.safe_load(path.read_text()) == {'new': 1}
    assert path.stat().st_mode & 0o777 == 0o640                # mode kept


def test_nothing_truncates_the_config_any_more():
    """Every writer goes through frame.config.write_config."""
    offenders = []
    for f in sorted((REPO / 'frame').rglob('*.py')):
        src = f.read_text()
        for m in re.finditer(r"open\([^)]*config[^)]*,\s*'w'\)", src):
            offenders.append('%s: %s' % (f.relative_to(REPO), m.group(0)))
        if 'yaml.dump(' in src and f.name != 'config.py':
            offenders.append('%s: yaml.dump' % f.relative_to(REPO))
    assert not offenders, offenders


def post(frame, path, data):
    req = urllib.request.Request(frame.url(path), data=json.dumps(data).encode(),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


@pytest.fixture
def portrait(tmp_path):
    f = start_frame(tmp_path, orientation='vertical', videos=0)
    yield f
    f.stop()


def test_the_language_chosen_on_the_phone_reaches_the_frame(portrait, tmp_path):
    assert post(portrait, '/api/frame/settings', {'language': 'en'})['ok']
    assert portrait.config()['frame']['language'] == 'en'
    # The panel reads it from the config.
    from frame.slideshow import NativeSlideshow
    s = NativeSlideshow(str(portrait.photos_dir), portrait.app.config_path)
    assert s._lang() == 'en'
    with pytest.raises(Exception):
        post(portrait, '/api/frame/settings', {'language': 'xx'})
    assert portrait.config()['frame']['language'] == 'en'


def test_saving_only_the_sleep_method_keeps_a_portrait_frame_upright(portrait):
    assert post(portrait, '/api/frame/settings', {'sleep_method': 'dpms'})['ok']
    cfg = portrait.config()
    assert cfg['frame']['orientation'] == 'vertical'
    assert cfg['energy_save']['method'] == 'dpms'


def test_the_wizard_and_the_phone_page_send_the_language():
    wizard = (REPO / 'viewer' / 'wizard.html').read_text()
    remote = (REPO / 'viewer' / 'remote.html').read_text()
    for page in (wizard, remote):
        assert re.search(r"/api/frame/settings'[^;]*language", page, re.S)
