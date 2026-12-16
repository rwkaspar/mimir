"""A full card: visible on the phone, and the sync survives it.

13 Dec 2026: a 32 GB card filled up in the first night with originals. The
database could no longer be opened ("database or disk is full"); that
happened outside the sync's error handling, the sync thread died with its
"running" flag set, and no sync ran again until a restart. The phone page
showed nothing but "no new pictures".
"""
import sqlite3
from collections import namedtuple

import pytest

from frame import sync
from synchelp import FakeAlbum, photo, rows, run_worker, video

Usage = namedtuple('Usage', 'total used free')
MB = 1024 * 1024


@pytest.mark.parametrize('where, message', [
    ('open', 'database or disk is full'),
    ('forgive', 'database is locked'),
])
def test_a_database_that_cannot_be_written_ends_the_run_cleanly(
        tmp_path, monkeypatch, where, message):
    s = run_worker(tmp_path, monkeypatch, [photo('a')])
    real = sync.PhotoDatabase

    class Broken(real):
        def __init__(self, path):
            if where == 'open':
                raise sqlite3.OperationalError(message)
            super().__init__(path)

        def forgive_failures(self, version):
            raise sqlite3.OperationalError(message)
    monkeypatch.setattr(sync, 'PhotoDatabase', Broken)
    s.go()
    st = s.get_status()
    assert st['running'] is False and st['phase'] == 'error'
    assert message in st['error']
    assert st['card_full'] is (where == 'open')
    s.run_sync()                              # and the next one may run
    s._thread.join(10)
    assert s.get_status()['running'] is False


def test_items_that_do_not_fit_wait_and_the_phone_is_told(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [photo('a'), video('b', filesize=200 * MB)])
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 250 * MB))
    s.go()
    st = s.get_status()
    assert st['card_full'] is True and st['free_mb'] == 250
    assert FakeAlbum.downloads == []
    assert all(r['download_failed'] == 0 and not r['h_filename']
               for r in rows(s).values())          # waiting, not failed


def test_a_video_of_unknown_size_is_measured_once_it_is_here(tmp_path, monkeypatch):
    """Google and Amazon do not say how large a video is. Assumed 1 GB, every
    such video stayed away from a card with 1.5 GB free."""
    room = sync.PhotoSyncer._room_for
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 1700 * MB))
    assert room(tmp_path, 'video', None)
    assert room(tmp_path, 'video', 0)

    s = run_worker(tmp_path, monkeypatch, [video('big', filesize=0)])
    downloads = tmp_path / 'photos' / '.downloads'

    def usage(p):          # the download itself takes the room
        here = downloads.exists() and any(downloads.iterdir())
        return Usage(0, 0, (1000 if here else 1700) * MB)
    monkeypatch.setattr(sync.shutil, 'disk_usage', usage)
    converted = []
    monkeypatch.setattr(sync, 'transcode_video_in_subprocess',
                        lambda *a, **k: converted.append(a) or None)
    s.go()
    assert FakeAlbum.downloads == ['big'] and converted == []
    r = rows(s)['imm_big']
    assert r['download_failed'] == 0 and not r['h_filename']
    assert s.get_status()['card_full'] is True
    assert not downloads.exists() or not any(downloads.iterdir())


def test_room_on_the_card_shows_no_warning(tmp_path, monkeypatch):
    s = run_worker(tmp_path, monkeypatch, [])
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 9000 * MB))
    st = s.get_status()
    assert st['card_full'] is False and st['free_mb'] == 9000
