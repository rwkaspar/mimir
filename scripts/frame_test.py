#!/usr/bin/env python3
"""The whole check of a frame, run ON the frame after every deploy:

    python3 digital_photo_frame/scripts/frame_test.py
    scripts/test.sh --frame frame@<address>       (from a laptop: suite + this)

First the health check (scripts/frame_check.py: services, pages, sudo
rules, schedule, journal, power). Then what the person in front of the
frame sees and does, with the frame's own pictures, CPU and memory:

  - a picture is ready to show in time (render, clock and caption)
  - captions of pictures with GPS data carry the map and the country code
  - tap, swipe and the hold in the corner are told apart
  - the clock and caption plane for videos can be drawn
  - enough memory is left beside the running slideshow

Read-only like frame_check: it never writes the screen, the config or the
photo store; its scratch files live in /tmp and are removed again.
Exit code 0 = all passed, 1 = at least one FAIL.
"""
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import time

REPO = os.environ.get('MIMIR_REPO') or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

SCRATCH = '/tmp/mimir_frame_test.raw'
SAMPLE = 6
# Time budgets on a Pi Zero 2 W next to the running slideshow (measured
# 0.4 s render, 0.45 s overlay; a swipe should answer within a second).
RENDER_BUDGET_S = 1.2
OVERLAY_BUDGET_S = 1.0
MIN_FREE_MB = 60

results = []


def report(ok, title, detail=''):
    results.append(ok)
    mark = {True: ' ok ', False: 'FAIL', None: 'note'}[ok]
    print('[%s] %s%s' % (mark, title, (' — ' + detail) if detail else ''))


def slideshow():
    from frame.slideshow import NativeSlideshow
    cfg = os.path.join(REPO, 'config_frame.yaml')
    if not os.path.exists(cfg):
        cfg = os.path.join(REPO, 'config.yaml')
    s = NativeSlideshow(photos_dir(cfg), cfg)
    s._fb_write_bytes = lambda data: None          # never touch the screen
    s._fb_write_file = lambda path: None
    return s


def photos_dir(cfg_path):
    try:
        import yaml
        with open(cfg_path) as f:
            cfg = yaml.safe_load(f) or {}
        return (cfg.get('photos', {}) or {}).get('photos_dir') or '/srv/frame/photos'
    except Exception:
        return '/srv/frame/photos'


def pictures(s):
    d = os.path.join(s.photos_dir, s._orientation())
    try:
        return sorted(os.path.join(d, f) for f in os.listdir(d)
                      if f.lower().endswith(('.jpg', '.jpeg', '.png')))
    except OSError:
        return []


def check_render_speed(s, pics):
    if not pics:
        report(None, 'no pictures on the frame yet — render speed not measured')
        return
    random.seed(time.time())
    sample = random.sample(pics, min(SAMPLE, len(pics)))
    s._render_photo(sample[0], SCRATCH)            # imports and fonts once
    s._overlay_clock(SCRATCH)
    render, overlay, failed = [], [], []
    for p in sample:
        t = time.time()
        if not s._render_photo(p, SCRATCH):
            failed.append(os.path.basename(p))
            continue
        render.append(time.time() - t)
        t = time.time()
        s._overlay_clock(SCRATCH)
        overlay.append(time.time() - t)
    if failed:
        report(False, 'pictures render', 'failed: %s' % ', '.join(failed))
    if render:
        r, o = statistics.median(render), statistics.median(overlay)
        report(r <= RENDER_BUDGET_S, 'a picture is prepared in time',
               'median %.2f s (budget %.1f s) over %d' % (r, RENDER_BUDGET_S, len(render)))
        report(o <= OVERLAY_BUDGET_S, 'clock and caption are drawn in time',
               'median %.2f s (budget %.1f s)' % (o, OVERLAY_BUDGET_S))


def check_captions(s):
    info = s._info_cfg()
    db = os.path.join(s.photos_dir, 'state.db')
    if not os.path.exists(db):
        report(None, 'no album database — captions not checked')
        return
    conn = sqlite3.connect('file:%s?mode=ro' % db, uri=True, timeout=5)
    try:
        rows = conn.execute(
            "SELECT h_filename, v_filename, place FROM photos WHERE lat IS NOT NULL "
            "AND (h_filename IS NOT NULL OR v_filename IS NOT NULL) "
            "ORDER BY RANDOM() LIMIT 20").fetchall()
    except sqlite3.OperationalError as e:
        report(False, 'album database has the place columns', str(e))
        return
    finally:
        conn.close()
    if not rows:
        report(None, 'no pictures with GPS data — map captions not checked')
        return
    s._info_cfg = lambda: {'date': True, 'place': True}   # check, whatever is set
    s._captions.clear()
    no_map, no_code = [], []
    for h, v, place in rows:
        name = v if s._orientation() == 'vertical' and v else (h or v)
        cap = s._caption_for_item(os.path.join(s.photos_dir, s._orientation(), name))
        if not cap or cap.lat is None:
            no_map.append(name)
        elif not cap.code:
            no_code.append(name)
        elif s._map_image(cap.lat, cap.lon, 120) is None:
            no_map.append(name)
    report(not no_map, 'pictures with GPS data get the country map',
           '%d of %d' % (len(rows) - len(no_map), len(rows))
           + (' — none for %s' % ', '.join(no_map[:3]) if no_map else ''))
    report(None if no_code else True, 'country code beside the town',
           'missing for %d (no code for that country)' % len(no_code) if no_code else
           'set for all %d' % len(rows))
    shown = 'date %s, place %s' % ('on' if info['date'] else 'off',
                                   'on' if info['place'] else 'off')
    report(None, 'caption settings on this frame', shown)


def check_touch():
    from frame import native_ui as nu
    got = []
    r = nu.TouchReader(1000, 1600, on_tap=lambda x, y: got.append('tap'),
                       on_swipe=lambda d: got.append('swipe%+d' % d),
                       on_hot_corner=lambda: got.append('hot'))
    sx, sy = nu.TOUCH_XMAX / r.w, nu.TOUCH_YMAX / r.h

    def finger(points, t=100.0):
        r._event(nu.EV_KEY, nu.BTN_TOUCH, 1, t)
        for x, y in points:
            r._event(nu.EV_ABS, nu.ABS_X, int(x * sx), t)
            r._event(nu.EV_ABS, nu.ABS_Y, int(y * sy), t)
            r._event(nu.EV_SYN, 0, 0, t)
            r._tick(t)
            t += 0.05
        r._event(nu.EV_KEY, nu.BTN_TOUCH, 0, t)
    finger([(800, 900)])
    finger([(800, 900), (300, 920)])
    finger([(200, 900), (700, 900)])
    finger([(950, 50)] * 40)
    report(got == ['tap', 'swipe-1', 'swipe+1', 'hot'],
           'tap, swipe left/right and the corner hold are told apart', ' '.join(got))
    try:
        with open('/proc/bus/input/devices') as f:
            has = 'touchscreen' in f.read().lower()
    except OSError:
        has = False
    report(None, 'touch panel %s' % ('present' if has else 'not reported by the kernel'),
           '' if has else 'fine for a frame without touch')


def check_video_plane(s, pics):
    vids = [p for p in os.listdir(os.path.join(s.photos_dir, s._orientation()))
            if p.lower().endswith('.mp4')] if pics else []
    if not vids:
        report(None, 'no videos — clock plane over video not checked')
        return
    s._video_now = os.path.join(s.photos_dir, s._orientation(), vids[0])
    cfg = s._clock_cfg()
    ov = s._clock_overlay_image()
    s._video_now = None
    if not cfg['enabled'] and not s._info_cfg()['date'] and not s._info_cfg()['place']:
        report(None, 'clock and caption off — nothing to draw over videos')
    else:
        report(ov is not None, 'clock/caption over videos can be drawn',
               '%dx%d at %d,%d' % (ov[0].width, ov[0].height, ov[1], ov[2]) if ov else '')


def check_memory():
    try:
        with open('/proc/meminfo') as f:
            info = dict(line.split(':', 1) for line in f)
        avail = int(info['MemAvailable'].split()[0]) // 1024
    except Exception as e:
        report(None, 'memory not readable', str(e))
        return
    report(avail >= MIN_FREE_MB, 'memory left beside the slideshow',
           '%d MB available (at least %d)' % (avail, MIN_FREE_MB))


def main():
    print('== health (frame_check) ==', flush=True)
    health = subprocess.run([sys.executable, os.path.join(REPO, 'scripts', 'frame_check.py')])
    results.append(health.returncode == 0)
    print('\n== what the frame shows and does ==', flush=True)
    try:
        s = slideshow()
        pics = pictures(s)
        report(None if not pics else True, 'pictures on the frame', '%d' % len(pics))
        check_render_speed(s, pics)
        check_captions(s)
        check_video_plane(s, pics)
    except Exception as e:
        report(False, 'slideshow checks could not run', repr(e))
    finally:
        try:
            os.remove(SCRATCH)
        except OSError:
            pass
    check_touch()
    check_memory()
    failed = results.count(False)
    print('\n%d check group(s), %d failed' % (len(results), failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
