"""An album that cannot be read is not an empty album.

19 Dec 2026: in the morning every photo from the day before was gone from a
frame and only the default pictures were left. The frame had dropped off the
WiFi more than once. A sync that could read no album took that as "all
albums are empty", deleted every photo and put the defaults back. A single
album that failed lost its photos the same way, as "no longer in the album".
"""
import pytest

from frame.database import PhotoDatabase
from synchelp import FakeAlbum, photo, rows, run_worker

URL_A = 'https://immich.example/share/a'
URL_B = 'https://immich.example/share/b'


def on_frame(s, *names):
    """Pretend these were synced and processed earlier: a file on disk and
    a database row that points at it."""
    db = PhotoDatabase(str(s.base / 'state.db'))
    try:
        for n in names:
            (s.base / 'horizontal').mkdir(parents=True, exist_ok=True)
            (s.base / 'horizontal' / (n + '.jpg')).write_bytes(b'x')
            db.conn.execute(
                'UPDATE photos SET downloaded = 1, h_filename = ? WHERE item_id = ?',
                (n + '.jpg', 'imm_' + n))
        db.conn.commit()
    finally:
        db.close()


def files(s):
    return sorted(p.name for p in (s.base / 'horizontal').iterdir()
                  if not p.name.startswith('default_'))


@pytest.fixture
def frame(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [photo('a'), photo('b')])
    s.go()
    on_frame(s, 'a', 'b')
    return s


@pytest.mark.parametrize('outage', ['init', 'raises', 'empty'])
def test_photos_stay_when_no_album_can_be_read(frame, monkeypatch, outage):
    if outage == 'init':
        monkeypatch.setattr(FakeAlbum, 'initialize_share', lambda self: False)
    elif outage == 'raises':
        def boom(self):
            raise ConnectionError('Network is unreachable')
        monkeypatch.setattr(FakeAlbum, 'get_all_items', boom)
    else:
        FakeAlbum.items = []
    frame.go()
    assert files(frame) == ['a.jpg', 'b.jpg']
    assert set(rows(frame)) == {'imm_a', 'imm_b'}


def test_photos_of_an_album_that_fails_stay_while_the_other_is_read(
        tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': [URL_A, URL_B]}
    by_album = {URL_A: [photo('a')], URL_B: [photo('b')]}
    down = set()

    class TwoAlbums(FakeAlbum):
        def __init__(self, share_url, passphrase=''):
            super().__init__(share_url, passphrase)
            self.url = share_url

        def initialize_share(self):
            return self.url not in down

        def get_all_items(self):
            return [dict(i) for i in by_album[self.url]]
    monkeypatch.setattr('frame.sync.ImmichClient', TwoAlbums)
    s.go()
    on_frame(s, 'a', 'b')

    down.add(URL_B)
    s.go()
    assert files(s) == ['a.jpg', 'b.jpg']
    assert any(e['album'] == 2 for e in s.get_status()['album_errors'])

    down.clear()                     # both read again: a photo really gone goes
    by_album[URL_B] = []
    by_album[URL_A] = [photo('a')]
    s._config['immich'] = {'share_urls': [URL_A]}
    s.go()
    assert files(s) == ['a.jpg']
    assert set(rows(s)) == {'imm_a'}


def test_a_photo_taken_out_of_a_readable_album_still_goes(frame):
    FakeAlbum.items = [photo('a')]
    frame.go()
    assert files(frame) == ['a.jpg']
    assert set(rows(frame)) == {'imm_a'}


# The four shipped pictures show only while no album is set (Robert, 19 Dec
# 2026): they used to stay in the slideshow between the first real photos
# until a sync had run all the way through.

def defaults(s):
    return sorted(p.name for p in (s.base / 'horizontal').glob('default_*.jpg'))


def test_linking_an_album_takes_the_defaults_out_at_once(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': []}
    s.update_defaults()
    assert len(defaults(s)) == 4

    s._config['immich'] = {'share_urls': [URL_A]}
    s.update_defaults()              # what saving an album does, before any sync
    assert defaults(s) == []

    s._config['immich'] = {'share_urls': []}
    s.update_defaults()              # the last album removed: back they come
    assert len(defaults(s)) == 4


def test_a_sync_with_albums_never_leaves_the_defaults_in(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [photo('a')])
    s._restore_defaults(s.base)
    monkeypatch.setattr(FakeAlbum, 'initialize_share', lambda self: False)
    s.go()                           # album unreachable, nothing downloaded
    assert defaults(s) == []


def test_turning_the_frame_brings_no_defaults_back_while_albums_are_set(
        tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': [URL_A]}
    monkeypatch.setattr(s, 'restart', lambda *a, **k: None)
    s.switch_orientation('horizontal')
    assert defaults(s) == []
