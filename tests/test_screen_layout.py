"""Everything the slideshow writes over a picture, in every combination a
frame can be set to: portrait and landscape, the clock in each corner (or
off) at each size, and captions for places that are hard to lay out — a very
wide country, a very tall one, a tiny state, a long town name, no town, no
map. For each: nothing overlaps, nothing leaves the screen, the date is never
cut, the country code is never cut.

Each of these rules was broken once on a real frame ("24. Dezem…" next to
Russia, "Vereinigte Sta…"), so they are checked here for all combinations,
not for the one that happened to be looked at.
"""
import itertools

import pytest
from PIL import Image, ImageDraw

from frame.slideshow import NativeSlideshow, Caption

PANEL = (1920, 1200)                 # native framebuffer, as on the 10" panels

PLACES = {
    # name: (lat, lon, town)
    'russia': (55.03, 82.92, 'Nowosibirsk'),
    'usa': (39.8, -98.6, 'Puente de Piedra'),
    'chile': (-33.45, -70.67, 'Santiago'),            # very tall
    'indonesia': (-6.2, 106.8, 'Jakarta'),            # very wide, islands
    'norway': (69.65, 18.96, 'Tromsø'),
    'monaco': (43.7384, 7.4246, 'Monaco'),            # tiny
    'germany': (49.12, 10.86, 'Weißenburg i. Bay.'),
    'long-town': (53.22, -4.2, 'Llanfairpwllgwyngyllgogerychwyrndrobwllllantysiliogogogoch'),
    'no-town': (49.12, 10.86, ''),
}
DATES = ['30. September 2024', '24. Dezember 2025', '1. Mai 2023']
ORIENTATIONS = ['vertical', 'horizontal']
CLOCKS = [None] + list(itertools.product(['tl', 'tr', 'bl', 'br'], ['s', 'm', 'l']))


def _show(tmp_path, orientation, clock):
    cfg = 'setup_complete: true\nframe: {orientation: %s}\n' % orientation
    if clock:
        cfg += 'clock: {enabled: true, position: %s, size: %s}\n' % clock
    else:
        cfg += 'clock: {enabled: false}\n'
    p = tmp_path / 'config.yaml'
    p.write_text(cfg)
    s = NativeSlideshow(str(tmp_path), str(p))
    s.fb_w, s.fb_h, s.fb_bpp = PANEL[0], PANEL[1], 16
    return s


def _layers(s, cap):
    """(clock layer, caption layer, texts drawn for the caption) in the
    picture's own orientation."""
    vert = s._orientation() == 'vertical'
    size = (PANEL[1], PANEL[0]) if vert else PANEL
    cfg = s._clock_cfg()
    clock = Image.new('RGBA', size, (0, 0, 0, 0))
    if cfg['enabled']:
        s._draw_clock(clock, cfg)
    caption = Image.new('RGBA', size, (0, 0, 0, 0))
    drawn = []
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *a, **k):
        drawn.append(text)
        return real(self, xy, text, *a, **k)
    ImageDraw.ImageDraw.text = spy
    try:
        s._draw_caption(caption, cap, cfg)
    finally:
        ImageDraw.ImageDraw.text = real
    return clock, caption, drawn


def _overlap(a, b):
    return a and b and a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


@pytest.mark.parametrize('orientation', ORIENTATIONS)
@pytest.mark.parametrize('clock', CLOCKS, ids=lambda c: '%s-%s' % c if c else 'noclock')
def test_clock_and_caption_never_collide_and_stay_whole(tmp_path, orientation, clock):
    from frame import country_map
    s = _show(tmp_path, orientation, clock)
    problems = []
    for (name, (lat, lon, town)), date in itertools.product(PLACES.items(), DATES):
        code = country_map.country_code(lat, lon)
        cap = Caption(date, lat, lon, town, code)
        clock_l, cap_l, drawn = _layers(s, cap)
        cb, kb = cap_l.getbbox(), clock_l.getbbox()
        where = '%s / %s' % (name, date)
        if not cb:
            problems.append('%s: nothing drawn' % where)
            continue
        w, h = cap_l.size
        if cb[0] < 1 or cb[1] < 1 or cb[2] > w - 1 or cb[3] > h - 1:
            problems.append('%s: caption leaves the screen %s' % (where, cb))
        if _overlap(cb, kb):
            problems.append('%s: caption %s runs into the clock %s' % (where, cb, kb))
        dates = [t for t in drawn if any(ch.isdigit() for ch in t) and t.count('.') >= 1
                 and '·' not in t]
        if not dates or any('…' in t for t in dates):
            problems.append('%s: date cut or missing: %s' % (where, drawn))
        if code and not any(t.endswith(code) for t in drawn):
            problems.append('%s: country code %s missing: %s' % (where, code, drawn))
        if town and name != 'long-town' and not any(t.startswith(town) for t in drawn):
            problems.append('%s: town cut: %s' % (where, drawn))
    assert not problems, '\n'.join(problems)


@pytest.mark.parametrize('orientation', ORIENTATIONS)
def test_a_caption_without_a_map_is_one_whole_line(tmp_path, orientation):
    s = _show(tmp_path, orientation, ('br', 'l'))
    _, cap_l, drawn = _layers(s, Caption('Atlantik · 30. September 2024', None, None))
    assert cap_l.getbbox() and len(drawn) == 2               # text and its shadow
    assert all(t.endswith('2024') for t in drawn), drawn


@pytest.mark.parametrize('orientation', ORIENTATIONS)
def test_the_photo_and_video_paths_draw_the_same(tmp_path, orientation):
    """The photo (fb0) and the video (own plane) put clock and caption in the
    same place."""
    import numpy as np
    s = _show(tmp_path, orientation, ('br', 'm'))
    cap = Caption('24. Dezember 2025', 49.12, 10.86, 'Pfofeld', 'DE')
    s._caption_for_item = lambda item: cap
    s._caption_for = lambda raw: cap
    s._video_now = 'clip.mp4'
    ov, x, y = s._clock_overlay_image()
    raw = tmp_path / 'black.raw'
    raw.write_bytes(bytes(PANEL[0] * PANEL[1] * 2))
    out = []
    s._fb_write_bytes = out.append
    assert s._overlay_clock(str(raw))
    px = np.frombuffer(out[0], dtype='<u2').reshape(PANEL[1], PANEL[0])
    ys, xs = np.nonzero(px)
    # Within a few pixels: barely visible edge pixels round to black on fb0.
    assert abs(xs.min() - x) <= 3 and abs(ys.min() - y) <= 3
    assert abs(xs.max() + 1 - (x + ov.size[0])) <= 3
    assert abs(ys.max() + 1 - (y + ov.size[1])) <= 3


def test_the_clock_speaks_the_frame_language(tmp_path):
    import time
    for lang, want in (('de', ('Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So')),
                       ('en', ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'))):
        p = tmp_path / ('%s.yaml' % lang)
        p.write_text('frame: {language: %s}\nclock: {enabled: true, show_date: true}\n' % lang)
        s = NativeSlideshow(str(tmp_path), str(p))
        date = s._clock_lines(s._clock_cfg())[1]
        assert date.split(',')[0] == want[time.localtime().tm_wday], date
