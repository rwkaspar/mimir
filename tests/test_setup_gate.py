"""The slideshow's first-run gate and the config merge used at first boot."""
import subprocess
import sys

import yaml

from frame import services
from frame.slideshow import NativeSlideshow


def show(tmp_path, text):
    p = tmp_path / 'config.yaml'
    p.write_text(text)
    return NativeSlideshow(str(tmp_path), str(p))


def test_setup_state(tmp_path):
    assert show(tmp_path, 'setup_complete: true\n')._setup_state() == 'complete'
    assert show(tmp_path, 'setup_complete: false\n')._setup_state() == 'incomplete'
    assert show(tmp_path, 'frame: {name: x}\n')._setup_state() == 'incomplete'


def test_a_torn_or_missing_config_never_triggers_setup(tmp_path):
    s = show(tmp_path, '')
    assert s._setup_state() == 'unknown' and s._setup_needed() is False
    s.config_path = str(tmp_path / 'missing.yaml')
    assert s._setup_needed() is False
    assert show(tmp_path, 'setup_complete: true\n')._setup_needed() is False
    assert show(tmp_path, 'setup_complete: false\n')._setup_needed() is True


def test_variant_and_display_service():
    assert services.variant({}) == 'lcd'
    assert services.variant({'variant': 'eink'}) == 'eink'
    assert services.display_service({}) == 'photo_frame_slideshow'
    assert services.display_service({'variant': 'eink'}) == 'photo_frame_eink'


def test_merge_config_deep_merges(tmp_path):
    cfg = tmp_path / 'c.yaml'
    over = tmp_path / 'o.yaml'
    cfg.write_text(yaml.dump({'variant': 'lcd', 'frame': {'name': 'a', 'orientation': 'horizontal'},
                              'photos': {'horizontal': {'width': 1920, 'height': 1200}}}))
    over.write_text(yaml.dump({'variant': 'eink', 'frame': {'name': 'kueche'},
                               'eink': {'driver': 'waveshare:epd7in3f'}}))
    r = subprocess.run([sys.executable, 'scripts/merge_config.py', str(cfg), str(over)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = yaml.safe_load(cfg.read_text())
    assert out['variant'] == 'eink'
    assert out['frame'] == {'name': 'kueche', 'orientation': 'horizontal'}
    assert out['eink']['driver'] == 'waveshare:epd7in3f'
    assert out['photos']['horizontal']['width'] == 1920


def test_sudo_refusal_is_reported_as_config_fault_not_as_dead_panel(monkeypatch, caplog):
    """`sudo: a password is required` used to be read as "panel unreachable"
    and sent everyone hunting for a flaky DDC bus."""
    import types
    from frame import energy

    def fake_run(cmd, **kw):
        assert cmd[:3] == ['sudo', '-n', 'ddcutil']      # never prompt
        return types.SimpleNamespace(stdout='', returncode=1,
                                     stderr='sudo: Ein Passwort ist notwendig\n')
    monkeypatch.setattr(energy.subprocess, 'run', fake_run)
    monkeypatch.setattr(energy.EnergySaveManager, '_sudo_warned', False)
    es = energy.EnergySaveManager()
    with caplog.at_level('ERROR'):
        assert es._display_is_on() is None
        assert es._display_is_on() is None
    msgs = [r.message for r in caplog.records if 'sudo refused' in r.message]
    assert len(msgs) == 1 and 'NOPASSWD' in msgs[0]


def test_clock_overlay_for_video(tmp_path):
    """Over video the clock is a cropped RGBA picture for its own DRM plane;
    the video pipeline itself stays untouched (zero-copy)."""
    for orient in ('horizontal', 'vertical'):
        s = show(tmp_path, 'setup_complete: true\nframe: {orientation: %s}\n'
                           'clock: {enabled: true, size: l, position: br}\n' % orient)
        im, x, y = s._clock_overlay_image()
        assert im.mode == 'RGBA' and im.getbbox() == (0, 0) + im.size
        assert x + im.size[0] <= s.fb_w and y + im.size[1] <= s.fb_h
        assert im.size[0] * im.size[1] < s.fb_w * s.fb_h / 8   # small, not a full frame
        assert s._video_pipeline_desc('/x/a.mp4').endswith(
            'v4l2h264dec ! kmssink force-modesetting=true')
        assert s._video_pipeline_desc('/x/a.mp4', 7).endswith(
            'kmssink force-modesetting=true fd=7')
    off = show(tmp_path, 'setup_complete: true\nclock: {enabled: false}\n')
    assert off._clock_overlay_image() is None
    assert off._VideoClock(off).fd is None        # clock off: card is never opened
    broken = show(tmp_path, 'setup_complete: true\nclock: {enabled: true}\n')
    broken._overlay_broken = True
    assert broken._VideoClock(broken).fd is None
    quiet = show(tmp_path, 'setup_complete: true\nclock: {enabled: true}\n')
    c = quiet._VideoClock(quiet, want=False)
    assert c.fd is None
    c.tick(None); c.draw(); c.close()             # no-ops without an fd


def test_drm_plane_pixels():
    """KMS wants B,G,R,A bytes with colour premultiplied by alpha."""
    from PIL import Image
    from frame.display import drm_plane
    im = Image.new('RGBA', (2, 1))
    im.putpixel((0, 0), (255, 128, 0, 255))
    im.putpixel((1, 0), (255, 255, 255, 128))
    assert drm_plane.premultiplied_bgra(im) == bytes(
        [0, 128, 255, 255, 128, 128, 128, 128])


def test_power_on_qr_after_every_start(tmp_path, monkeypatch):
    """`frame.remote_qr_on_boot`: the QR after every power-on, touchscreen or
    not (that is how another phone gets the token), unless 'never'."""
    class UI:
        @classmethod
        def touch_present(cls):
            return True
    for conf in ('', 'frame: {remote_qr_on_boot: auto}\n',
                 'frame: {remote_qr_on_boot: always}\n'):
        s = show(tmp_path, 'setup_complete: true\n' + conf)
        s._native_ui = UI
        assert s._boot_qr_wanted() is True, conf
    never = show(tmp_path, 'setup_complete: true\nframe: {remote_qr_on_boot: never}\n')
    never._native_ui = UI
    assert never._boot_qr_wanted() is False


def test_power_on_during_sleep_hours_shows_the_qr_until_sleep(tmp_path, monkeypatch):
    """Touchscreen or not: a frame switched on in its sleep hours shows the
    phone-remote QR for as long as the server keeps it awake."""
    import io
    import json
    import urllib.request
    from frame import setup_screen
    answer = {'boot_grace': 240, 'on_time': '07:00'}

    def fake_open(url, timeout=None):
        assert url.endswith('/schedule')
        return io.BytesIO(json.dumps(answer).encode())
    monkeypatch.setattr(urllib.request, 'urlopen', fake_open)
    s = show(tmp_path, 'setup_complete: true\n')
    assert s._sleep_due() == (240, '07:00')
    answer['boot_grace'] = 0
    assert s._sleep_due() is None                       # awake hours / grace over
    answer['boot_grace'] = 240
    never = show(tmp_path, 'setup_complete: true\nframe: {remote_qr_on_boot: never}\n')
    assert never._sleep_due() is None
    for lang, word in (('de', '07:00 Uhr'), ('en', 'at 07:00')):
        assert word in setup_screen.sleep_soon_text(lang, '07:00')
    img, _ = setup_screen.render(
        (1920, 1200), 'remote', [[True, False], [False, True]],
        {'ssid': 'Zuhause', 'after': setup_screen.sleep_soon_text('de', '07:00')},
        theme='dark', lang='de', touch=True, skippable=True)
    img.save(str(tmp_path / 'sleep_soon.png'))


def test_fb0_under_a_video_holds_the_next_photo_with_the_current_time(tmp_path, monkeypatch):
    """When a clip ends, fb0 shows through for a moment. It must then hold the
    photo that follows with the current time — not the photo from before the
    clip with the time of back then."""
    import time as _time
    s = show(tmp_path, 'clock: {enabled: true}\n')
    calls = []
    monkeypatch.setattr(s, '_write_fb', lambda raw: calls.append(('photo', raw)))
    monkeypatch.setattr(s, '_overlay_clock', lambda raw, cfg=None: calls.append(('clock', raw)))
    now = [_time.mktime((2026, 11, 23, 10, 15, 30, 0, 0, -1))]
    monkeypatch.setattr('frame.slideshow.time.localtime',
                        lambda *a: _time.gmtime(now[0]) if not a else _time.gmtime(*a))
    state = {}
    s._refresh_under_video('/tmp/next.raw', state)
    assert calls == [('photo', '/tmp/next.raw'), ('clock', '/tmp/next.raw')]
    s._refresh_under_video('/tmp/next.raw', state)        # same minute: nothing
    assert len(calls) == 2
    now[0] += 60                                          # minute rolls over
    s._refresh_under_video('/tmp/next.raw', state)
    assert calls[2:] == [('clock', '/tmp/next.raw')]
    calls.clear()
    s._refresh_under_video(None, {})                      # nothing to put there
    assert calls == []

    off = show(tmp_path, 'clock: {enabled: false}\n')
    monkeypatch.setattr(off, '_write_fb', lambda raw: calls.append(('photo', raw)))
    st = {}
    off._refresh_under_video('/tmp/next.raw', st)
    now[0] += 60
    off._refresh_under_video('/tmp/next.raw', st)
    assert calls == [('photo', '/tmp/next.raw')]          # once, no clock


def test_a_clip_the_decoder_refuses_is_retried_with_plain_colour_tags(tmp_path, monkeypatch):
    """A phone clip tagged BT.601 + BT.470BG primaries: v4l2h264dec refuses to
    link ("not-linked") although it decodes fine once labelled plain BT.601.
    On the frame this also switched the clock off for all later videos."""
    import sys
    import types
    monkeypatch.setitem(sys.modules, 'gi', types.ModuleType('gi'))
    s = show(tmp_path, 'setup_complete: true\nclock: {enabled: true}\n')
    plain = s._video_pipeline_desc('/x/a.mp4')
    fixed = s._video_pipeline_desc('/x/a.mp4', 7, fix_color=True)
    assert 'capssetter' not in plain
    assert 'h264parse ! capssetter replace=false caps="video/x-h264,colorimetry=(string)bt601" ! v4l2h264dec' in fixed
    assert fixed.endswith('fd=7')
    calls = []

    def fake_play(path, overlay=True, under=None, fix_color=False):
        calls.append((overlay, fix_color))
        s._video_err = '' if fix_color else 'Internal data stream error. streaming stopped, reason not-linked (-1)'
        return fix_color
    monkeypatch.setattr(s, '_play_video_gi', fake_play)
    s._play_video('/x/a.mp4')
    assert calls == [(True, False), (True, True)]
    assert s._overlay_broken is False, 'the clock must stay on for later videos'
    calls.clear()
    s._play_video('/x/a.mp4')                 # remembered: no failed first try
    assert calls == [(True, True)]
    calls.clear()
    s._play_video('/x/b.mp4')                 # another clip starts untouched
    assert calls[0] == (True, False)


def test_a_new_photo_goes_up_together_with_its_clock(tmp_path, monkeypatch):
    """Seen on the frame: the photo changed and the clock popped in a moment
    later. Photo and clock must reach the screen in a single write."""
    s = show(tmp_path, 'clock: {enabled: true}\n')
    raw = tmp_path / 'p.raw'
    raw.write_bytes(b'\x00' * (s.fb_w * s.fb_h * 2))
    writes = []
    monkeypatch.setattr(s, '_fb_write_file', lambda p: writes.append('file'))
    monkeypatch.setattr(s, '_fb_write_bytes', lambda b: writes.append('bytes'))
    s._put_photo(str(raw))
    assert writes == ['bytes'] and s._cur_fb_raw == str(raw)

    off = show(tmp_path, 'clock: {enabled: false}\n')
    del writes[:]
    monkeypatch.setattr(off, '_fb_write_file', lambda p: writes.append('file'))
    monkeypatch.setattr(off, '_fb_write_bytes', lambda b: writes.append('bytes'))
    off._put_photo(str(raw))
    assert writes == ['file'] and off._cur_fb_raw == str(raw)


def test_a_tap_pages_through_the_pictures(tmp_path, monkeypatch):
    """Right half of the screen: next picture now. Left half: the one before."""
    s = show(tmp_path, 'setup_complete: true\n')
    monkeypatch.setattr(s, '_is_video', lambda p: p.endswith('.mp4'))
    monkeypatch.setattr(s, '_is_hidden', lambda p: False)
    items = ['a.jpg', 'b.jpg', 'clip.mp4', 'c.jpg']
    assert s._step(items, -1) == 0                 # no tap: one after the other
    s._shown_i = 0
    assert s._step(items, 0) == 1
    s._shown_i = 1
    s._nav = 1                                     # tap right
    assert s._step(items, 1) == 2 and s._nav == 0
    s._shown_i = 3                                 # c.jpg is up
    s._nav = -1                                    # tap left: back over the clip
    assert s._step(items, 3) == 1
    s._shown_i = 0
    s._nav = -1                                    # nothing before the first
    assert s._step(items, 0) == 0
    assert s._step(items, 3) is None               # end of the round


def test_a_tap_ends_the_wait_for_the_current_picture(tmp_path):
    import time as _time
    s = show(tmp_path, 'setup_complete: true\n')
    s._nav = 1
    t = _time.time()
    s._wait_photo(30, None)
    assert _time.time() - t < 2


# --------------------------------------------------------------------------
# Caption: when and where a picture was taken
# --------------------------------------------------------------------------

def _album_db(tmp_path, place='Lissabon, Portugal', gps=None):
    from frame.database import PhotoDatabase
    import calendar
    db = PhotoDatabase(str(tmp_path / 'state.db'))
    item = {'id': 'syn_1', 'filename': 'a.jpg',
            'time': calendar.timegm((2024, 7, 12, 23, 30, 0))}
    if place:
        item['place'] = place
    if gps:
        item['lat'], item['lon'] = gps
    db.update_items([item])
    db.mark_processed('syn_1', 'syn_1_a.jpg', 'syn_1_a.jpg')
    return db


def test_caption_says_where_and_when_the_picture_was_taken(tmp_path):
    _album_db(tmp_path).close()
    s = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    s._raw_item['/x/a.raw'] = str(tmp_path / 'vertical' / 'syn_1_a.jpg')
    assert s._caption_for('/x/a.raw').text == 'Lissabon, Portugal \u00b7 12. Juli 2024'
    en = show(tmp_path, 'frame: {language: en}\nphoto_info: {date: true}\n')
    en._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    assert en._caption_for('/x/a.raw').text == '12 July 2024'
    only_place = show(tmp_path, 'photo_info: {place: true}\n')
    only_place._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    assert only_place._caption_for('/x/a.raw').text == 'Lissabon, Portugal'


def test_no_caption_unless_switched_on_or_when_nothing_is_known(tmp_path):
    _album_db(tmp_path).close()
    off = show(tmp_path, 'setup_complete: true\n')
    off._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    assert off._caption_for('/x/a.raw') is None
    on = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    on._raw_item['/x/b.raw'] = 'my_own_upload.jpg'       # not from an album
    assert on._caption_for('/x/b.raw') is None
    assert on._caption_for('/x/unknown.raw') is None


def test_a_listing_without_place_keeps_the_place_already_known(tmp_path):
    db = _album_db(tmp_path)
    db.update_items([{'id': 'syn_1', 'filename': 'a.jpg', 'time': 0}])
    row = db.conn.execute('SELECT taken_time, place FROM photos').fetchone()
    assert row['place'] == 'Lissabon, Portugal' and row['taken_time'] > 0


def test_caption_goes_up_with_the_photo_also_without_a_clock(tmp_path, monkeypatch):
    _album_db(tmp_path).close()
    s = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    raw = tmp_path / 'p.raw'
    raw.write_bytes(b'\x00' * (s.fb_w * s.fb_h * 2))
    s._raw_item[str(raw)] = 'syn_1_a.jpg'
    writes = []
    monkeypatch.setattr(s, '_fb_write_file', lambda p: writes.append('file'))
    monkeypatch.setattr(s, '_fb_write_bytes', lambda b: writes.append(b))
    s._put_photo(str(raw))
    assert len(writes) == 1 and writes[0] != 'file'
    assert any(writes[0])                      # something was drawn on black


def test_synology_place_from_its_address():
    from frame.clients.synology import SynologyPhotosClient as C
    assert C._place({'city': 'Lissabon', 'country': 'Portugal', 'state': 'x'}) == 'Lissabon, Portugal'
    assert C._place({'city': '', 'village': 'Hallstatt', 'country': 'Österreich'}) == 'Hallstatt, Österreich'
    assert C._place({'country': 'Island'}) == 'Island'
    assert C._place({'city': 'Monaco', 'country': 'Monaco'}) == 'Monaco'
    assert C._place(None) == '' and C._place({}) == ''


# --------------------------------------------------------------------------
# Every picture once before any comes again
# --------------------------------------------------------------------------

def _pictures(tmp_path, n=6):
    d = tmp_path / 'horizontal'
    d.mkdir(exist_ok=True)
    return [str(d / ('p%d.jpg' % i)) for i in range(n)]


def test_a_round_shows_every_picture_once_across_restarts(tmp_path):
    items = _pictures(tmp_path)
    seen = []
    for _ in range(3):                         # three "days", two shown each
        s = show(tmp_path, 'setup_complete: true\n')
        todo = s._round_order(items)
        assert not set(todo) & set(seen)       # nothing that was shown already
        for p in todo[:2]:
            s._mark_shown(p)
            seen.append(p)
        s.stop()                               # sleep / reboot: list is saved
    assert sorted(seen) == sorted(items)
    s = show(tmp_path, 'setup_complete: true\n')
    assert sorted(s._round_order(items)) == sorted(items)     # new round


def test_new_pictures_join_the_running_round_and_deleted_ones_are_forgotten(tmp_path):
    items = _pictures(tmp_path, 3)
    s = show(tmp_path, 'setup_complete: true\n')
    s._mark_shown(items[0])
    new = items[1:] + [items[0].replace('p0', 'new')]         # p0 deleted, one new
    assert sorted(s._round_order(new)) == sorted(new)
    assert 'p0.jpg' not in s._shown_names


def test_the_shown_list_survives_a_power_cut_within_a_few_pictures(tmp_path):
    items = _pictures(tmp_path, 30)
    s = show(tmp_path, 'setup_complete: true\n')
    for p in items[:25]:
        s._mark_shown(p)                       # no stop(): the plug is pulled
    again = show(tmp_path, 'setup_complete: true\n')
    assert len(again._round_order(items)) <= 10 + 5



# --------------------------------------------------------------------------
# The place as a small map of the country with a dot
# --------------------------------------------------------------------------

def test_the_place_is_a_map_of_the_country_with_a_dot(tmp_path):
    _album_db(tmp_path, place='Hamburg, Deutschland', gps=(53.55, 9.99)).close()
    s = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    s._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    cap = s._caption_for('/x/a.raw')
    assert cap.text == '12. Juli 2024'            # no place name next to the map
    assert cap.title == 'Hamburg'                 # the town over the date; the map shows the country
    assert cap.code == 'DE'                       # and the country's code beside it
    assert (cap.lat, cap.lon) == (53.55, 9.99)
    img = s._map_image(cap.lat, cap.lon, 100)
    assert img.mode == 'RGBA' and img.height <= 100 and img.width <= 180
    # The dot sits where Hamburg is: in the upper part of Germany.
    reds = [(x, y) for y in range(img.height) for x in range(img.width)
            if img.getpixel((x, y))[0] > 200 and img.getpixel((x, y))[1] < 110]
    ys = [y for _, y in reds]
    assert reds and sum(ys) / len(ys) < img.height * 0.4


def test_where_no_map_can_be_drawn_the_place_is_written(tmp_path):
    _album_db(tmp_path, place='Atlantik', gps=(35.0, -40.0)).close()   # open sea
    s = show(tmp_path, 'photo_info: {place: true}\n')
    s._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    cap = s._caption_for('/x/a.raw')
    assert cap.text == 'Atlantik' and cap.lat is None and cap.title == ''


def test_countries_are_found_and_shown_without_their_far_territories():
    from frame import country_map as cm
    assert cm.country_name(52.52, 13.40) == 'Deutschland'
    assert cm.country_name(38.72, -9.14, 'en') == 'Portugal'
    assert cm.country_name(43.7384, 7.4246) == 'Monaco'            # a tiny state
    assert cm.country_name(-29.3, 28.2, 'en') == 'Lesotho'         # inside South Africa
    assert cm.country_name(54.18, 7.89) == 'Deutschland'           # Heligoland, off the coast
    assert cm.locate(35.0, -40.0) is None
    hit = cm.locate(48.86, 2.35)                                    # Paris
    xs = [x for r in cm._shape(*hit) for x, _ in r]
    assert min(xs) > -10                                            # not French Guiana
    ny = [x for r in cm._shape(*cm.locate(40.71, -74.0)) for x, _ in r]
    assert min(ny) > -130                                           # not Alaska
    cph = cm._shape(*cm.locate(55.68, 12.57))                       # Copenhagen
    assert any(min(x for x, _ in r) < 9 for r in cph)               # Jutland too


def test_caption_and_map_go_on_the_plane_over_a_video(tmp_path):
    _album_db(tmp_path, gps=(53.55, 9.99)).close()
    s = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    assert s._clock_overlay_image() is None                  # no clip, no clock
    s._video_now = str(tmp_path / 'vertical' / 'syn_1_a.jpg')
    ov = s._clock_overlay_image()
    assert ov is not None and ov[0].mode == 'RGBA'


def test_synology_keeps_the_gps_position():
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {'success': True, 'data': {'list': [
                {'id': 1, 'filename': 'a.jpg', 'type': 'photo',
                 'additional': {'gps': {'latitude': 53.55, 'longitude': 9.99}}},
                {'id': 2, 'filename': 'b.jpg', 'type': 'photo',
                 'additional': {'gps': {'latitude': 0, 'longitude': 0}}}]}}
    c.session.post = lambda *a, **k: R()
    items = {i['id']: i for i in c.get_all_items()}
    assert (items[1]['lat'], items[1]['lon']) == (53.55, 9.99)
    assert 'lat' not in items[2]



def test_a_long_date_beside_a_wide_country_and_a_large_clock_stays_whole(tmp_path, monkeypatch):
    """Seen on the frame: "24. Dezem…" next to Russia with the clock large."""
    from PIL import Image
    from frame.slideshow import Caption
    for pos in ('br', 'bl'):
        s = show(tmp_path, 'clock: {enabled: true, position: %s, size: l}\n' % pos)
        drawn = []
        import PIL.ImageDraw as ID
        real = ID.ImageDraw.text

        def spy(self, xy, text, *a, **k):
            drawn.append(text)
            return real(self, xy, text, *a, **k)
        monkeypatch.setattr(ID.ImageDraw, 'text', spy)
        im = Image.new('RGB', (1200, 1920))
        cfg = s._clock_cfg()
        s._draw_caption(im, Caption('24. Dezember 2025', 61.5, 105.3, 'Nowosibirsk'), cfg)
        monkeypatch.setattr(ID.ImageDraw, 'text', real)
        assert drawn and all('\u2026' not in t for t in drawn), drawn
        assert set(drawn) - {'Nowosibirsk'} <= {'24. Dezember 2025', '24. Dez. 2025'}
        assert 'Nowosibirsk' in drawn


def test_only_the_town_goes_above_the_date(tmp_path):
    _album_db(tmp_path, place='Germany', gps=(53.55, 9.99)).close()   # no town known
    s = show(tmp_path, 'photo_info: {date: true, place: true}\n')
    s._raw_item['/x/a.raw'] = 'syn_1_a.jpg'
    cap = s._caption_for('/x/a.raw')
    assert cap.title == '' and cap.code == 'DE' and cap.text == '12. Juli 2024'
    from frame import country_map as cm
    assert cm.country_name(39.9, 116.4) == 'China'           # not "Volksrepublik China"
    assert cm.country_code(9.93, -84.08) == 'CR'
    assert cm.country_code(42.66, 21.17) == 'XK'            # Kosovo
    assert cm.country_code(35.0, -40.0) == ''                # open sea


# --------------------------------------------------------------------------
# Touch: tap, swipe, hold in the corner
# --------------------------------------------------------------------------

def _touch(reader, points, t0=100.0, dt=0.05):
    """Feed a finger down at points[0], moving through the rest, then up —
    in the order this panel sends it (BTN_TOUCH before the position)."""
    from frame import native_ui as nu
    sx, sy = nu.TOUCH_XMAX / reader.w, nu.TOUCH_YMAX / reader.h
    t = t0
    reader._event(nu.EV_KEY, nu.BTN_TOUCH, 1, t)
    for x, y in points:
        reader._event(nu.EV_ABS, nu.ABS_X, int(x * sx), t)
        reader._event(nu.EV_ABS, nu.ABS_Y, int(y * sy), t)
        reader._event(nu.EV_SYN, 0, 0, t)
        reader._tick(t)
        t += dt
    reader._event(nu.EV_KEY, nu.BTN_TOUCH, 0, t)
    reader._event(nu.EV_SYN, 0, 0, t)


def test_touch_tells_a_tap_from_a_swipe():
    from frame import native_ui as nu
    got = []
    r = nu.TouchReader(1000, 1600, on_tap=lambda x, y: got.append(('tap', x, y)),
                       on_swipe=lambda d: got.append(('swipe', d)),
                       on_hot_corner=lambda: got.append(('hot',)))
    _touch(r, [(800, 900), (804, 902)])
    assert got[-1][0] == 'tap' and abs(got[-1][1] - 804) < 3
    _touch(r, [(800, 900), (600, 920), (300, 930)])
    assert got[-1] == ('swipe', -1)                      # finger moved left
    _touch(r, [(200, 900), (700, 880)])
    assert got[-1] == ('swipe', 1)
    n = len(got)
    _touch(r, [(500, 300), (520, 1200)])                 # up/down: no page turn
    assert all(g[0] != 'swipe' for g in got[n:])
    # Hold in the top-right corner opens the menu, as before.
    _touch(r, [(950, 50)] * 40)
    assert ('hot',) in got
    # A swipe that merely ends in the corner and rests there does not.
    got.clear()
    _touch(r, [(300, 60)] + [(950, 50)] * 40)
    assert ('hot',) not in got


def test_without_a_swipe_handler_a_swipe_is_a_tap():
    from frame import native_ui as nu
    got = []
    r = nu.TouchReader(1000, 1600, on_tap=lambda x, y: got.append((x, y)))
    _touch(r, [(200, 900), (700, 880)])
    assert len(got) == 1


# --------------------------------------------------------------------------
# Paging speed: fast render, overlay only where it draws, the picture before kept
# --------------------------------------------------------------------------

def _frame_show(tmp_path, text=''):
    s = show(tmp_path, 'setup_complete: true\nframe: {orientation: vertical}\n' + text)
    s.fb_w, s.fb_h, s.fb_bpp = 320, 200, 16          # native landscape panel
    return s


def _test_picture(path, size=(200, 320)):
    from PIL import Image, ImageDraw
    im = Image.new('RGB', size, (30, 60, 90))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, size[0] // 2, size[1] // 3), fill=(220, 40, 40))   # top left red
    d.rectangle((size[0] // 2, size[1] * 2 // 3, size[0], size[1]), fill=(40, 200, 60))
    im.save(path, quality=95)
    return path


def test_a_picture_at_screen_size_takes_the_fast_way_and_looks_the_same(tmp_path):
    import shutil
    import numpy as np
    s = _frame_show(tmp_path)
    src = _test_picture(str(tmp_path / 'p.jpg'))
    assert s._render_exact(src, str(tmp_path / 'fast.raw'), 200, 320, True)
    assert not s._render_exact(_test_picture(str(tmp_path / 'q.jpg'), (300, 300)),
                               str(tmp_path / 'x.raw'), 200, 320, True)
    if not shutil.which('ffmpeg'):
        return
    import subprocess
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', src, '-vf',
                    'transpose=2,format=rgb565le', '-frames:v', '1', '-f', 'rawvideo',
                    str(tmp_path / 'slow.raw')], check=True)

    def rgb(p):
        a = np.fromfile(p, dtype='<u2').astype(int).reshape(200, 320)
        return np.dstack([(a >> 11) << 3, ((a >> 5) & 63) << 2, (a & 31) << 3])
    diff = np.abs(rgb(tmp_path / 'fast.raw') - rgb(tmp_path / 'slow.raw'))
    assert diff.mean() < 4, diff.mean()                # same picture, same way up


def test_the_clock_is_blended_only_where_it_draws(tmp_path):
    import numpy as np
    from PIL import Image
    s = _frame_show(tmp_path, 'clock: {enabled: true, position: br, size: l}\n')
    src = _test_picture(str(tmp_path / 'p.jpg'))
    raw = str(tmp_path / 'p.raw')
    assert s._render_photo(src, raw)
    out = []
    s._fb_write_bytes = out.append
    assert s._overlay_clock(raw)
    new = np.frombuffer(out[0], dtype='<u2').reshape(200, 320)
    base = np.fromfile(raw, dtype='<u2').reshape(200, 320)
    # The reference: the whole picture unpacked, turned, drawn on, turned back.
    a = base.astype(np.uint32)
    im = Image.fromarray(np.dstack([((a >> 11) & 31) << 3, ((a >> 5) & 63) << 2,
                                    (a & 31) << 3]).astype('uint8'), 'RGB')
    im = im.rotate(-90, expand=True)
    s._draw_clock(im, s._clock_cfg())
    ref = np.asarray(s._pack565(im.rotate(90, expand=True)))
    changed = new != base
    assert changed.any()
    # Bottom right of the portrait picture is, turned 90° CCW into the
    # landscape panel memory, its top right.
    ys, xs = np.nonzero(changed)
    assert xs.min() > 160 and ys.max() < 100
    def chan(v):
        v = v.astype(int)
        return np.dstack([v >> 11, (v >> 5) & 63, v & 31])
    # The same picture; only a few antialiased edge pixels differ a little.
    assert (np.abs(chan(new) - chan(ref)) > 2).any(axis=2).mean() < 0.005


def test_paging_back_reuses_the_picture_before(tmp_path, monkeypatch):
    s = _frame_show(tmp_path)
    items = [str(tmp_path / ('p%d.jpg' % i)) for i in range(5)]
    rendered, put = [], []

    def fake_render(src, dst):
        rendered.append(src)
        s._raw_item[dst] = src
        open(dst, 'wb').write(src.encode())
        return True
    # Swipe sequence while each picture is up: next, next, back, back, next.
    navs = [1, 1, -1, -1, 1, 0, 0, 0]

    def fake_wait(seconds, raw):
        put.append(open(raw).read())
        if not navs:
            s._stop.set()
            return
        s._nav = navs.pop(0)
    bufs = {}
    monkeypatch.setattr(s, '_render_photo', fake_render)
    monkeypatch.setattr(s, '_put_photo', lambda raw: None)
    monkeypatch.setattr(s, '_wait_photo', fake_wait)
    monkeypatch.setattr(s, '_playlist', lambda: list(items))
    monkeypatch.setattr(s, '_is_video', lambda p: False)
    for name in ('_start_touch', '_boot_splash', '_watch_wifi_hint', '_mark_shown'):
        monkeypatch.setattr(s, name, lambda *a: None)
    monkeypatch.setattr(s, '_setup_needed', lambda: False)
    import frame.slideshow as fs
    monkeypatch.setattr(fs, 'os', fs.os)
    real_open = open
    monkeypatch.setattr('builtins.open', lambda p, *a, **k: real_open(
        str(tmp_path / os_path_base(p)) if str(p).startswith('/tmp/slideshow_') else p, *a, **k))
    s.run()
    shown = [p.rsplit('/', 1)[1] for p in put]
    assert shown[:6] == ['p0.jpg', 'p1.jpg', 'p2.jpg', 'p1.jpg', 'p0.jpg', 'p1.jpg'], shown
    # p1 came back from its buffer; only p0 had to be drawn again (two back).
    assert rendered.count('%s' % items[1]) == 1, rendered


def os_path_base(p):
    import os
    return os.path.basename(str(p))


# Videos without black (22 Dec 2026): with only videos the screen went black
# between all of them, and each clip's clock popped in late.

def test_between_two_clips_the_screen_holds_the_next_ones_first_picture(
        tmp_path, monkeypatch):
    import time as _t
    s = show(tmp_path, 'setup_complete: true\n')
    items = ['/v/a.mp4', '/v/b.mp4', '/v/c.mp4']
    posters, put, played = [], [], []

    def fake_poster(video, dst):
        posters.append(video)
        s._raw_item[dst] = video
        return True

    def fake_play(item, under=None):
        if callable(under):
            end = _t.time() + 2
            while under() is None and _t.time() < end:
                _t.sleep(0.01)
            under = s._raw_item.get(under())
        played.append((item, under))
        if len(played) == 3:
            s._stop.set()
    monkeypatch.setattr(s, '_render_poster', fake_poster)
    monkeypatch.setattr(s, '_put_photo', lambda raw: put.append(s._raw_item.get(raw)))
    monkeypatch.setattr(s, '_play_video', fake_play)
    monkeypatch.setattr(s, '_playlist', lambda: list(items))
    for name in ('_start_touch', '_boot_splash', '_watch_wifi_hint', '_mark_shown'):
        monkeypatch.setattr(s, name, lambda *a: None)
    monkeypatch.setattr(s, '_setup_needed', lambda: False)
    s.run()
    assert put == ['/v/a.mp4']                  # the first clip's picture first
    assert played == [('/v/a.mp4', '/v/b.mp4'), ('/v/b.mp4', '/v/c.mp4'),
                      ('/v/c.mp4', None)]



def test_the_power_on_qr_survives_the_clock_jump_of_the_first_time_sync(tmp_path, monkeypatch):
    """27.12.: the frame came up with its saved clock 23 minutes behind; the
    time sync jumped it forward three seconds after the QR went up, and the QR
    vanished at once. The QR's minute must be measured on a clock that does not
    jump."""
    import time as _time
    from frame import setup_screen
    s = show(tmp_path, 'setup_complete: true\n')

    class Canvas:
        w, h, img = 800, 1280, None

        def flush(self):
            pass

    class UI:
        canvas = Canvas()

        def api_get(self, path):
            if path == '/api/wifi/status':
                return {'mode': 'client', 'ssid': 'Zuhause'}
            if path == '/api/access':
                return {'urls': ['http://192.168.1.2:8080/remote?token=t']}
            return {'modules': [[True]]}

    class Native:
        @staticmethod
        def touch_present():
            return False

        @staticmethod
        def _q(text):
            return text

        @staticmethod
        def _hit(box, x, y):
            return False

    real_time = _time.time
    drawn = []

    def render(*a, **k):
        drawn.append(_time.monotonic())
        # The first time sync lands right after the QR is up.
        monkeypatch.setattr(_time, 'time', lambda: real_time() + 23 * 60)
        return None, {}
    monkeypatch.setattr(setup_screen, 'render', render)
    monkeypatch.setattr(NativeSlideshow, 'REMOTE_QR_SECONDS', 0.8)
    s._native_ui, s._ui = Native, UI()
    start = _time.monotonic()
    s._run_setup('remote')
    assert drawn, "the QR was never drawn"
    assert _time.monotonic() - start >= 0.7
