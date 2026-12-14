"""What the family in front of the frame noticed (December 2026):

- "the pictures keep repeating": a third of the photos were series taken
  seconds apart; shuffled one by one, the same scene came back all day
- "a picture before the clip and again after it": two clips in a row showed
  the photo that follows them in the short gap between the clips
- clips had no place, although the phone recorded one
- the clips in the album server's 720p version looked soft; long clips were
  left out instead of shown in part

and how a frame converts a 4K phone clip without running out of memory.
"""
import calendar
import os
import shutil
import subprocess

import pytest

from frame.slideshow import NativeSlideshow


def show(tmp_path, text='setup_complete: true\n'):
    p = tmp_path / 'config.yaml'
    p.write_text(text)
    return NativeSlideshow(str(tmp_path), str(p))


def _db(tmp_path, items):
    """items: (item_id, out_name, media_type, taken, extra dict)"""
    from frame.database import PhotoDatabase
    db = PhotoDatabase(str(tmp_path / 'state.db'))
    rows = []
    for iid, name, mt, taken, extra in items:
        row = {'id': iid, 'filename': name, 'time': taken, 'media_type': mt}
        row.update(extra)
        rows.append(row)
    db.update_items(rows)
    for iid, name, *_ in items:
        db.mark_processed(iid, name, name)
    return db


# --------------------------------------------------------------------------
# Series count as one moment

def test_a_series_is_one_moment_and_comes_once_a_round(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    t0 = calendar.timegm((2025, 8, 1, 12, 0, 0))
    items = []
    for k in range(10):                       # ten shots, 3 s apart
        items.append(('s%d' % k, 'series_%d.jpg' % k, 'photo', t0 + 3 * k, {}))
    for k in range(5):                        # five single pictures, hours apart
        items.append(('p%d' % k, 'single_%d.jpg' % k, 'photo', t0 + 3600 * (k + 1), {}))
    _db(tmp_path, items).close()
    paths = [str(d / name) for _, name, *_ in items]
    s = show(tmp_path)
    todo = s._round_order(paths)
    assert len(todo) == 6                     # the series once, the five singles
    assert sum(os.path.basename(p).startswith('series') for p in todo) == 1
    for p in todo:
        s._mark_shown(p)
    s.stop()
    again = show(tmp_path)._round_order(paths)  # everything seen: a new round
    assert len(again) == 6


def test_pictures_without_a_known_time_each_stand_alone(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    paths = [str(d / ('p%d.jpg' % i)) for i in range(7)]
    assert sorted(show(tmp_path)._round_order(paths)) == sorted(paths)


def test_two_clips_never_follow_each_other_while_there_are_photos(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    photos = [str(d / ('p%d.jpg' % i)) for i in range(12)]
    clips = [str(d / ('v%d.mp4' % i)) for i in range(10)]
    s = show(tmp_path)
    for _ in range(30):
        todo = s._round_order(photos + clips)
        assert sorted(todo) == sorted(photos + clips)
        assert not any(a.endswith('.mp4') and b.endswith('.mp4')
                       for a, b in zip(todo, todo[1:])), todo


# --------------------------------------------------------------------------
# Where a clip was taken

def _clip_with_location(path, location=None, seconds=1, size='320x240'):
    cmd = ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
           '-i', 'testsrc2=size=%s:rate=30' % size, '-t', str(seconds),
           '-c:v', 'libx264', '-pix_fmt', 'yuv420p']
    if location:
        cmd += ['-metadata', 'location=%s' % location]
    subprocess.run(cmd + [str(path)], check=True)


needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')


@needs_ffmpeg
def test_a_clip_gets_its_place_from_the_file_and_the_town_from_a_photo_nearby(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    t = calendar.timegm((2026, 11, 15, 10, 42, 0))
    _clip_with_location(d / 'syn_9_v.mp4', '+49.1204+010.8637/')
    _db(tmp_path, [
        ('syn_9', 'syn_9_v.mp4', 'video', t, {}),
        # A photo a few hundred metres away, months earlier: its town counts.
        ('syn_1', 'syn_1_a.jpg', 'photo', t - 9e6,
         {'place': 'Pfofeld, Deutschland', 'lat': 49.118, 'lon': 10.862}),
        # Far away at the same time: not taken for the town.
        ('syn_2', 'syn_2_b.jpg', 'photo', t,
         {'place': 'Lissabon, Portugal', 'lat': 38.72, 'lon': -9.14}),
    ]).close()
    s = show(tmp_path, 'setup_complete: true\nphoto_info: {date: true, place: true}\n')
    cap = s._caption_for_item(str(d / 'syn_9_v.mp4'))
    assert cap and abs(cap.lat - 49.1204) < 1e-3 and abs(cap.lon - 10.8637) < 1e-3
    assert cap.title == 'Pfofeld' and cap.code == 'DE'
    assert '2026' in cap.text


@needs_ffmpeg
def test_a_clip_without_a_position_takes_the_one_of_a_photo_from_then(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    t = calendar.timegm((2025, 8, 29, 14, 14, 0))
    _clip_with_location(d / 'syn_9_v.mp4')
    _db(tmp_path, [
        ('syn_9', 'syn_9_v.mp4', 'video', t, {}),
        ('syn_1', 'syn_1_a.jpg', 'photo', t + 300,
         {'place': 'Erlangen, Deutschland', 'lat': 49.59, 'lon': 11.0}),
        ('syn_2', 'syn_2_b.jpg', 'photo', t + 4 * 3600,       # hours later: no
         {'place': 'Lissabon, Portugal', 'lat': 38.72, 'lon': -9.14}),
    ]).close()
    s = show(tmp_path, 'setup_complete: true\nphoto_info: {date: true, place: true}\n')
    cap = s._caption_for_item(str(d / 'syn_9_v.mp4'))
    assert cap.title == 'Erlangen' and cap.code == 'DE'


@needs_ffmpeg
def test_a_clip_with_nothing_known_nearby_keeps_just_its_date(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    t = calendar.timegm((2025, 8, 29, 14, 14, 0))
    _clip_with_location(d / 'syn_9_v.mp4')
    _db(tmp_path, [('syn_9', 'syn_9_v.mp4', 'video', t, {})]).close()
    s = show(tmp_path, 'setup_complete: true\nphoto_info: {date: true, place: true}\n')
    cap = s._caption_for_item(str(d / 'syn_9_v.mp4'))
    assert cap.lat is None and '2025' in cap.text


# --------------------------------------------------------------------------
# Converting: the original, cut to a minute, lean enough for a Pi Zero

@pytest.fixture
def zero(monkeypatch):
    """Convert as a Pi Zero 2 W would (415 MB, four cores, at night)."""
    from frame import hardware
    monkeypatch.setattr(hardware, 'total_memory_mb', lambda: 415)
    monkeypatch.setattr(hardware, 'cpu_count', lambda: 4)


@needs_ffmpeg
def test_a_zero_never_decodes_frame_threaded_and_keeps_the_encoder_lean(zero, monkeypatch, tmp_path):
    from frame import video
    hw = video.transcode_profile(full_power=True)
    assert hw['threads'] == 4 and hw['thread_type'] == 'slice' and hw['x264_lean']
    calls = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        if cmd and cmd[0] == 'ffmpeg' and '-thread_type' in cmd:
            calls.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(video.subprocess, 'run', spy)
    src = tmp_path / 'in' / 'clip.mp4'
    src.parent.mkdir()
    _clip_with_location(src, '+49.1204+010.8637/', seconds=3, size='2560x1440')
    res = video.transcode_video(src, tmp_path, 'syn_5', 'clip.mp4',
                                (1920, 1200), (1200, 1920), 40,
                                orientations=('vertical',), max_duration=2,
                                full_power=True)
    assert res == (None, 'syn_5_clip.mp4')
    assert len(calls) == 2                                  # pre-scale, final
    for cmd in calls:
        i = cmd.index('-i')
        assert cmd[i - 4:i] == ['-thread_type', 'slice', '-threads', '4']
        assert cmd[cmd.index('-t') + 1] == '2'              # cut to the limit
    assert 'zerolatency' in calls[0]
    assert 'sliced-threads=1' in calls[1][calls[1].index('-x264-params') + 1]
    out = tmp_path / 'vertical' / 'syn_5_clip.mp4'
    assert not list((tmp_path / 'vertical').glob('*.part'))
    probe = video.probe_video(out)
    assert (probe['width'], probe['height']) == (1920, 1200)   # turned, full size
    assert 1.5 < probe['duration'] < 2.6
    tags = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                           'format_tags=location', '-of', 'default=nw=1:nk=1',
                           str(out)], capture_output=True, text=True).stdout
    assert tags.startswith('+49.1204+010.8637')             # the place survives


@needs_ffmpeg
def test_a_failed_conversion_leaves_the_old_clip_in_place(zero, monkeypatch, tmp_path):
    from frame import video
    src = tmp_path / 'in' / 'clip.mp4'
    src.parent.mkdir()
    _clip_with_location(src, seconds=1, size='640x360')
    old = tmp_path / 'vertical' / 'syn_5_clip.mp4'
    old.parent.mkdir()
    old.write_bytes(b'the 720p version')
    real = subprocess.run

    def killed(cmd, *a, **k):
        if cmd and cmd[0] == 'ffmpeg':
            out = cmd[-1]
            with open(out, 'wb') as f:
                f.write(b'half')
            return subprocess.CompletedProcess(cmd, -9, '', '')
        return real(cmd, *a, **k)
    monkeypatch.setattr(video.subprocess, 'run', killed)
    assert video.transcode_video(src, tmp_path, 'syn_5', 'clip.mp4',
                                 (1920, 1200), (1200, 1920), 40,
                                 orientations=('vertical',)) is None
    assert old.read_bytes() == b'the 720p version'
    assert not list(old.parent.glob('*.part'))


def test_long_clips_are_cut_not_left_out_and_old_limits_count_as_unset():
    from frame import video
    import inspect
    sig = inspect.signature(video.transcode_video).parameters
    assert sig['max_duration'].default == 60
    src = open(os.path.join(os.path.dirname(video.__file__), 'sync.py')).read()
    assert "if video_max_duration == 120:" in src
    assert "if video_max_filesize_mb == 100:" in src


def test_work_time_follows_the_frames_to_decode(zero):
    from frame.video import work_seconds
    clip_4k60 = {'duration': 151, 'fps': 59.8, 'width': 3840, 'height': 2160}
    clip_hd30 = {'duration': 20, 'fps': 30, 'width': 1920, 'height': 1080}
    # Only the first minute is converted; at ~1.7 pictures a second on a Zero.
    assert 3600 <= work_seconds(clip_4k60, 60) <= 4500
    assert work_seconds(clip_hd30, 60) < 1000


# --------------------------------------------------------------------------
# The album server's 720p version: only as a way out, and redone later

def _video(id_, mb, w, h, convs):
    return {'id': id_, 'filename': 'v%d.mp4' % id_, 'type': 'video',
            'filesize': mb * 1024 * 1024,
            'additional': {'resolution': {'width': w, 'height': h},
                           'video_convert': [
                               {'quality': q, 'metadata': {'video_codec': 'h264'}}
                               for q in convs]}}


def test_synology_takes_the_original_and_keeps_the_720p_version_as_a_way_out():
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')
    q = c._converted_quality
    assert q(_video(1, 292, 2160, 3840, ['high'])) == ''           # 4K HEVC
    assert q(_video(2, 1133, 3840, 2160, ['high'])) == ''          # 1.1 GB
    assert q(_video(3, 5000, 3840, 2160, ['high'])) == 'high'      # beyond the card
    assert c._has_converted(_video(1, 292, 2160, 3840, ['high']))
    assert not c._has_converted(_video(5, 292, 2160, 3840, []))


def test_clips_from_the_720p_days_are_listed_for_redoing(tmp_path):
    import time
    d = tmp_path / 'vertical'
    d.mkdir()
    db = _db(tmp_path, [
        ('syn_1', 'syn_1_a.mp4', 'video', 100, {}),    # from before: original
        ('syn_2', 'syn_2_b.mp4', 'video', 300, {}),    # 720p days, no source kept
        ('syn_3', 'syn_3_c.mp4', 'video', 200, {}),    # marked 'nas'
        ('syn_4', 'syn_4_d.mp4', 'video', 400, {}),    # redone already
        ('syn_5', 'syn_5_e.mp4', 'video', 500, {}),    # original failed
        ('syn_6', 'syn_6_f.jpg', 'photo', 600, {}),
    ])
    since = time.time() - 3600
    for name in ('syn_1_a.mp4', 'syn_2_b.mp4', 'syn_3_c.mp4', 'syn_4_d.mp4',
                 'syn_5_e.mp4', 'syn_6_f.jpg'):
        (d / name).write_bytes(b'x')
    os.utime(d / 'syn_1_a.mp4', (since - 86400, since - 86400))
    db.set_video_source('syn_3', 'nas')
    db.set_video_source('syn_4', 'orig')
    db.set_video_source('syn_5', 'nas-final')
    todo = db.get_video_upgrades('vertical', tmp_path, since)
    assert [r['item_id'] for r in todo] == ['syn_2', 'syn_3']    # newest first


# --------------------------------------------------------------------------
# The card: 600 clips filled a 32 GB card, and the night ended in
# "database or disk is full" (13 Dec 2026)

def test_a_zero_keeps_a_converted_minute_small(zero):
    from frame.hardware import transcode_profile
    hw = transcode_profile(full_power=True)
    assert hw['maxrate_k'] * 60 / 8 / 1000 < 40          # MB a minute


@needs_ffmpeg
def test_a_clip_converted_whole_is_cut_to_a_minute_without_converting(tmp_path):
    from frame import video
    clip = tmp_path / 'syn_7_long.mp4'
    _clip_with_location(clip, '+49.1204+010.8637/', seconds=5)
    assert video.trim_clip(clip, 2) is not None
    probe = video.probe_video(clip)
    assert probe['duration'] < 3
    assert not list(tmp_path.glob('*.part'))
    tags = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                           'format_tags=location', '-of', 'default=nw=1:nk=1',
                           str(clip)], capture_output=True, text=True).stdout
    assert tags.startswith('+49.1204+010.8637')
    assert video.trim_clip(clip, 2) is None                # short enough now


def test_items_that_do_not_fit_wait_instead_of_filling_the_card(monkeypatch, tmp_path):
    from collections import namedtuple
    from frame import sync
    Usage = namedtuple('Usage', 'total used free')
    MB = 1024 * 1024
    cls = next(c for c in vars(sync).values()
               if isinstance(c, type) and hasattr(c, '_room_for'))
    room = cls._room_for
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 476 * MB))
    assert room(tmp_path, 'photo', 5 * MB)
    assert not room(tmp_path, 'video', 300 * MB)       # the night of 13 Dec
    assert not room(tmp_path, 'video', None)
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 3000 * MB))
    assert room(tmp_path, 'video', 900 * MB)
    assert not room(tmp_path, 'video', 2500 * MB)
    monkeypatch.setattr(sync.shutil, 'disk_usage', lambda p: Usage(0, 0, 200 * MB))
    assert not room(tmp_path, 'photo', 5 * MB)
