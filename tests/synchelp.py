"""Run the real sync worker against a fake album, in the test's thread."""
from pathlib import Path

from frame import sync
from frame.database import PhotoDatabase


class FakeAlbum:
    """An Immich share as the sync sees it: the items, and downloads that
    write a small file (or fail)."""
    items = []
    fail = set()
    size = 1000
    downloads = []

    def __init__(self, share_url, passphrase=''):
        self.last_error = None

    def initialize_share(self):
        return True

    def get_all_items(self):
        return [dict(i) for i in FakeAlbum.items]

    def download_item(self, uuid, path):
        FakeAlbum.downloads.append(uuid)
        if uuid in FakeAlbum.fail:
            return False
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b'x' * FakeAlbum.size)
        return True


def video(name, filesize=1000, taken=1):
    return {'id': 'imm_' + name, 'filename': name + '.mp4', 'media_type': 'video',
            'filesize': filesize, 'time': taken}


def photo(name, filesize=1000, taken=1):
    return {'id': 'imm_' + name, 'filename': name + '.jpg', 'media_type': 'photo',
            'filesize': filesize, 'time': taken}


def run_worker(tmp_path, monkeypatch, items, allow_videos=True, full_power=True):
    FakeAlbum.items = items
    FakeAlbum.fail = set()
    FakeAlbum.downloads = []
    FakeAlbum.size = 1000
    monkeypatch.setattr(sync, 'ImmichClient', FakeAlbum)
    monkeypatch.setattr(sync, '_code_version', lambda: '')
    base = tmp_path / 'photos'
    config = {'immich': {'share_urls': ['https://immich.example/share/abc']},
              'photos': {'base_dir': str(base)},
              'frame': {'orientation': 'horizontal'}}
    s = sync.PhotoSyncer(config)

    def go():
        s._allow_videos, s._full_power, s._running = allow_videos, full_power, True
        s._stop_event.clear()
        s._sync_worker()
        return s
    s.go = go
    s.base = base
    return s


def rows(s):
    db = PhotoDatabase(str(s.base / 'state.db'))
    try:
        return {r['item_id']: dict(r) for r in
                db.conn.execute('SELECT * FROM photos').fetchall()}
    finally:
        db.close()
