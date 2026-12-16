"""Synology videos: shares that refuse originals, and the nightly redo.

- On a share that refuses the originals (error 804), every video failed at
  the download, three times, before the server's 720p version could be
  taken.
- The nightly redo fetched originals of several GB only for the conversion
  to reject them, and a download cut by the network made the 720p version
  final for good.
"""
from pathlib import Path

from frame import sync
from frame.clients.synology import SynologyPhotosClient
from frame.database import PhotoDatabase


def client(monkeypatch, original_ok, converted=True):
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')
    if converted:
        c._converted[7] = 'high'
    fetched = []

    def original(item_id, path):
        fetched.append('orig')
        if original_ok:
            Path(path).write_bytes(b'original')
        return original_ok

    def stream(item_id, quality, path):
        fetched.append(quality)
        Path(path).write_bytes(b'720p')
        return True
    monkeypatch.setattr(c, '_download_original', original)
    monkeypatch.setattr(c, '_download_stream', stream)
    return c, fetched


def test_a_refused_video_comes_as_the_servers_720p_version(monkeypatch, tmp_path):
    c, fetched = client(monkeypatch, original_ok=False)
    out = tmp_path / 'v.mp4'
    assert c.download_item(7, out)
    assert out.read_bytes() == b'720p' and fetched == ['orig', 'high']
    assert c.last_video_source == 'nas'          # redone should originals come
    assert c.video_originals_refused
    assert not c.originals_refused               # photos are not affected
    # The nightly redo asks for the original only.
    fetched.clear()
    assert not c.download_item(7, tmp_path / 'w.mp4', allow_converted=False)
    assert fetched == ['orig']


def test_a_refused_video_without_a_720p_version_still_fails(monkeypatch, tmp_path):
    c, fetched = client(monkeypatch, original_ok=False, converted=False)
    assert not c.download_item(7, tmp_path / 'v.mp4')


def test_a_handed_out_original_is_taken(monkeypatch, tmp_path):
    c, fetched = client(monkeypatch, original_ok=True)
    assert c.download_item(7, tmp_path / 'v.mp4')
    assert c.last_video_source == 'orig' and fetched == ['orig']


class FakeNas:
    """The share as _upgrade_videos sees it."""

    def __init__(self, fail_ids=(), refuse=False):
        self.fail_ids, self.refuse = set(fail_ids), refuse
        self.video_originals_refused = False
        self.asked = []

    def download_item(self, syn_id, path, allow_converted=True):
        assert allow_converted is False
        self.asked.append(syn_id)
        if self.refuse:
            self.video_originals_refused = True
            return False
        if syn_id in self.fail_ids:
            return False                      # the network
        Path(path).write_bytes(b'original')
        return True


def redo(tmp_path, monkeypatch, nas, convert_ok):
    MB = 1024 * 1024
    db = PhotoDatabase(str(tmp_path / 'state.db'))
    items = [  # id, size: newest first
        (1, 5000 * MB),        # beyond the 4 GB limit
        (2, 300 * MB),         # the download breaks off
        (3, 300 * MB),         # converts
    ]
    db.update_items([{'id': 'syn_%d' % i, 'filename': 'v%d.mp4' % i, 'media_type': 'video',
                      'filesize': size, 'time': 100 - i} for i, size in items])
    for i, _ in items:
        db.mark_processed('syn_%d' % i, 'syn_%d_v%d.mp4' % (i, i), None)
        db.set_video_source('syn_%d' % i, 'nas')
    monkeypatch.setattr(sync.PhotoSyncer, '_room_for', classmethod(lambda cls, *a: True))
    converted = []

    def convert(path, base, item_id, *a, **k):
        converted.append(item_id)
        return ('x.mp4', None) if convert_ok else None
    monkeypatch.setattr(sync, 'transcode_video_in_subprocess', convert)
    s = sync.PhotoSyncer({})
    tmp = tmp_path / 'dl'
    tmp.mkdir()
    s._upgrade_videos(db, tmp_path, tmp, 'horizontal',
                      {'syn_%d' % i: ('synology', 0) for i, _ in items}, [nas],
                      (1920, 1200), (1200, 1920), 40, 60, 4096, True)
    src = {r['item_id']: r['video_source'] for r in
           db.conn.execute('SELECT item_id, video_source FROM photos')}
    db.close()
    return src, converted


def test_the_redo_skips_originals_too_large_and_keeps_trying_after_a_broken_download(
        tmp_path, monkeypatch):
    nas = FakeNas(fail_ids={2})
    src, converted = redo(tmp_path, monkeypatch, nas, convert_ok=True)
    assert 1 not in nas.asked                    # 5 GB never fetched
    assert src['syn_1'] == 'nas'
    assert src['syn_2'] == 'nas'                 # next night again
    assert src['syn_3'] == 'orig' and converted == ['syn_3']


def test_only_a_failed_conversion_makes_the_720p_version_final(tmp_path, monkeypatch):
    nas = FakeNas(fail_ids={2})
    src, _ = redo(tmp_path, monkeypatch, nas, convert_ok=False)
    assert src['syn_2'] == 'nas' and src['syn_3'] == 'nas-final'


def test_a_share_that_refuses_originals_is_asked_once_a_night(tmp_path, monkeypatch):
    nas = FakeNas(refuse=True)
    src, converted = redo(tmp_path, monkeypatch, nas, convert_ok=True)
    assert nas.asked == [2] and converted == []
    assert set(src.values()) == {'nas'}
