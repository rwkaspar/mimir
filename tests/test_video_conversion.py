"""Converting a clip, and what happens when the frame wakes in the middle.

Seen on the frames (Dec 2026):
- on wake the energy manager killed ffmpeg; the conversion then ran the clip
  again with one thread and again as letterbox, with the slideshow back on
  the screen, and the sync counted the clip as failed (three wakes during
  one clip shelved it for good)
- when the time was up the parent killed its child, but ffmpeg (the child's
  child) went on converting for nobody
- a 60 fps phone clip made a near-lossless 60 fps intermediate
- iPhone clips lost their place: the phone wrote only Apple's own key
- cutting old long clips gave them a new file time, and the nightly redo took
  them for the album server's 720p clips and fetched them again whole
"""
import os
import shutil
import signal
import subprocess
import threading
import time

import pytest

from synchelp import rows, run_worker, video
from test_moments_and_clips import _clip_with_location

needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')


@pytest.fixture
def pi4(monkeypatch):
    """A Pi 4: frame-threaded, several threads, no pre-scale pass."""
    from frame import hardware
    monkeypatch.setattr(hardware, 'total_memory_mb', lambda: 4096)
    monkeypatch.setattr(hardware, 'cpu_count', lambda: 4)


@pytest.fixture
def zero(monkeypatch):
    from frame import hardware
    monkeypatch.setattr(hardware, 'total_memory_mb', lambda: 415)
    monkeypatch.setattr(hardware, 'cpu_count', lambda: 4)


def passes_after(monkeypatch, tmp_path, first):
    """Convert a landscape clip for a portrait frame (blur-fill); the first
    final pass ends as `first` says. Returns the final passes run."""
    from frame import video as v
    src = tmp_path / 'in' / 'clip.mp4'
    src.parent.mkdir()
    _clip_with_location(src, seconds=1, size='640x360')
    passes = []
    real = subprocess.run

    def fake(cmd, *a, **k):
        if cmd and cmd[0] == 'ffmpeg':
            passes.append(cmd)
            if len(passes) == 1:
                if first == 'timeout':
                    raise subprocess.TimeoutExpired(cmd, 1)
                return subprocess.CompletedProcess(cmd, first, '', 'boom')
        return real(cmd, *a, **k)
    monkeypatch.setattr(v.subprocess, 'run', fake)
    v.transcode_video(src, tmp_path, 'syn_5', 'clip.mp4', (1920, 1200), (1200, 1920),
                      40, orientations=('vertical',), full_power=True)
    return [('threads=1' if c[c.index('-threads') + 1] == '1' else 'threads=n',
             'letterbox' if 'pad=' in ' '.join(c) else 'blur') for c in passes]


@needs_ffmpeg
@pytest.mark.parametrize('first, then', [
    # Out of time: one thread is slower, a letterbox decodes the same pictures.
    ('timeout', []),
    # Someone stopped it (SIGTERM): no other pass.
    (-signal.SIGTERM, []),
    # SIGKILL is also the out-of-memory killer: the leanest pass, once.
    (-signal.SIGKILL, [('threads=n', 'letterbox')]),
    # ffmpeg gave up by itself (e.g. out of memory): one thread first.
    (1, [('threads=1', 'blur')]),
])
def test_which_failure_gets_another_pass(pi4, monkeypatch, tmp_path, first, then):
    done = passes_after(monkeypatch, tmp_path, first)
    assert done[0] == ('threads=n', 'blur')
    assert done[1:] == then


def _alive(pid):
    try:
        with open('/proc/%d/stat' % pid) as f:
            return f.read().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return False


def _converting_forever(monkeypatch, tmp_path):
    """A child that starts a long 'ffmpeg' (sleep) and waits for it."""
    from frame import video as v
    pid_file = tmp_path / 'grandchild.pid'

    def slow(*a, **k):
        p = subprocess.Popen(['sleep', '300'])
        pid_file.write_text(str(p.pid))
        p.wait()
        return None
    monkeypatch.setattr(v, 'transcode_video', slow)
    monkeypatch.setattr(v, 'probe_video', lambda p: {'duration': 1, 'fps': 1,
                                                     'width': 10, 'height': 10})
    src = tmp_path / 'clip.mp4'
    src.write_bytes(b'x')
    return v, src, pid_file


def _wait_for(pid_file):
    deadline = time.time() + 10
    while time.time() < deadline and not pid_file.exists():
        time.sleep(0.05)
    time.sleep(0.1)
    return int(pid_file.read_text())


def test_when_the_time_is_up_ffmpeg_dies_with_the_conversion(monkeypatch, tmp_path):
    v, src, pid_file = _converting_forever(monkeypatch, tmp_path)
    monkeypatch.setattr(v, 'work_seconds', lambda probe, d: 0)
    monkeypatch.setattr(v, 'SUBPROCESS_SLACK_S', 2)
    t0 = time.time()
    assert v.transcode_video_in_subprocess(src, tmp_path, 'x', 'clip.mp4', (1920, 1200),
                                           (1200, 1920), 40, ('horizontal',)) is None
    assert time.time() - t0 < 10
    pid = _wait_for(pid_file)
    time.sleep(0.2)
    assert not _alive(pid)


def test_waking_ends_the_conversion_within_a_second(monkeypatch, tmp_path):
    v, src, pid_file = _converting_forever(monkeypatch, tmp_path)
    stop = threading.Event()
    out = []
    th = threading.Thread(target=lambda: out.append(v.transcode_video_in_subprocess(
        src, tmp_path, 'x', 'clip.mp4', (1920, 1200), (1200, 1920), 40,
        ('horizontal',), stop_event=stop)))
    th.start()
    pid = _wait_for(pid_file)
    t0 = time.time()
    stop.set()
    th.join(10)
    assert not th.is_alive() and out == [None]
    assert time.time() - t0 < 3
    time.sleep(0.2)
    assert not _alive(pid)


def test_the_time_allowed_covers_every_pass_the_child_may_run():
    from frame import video as v
    import inspect
    src = inspect.getsource(v.transcode_video_in_subprocess)
    # pre-scale once + three final passes per orientation
    assert 'work * (1 + 3 * len(orientations))' in src


def test_a_wake_during_a_clip_does_not_count_against_it(monkeypatch, tmp_path):
    from frame import sync
    s = run_worker(tmp_path, monkeypatch, [video('a', taken=2), video('b', taken=1)])
    seen = []

    def woken(path, base, item_id, name, *a, stop_event=None, **k):
        seen.append(name)
        stop_event.set()                    # the frame wakes during the clip
        return None
    monkeypatch.setattr(sync, 'transcode_video_in_subprocess', woken)
    s.go()
    assert len(seen) == 1                   # and the sync ends there
    assert all(r['download_failed'] == 0 for r in rows(s).values())
    assert s.get_status()['running'] is False


@needs_ffmpeg
def test_the_pre_scale_pass_caps_the_frame_rate(zero, monkeypatch, tmp_path):
    from frame import video as v
    src = tmp_path / 'in' / 'clip.mp4'
    src.parent.mkdir()
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=2560x1440:rate=60', '-t', '1', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', str(src)], check=True)
    calls = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        if cmd and cmd[0] == 'ffmpeg':
            calls.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(v.subprocess, 'run', spy)
    assert v.transcode_video(src, tmp_path, 'syn_5', 'clip.mp4', (1920, 1200),
                             (1200, 1920), 40, orientations=('horizontal',),
                             full_power=True)
    pre = calls[0]
    assert 'zerolatency' in pre and pre[pre.index('-r') + 1] == '30'


@needs_ffmpeg
def test_an_iphone_clip_keeps_its_place(pi4, tmp_path):
    from frame import video as v
    from frame.slideshow import NativeSlideshow
    src = tmp_path / 'in' / 'IMG_0001.mov'
    src.parent.mkdir()
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=320x240:rate=30', '-t', '1', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', '-movflags', 'use_metadata_tags',
                    '-metadata', 'com.apple.quicktime.location.ISO6709=+49.1204+010.8637+000.000/',
                    str(src)], check=True)
    # Not converted: the slideshow reads Apple's key itself.
    lat, lon = NativeSlideshow._file_location(str(src))
    assert abs(lat - 49.1204) < 1e-3 and abs(lon - 10.8637) < 1e-3
    assert v.probe_video(src)['location'].startswith('+49.1204+010.8637')
    assert v.transcode_video(src, tmp_path, 'syn_5', 'IMG_0001.mov', (1920, 1200),
                             (1200, 1920), 40, orientations=('horizontal',),
                             full_power=True)
    out = tmp_path / 'horizontal' / 'syn_5_IMG_0001.mp4'
    tag = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format_tags=location',
                          '-of', 'default=nw=1:nk=1', str(out)],
                         capture_output=True, text=True).stdout
    assert tag.startswith('+49.1204+010.8637')
    assert NativeSlideshow._file_location(str(out))[0] == pytest.approx(49.1204, abs=1e-3)


@needs_ffmpeg
def test_a_cut_clip_keeps_its_file_time_and_is_looked_at_once(monkeypatch, tmp_path):
    from frame import sync, video as v
    d = tmp_path / 'horizontal'
    d.mkdir()
    long_clip, short_clip = d / 'syn_1_long.mp4', d / 'syn_2_short.mp4'
    _clip_with_location(long_clip, seconds=5)
    _clip_with_location(short_clip, seconds=2)
    old = 1_790_000_000                     # before the 720p days
    for f in (long_clip, short_clip):
        os.utime(f, (old, old))
    monkeypatch.setattr(sync.PhotoSyncer, 'TRIM_CHECK_MB', 0)
    probed = []
    real = v.trim_clip

    def counting(path, max_duration):
        probed.append(path.name)
        return real(path, max_duration)
    monkeypatch.setattr(sync, 'trim_clip', counting)
    s = sync.PhotoSyncer({})
    assert s._trim_long_clips(tmp_path, 'horizontal', 2) > 0
    assert v.probe_video(long_clip)['duration'] < 3
    assert long_clip.stat().st_mtime == old            # not a "720p days" clip
    assert sorted(probed) == ['syn_1_long.mp4', 'syn_2_short.mp4']
    probed.clear()
    s._trim_long_clips(tmp_path, 'horizontal', 2)
    assert probed == []                                # known: not probed again
    _clip_with_location(short_clip, seconds=4)         # replaced by a new clip
    s._trim_long_clips(tmp_path, 'horizontal', 2)
    assert probed == ['syn_2_short.mp4']


# Colour tags (22 Dec 2026): the Pi's decoder turned 3 of 4 clips on a frame
# down at first ("not-linked") — they kept the phone's HDR/BT.2020 or
# full-range BT.601 tags. Each refusal was a failed start and an extra black
# gap before the clip.

def _hdr_clip(path, size='320x240'):
    path.parent.mkdir(exist_ok=True)
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    f'testsrc2=size={size}:rate=30', '-t', '1', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', '-color_primaries', 'bt2020',
                    '-color_trc', 'arib-std-b67', '-colorspace', 'bt2020nc',
                    str(path)], check=True)
    return path


@needs_ffmpeg
def test_a_converted_clip_gets_the_standard_colour_tags(pi4, tmp_path):
    from frame import video as v
    src = _hdr_clip(tmp_path / 'in' / 'PXL_1.mp4')
    assert not v.colour_ok(v.colour_tags(src))
    assert v.transcode_video(src, tmp_path, 'syn_7', 'PXL_1.mp4', (1920, 1200),
                             (1200, 1920), 40, orientations=('horizontal',),
                             full_power=True)
    out = next((tmp_path / 'horizontal').glob('*.mp4'))
    assert v.colour_tags(out) == {'color_range': 'tv', 'color_space': 'bt709',
                                  'color_primaries': 'bt709', 'color_transfer': 'bt709'}


def test_every_filter_graph_relabels_the_pictures_themselves():
    """25 Dec 2026: ffmpeg 7.1 on the frame took primaries and transfer for the
    H.264 stream from the decoded frames, so -color_primaries/-color_trc did
    not reach it: 2023 Android clips (BT.470BG/BT.601) came out BT.709 in the
    container, 5/6 in the stream, and the Pi decoder refused 19 of 26 plays.
    Every graph (cover, letterbox, blur fill; turned or not) ends with the
    relabel, after setsar."""
    from frame import video as v
    for src, tgt in (((1920, 1080), (1920, 1200)), ((1080, 1920), (1920, 1200))):
        for blur in (True, False):
            for rot in (True, False):
                f = v._build_filter(*src, *tgt, 40, blur_fill=blur, post_rotate=rot)
                assert f.endswith(',setsar=1' + v.COLOUR_TAIL), f


@needs_ffmpeg
def test_a_bt601_phone_clip_comes_out_bt709_in_the_pictures_too(pi4, tmp_path):
    from frame import video as v
    src = tmp_path / 'in' / 'VID_2023.mp4'
    src.parent.mkdir()
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=320x240:rate=30', '-t', '1',
                    '-vf', 'setparams=color_primaries=bt470bg:color_trc=smpte170m:colorspace=bt470bg',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-color_primaries', 'bt470bg',
                    '-color_trc', 'smpte170m', '-colorspace', 'bt470bg', str(src)], check=True)
    assert v.transcode_video(src, tmp_path, 'syn_9', 'VID_2023.mp4', (1920, 1200),
                             (1200, 1920), 40, orientations=('horizontal',),
                             full_power=True)
    out = next((tmp_path / 'horizontal').glob('*.mp4'))
    frame = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                            '-read_intervals', '%+#1', '-show_entries',
                            'frame=color_primaries,color_transfer', '-of', 'csv=p=0',
                            str(out)], capture_output=True, text=True).stdout.split()[0]
    assert frame.strip(',') == 'bt709,bt709'


@needs_ffmpeg
def test_an_old_clip_is_retagged_without_converting_it(tmp_path):
    from frame import video as v
    clip = _hdr_clip(tmp_path / 'horizontal' / 'syn_8_PXL.mp4')
    os.utime(clip, (1_700_000_000, 1_700_000_000))
    frames = v.probe_video(clip)['duration']
    assert v.retag_clip(clip) is True
    assert v.colour_ok(v.colour_tags(clip))
    assert v.probe_video(clip)['duration'] == pytest.approx(frames, abs=0.05)
    assert int(clip.stat().st_mtime) == 1_700_000_000   # the nightly redo goes by it
    assert v.retag_clip(clip) is False                  # nothing more to do
    assert not list(clip.parent.glob('*.part'))


@needs_ffmpeg
def test_the_night_retags_each_clip_once(tmp_path, monkeypatch):
    import threading
    import types
    from frame import sync as s
    _hdr_clip(tmp_path / 'vertical' / 'a.mp4')
    _hdr_clip(tmp_path / 'vertical' / 'b.mp4')
    me = types.SimpleNamespace(_stop_event=threading.Event(),
                               COLOUR_CHECKED_FILE=s.PhotoSyncer.COLOUR_CHECKED_FILE)
    assert s.PhotoSyncer._retag_clips(me, tmp_path, 'vertical') == 2
    looked = []
    monkeypatch.setattr(s, 'retag_clip', lambda f: looked.append(f) or False)
    assert s.PhotoSyncer._retag_clips(me, tmp_path, 'vertical') == 0
    assert looked == []                     # remembered: not probed again
