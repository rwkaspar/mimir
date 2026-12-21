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
# 2026): out of the slideshow as soon as an album has a photo of its own on
# the frame, back once the last album is removed. They stay on the card, so
# they come back without WiFi. Until the first own photo (or with a link
# that does not work) they still fill the screen: the rc5 review found the
# setup screen staying up for good otherwise.

from frame import library


def defaults_on_card(s):
    return sorted(p.name for p in (s.base / 'horizontal').glob('default_*.jpg'))


def shown(s):
    return sorted(p.name for p in
                  library.visible((s.base / 'horizontal').glob('*.jpg'), s.base))


def own_photo(s, name='own.jpg'):
    (s.base / 'horizontal' / name).write_bytes(b'x')


def test_the_defaults_leave_with_the_first_own_photo(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': []}
    s.update_defaults()
    assert len(shown(s)) == 4

    s._config['immich'] = {'share_urls': [URL_A]}
    s.update_defaults()              # what saving an album does, before any sync
    assert len(shown(s)) == 4        # nothing of its own yet: still the defaults
    own_photo(s)
    assert shown(s) == ['own.jpg']
    assert len(defaults_on_card(s)) == 4
    assert [i['name'] for i in library.listing(s.base, 'horizontal')] == ['own.jpg']

    s._config['immich'] = {'share_urls': []}
    s.update_defaults()              # the last album removed: back they come
    assert len(shown(s)) == 5


def test_an_album_that_never_works_leaves_the_defaults_on_screen(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [photo('a')])
    s._restore_defaults(s.base)
    monkeypatch.setattr(FakeAlbum, 'initialize_share', lambda self: False)
    s.go()                           # album unreachable, nothing downloaded
    assert len(shown(s)) == 4 and len(defaults_on_card(s)) == 4


def test_real_photos_are_shown_without_the_defaults(frame):
    frame._restore_defaults(frame.base)
    assert shown(frame) == ['a.jpg', 'b.jpg']


def test_defaults_deleted_by_an_older_version_come_back(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': []}
    s.update_defaults()
    assert len(defaults_on_card(s)) == 4


def test_turning_the_frame_brings_no_defaults_back_beside_own_photos(
        tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    s._config['immich'] = {'share_urls': [URL_A]}
    monkeypatch.setattr(s, 'restart', lambda *a, **k: None)
    s.update_defaults()
    own_photo(s)
    s.switch_orientation('vertical')     # the old one; horizontal is current
    assert shown(s) == ['own.jpg']


# A listing that is short without an error (rc5 review): a Synology album
# read half-way when the Wi-Fi went, or an empty answer.

def test_a_listing_cut_short_removes_nothing(frame, monkeypatch):
    real = FakeAlbum.get_all_items

    def half(self):
        self.incomplete = True
        return real(self)[:1]
    monkeypatch.setattr(FakeAlbum, 'get_all_items', half)
    frame.go()
    assert files(frame) == ['a.jpg', 'b.jpg']
    assert any(e['album'] == 1 for e in frame.get_status()['album_errors'])


def test_a_much_shorter_album_is_believed_only_the_second_time(tmp_path, monkeypatch):
    names = ['p%02d' % i for i in range(30)]
    s = run_worker(tmp_path, monkeypatch, [photo(n) for n in names])
    s.go()
    on_frame(s, *names)
    FakeAlbum.items = [photo(n) for n in names[:5]]
    s.go()                           # 30 -> 5: a hiccup or a real clean-up?
    assert len(files(s)) == 30
    s.go()                           # 5 again: real
    assert files(s) == sorted(n + '.jpg' for n in names[:5])


def test_an_album_emptied_by_its_owner_is_emptied_on_the_frame_one_sync_later(frame):
    FakeAlbum.items = []
    frame.go()
    assert files(frame) == ['a.jpg', 'b.jpg']
    frame.go()
    assert files(frame) == []
    assert len(shown(frame)) == 4    # and the defaults are back on screen


def test_pictures_gone_from_the_card_are_fetched_again(frame):
    """18 Dec 2026, the real case: the wipe deleted the files but left their
    rows marked done. Every later sync said "0 new photos"; only videos,
    which were still waiting, came back."""
    for f in (frame.base / 'horizontal').glob('[!d]*.jpg'):
        f.unlink()
    FakeAlbum.downloads = []
    frame.go()
    assert sorted(FakeAlbum.downloads) == ['a', 'b']


def test_synology_says_when_its_listing_broke_off(monkeypatch):
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/x', '')
    pages = [{'list': [{'id': i, 'filename': 'p%d.jpg' % i, 'type': 'photo'}
                       for i in range(100)]}, None]
    monkeypatch.setattr(c, 'list_items', lambda offset=0, limit=100: pages.pop(0))
    items = c.get_all_items()
    assert len(items) == 100 and c.incomplete is True
