"""Native slideshow engine — photos AND videos, no browser.

Replaces the cog/WPE kiosk for the slideshow. Photos are blur-filled to the
panel resolution and written straight to the Linux framebuffer (/dev/fb0, RGB565
on this board); videos are hardware-decoded straight to the panel with
GStreamer + kmssink. Both share the one display with no compositor, so items —
photos and videos — play in a single shuffled sequence with no mode-switch
restart between them.

Design notes / hardware facts (see memory zero-video-ram-limit):
  * The kiosk (photo_frame_cage) must NOT run while this plays — it holds the
    CMA pool and DRM master. This daemon assumes it owns the display.
  * Photos: ffmpeg composites blur-fill -> rgb565le raw -> written to /dev/fb0.
    A still needs no DRM master, so it coexists with fbcon.
  * Videos: `gst-launch ... v4l2h264dec ! kmssink force-modesetting=true`. It
    grabs the DRM master for the clip, then releases it back to fbcon. Shut it
    down cleanly (EOS / SIGINT) — NEVER SIGKILL (leaks the MMAL decoder).
    (Not on an overlay plane above the photo without the modeset: measured
    22 Dec 2026, a full-screen video there exceeds what the Zero's display
    controller may scan out — drmModeSetPlane ENOSPC.)
  * Resolution comes from the panel (fb0 geometry), capped for weak boards.
"""
import collections
import glob
import logging
import math
import os
import json
import random
import signal
import subprocess
import threading
import time

import yaml

logger = logging.getLogger(__name__)

PHOTO_EXTS = ('*.jpg', '*.jpeg', '*.png')
VIDEO_EXTS = ('*.mp4',)
# Upper resolution bound for a memory-constrained board (Pi Zero 2 W). The
# target is min(panel, this). 1920x1200 is validated; higher is unexplored.
LOW_MEM_MAX_DIM = 1920


class Caption(collections.namedtuple('Caption', 'text lat lon title code',
                                     defaults=('', ''))):
    """What goes under a picture: a line of text (date, or place name where
    no map can be drawn), with lat/lon a map of the country, and as `title`
    the town, written below the map next to the country's `code` ('DE')."""

class NativeSlideshow:
    def __init__(self, photos_dir, config_path, low_memory=True):
        self.photos_dir = str(photos_dir)
        self.config_path = str(config_path)
        self.low_memory = low_memory
        self.fb_w, self.fb_h, self.fb_bpp = self._fb_geometry()
        self._stop = threading.Event()
        # Names of the pictures shown in the current round — see _round_order().
        self._shown_names = None
        self._shown_unsaved = 0
        # Settings menu (hot corner): a TouchReader watches for a hold in the
        # top-right corner; _menu_req then pauses playback so the menu can own
        # the framebuffer. See _start_touch() / _open_menu().
        self._menu_req = threading.Event()
        self._ui = None
        self._touch = None
        self._native_ui = None
        self._menu_activity = 0.0
        # Hot-corner hold feedback: a centred progress overlay (dimmed backdrop +
        # ring + caption) while the corner is held. _fb_lock serialises the two
        # threads that write fb0 (main slideshow + the TouchReader-driven overlay).
        # _showing_photo means fb0 is ours (a photo is up, or a video reveal is
        # active) so the overlay can be drawn directly. _hold_bg is the cached
        # dimmed backdrop PIL image for the current hold.
        self._fb_lock = threading.Lock()
        self._fbfd = None          # cached /dev/fb0 fd for direct writes
        self._cur_fb_raw = None
        self._all_hidden = False
        self._showing_photo = False
        self._hold_bg = None
        # Over video the ring can't be drawn under kmssink; a hold instead sets
        # _hold_req, the player tears down, and the main loop runs _hold_overlay
        # to draw the ring on a revealed framebuffer. _hold_frac is the latest
        # progress from the TouchReader thread.
        self._hold_req = threading.Event()
        self._hold_frac = 0.0
        # First-run / Wi-Fi setup screen (see _run_setup): while it is up, taps
        # go to its buttons and the hot corner is inert.
        self._setup_active = False
        self._setup_taps = collections.deque()
        # A screen to show instead of the menu on the next menu request:
        # 'hint' (Wi-Fi lost) or 'remote' (power-on QR for the phone remote).
        self._hint_pending = False
        # A tap on the picture: right half = next, left half = back. Set by
        # the touch thread (+1 / -1), consumed by the main loop (_step).
        self._nav = 0
        self._raw_item = {}         # render buffer -> the picture it holds
        self._captions = {}         # picture -> its Caption
        self._maps = {}             # (lat, lon, height) -> rendered country map
        self._video_now = None      # clip on screen, for its caption
        self._shown_i = None        # playlist index of the photo on screen
        self._tap_w = 0             # logical screen width, for left/right
        self._color_fix = set()     # clips that only play with COLOR_FIX
        self._video_err = ''        # last pipeline error text
        # Power-on during sleep hours: (seconds the QR stays, wake time "HH:MM")
        self._sleep_soon = None
        # Target render size = panel, capped on weak boards.
        cap = LOW_MEM_MAX_DIM if low_memory else 10**9
        scale = min(1.0, cap / float(max(self.fb_w, self.fb_h)))
        self.out_w = (int(self.fb_w * scale) // 2) * 2
        self.out_h = (int(self.fb_h * scale) // 2) * 2
        logger.info("Slideshow: panel %dx%d bpp%d -> render %dx%d",
                    self.fb_w, self.fb_h, self.fb_bpp, self.out_w, self.out_h)

    # --- config ---

    def _cfg(self):
        try:
            with open(self.config_path) as f:
                return yaml.safe_load(f) or {}
        except Exception:
            return {}

    def _orientation(self):
        return self._cfg().get('frame', {}).get('orientation', 'horizontal')

    def _photo_seconds(self):
        ss = self._cfg().get('slideshow', {}) or {}
        # Accept a few likely keys; default 30s (a calm pace for a photo frame).
        for k in ('interval', 'duration', 'photo_seconds', 'interval_seconds'):
            if k in ss:
                try:
                    return max(2, int(ss[k]))
                except (TypeError, ValueError):
                    pass
        return 30

    def _blur_radius(self):
        photos = self._cfg().get('photos', {}) or {}
        try:
            return max(5, int(photos.get('blur_radius', 20)) // 2)
        except (TypeError, ValueError):
            return 10

    # --- framebuffer ---

    @staticmethod
    def _fb_geometry():
        def _read(p, default):
            try:
                with open(p) as f:
                    return f.read().strip()
            except Exception:
                return default
        size = _read('/sys/class/graphics/fb0/virtual_size', '1920,1200')
        w, h = (int(x) for x in size.split(','))
        bpp = int(_read('/sys/class/graphics/fb0/bits_per_pixel', '16'))
        return w, h, bpp

    def _fb_pixfmt(self):
        return 'rgb565le' if self.fb_bpp == 16 else 'bgra'

    def _fb_fd(self):
        """A cached write fd for /dev/fb0. The frame user is in the 'video'
        group, so it can write the framebuffer directly — a ~5ms os.write vs a
        ~100ms+ `sudo dd` process spawn per frame (the old path). -1 if it can't
        be opened (then callers fall back to sudo dd)."""
        if self._fbfd is None:
            try:
                self._fbfd = os.open('/dev/fb0', os.O_WRONLY)
            except Exception as e:
                logger.warning('open /dev/fb0 failed (%s); using sudo dd', e)
                self._fbfd = -1
        return self._fbfd

    def _fb_write_bytes(self, data):
        with self._fb_lock:
            fd = self._fb_fd()
            if fd >= 0:
                try:
                    os.pwrite(fd, data, 0)
                    return
                except Exception as e:
                    logger.debug('direct fb write failed (%s); sudo dd', e)
            with open(self._RING_RAW, 'wb') as f:   # fallback
                f.write(data)
            self._dd(self._RING_RAW)

    def _fb_write_file(self, path):
        try:
            with open(path, 'rb') as f:
                self._fb_write_bytes(f.read())
        except Exception as e:
            logger.debug('fb write %s failed: %s', path, e)

    def _write_fb(self, raw_path):
        self._fb_write_file(raw_path)
        self._cur_fb_raw = raw_path

    # --- playlist ---

    def _videos_only(self):
        ss = self._cfg().get('slideshow', {}) or {}
        return bool(ss.get('videos_only', False))

    def _collect_videos(self):
        base = os.path.join(self.photos_dir, self._orientation())
        videos = []
        for pat in VIDEO_EXTS:
            videos += glob.glob(os.path.join(base, pat))
        return videos

    def _playlist(self):
        orient = self._orientation()
        base = os.path.join(self.photos_dir, orient)
        photos = []
        for pat in PHOTO_EXTS:
            photos += glob.glob(os.path.join(base, pat))
        videos = self._collect_videos()
        # Video-only mode: skip photos entirely (user wants videos back-to-back,
        # no photo hold between them). Falls back to photos only if no videos
        # exist, so the panel is never blank.
        if self._videos_only() and videos:
            items = videos
        else:
            items = photos + videos
        # Pictures the owner took out on the phone page (/library). If that
        # leaves nothing, everything plays (never a blank panel).
        from frame import library
        shown = library.visible(items, self.photos_dir)
        self._all_hidden = bool(items) and all(
            library.is_hidden(self.photos_dir, p) for p in items)
        return self._round_order(shown)

    def _is_hidden(self, path):
        from frame import library
        return library.is_hidden(self.photos_dir, path)

    # --- play order: every picture once before any comes again ---
    #
    # What has been shown is remembered on the card (shown.json). A round
    # plays, in a fresh shuffle, only what has not been shown yet; when
    # nothing is left the list is cleared and the next round begins. So a
    # reboot, the night's sleep, the menu or newly synced pictures never start
    # the round over: with an album of 5000 pictures, which takes days to get
    # through, the old order (a new shuffle from the top every day and after
    # every restart) repeated some pictures daily and never reached others.

    SHOWN_FILE = 'shown.json'
    SHOWN_SAVE_EVERY = 10       # pictures between two writes to the card

    def _shown_path(self):
        return os.path.join(self.photos_dir, self.SHOWN_FILE)

    def _shown_set(self):
        if self._shown_names is None:
            names = set()
            try:
                with open(self._shown_path()) as f:
                    data = json.load(f)
                if data.get('orientation') == self._orientation():
                    names = set(data.get('shown') or [])
            except Exception:
                pass
            self._shown_names = names
        return self._shown_names

    def _save_shown(self):
        if self._shown_names is None:
            return
        try:
            path = self._shown_path()
            tmp = path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump({'orientation': self._orientation(),
                           'shown': sorted(self._shown_names)}, f)
            os.replace(tmp, path)
            self._shown_unsaved = 0
        except Exception as e:
            logger.debug('could not save the list of shown pictures: %s', e)

    def _mark_shown(self, path):
        shown = self._shown_set()
        name = os.path.basename(path)
        if name not in shown:
            shown.add(name)
            self._shown_unsaved += 1
            if self._shown_unsaved >= self.SHOWN_SAVE_EVERY:
                self._save_shown()

    # Phone albums are full of series: on one frame 1820 of 5002 photos were
    # taken less than 10 s after the one before. Shuffled one by one, the
    # same scene came back again and again ("the pictures keep repeating").
    # So photos taken in one go count as one moment, and a round shows each
    # moment once, with one of its photos (another one next round).
    MOMENT_GAP_S = 20
    # A moment spans at most this long. Chained 20 s at a time, a party or a
    # timelapse (a picture every few seconds for an hour) became one moment
    # and came once a round with one of its hundreds of photos.
    MOMENT_MAX_SPAN_S = 180

    def _taken_times(self):
        """file name -> time taken, from the sync database ({} if unknown)."""
        try:
            import sqlite3
            photos = self._cfg().get('photos', {}) or {}
            db = photos.get('state_db') or os.path.join(self.photos_dir, 'state.db')
            if not os.path.exists(db):
                return {}
            conn = sqlite3.connect('file:%s?mode=ro' % db, uri=True, timeout=2)
            try:
                rows = conn.execute(
                    "SELECT h_filename, v_filename, taken_time FROM photos "
                    "WHERE media_type = 'photo' AND taken_time > 0").fetchall()
            finally:
                conn.close()
        except Exception as e:
            logger.debug('taken times unavailable: %s', e)
            return {}
        out = {}
        for h, v, t in rows:
            for name in (h, v):
                if name:
                    out[name] = int(t)
        return out

    def _moments(self, photos):
        """The photos grouped into moments: taken within MOMENT_GAP_S of
        the one before (in a chain), no longer than MOMENT_MAX_SPAN_S from
        the first. Photos with no known time stand alone."""
        taken = self._taken_times()
        timed = sorted((taken[os.path.basename(p)], p) for p in photos
                       if os.path.basename(p) in taken)
        known = {p for _, p in timed}
        groups, last, start = [], None, None
        for t, p in timed:
            if (last is not None and t - last <= self.MOMENT_GAP_S
                    and t - start <= self.MOMENT_MAX_SPAN_S):
                groups[-1].append(p)
            else:
                groups.append([p])
                start = t
            last = t
        groups += [[p] for p in photos if p not in known]
        return groups

    def _round_order(self, items):
        """What is left of the current round, freshly shuffled; a whole new
        round when every moment has been shown. One photo per moment, and the
        clips spread out between the photos (two clips in a row showed the
        photo that comes after them in the short gap between the clips)."""
        shown = self._shown_set()
        shown &= {os.path.basename(p) for p in items}    # forget deleted ones
        videos = [p for p in items if self._is_video(p)]
        moments = self._moments([p for p in items if not self._is_video(p)])

        def left():
            vs = [p for p in videos if os.path.basename(p) not in shown]
            ps = [random.choice(m) for m in moments
                  if not any(os.path.basename(p) in shown for p in m)]
            return ps, vs
        photos, vids = left()
        if not photos and not vids and items:
            logger.info("Slideshow: all %d pictures (%d moments) have been shown "
                        "— new round", len(items), len(moments) + len(videos))
            shown.clear()
            self._save_shown()
            photos, vids = left()
        random.shuffle(photos)
        random.shuffle(vids)
        if len(vids) > len(photos):        # mostly clips: nothing to spread
            todo = photos + vids
            random.shuffle(todo)
            return todo
        # Each clip into its own gap between two photos.
        slots = set(random.sample(range(len(photos) + 1), len(vids)))
        todo, vi = [], iter(vids)
        for k in range(len(photos) + 1):
            if k in slots:
                todo.append(next(vi))
            if k < len(photos):
                todo.append(photos[k])
        return todo

    @staticmethod
    def _is_video(path):
        return path.lower().endswith('.mp4')

    # --- rendering ---

    def _render_photo(self, src, dst_raw):
        """Blur-fill composite -> RGB565 raw at panel size. In vertical mounting
        we compose in LOGICAL portrait, then transpose 90° (CCW, matching the
        menu's FbCanvas rotate) so the raw is already at the physical landscape
        panel size — the Pi can't rotate the framebuffer, so we bake it in."""
        self._raw_item[dst_raw] = src
        box = self._blur_radius()
        if self._orientation() == 'vertical':
            W, H = self.fb_h, self.fb_w        # compose portrait (e.g. 1200x1920)
            post = ',transpose=2'              # -> landscape, upright when turned
        else:
            W, H = self.fb_w, self.fb_h
            post = ''
        if self._render_exact(src, dst_raw, W, H, bool(post)):
            return True
        vf = (
            f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,split=2[bg][fg];"
            f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H},boxblur={box}:1,eq=brightness=-0.2[bg2];"
            f"[bg2][fg]overlay=(W-w)/2:(H-h)/2{post},format={self._fb_pixfmt()}"
        )
        try:
            subprocess.run(
                ['ffmpeg', '-y', '-v', 'error', '-i', src,
                 '-filter_complex', vf, '-frames:v', '1', '-f', 'rawvideo', dst_raw],
                capture_output=True, timeout=30)
            return os.path.exists(dst_raw) and os.path.getsize(dst_raw) > 0
        except Exception as e:
            logger.warning("Render failed for %s: %s", src, e)
            return False

    def _render_exact(self, src, dst_raw, W, H, turn):
        """The sync stores pictures already at the screen's size, blurred
        border and all: those only need decoding, turning and packing — about
        0.3 s with PIL on a Pi Zero 2 W, where starting ffmpeg for it took 1–1.5 s.
        False (nothing written) for any other picture."""
        if self._fb_pixfmt() not in ('rgb565le', 'rgb565'):
            return False
        try:
            from PIL import Image
            with Image.open(src) as im:
                if im.size != (W, H) or im.format != 'JPEG':
                    return False
                im = im.convert('RGB')
            if turn:
                im = im.transpose(Image.ROTATE_90)   # as ffmpeg transpose=2
            with open(dst_raw, 'wb') as f:
                f.write(self._pack565(im).tobytes())
            return True
        except Exception as e:
            logger.debug('fast render failed for %s: %s', src, e)
            return False

    @staticmethod
    def _pack565(im):
        import numpy as np
        a = np.asarray(im, dtype=np.uint16)
        return (((a[:, :, 0] & 0xF8) << 8) | ((a[:, :, 1] & 0xFC) << 3)
                | (a[:, :, 2] >> 3)).astype('<u2')

    # --- clock / date overlay (photos only) ---

    _WDAYS = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So']
    _WDAYS_EN = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    _MONTHS_EN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    _MONTHS = ['Jan', 'Feb', 'März', 'Apr', 'Mai', 'Jun',
               'Jul', 'Aug', 'Sep', 'Okt', 'Nov', 'Dez']

    def _clock_cfg(self):
        c = self._cfg().get('clock', {}) or {}
        return {
            'enabled': bool(c.get('enabled', False)),
            'size': c.get('size', 'm') if c.get('size') in ('s', 'm', 'l') else 'm',
            'position': c.get('position', 'br') if c.get('position') in
                        ('tl', 'tr', 'bl', 'br') else 'br',
            'show_date': bool(c.get('show_date', True)),
        }

    def _clock_lines(self, cfg):
        t = time.localtime()
        lines = [time.strftime('%H:%M', t)]
        if cfg['show_date']:
            if self._lang() == 'en':
                lines.append('%s, %d %s' % (self._WDAYS_EN[t.tm_wday], t.tm_mday,
                                            self._MONTHS_EN[t.tm_mon - 1]))
            else:
                lines.append('%s, %d. %s' % (self._WDAYS[t.tm_wday], t.tm_mday,
                                             self._MONTHS[t.tm_mon - 1]))
        return lines

    def _overlay_clock(self, base_raw, cfg=None):
        """Composite the clock/date onto a copy of the clean photo (base_raw, the
        RGB565 the panel is currently showing) and push it to fb0. The base file
        is never modified, so each minute's refresh redraws from the clean photo
        (no text stacking). Drawn in LOGICAL orientation then rotated into the
        native framebuffer — same pipeline as photos and the hold ring. Over
        video kmssink owns the display: there the clock plane shows both
        (_clock_overlay_image)."""
        cfg = cfg or self._clock_cfg()
        caption = self._caption_for(base_raw)
        if ((not cfg['enabled'] and not caption) or not base_raw
                or not os.path.exists(base_raw)):
            return False
        try:
            from PIL import Image
            import numpy as np
            vert = self._orientation() == 'vertical'
            lw, lh = (self.fb_h, self.fb_w) if vert else (self.fb_w, self.fb_h)
            # Clock and caption go on a clear layer in the picture's own
            # orientation; only the pixels they cover are blended into the
            # photo. (Unpacking, turning and repacking the whole screen for
            # them took 1–3 s per picture on a Pi Zero 2 W.)
            layer = Image.new('RGBA', (lw, lh), (0, 0, 0, 0))
            if cfg['enabled']:
                self._draw_clock(layer, cfg)
            if caption:
                self._draw_caption(layer, caption, cfg)
            with open(base_raw, 'rb') as f:
                data = f.read()
            px = np.frombuffer(data, dtype='<u2')[:self.fb_w * self.fb_h]
            px = px.reshape(self.fb_h, self.fb_w).copy()
            alpha = layer.getchannel('A')
            for half in ((0, 0, lw, lh // 2), (0, lh // 2, lw, lh)):
                bb = alpha.crop(half).getbbox()
                if not bb:
                    continue
                box = (bb[0] + half[0], bb[1] + half[1], bb[2] + half[0], bb[3] + half[1])
                ov = layer.crop(box)
                if vert:                        # logical (x, y) -> native (y, lw-1-x)
                    ov = ov.transpose(Image.ROTATE_90)
                    x0, y0 = box[1], lw - box[2]
                else:
                    x0, y0 = box[0], box[1]
                self._blend565(px, ov, x0, y0)
            self._fb_write_bytes(px.tobytes())
            return True
        except Exception as e:
            logger.debug('clock overlay failed: %s', e)
            return False

    @staticmethod
    def _blend565(px, ov, x0, y0):
        """Blend RGBA image `ov` into the RGB565 array `px` at (x0, y0)."""
        import numpy as np
        w, h = ov.size
        reg = px[y0:y0 + h, x0:x0 + w].astype(np.uint32)
        o = np.asarray(ov, dtype=np.uint32)
        a = o[:, :, 3]
        inv = 255 - a
        r = (o[:, :, 0] * a + (((reg >> 11) & 0x1F) << 3) * inv) // 255
        g = (o[:, :, 1] * a + (((reg >> 5) & 0x3F) << 2) * inv) // 255
        b = (o[:, :, 2] * a + ((reg & 0x1F) << 3) * inv) // 255
        px[y0:y0 + h, x0:x0 + w] = (((r & 0xF8) << 8) | ((g & 0xFC) << 3)
                                    | (b >> 3)).astype('<u2')

    def _put_photo(self, raw):
        """Show the photo `raw` together with its clock in ONE write to the
        screen. (It used to be the photo first and the clock drawn over it
        about a second later: the clock visibly popped in after each change.)
        Without a clock, or if drawing it fails, the plain photo goes up."""
        if self._overlay_clock(raw):
            self._cur_fb_raw = raw
        else:
            self._write_fb(raw)

    # --- caption: when and where the picture was taken ---

    _MONTHS_LONG = {
        'de': ['Januar', 'Februar', 'März', 'April', 'Mai', 'Juni', 'Juli',
               'August', 'September', 'Oktober', 'November', 'Dezember'],
        'en': ['January', 'February', 'March', 'April', 'May', 'June', 'July',
               'August', 'September', 'October', 'November', 'December'],
    }

    _MONTHS_SHORT = {
        'de': ['Jan.', 'Feb.', 'März', 'Apr.', 'Mai', 'Juni', 'Juli', 'Aug.',
               'Sept.', 'Okt.', 'Nov.', 'Dez.'],
        'en': ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep',
               'Oct', 'Nov', 'Dec'],
    }

    def _short_months(self, text):
        for lang, long_names in self._MONTHS_LONG.items():
            for full, short in zip(long_names, self._MONTHS_SHORT[lang]):
                if full in text:
                    return text.replace(full, short)
        return text

    def _info_cfg(self):
        c = self._cfg().get('photo_info', {}) or {}
        return {'date': bool(c.get('date', False)), 'place': bool(c.get('place', False))}

    def _photo_facts(self, path):
        """(taken_time, place, lat, lon) of a picture from the sync database;
        (0, '', None, None) when it is not known there (own uploads, defaults,
        older database)."""
        none = (0, '', None, None)
        try:
            import sqlite3
            photos = self._cfg().get('photos', {}) or {}
            db = photos.get('state_db') or os.path.join(self.photos_dir, 'state.db')
            if not os.path.exists(db):
                return none
            conn = sqlite3.connect('file:%s?mode=ro' % db, uri=True, timeout=2)
            try:
                name = os.path.basename(path)
                try:
                    row = conn.execute(
                        'SELECT taken_time, place, lat, lon FROM photos '
                        'WHERE h_filename = ? OR v_filename = ? LIMIT 1',
                        (name, name)).fetchone()
                except sqlite3.OperationalError:     # not migrated yet
                    row = conn.execute(
                        'SELECT taken_time, place, NULL, NULL FROM photos '
                        'WHERE h_filename = ? OR v_filename = ? LIMIT 1',
                        (name, name)).fetchone()
                if row and self._is_video(path) and row[2] is None:
                    row = self._video_place(conn, path, row)
            finally:
                conn.close()
            if not row:
                return none
            return int(row[0] or 0), row[1] or '', row[2], row[3]
        except Exception as e:
            logger.debug('caption lookup failed: %s', e)
            return none

    # Where a clip was taken. The albums give no GPS data for videos, but the
    # phone writes it into the file ('location' = '+49.1204+010.8637/'), and
    # the conversion keeps it. The town comes from a photo taken near that
    # spot (the photos have it from the album). A clip without its own
    # position takes the one of a photo from the same quarter of an hour.
    NEAR_KM = 3.0
    SAME_TIME_S = 15 * 60

    @staticmethod
    def _file_location(path):
        # 'location', or the key an iPhone writes (clips converted before the
        # conversion copied it over, or not converted at all).
        try:
            out = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries',
                 'format_tags=location,com.apple.quicktime.location.ISO6709',
                 '-of', 'default=nw=1:nk=1', path],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        import re
        m = re.match(r'\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)', out or '')
        if not m:
            return None
        lat, lon = float(m.group(1)), float(m.group(2))
        if (lat, lon) == (0.0, 0.0) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return lat, lon

    def _video_place(self, conn, path, row):
        taken, place = int(row[0] or 0), row[1] or ''
        pos = self._file_location(path)
        try:
            if pos:
                lat, lon = pos
                if not place:
                    # The nearest photo with a town, within NEAR_KM.
                    d = self.NEAR_KM / 111.0
                    cos = max(0.1, math.cos(math.radians(lat)))
                    near = conn.execute(
                        "SELECT place FROM photos WHERE media_type = 'photo' "
                        "AND place IS NOT NULL AND place != '' "
                        "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                        "ORDER BY (lat - ?) * (lat - ?) + (lon - ?) * (lon - ?) * ? "
                        "LIMIT 1",
                        (lat - d, lat + d, lon - d / cos, lon + d / cos,
                         lat, lat, lon, lon, cos * cos)).fetchone()
                    place = near[0] if near else ''
                return taken, place, lat, lon
            if taken > 0:
                same = conn.execute(
                    "SELECT place, lat, lon FROM photos WHERE media_type = 'photo' "
                    "AND lat IS NOT NULL AND taken_time BETWEEN ? AND ? "
                    "ORDER BY abs(taken_time - ?) LIMIT 1",
                    (taken - self.SAME_TIME_S, taken + self.SAME_TIME_S,
                     taken)).fetchone()
                if same:
                    return taken, place or same[0] or '', same[1], same[2]
        except Exception as e:
            logger.debug('place of %s: %s', os.path.basename(path), e)
        return row

    def _caption_build(self, taken, place, lat, lon, info, lang='de'):
        """The Caption, or None. With 'place' on, the place is a small map of
        the country with a dot; only where that cannot be drawn (no GPS data,
        a spot in no country) the place name is written instead."""
        mapped = (info['place'] and lat is not None and lon is not None
                  and self._country_map().locate(lat, lon) is not None)
        parts = []
        if info['place'] and place and not mapped:
            parts.append(place)
        if info['date'] and taken > 0:
            # The albums give the time as it was on the camera's clock.
            t = time.gmtime(taken)
            if t.tm_year >= 1990:
                months = self._MONTHS_LONG.get(lang, self._MONTHS_LONG['en'])
                fmt = '%d. %s %d' if lang == 'de' else '%d %s %d'
                parts.append(fmt % (t.tm_mday, months[t.tm_mon - 1], t.tm_year))
        text = ' \u00b7 '.join(parts)
        if not text and not mapped:
            return None
        if not mapped:
            return Caption(text, None, None)
        # The map already shows the country: below it only the town
        # ('Pfofeld' of 'Pfofeld, Germany'; nothing where only the country is
        # known).
        town = place.rsplit(', ', 1)[0] if info['place'] and ', ' in place else ''
        return Caption(text, lat, lon, town, self._country_map().country_code(lat, lon))

    @staticmethod
    def _country_map():
        from frame import country_map
        return country_map

    def _caption_for_item(self, item):
        """The Caption for the picture or clip at `item` (None = none)."""
        info = self._info_cfg()
        if not item or not (info['date'] or info['place']):
            return None
        key = (item, info['date'], info['place'])
        if key not in self._captions:
            if len(self._captions) > 200:
                self._captions.clear()
            lang = (self._cfg().get('frame', {}) or {}).get('language', 'de')
            taken, place, lat, lon = self._photo_facts(item)
            self._captions[key] = self._caption_build(taken, place, lat, lon,
                                                      info, lang)
        return self._captions[key]

    def _caption_for(self, raw):
        """The Caption for the picture in render buffer `raw` (None = none)."""
        return self._caption_for_item(self._raw_item.get(raw))

    def _map_image(self, lat, lon, height):
        key = (lat, lon, height)
        if key not in self._maps:
            if len(self._maps) > 30:
                self._maps.clear()
            try:
                self._maps[key] = self._country_map().render(
                    lat, lon, height, max_width=int(height * 1.8))
            except Exception as e:
                logger.debug('country map failed: %s', e)
                self._maps[key] = None
        return self._maps[key]

    def _draw_caption(self, im, cap, clock_cfg):
        """At the bottom edge, on the side the clock is not: the country map
        with its dot and the date beside it, the town and country code below."""
        from PIL import ImageDraw
        d = ImageDraw.Draw(im)
        lw, lh = im.size
        base = min(lw, lh)
        sizes = {'s': 0.052, 'm': 0.075, 'l': 0.10}
        fs = max(14, int(base * sizes[clock_cfg['size']] * 0.42))
        try:
            from frame import native_ui
            font = native_ui.FbCanvas.font(fs)
        except Exception:
            return
        margin = int(base * 0.045)
        room = lw - 2 * margin
        if clock_cfg['enabled'] and clock_cfg['position'] in ('bl', 'br'):
            # The clock has the other side: leave it its real width and a gap.
            room -= self._clock_width(base, clock_cfg) + fs
        right = clock_cfg['enabled'] and clock_cfg['position'] == 'bl'
        anchor = 'r' if right else 'l'
        x = (lw - margin) if right else margin
        y = lh - margin

        def put(text, tx, ty, width, vert='s', keep=''):
            # `keep` stays whole at the end ("Puente de Pi… · CR").
            if d.textlength(text + keep, font=font) > width:
                # "24. Dezember 2025" next to a wide country and a large clock:
                # "24. Dez. 2025" rather than "24. Dezem…".
                text = self._short_months(text)
            while len(text) > 4 and d.textlength(text + keep, font=font) > width:
                text = text[:-2].rstrip(' ,\u00b7') + '\u2026'
            text += keep
            for dx, dy, col in ((2, 2, (0, 0, 0)), (0, 0, (255, 255, 255))):
                d.text((tx + dx, ty + dy), text, font=font, fill=col,
                       anchor=anchor + vert)

        mp = None
        if cap.lat is not None:
            mp = self._map_image(cap.lat, cap.lon, int(fs * 2.8))
        if mp is None:
            if cap.text:
                put(cap.text, x, y, room)
            return
        # A small grid: the map with the date beside it, the town below.
        town, code = getattr(cap, 'title', ''), getattr(cap, 'code', '')
        if town or code:
            if town and code:
                put(town, x, y, room, keep=' \u00b7 ' + code)
            else:
                put(town or code, x, y, room)
            y -= int(fs * 1.2)
        mx = x - mp.width if right else x
        my = y - mp.height
        if im.mode == 'RGBA':
            im.alpha_composite(mp, (mx, my))
        else:
            im.paste(mp, (mx, my), mp)
        if cap.text:
            # On the map's bottom line, so date and town read as one block
            # (centred beside the map it left a wide gap above the town).
            gap = int(fs * 0.45)
            tx = (mx - gap) if right else (mx + mp.width + gap)
            put(cap.text, tx, my + mp.height, room - mp.width - gap, 's')

    @staticmethod
    def _clock_fonts(base, cfg):
        """(time font, date font, time font size) of the clock, or None."""
        sizes = {'s': 0.052, 'm': 0.075, 'l': 0.10}
        fs = max(20, int(base * sizes[cfg['size']]))
        try:
            from frame import native_ui
            return (native_ui.FbCanvas.font(fs),
                    native_ui.FbCanvas.font(max(14, int(fs * 0.5))), fs)
        except Exception:
            return None

    def _clock_width(self, base, cfg):
        """How wide the clock block is on screen (0 when it is off)."""
        fonts = self._clock_fonts(base, cfg) if cfg['enabled'] else None
        if not fonts:
            return 0
        lines = self._clock_lines(cfg)
        return int(max(f.getlength(t) for f, t in zip(fonts[:2], lines)))

    def _draw_clock(self, im, cfg):
        from PIL import ImageDraw
        d = ImageDraw.Draw(im)
        lw, lh = im.size
        base = min(lw, lh)
        fonts = self._clock_fonts(base, cfg)
        if not fonts:
            return
        time_font, date_font, fs = fonts
        lines = self._clock_lines(cfg)
        margin = int(base * 0.045)
        pos = cfg['position']
        right = pos in ('tr', 'br')
        bottom = pos in ('bl', 'br')
        x = (lw - margin) if right else margin
        anchor_h = 'r' if right else 'l'
        # Stack time (big) then date (small). Anchor the block to the chosen edge.
        fonts = [time_font] + ([date_font] if len(lines) > 1 else [])
        heights = [f.getbbox(t)[3] - f.getbbox(t)[1] for f, t in zip(fonts, lines)]
        gap = int(fs * 0.12)
        block_h = sum(heights) + gap * (len(lines) - 1)
        y = (lh - margin - block_h) if bottom else margin
        for f, text, h in zip(fonts, lines, heights):
            for dx, dy, col in ((2, 2, (0, 0, 0)), (0, 0, (255, 255, 255))):
                d.text((x + dx, y + dy), text, font=f, fill=col,
                       anchor=anchor_h + 'a')
            y += h + gap

    # --- clock over video ---
    #
    # While a clip plays, kmssink owns the display and fb0 (where the photo
    # clock is drawn) is not shown. So for video the clock gets its own hardware
    # plane above the video (frame/display/drm_plane.py): the same PIL rendering
    # as the photo clock, blended by the display controller. That costs nothing
    # per video frame and leaves the decoder -> display path zero-copy. (Blending
    # it into the stream with gdkpixbufoverlay copied every frame: ~13x the CPU
    # of plain playback on a Pi Zero 2 W.)
    #
    # KMS has one master, so the plane must share kmssink's DRM fd: we open the
    # card, pass `fd=` to kmssink and put the plane on the same fd.

    _overlay_broken = False     # shared-fd playback failed once: play without

    def _clock_overlay_image(self):
        """The current clock — and the caption of the clip on screen — as a
        cropped RGBA image in NATIVE (framebuffer) orientation. Returns
        (image, x, y) — where it goes on screen — or None when there is
        nothing to show."""
        cfg = self._clock_cfg()
        cap = self._caption_for_item(self._video_now) if self._video_now else None
        if (not cfg['enabled'] and not cap) or self._overlay_broken:
            return None
        try:
            from PIL import Image
            vert = self._orientation() == 'vertical'
            lw, lh = (self.fb_h, self.fb_w) if vert else (self.fb_w, self.fb_h)
            im = Image.new('RGBA', (lw, lh), (0, 0, 0, 0))
            if cfg['enabled']:
                self._draw_clock(im, cfg)
            if cap:
                self._draw_caption(im, cap, cfg)
            if vert:
                im = im.rotate(90, expand=True)       # logical -> native landscape
            box = im.getbbox()
            if not box:
                return None
            return im.crop(box), box[0], box[1]
        except Exception as e:
            logger.warning('clock overlay render failed: %s', e)
            return None

    # The Pi's hardware decoder refuses a stream whose colour tags are a
    # combination it does not list (seen: BT.601 matrix with BT.470BG
    # primaries, which phones write for some clips) — the pipeline then dies
    # with "not-linked" although the picture data is perfectly decodable.
    # Re-labelling the stream as plain BT.601 makes it accept the clip.
    COLOR_FIX = 'capssetter replace=false caps="video/x-h264,colorimetry=(string)bt601" ! '

    def _video_pipeline_desc(self, path, fd=None, fix_color=False):
        """gst-launch description for playing `path` straight to the panel.
        `fd`: a DRM fd we opened, shared with kmssink so the clock plane can
        live next to the video. `fix_color`: see COLOR_FIX."""
        sink = 'kmssink force-modesetting=true'
        if fd is not None:
            sink += ' fd=%d' % fd
        return ('filesrc location="%s" ! qtdemux ! h264parse ! %sv4l2h264dec ! %s'
                % (path, self.COLOR_FIX if fix_color else '', sink))

    class _VideoClock:
        """The clock plane for one video pipeline. `fd` is None when there is
        no clock to show (off, or the DRM card could not be opened) — then the
        pipeline is built without a shared fd and nothing else happens."""

        def __init__(self, show, want=True):
            self._show = show
            self.fd = None
            self._plane = None
            self._playing = False
            self._min = None
            self._ready = None          # (minute, image, x, y, data) made ahead
            self._prep = None
            if want and show._clock_overlay_image() is not None:
                try:
                    from frame.display import drm_plane
                    self.fd = drm_plane.open_card()
                except Exception as e:
                    logger.warning('clock over video unavailable: %s', e)

        def tick(self, pipe):
            """Call regularly while the pipeline runs: draws the clock once the
            video is actually playing, and again when the minute rolls over.
            (Not earlier: kmssink's mode-set on start clears other planes.)"""
            if self.fd is None:
                return
            if not self._playing:
                from gi.repository import Gst
                if pipe.get_state(0)[1] != Gst.State.PLAYING:
                    return
                self._playing = True
            m = time.localtime().tm_min
            if m != self._min:
                self._min = m
                self.draw()

        def prepare(self):
            """Make the clock picture and its plane in the background while
            the pipeline starts, so that at the first video picture only the
            plane has to be switched on (rendering it there took 0.5 s on a
            Pi Zero 2 W: the clock came visibly after the video)."""
            if self.fd is None:
                return

            def work():
                try:
                    ov = self._show._clock_overlay_image()
                    if not ov:
                        return
                    from frame.display import drm_plane
                    img, x, y = ov
                    data = drm_plane.premultiplied_bgra(img)
                    if self._plane is None:
                        self._plane = drm_plane.Plane(self.fd)
                    self._ready = (time.localtime().tm_min, img, x, y, data)
                except Exception as e:
                    logger.debug('clock picture ahead failed: %s', e)
            self._prep = threading.Thread(target=work, daemon=True)
            self._prep.start()

        def follow(self, pipe):
            """Draw the clock right after the first picture is on screen —
            the modeset is done then — instead of waiting for the pipeline to
            report PLAYING (measured 22 Dec 2026: 0.6 s of video without the
            clock, which then popped in)."""
            if self.fd is None:
                return
            try:
                from gi.repository import Gst, GLib
                sink, it = None, pipe.iterate_sinks()
                while sink is None:
                    res, e = it.next()        # (a Gst.Iterator is not iterable)
                    if res != Gst.IteratorResult.OK:
                        break
                    if e.get_factory() and e.get_factory().get_name() == 'kmssink':
                        sink = e
            except Exception as e:
                logger.debug('clock: no first-picture hook (%s)', e)
                return
            if sink is None:
                return
            def ready():
                if not self._playing:
                    self._playing = True
                    self._min = time.localtime().tm_min
                    self.draw()
                return False

            def probe(_pad, _info):
                GLib.timeout_add(60, ready)       # one frame later: shown
                return Gst.PadProbeReturn.REMOVE
            sink.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, probe)

        def draw(self):
            if self.fd is None:
                return
            if self._prep is not None:
                self._prep.join(2)
                self._prep = None
            ready, self._ready = self._ready, None
            try:
                if ready and ready[0] == time.localtime().tm_min:
                    self._plane.show(ready[1], ready[2], ready[3], data=ready[4])
                    return
                ov = self._show._clock_overlay_image()
                if self._plane is None:
                    from frame.display import drm_plane
                    self._plane = drm_plane.Plane(self.fd)
                if ov:
                    self._plane.show(*ov)
            except Exception as e:
                logger.warning('clock plane failed: %s', e)

        def close(self):
            """After the pipeline is in NULL: drop the plane, then the fd (the
            last close hands the screen back to fb0)."""
            if self._prep is not None:
                self._prep.join(5)
                self._prep = None
            if self._plane is not None:
                try:
                    self._plane.close()
                except Exception:
                    pass
                self._plane = None
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None

    def _refresh_under_video(self, raw, state):
        """Keep fb0 ready for the moment the video ends. While kmssink plays,
        fb0 is hidden — but it shows again for a moment as soon as the clip
        stops, before the next photo is drawn. Left alone it would still hold
        the photo from before the video, with the time of back then. So put
        `raw` (the photo that comes next) there with the current time, and
        again whenever the minute rolls over. Only call once the video is on
        screen, or the photo would flash up before it."""
        if callable(raw):
            raw = raw()       # a picture still being made: None until ready
        m = time.localtime().tm_min
        if not raw or state.get('min') == m:
            return
        first = 'min' not in state
        state['min'] = m
        try:
            clk = self._clock_cfg()
            if first:
                self._write_fb(raw)
            self._overlay_clock(raw, clk)       # clock and caption, if any
        except Exception as e:
            logger.debug('fb0 refresh under video failed: %s', e)

    def _play_video_gi(self, path, overlay=True, under=None, fix_color=False):
        """Play one clip in-process (GStreamer via python-gi) so the clock
        plane can share its DRM fd. Returns False if the pipeline errored (the
        caller may retry without the clock). `under`: the photo to leave on
        fb0 for when the clip ends (see _refresh_under_video)."""
        import gi
        gi.require_version('Gst', '1.0')
        from gi.repository import Gst, GLib
        Gst.init(None)
        clock = self._VideoClock(self, overlay)
        self._video_err = ''
        clock.prepare()
        pipe = Gst.parse_launch(self._video_pipeline_desc(path, clock.fd, fix_color))
        clock.follow(pipe)
        gloop = GLib.MainLoop()
        bus = pipe.get_bus()
        bus.add_signal_watch()
        result = {'ok': True}

        def on_msg(_bus, msg):
            if msg.type == Gst.MessageType.EOS:
                gloop.quit()
            elif msg.type == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                logger.error("Video gst error: %s (%s)", err, dbg)
                self._video_err = '%s %s' % (err, dbg)
                result['ok'] = False
                gloop.quit()

        bus.connect('message', on_msg)
        deadline = time.monotonic() + self._duration(path) + 15
        under_state = {}
        def tick():
            if self._menu_req.is_set():
                self._prep_menu()     # draw menu to fb0 BEFORE kmssink releases
                gloop.quit()
                return False
            if (self._hold_req.is_set() or self._stop.is_set() or self._nav
                    or time.monotonic() > deadline):
                gloop.quit()
                return False
            clock.tick(pipe)
            if under and pipe.get_state(0)[1] == Gst.State.PLAYING:
                self._refresh_under_video(under, under_state)
            return True

        GLib.timeout_add(150, tick)
        pipe.set_state(Gst.State.PLAYING)
        try:
            gloop.run()
        finally:
            pipe.set_state(Gst.State.NULL)   # clean teardown, no MMAL leak
            bus.remove_signal_watch()
            clock.close()
        return result['ok']

    def _play_video(self, path, under=None):
        self._showing_photo = False     # over video the fb0 ring is invisible
        logger.info("Slideshow video: %s", path)
        self._video_now = path          # its caption goes on the clock plane
        try:
            self._play_video_inner(path, under)
        finally:
            self._video_now = None

    def _play_video_inner(self, path, under=None):
        # Preferred: in-process pipeline (clock overlay stays current). If the
        # overlay element is what breaks it, remember that and play without.
        try:
            import gi  # noqa: F401
            fix = path in self._color_fix
            if self._play_video_gi(path, under=under, fix_color=fix):
                return
            interrupted = (self._stop.is_set() or self._menu_req.is_set()
                           or bool(self._nav))
            if not fix and not interrupted and 'not-linked' in self._video_err:
                # The decoder turned the stream down before a single frame:
                # that is the colour-tag case, not the clock plane. Without
                # this branch one such clip switched the clock off for every
                # video that followed.
                logger.warning("Video refused by the decoder as tagged; "
                               "retrying with standard colour tags")
                self._color_fix.add(path)
                fix = True
                if self._play_video_gi(path, under=under, fix_color=True):
                    return
                interrupted = self._stop.is_set() or self._menu_req.is_set()
            wanted = (self._clock_cfg()['enabled']
                      or self._caption_for_item(path) is not None)
            if wanted and not self._overlay_broken and not interrupted:
                logger.warning("Video failed with the clock plane; "
                               "retrying without it")
                self._overlay_broken = True
                if self._play_video_gi(path, overlay=False, under=under,
                                       fix_color=fix):
                    return
            else:
                return
        except Exception as e:
            logger.warning("In-process video unavailable (%s); using gst-launch", e)
        cmd = ['gst-launch-1.0', '-q',
               'filesrc', f'location={path}', '!', 'qtdemux', '!',
               'h264parse', '!']
        if path in self._color_fix:
            cmd += ['capssetter', 'replace=false',
                    'caps=video/x-h264,colorimetry=(string)bt601', '!']
        cmd += ['v4l2h264dec', '!', 'kmssink', 'force-modesetting=true']
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + self._duration(path) + 15
        started, under_state = time.monotonic(), {}
        while proc.poll() is None:
            if time.monotonic() - started > 3:      # video is on screen by now
                self._refresh_under_video(under, under_state)
            if self._menu_req.is_set():
                self._prep_menu()     # draw menu to fb0 BEFORE kmssink releases
                self._sigint(proc)
                break
            if self._hold_req.is_set():
                self._sigint(proc)    # reveal fb0 for the hold-progress ring
                break
            if self._stop.is_set() or self._nav or time.monotonic() > deadline:
                self._sigint(proc)
                break
            time.sleep(0.1)

    @staticmethod
    def _sigint(proc):
        for _ in range(2):
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=8)
                return
            except subprocess.TimeoutExpired:
                continue
            except Exception:
                return

    @staticmethod
    def _duration(path):
        try:
            out = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', path],
                capture_output=True, text=True, timeout=10)
            return max(3.0, float(out.stdout.strip()))
        except Exception:
            return 60.0

    # --- video wall (video-only, gapless) ---

    _CONCAT_LIST = '/tmp/slideshow_concat.txt'
    _CONCAT_OUT = '/tmp/slideshow_concat.mp4'

    def _build_concat(self, videos):
        """Join the clips into ONE stream so a single decoder/kmssink plays them
        back-to-back with no per-clip modeset (= no black between clips).

        Our transcoder normalises every clip to the same codec params
        (Constrained Baseline, panel size, yuv420p, SAR 1:1), so a stream copy
        through the concat demuxer yields one continuous, seamlessly decodable
        file. Falls back to single-file playback if the join fails.
        """
        if len(videos) == 1:
            return videos[0]
        try:
            with open(self._CONCAT_LIST, 'w') as f:
                for v in videos:
                    f.write("file '%s'\n" % v.replace("'", "'\\''"))
            subprocess.run(
                ['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0',
                 '-i', self._CONCAT_LIST, '-c', 'copy', '-movflags', '+faststart',
                 self._CONCAT_OUT],
                capture_output=True, timeout=120, check=True)
            if os.path.getsize(self._CONCAT_OUT) > 0:
                return self._CONCAT_OUT
        except Exception as e:
            logger.warning("Concat build failed (%s); playing clips singly", e)
        return None

    @staticmethod
    def _video_sig(videos):
        """A signature of the video set (path/size/mtime) to detect changes."""
        sig = []
        for v in sorted(videos):
            try:
                st = os.stat(v)
                sig.append((v, st.st_size, int(st.st_mtime)))
            except OSError:
                pass
        return tuple(sig)

    def _run_video_wall(self, videos):
        """Loop the clips as one gapless stream until stopped.

        Preferred path: one long-lived GStreamer pipeline that loops via a
        SEGMENT seek, so the decoder and the kmssink modeset stay up across the
        loop boundary — zero black between cycles. Falls back to relaunching
        gst-launch per cycle (a few seconds of black per loop) if python-gi /
        GStreamer bindings are unavailable.

        Order is already the daily-fixed shuffle from _playlist().
        """
        logger.info("Video wall: %d clip(s)", len(videos))
        self._showing_photo = False     # over video the fb0 ring is invisible
        try:
            import gi  # noqa: F401
            self._video_wall_seamless(videos)
            return
        except Exception as e:
            logger.warning("Seamless loop unavailable (%s); using relaunch loop", e)
        while not self._stop.is_set():
            joined = self._build_concat(videos)
            if joined:
                self._play_video(joined)
            else:
                for v in videos:
                    if self._stop.is_set() or self._hold_req.is_set():
                        break
                    self._play_video(v)
            if self._menu_req.is_set() or self._hold_req.is_set():
                return  # let run() handle the menu / hold overlay
            if self._video_sig(self._collect_videos()) != self._video_sig(videos):
                return  # media changed -> let run() rebuild the playlist

    def _video_wall_seamless(self, videos):
        """One pipeline, looped with a non-flushing SEGMENT seek (no black)."""
        import gi
        gi.require_version('Gst', '1.0')
        from gi.repository import Gst, GLib
        Gst.init(None)

        joined = self._build_concat(videos) or videos[0]
        start_sig = self._video_sig(videos)
        clock = self._VideoClock(self)
        clock.prepare()
        pipe = Gst.parse_launch(self._video_pipeline_desc(joined, clock.fd))
        clock.follow(pipe)
        gloop = GLib.MainLoop()
        bus = pipe.get_bus()
        bus.add_signal_watch()

        def seg_seek(flush):
            flags = Gst.SeekFlags.SEGMENT
            if flush:
                flags |= Gst.SeekFlags.FLUSH
            return pipe.seek(1.0, Gst.Format.TIME, flags,
                             Gst.SeekType.SET, 0, Gst.SeekType.NONE, 0)

        def on_msg(_bus, msg):
            t = msg.type
            if t == Gst.MessageType.SEGMENT_DONE:
                seg_seek(False)          # seamless: no flush, no modeset
            elif t == Gst.MessageType.EOS:
                gloop.quit()
            elif t == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                logger.error("Video wall gst error: %s (%s)", err, dbg)
                gloop.quit()

        bus.connect('message', on_msg)

        def tick():
            # Exit the loop on stop, on a menu request (so the menu can take the
            # framebuffer), or when the video set changed. False stops the timer.
            if self._menu_req.is_set():
                self._prep_menu()     # draw menu to fb0 BEFORE kmssink releases
                gloop.quit()
                return False
            if self._hold_req.is_set():
                gloop.quit()          # reveal fb0 for the hold-progress ring
                return False
            if self._stop.is_set():
                gloop.quit()
                return False
            if self._video_sig(self._collect_videos()) != start_sig:
                logger.info("Video wall: media changed, rebuilding")
                gloop.quit()
                return False
            clock.tick(pipe)
            return True

        GLib.timeout_add(150, tick)
        pipe.set_state(Gst.State.PAUSED)
        pipe.get_state(Gst.CLOCK_TIME_NONE)
        if not seg_seek(True):
            logger.warning("Video wall: initial segment seek failed")
        pipe.set_state(Gst.State.PLAYING)
        try:
            gloop.run()
        finally:
            pipe.set_state(Gst.State.NULL)   # clean teardown, no MMAL leak
            clock.close()

    # --- settings menu (hot corner) ---

    def _wait(self, seconds):
        """Sleep up to `seconds`, returning early on stop or a menu request."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._stop.is_set() or self._menu_req.is_set():
                return
            time.sleep(0.1)

    def _start_touch(self):
        """Start the TouchReader that opens the settings menu from a hot-corner
        hold and drives it while open. No-op if native UI deps are missing."""
        try:
            from frame import native_ui
        except Exception as e:
            logger.warning("Native UI unavailable, no touch menu: %s", e)
            return
        self._native_ui = native_ui

        def on_hot_corner():
            if self._setup_active:
                return                 # no settings menu before setup is done
            if self._ui is None or self._ui.screen is None:
                logger.info("Hot corner: opening settings")
                self._menu_req.set()

        def on_tap(x, y):
            if self._setup_active:
                self._setup_taps.append((x, y))
                return
            if self._ui is not None and self._ui.screen is not None:
                self._menu_activity = time.monotonic()
                # Don't render on the touch thread (a render would block event
                # reads and swallow follow-up taps) — just enqueue; _open_menu
                # drains and renders on its own thread.
                self._ui.enqueue_tap(x, y)
                return
            # On the slideshow itself: page through the pictures.
            self._nav = -1 if x < self._tap_w / 2 else 1

        def on_swipe(direction):
            if self._setup_active or (self._ui is not None
                                      and self._ui.screen is not None):
                return                 # the menu and the setup have no swiping
            # Like turning a page: the finger pulls the next picture in from
            # the right (moves left), the previous one from the left.
            self._nav = 1 if direction < 0 else -1

        def on_hot_corner_fire():
            self._hold_bg = None       # the menu is about to take the framebuffer
            on_hot_corner()

        # Portrait mounting: the UI is composed in LOGICAL portrait coords and
        # rotated 90° CCW (PIL rotate(90) / ffmpeg transpose=2) into the native
        # landscape framebuffer. Touch therefore maps raw -> logical as the exact
        # inverse of that render rotation: logical_x = 1 - raw_y_frac,
        # logical_y = raw_x_frac  ==  swap + flip_x. Derived & confirmed from live
        # raw capture (the visual hot corner read raw≈(0,0) = native top-left).
        orient = self._orientation()
        if orient == 'vertical':
            tw, th = self.fb_h, self.fb_w   # logical portrait (e.g. 1200x1920)
            swap, flip_x, flip_y = True, True, False
        else:
            tw, th = self.fb_w, self.fb_h
            swap, flip_x, flip_y = False, False, False
        self._tap_w = tw
        self._touch = native_ui.TouchReader(
            tw, th, on_tap=on_tap, on_swipe=on_swipe,
            on_hot_corner=on_hot_corner_fire,
            on_hot_progress=self._on_hot_progress, on_hot_cancel=self._on_hot_cancel,
            swap=swap, flip_x=flip_x, flip_y=flip_y)
        threading.Thread(target=self._touch.run, daemon=True).start()
        logger.info("Touch menu armed (hot corner: hold top-right)")

    def _menu_hooks(self):
        return {
            'wifi_networks': lambda: [],   # TODO: wire WiFiManager.scan_networks
            'action': self._menu_action,
            'info_lines': self._info_lines,
        }

    def _menu_action(self, name):
        # The server owns sleep/power (energy.py has touch-to-wake). These are
        # POST endpoints on localhost:8080.
        endpoint = {'sleep': '/sleep', 'wake': '/wake',
                    'shutdown': '/shutdown', 'reboot': '/reboot'}.get(name)
        if not endpoint:
            return
        try:
            import urllib.request
            req = urllib.request.Request('http://localhost:8080' + endpoint,
                                         data=b'', method='POST')
            urllib.request.urlopen(req, timeout=5)
        except Exception as e:
            logger.warning("action %s failed: %s", name, e)

    def _info_lines(self):
        import socket
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = '?'
        return ['mimir', 'IP: %s' % ip]

    # --- hot-corner hold feedback (a centred progress overlay while held) ---

    _RING_RAW = '/tmp/slideshow_ring.raw'

    def _dd(self, raw_path):
        subprocess.run(['sudo', 'dd', f'if={raw_path}', 'of=/dev/fb0', 'bs=4M'],
                       capture_output=True, timeout=10)

    def _hold_is_vertical(self):
        return self._orientation() == 'vertical'

    def _build_hold_bg(self, from_raw):
        """A dimmed backdrop for the hold overlay: the current photo darkened,
        or a dark panel when none is available (e.g. a hold over video).

        Returned in LOGICAL orientation (portrait for a vertical mount): the
        cached framebuffer is native landscape, so for vertical we rotate it
        90° CW back to logical. _draw_hold composes the ring/caption on top in
        logical space and rotates the whole thing 90° CCW before packing, so the
        photo lands back in native orientation and the ring/text come out
        upright on the turned panel — same pipeline as the menu and photos."""
        from PIL import Image, ImageEnhance
        import numpy as np
        vert = self._hold_is_vertical()
        try:
            if from_raw and os.path.exists(from_raw):
                data = open(from_raw, 'rb').read()
                a = np.frombuffer(data, dtype='<u2').astype(np.uint32)
                a = a[:self.fb_w * self.fb_h].reshape(self.fb_h, self.fb_w)
                r = ((a >> 11) & 0x1F) << 3
                g = ((a >> 5) & 0x3F) << 2
                b = (a & 0x1F) << 3
                rgb = np.dstack([r, g, b]).astype('uint8')
                im = ImageEnhance.Brightness(
                    Image.fromarray(rgb, 'RGB')).enhance(0.25)
                if vert:
                    im = im.rotate(-90, expand=True)   # native -> logical portrait
                return im
        except Exception as e:
            logger.debug("hold backdrop from photo failed: %s", e)
        lw, lh = (self.fb_h, self.fb_w) if vert else (self.fb_w, self.fb_h)
        return Image.new('RGB', (lw, lh), (16, 18, 22))

    def _draw_hold(self, frac):
        """Draw the centred progress ring + caption on the cached backdrop and
        push it to fb0 (smooth PIL arc, not a blocky numpy ring)."""
        from PIL import ImageDraw
        import numpy as np
        if self._hold_bg is None:
            return
        im = self._hold_bg.copy()
        d = ImageDraw.Draw(im)
        lw, lh = im.size
        cx, cy = lw // 2, lh // 2
        R = max(60, min(lw, lh) // 7)
        th = max(12, R // 6)
        box = (cx - R, cy - R, cx + R, cy + R)
        d.arc(box, 0, 360, fill=(70, 78, 90), width=th)              # track
        frac = max(0.0, min(1.0, frac))
        if frac > 0:
            d.arc(box, -90, -90 + int(frac * 360), fill=(64, 142, 232), width=th)
        try:
            f = self._native_ui.FbCanvas.font(max(24, R // 3))
            d.text((cx, cy + R + int(R * 0.55)), 'Einstellungen', anchor='mm',
                   fill=(214, 218, 224), font=f)
        except Exception:
            pass
        if self._hold_is_vertical():
            im = im.rotate(90, expand=True)   # logical portrait -> native landscape
        a = np.asarray(im, dtype=np.uint16)
        r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
        packed = (((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)).astype('<u2')
        self._fb_write_bytes(packed.tobytes())

    def _on_hot_progress(self, frac):
        # Ignore while the menu is already open, or during first-run setup.
        if self._setup_active:
            return
        if self._ui is not None and self._ui.screen is not None:
            return
        self._hold_frac = frac
        if self._showing_photo:
            # fb0 is ours (a photo is up): draw the overlay directly.
            try:
                if self._hold_bg is None:
                    self._hold_bg = self._build_hold_bg(self._cur_fb_raw)
                self._draw_hold(frac)
            except Exception as e:
                logger.debug("hold draw failed: %s", e)
        elif frac >= 0.12 and not self._hold_req.is_set():
            # Over video kmssink hides fb0: ask the player to tear down so the
            # main loop can run _hold_overlay on a revealed fb0. Debounced so a
            # quick accidental corner brush doesn't interrupt playback.
            self._hold_req.set()

    def _on_hot_cancel(self):
        # Released / wandered out before the hold filled.
        self._hold_req.clear()
        had_bg = self._hold_bg is not None
        self._hold_bg = None
        if had_bg and self._showing_photo and self._cur_fb_raw:
            self._fb_write_file(self._cur_fb_raw)   # restore the clean photo
            self._overlay_clock(self._cur_fb_raw)   # and its clock / caption

    def _hold_overlay(self):
        """A hold happened over video: the player has torn down, so fb0 is ours.
        Draw the progress overlay (dimmed last photo / dark) until the hold
        completes (menu opens) or is cancelled."""
        try:
            self._hold_bg = self._build_hold_bg(self._cur_fb_raw)
            self._showing_photo = True
            while (self._hold_req.is_set() and not self._menu_req.is_set()
                   and not self._stop.is_set()):
                self._draw_hold(self._hold_frac)
                time.sleep(0.05)
        except Exception as e:
            logger.debug("hold overlay failed: %s", e)
        finally:
            self._hold_bg = None
            self._showing_photo = False
            self._hold_req.clear()

    def _prep_menu(self):
        """Render the menu into the framebuffer. Called BEFORE a video pipeline
        is torn down so that when kmssink releases the display, fb0 already shows
        the menu instead of the stale last photo (no photo flash)."""
        if self._native_ui is None:
            return False
        if self._hint_pending:
            return False                    # _open_menu shows the Wi-Fi hint
        if self._ui is None:
            self._ui = self._native_ui.NativeUI(
                hooks=self._menu_hooks(), orientation=self._orientation())
        if self._ui.screen is None:
            self._ui.clear_taps()           # drop any taps from before it opened
            self._ui.open()                 # renders the menu to fb0
        self._menu_activity = time.monotonic()
        return True

    def _open_menu(self):
        """Show the settings menu and block playback until it closes."""
        self._menu_req.clear()
        self._hold_req.clear()
        if self._hint_pending:
            mode, self._hint_pending = self._hint_pending, False
            self._run_setup(mode=mode)
            return
        if not self._prep_menu():
            return
        # Block the slideshow while the menu is open. The TouchReader thread only
        # enqueues taps; we drain + render them HERE so a slow render never
        # blocks event reads. Auto-close after inactivity so we never hang.
        while (self._ui.screen is not None and not self._stop.is_set()):
            if time.monotonic() - self._menu_activity > 45:
                logger.info("Settings menu: auto-close (idle)")
                self._ui.screen = None
                break
            if not self._ui.process_pending():   # renders queued taps on this thread
                break
            time.sleep(0.03)
        logger.info("Settings menu closed, resuming slideshow")

    # --- boot splash ---

    COLD_BOOT_MAX_UPTIME = 150.0

    def _uptime(self):
        try:
            with open('/proc/uptime') as f:
                return float(f.read().split()[0])
        except Exception:
            return None

    def _boot_splash_enabled(self):
        """True only on a cold boot: the "dot draws the mimir logo" splash is a
        welcome, not something to replay on every service restart (e.g. after a
        sleep-wake, which restarts this daemon). Gated on a low system uptime so
        it runs once at power-on. `slideshow.boot_splash: false` disables it.

        Logs its decision — the gate is otherwise invisible and a silent skip is
        indistinguishable from a crash."""
        ss = self._cfg().get('slideshow', {}) or {}
        if not ss.get('boot_splash', True):
            logger.info("Boot splash: disabled by config")
            return False
        up = self._uptime()
        if up is None or up >= self.COLD_BOOT_MAX_UPTIME:
            logger.info("Boot splash: skip (uptime=%s, not a cold boot)", up)
            return False
        logger.info("Boot splash: cold boot (uptime=%.0fs)", up)
        return True

    def _wait_fb_writable(self, tries=20, delay=0.2):
        """/dev/fb0 can be briefly unwritable right after Plymouth releases the
        DRM master; re-open it until a direct write fd is available (best effort —
        falls back to the sudo-dd path if it never opens)."""
        for _ in range(tries):
            self._fbfd = None                      # drop any cached -1, re-open
            if self._fb_fd() >= 0:
                return True
            if self._stop.is_set() or self._menu_req.is_set():
                break
            time.sleep(delay)
        return False

    def _boot_splash(self):
        """Animate the mimir logo being drawn by a bright dot on /dev/fb0, then
        hold the finished mark. Bridges the gap between Plymouth quitting and the
        first photo. Aborts immediately on stop or a menu request.

        Tuned for the Pi Zero 2 W: the logo occupies only a band of the screen,
        so we clear to black ONCE, then each frame composites a small tile in
        numpy and rewrites only that band's rows (a full 1920x1200 pack+write
        per frame is ~250ms = a slideshow, not an animation). No supersampling —
        on a 1920px panel the aliasing on a 16px stroke is not worth 10x cost."""
        if not self._boot_splash_enabled():
            return
        logger.info("Boot splash: drawing mimir logo")
        self._wait_fb_writable()
        try:
            import numpy as np
            from frame import logo_anim
            vert = self._orientation() == 'vertical'
            tile_w = max(120, int(min(self.fb_w, self.fb_h) * 0.5))

            def cell565(p):
                """RGB565 of the logo tile at progress p, in native orientation,
                composited over black (premultiplied alpha)."""
                tile = logo_anim.render_tile(tile_w, p, supersample=1)
                if vert:
                    tile = tile.rotate(90, expand=True)   # -> native landscape
                t = np.asarray(tile)                       # (h, w, 4)
                a = t[:, :, 3].astype(np.uint16)
                r = (t[:, :, 0] * a) // 255
                g = (t[:, :, 1] * a) // 255
                b = (t[:, :, 2] * a) // 255
                return ((((r & 0xF8) << 8) | ((g & 0xFC) << 3) |
                         (b >> 3)).astype('<u2'))

            probe = cell565(1.0)
            sh, sw = probe.shape
            oy = max(0, (self.fb_h - sh) // 2)
            ox = max(0, (self.fb_w - sw) // 2)
            base = np.zeros((self.fb_h, self.fb_w), dtype='<u2')
            self._fb_write_bytes(base.tobytes())           # clear screen once
            fd = self._fb_fd()
            r0, r1 = oy, min(self.fb_h, oy + sh)
            cw = min(sw, self.fb_w - ox)

            logger.info("Boot splash: drawing mimir logo")
            DRAW, HOLD = 2.2, 0.7
            start = time.monotonic()
            while not self._stop.is_set() and not self._menu_req.is_set():
                el = time.monotonic() - start
                if el < DRAW:
                    p = el / DRAW
                elif el < DRAW + HOLD:
                    p = 1.0
                else:
                    break
                cell = cell565(p)
                base[r0:r1, ox:ox + cw] = cell[:r1 - r0, :cw]
                band = base[r0:r1, :].tobytes()            # only the logo rows
                if fd >= 0:
                    os.pwrite(fd, band, r0 * self.fb_w * 2)
                else:
                    self._fb_write_bytes(base.tobytes())
        except Exception as e:
            logger.warning('boot splash failed: %s', e, exc_info=True)

    # --- first-run setup (phone-first) ---

    # After setup, a frame that boots without its Wi-Fi shows how to reconnect
    # it for this long, then carries on with the photos it has (an offline frame
    # must still be a photo frame). Cold boot only.
    WIFI_HINT_SECONDS = 90
    REMOTE_QR_SECONDS = 60
    # "mimir is starting…" for longer than this is no longer a start: the panel
    # then says why (packages still loading / could not be loaded / unknown).
    STARTING_PATIENCE_SECONDS = 60
    SETUP_POLL_SECONDS = 3.0

    def _setup_state(self):
        """'incomplete' | 'complete' | 'unknown'.

        The server rewrites the config in place, so a read can catch it half
        written (-> {} here). 'unknown' means "don't act on this read" — a
        working frame must never flash the setup screen because of a torn read.
        """
        cfg = self._cfg()
        if not cfg:
            return 'unknown'
        return 'complete' if cfg.get('setup_complete') else 'incomplete'

    def _setup_needed(self):
        """True only if two reads in a row say setup is incomplete."""
        if self._setup_state() != 'incomplete':
            return False
        time.sleep(0.3)
        return self._setup_state() == 'incomplete'

    def _lang(self):
        lang = (self._cfg().get('frame', {}) or {}).get('language', 'de')
        return lang if lang in ('de', 'en') else 'de'

    def _run_setup(self, mode='setup'):
        """Show "set me up with your phone" until setup is complete.

        The frame is configured from a phone, so the panel just has to say how
        to get there (frame/setup_screen.py): a QR that joins the frame's own
        hotspot while it has no Wi-Fi, then a QR that opens the wizard once it
        is on the home network. A touch panel is optional — touch builds get a
        "continue here" button that opens the on-panel menu instead.

        State comes from the server over localhost (/api/wifi/status,
        /api/access, /api/qrcode) and the config file (`setup_complete`, which
        the wizard flips).

        `mode` picks the variant: 'setup' (first run, stays until the wizard
        completes), 'hint' (after setup: a time-limited "Wi-Fi not reachable"
        screen, only while the hotspot is up) or 'remote' (after setup: the QR
        that opens the phone remote, shown briefly at power-on — the way back
        into the settings on a frame without a touchscreen).
        """
        hint_only = mode != 'setup'       # time-limited, skippable, post-setup
        remote = mode == 'remote'
        if self._native_ui is None:
            logger.warning("Setup screen unavailable (no native UI deps)")
            return
        try:
            from frame import setup_screen
        except Exception as e:
            logger.warning("Setup screen unavailable: %s", e)
            return
        if self._ui is None:
            self._ui = self._native_ui.NativeUI(
                hooks=self._menu_hooks(), orientation=self._orientation())
        ui = self._ui
        canvas = ui.canvas
        logger.info("Setup screen: %s",
                    {'hint': "Wi-Fi hint", 'remote': "phone-remote QR"}.get(
                        mode, "first-run setup"))
        self._showing_photo = False
        self._setup_taps.clear()
        self._setup_active = True
        drawn_key = None
        hits = {}
        next_poll = 0.0
        waiting_since = None        # since when the server has not answered
        soon, self._sleep_soon = (self._sleep_soon if remote else None), None
        deadline = (time.monotonic() + (soon[0] if soon else
                                   self.REMOTE_QR_SECONDS if remote
                                   else self.WIFI_HINT_SECONDS)
                    if hint_only else None)
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if deadline is not None and now > deadline:
                    logger.info("Setup screen: timed out, playing")
                    break
                if now >= next_poll:
                    next_poll = now + self.SETUP_POLL_SECONDS
                    if not hint_only and self._setup_state() == 'complete':
                        logger.info("Setup screen: setup complete")
                        break
                    st = ui.api_get('/api/wifi/status')
                    touch = self._native_ui.touch_present()
                    info, qr_text = {}, None
                    if st is not None:
                        waiting_since = None
                    if st is None:
                        stage = 'starting'            # server not up yet
                        waiting_since = waiting_since or now
                        if now - waiting_since > self.STARTING_PATIENCE_SECONDS:
                            # Not "one moment" any more: say what is going on
                            # instead of the same sentence for ever.
                            stage = 'trouble'
                            info = {'why': setup_screen.startup_trouble(
                                os.path.dirname(os.path.dirname(
                                    os.path.abspath(__file__))))}
                    elif st.get('mode') == 'hotspot':
                        stage = 'wifi_lost' if hint_only else 'wifi'
                        info = {'ssid': st.get('hotspot_ssid') or 'mimir-Setup',
                                'password': st.get('hotspot_password') or 'photoframe',
                                'url': 'http://10.42.0.1:8080'}
                        if st.get('join_failed'):
                            info['failed'] = st['join_failed']   # "did not work"
                        qr_text = setup_screen.wifi_qr_payload(
                            info['ssid'], info['password'])
                    elif hint_only and not remote:
                        break                          # Wi-Fi is fine: nothing to say
                    elif remote:
                        stage = 'remote'
                        acc = ui.api_get('/api/access') or {}
                        urls = acc.get('urls') or []
                        info = {'ssid': st.get('ssid') or 'WLAN'}
                        if soon:
                            info['after'] = setup_screen.sleep_soon_text(
                                self._lang(), soon[1])
                        if not urls:
                            break                      # no address: nothing to scan
                        qr_text = urls[0]
                    else:
                        stage = 'phone'
                        acc = ui.api_get('/api/access') or {}
                        ips = acc.get('ips') or []
                        host = ips[0] if ips else (st.get('ip') or 'mimir.local')
                        info = {'ssid': st.get('ssid') or 'WLAN'}
                        if acc.get('token'):
                            qr_text = 'http://%s:8080/wizard?token=%s' % (
                                host, acc['token'])
                    key = (stage, tuple(sorted(info.items())), qr_text, touch)
                    if key != drawn_key:
                        mods = None
                        if qr_text:
                            qr = ui.api_get('/api/qrcode?text=' +
                                            self._native_ui._q(qr_text)) or {}
                            mods = qr.get('modules')
                        img, hits = setup_screen.render(
                            (canvas.w, canvas.h), stage, mods, info,
                            theme='dark', lang=self._lang(),
                            touch=touch,
                            skippable=hint_only and touch)   # a button needs touch
                        canvas.img = img
                        canvas.flush()
                        # Without the code the screen is incomplete: retry next
                        # poll instead of remembering it as drawn.
                        drawn_key = key if (mods or not qr_text) else None
                while self._setup_taps:
                    x, y = self._setup_taps.popleft()
                    if self._native_ui._hit(hits.get('skip'), x, y):
                        logger.info("Setup screen: skipped by tap")
                        return
                    if self._native_ui._hit(hits.get('continue'), x, y):
                        # Touch build: finish setup here and open the on-panel
                        # menu. Completing first is what keeps this screen from
                        # coming back on the next boot.
                        logger.info("Setup screen: continue on the panel")
                        ui.api_post('/api/wizard/complete')
                        self._menu_req.set()
                        return
                time.sleep(0.1)
        except Exception as e:
            logger.warning("Setup screen failed: %s", e, exc_info=True)
        finally:
            self._setup_active = False
            self._setup_taps.clear()

    def _boot_qr_wanted(self):
        """`frame.remote_qr_on_boot`: shown after every power-on unless
        'never'. Touchscreen or not: switching the frame off and on is how
        another phone in the house gets the token (and with it the frame's
        NFC tag / `http://mimir.local/`). 'auto' and 'always', the old values,
        both mean shown."""
        want = str((self._cfg().get('frame', {}) or {}).get(
            'remote_qr_on_boot', 'auto')).lower()
        return want not in ('never', 'false', 'off', 'no')

    def _sleep_due(self):
        """(seconds, wake time) when the server is about to put the frame to
        sleep because it was switched on during its sleep hours, else None.
        `frame.remote_qr_on_boot: never` switches this screen off as well."""
        want = str((self._cfg().get('frame', {}) or {}).get(
            'remote_qr_on_boot', 'auto')).lower()
        if want in ('never', 'false', 'off', 'no'):
            return None
        import json
        import urllib.request
        try:
            with urllib.request.urlopen(
                    'http://localhost:8080/schedule', timeout=3) as r:
                sched = json.loads(r.read().decode())
            left = int(sched.get('boot_grace') or 0)
        except Exception:
            return None
        if left < 20:                 # not worth interrupting the photos for
            return None
        return left, str(sched.get('on_time') or '')

    def _watch_wifi_hint(self):
        """Post-setup, cold boot only: interrupt playback once with a screen
        that says how to reach the frame from a phone.

          * the server fell back to its setup hotspot (the frame did not find
            its Wi-Fi) -> the "how to reconnect" screen;
          * otherwise, on a frame without a touchscreen -> the QR that opens
            the phone remote, for REMOTE_QR_SECONDS. Unplug, plug in, scan:
            that is how a new phone gets to the settings (the remote needs the
            access token, and without touch there is no menu to show it);
          * on any frame switched on during its sleep hours -> the same QR,
            until the schedule puts the frame to sleep (a few minutes).

        Runs in a background thread so a slow-starting server never delays the
        first photo; it raises the hint through the menu-request path, which
        every playback wait already honours."""
        up = self._uptime()
        if up is None or up > 300 or self._native_ui is None:
            return

        def watch():
            import json
            import urllib.request
            for _ in range(30):                      # ~60s for the server to settle
                if self._stop.wait(2):
                    return
                try:
                    with urllib.request.urlopen(
                            'http://localhost:8080/api/wifi/status', timeout=3) as r:
                        mode = json.loads(r.read().decode()).get('mode')
                except Exception:
                    continue
                if mode == 'hotspot':
                    logger.info("Wi-Fi hint: frame is on its setup hotspot")
                    self._hint_pending = 'hint'
                    self._menu_req.set()
                    return
                soon = self._sleep_due()
                if soon:
                    # Switched on during its sleep hours: the frame goes dark
                    # again in a few minutes. Show the way to the settings for
                    # all of that time, touchscreen or not — this may be the
                    # only moment the owner sees the panel lit.
                    logger.info("Power-on during sleep hours: phone-remote QR "
                                "for %d s, then sleep", soon[0])
                    self._sleep_soon = soon
                    self._hint_pending = 'remote'
                    self._menu_req.set()
                elif self._boot_qr_wanted():
                    logger.info("Power-on: showing the phone-remote QR")
                    self._hint_pending = 'remote'
                    self._menu_req.set()
                return

        threading.Thread(target=watch, daemon=True).start()

    # --- main loop ---

    def stop(self):
        self._stop.set()
        self._save_shown()

    def run(self):
        logger.info("Native slideshow starting")
        self._start_touch()
        self._boot_splash()
        if self._setup_needed():
            self._run_setup()
        else:
            self._watch_wifi_hint()
        bufs = ['/tmp/slideshow_a.raw', '/tmp/slideshow_b.raw', '/tmp/slideshow_c.raw']
        while not self._stop.is_set():
            if self._menu_req.is_set():
                self._open_menu()
                continue
            items = self._playlist()
            if not items:
                logger.info("Slideshow: no media, waiting")
                self._stop.wait(10)
                continue
            # Video-only mode: play all clips as one gapless stream, loop.
            if self._videos_only() and all(self._is_video(x) for x in items):
                self._run_video_wall(items)
                if self._hold_req.is_set():
                    self._hold_overlay()
                if self._menu_req.is_set():
                    self._open_menu()
                continue
            # Rendered pictures, ready to show: the one on screen, the one
            # before it (a swipe back is then instant) and the next one.
            ready = {}      # item -> raw buffer
            pending = None  # (raw_path, src) already rendered, ready to show
            shown = None    # raw of the photo last put on screen
            prev_item = cur_item = None

            def free_buf():
                busy = {ready.get(prev_item), ready.get(cur_item), shown}
                buf = next(b for b in bufs if b not in busy)
                for k in [k for k, v in ready.items() if v == buf]:
                    del ready[k]
                return buf

            def render(it):
                buf = free_buf()
                if self._render_photo(it, buf):
                    ready[it] = buf
                    return buf
                return None
            self._shown_i = None
            self._nav = 0
            i = -1
            while True:
                i = self._step(items, i)
                if i is None:
                    break
                item = items[i]
                if self._stop.is_set():
                    break
                if self._menu_req.is_set():
                    self._open_menu()
                    break  # rebuild playlist after the menu
                # Unticked on the phone since this round started: skip it now,
                # not only from the next round on.
                if not self._all_hidden and self._is_hidden(item):
                    continue
                if self._is_video(item):
                    # fb0 shows through for a moment when the clip ends: have
                    # what follows waiting there (with the current time), not
                    # the photo from before the clip. Another clip next: its
                    # first picture, so a frame with only videos never goes
                    # black between them (22 Dec 2026). A photo next:
                    # `pending` is that photo already; render it now if
                    # nothing was shown before this clip.
                    nxt = items[i + 1] if i + 1 < len(items) else None
                    if nxt and self._is_video(nxt):
                        under = self._poster_later(nxt)
                    else:
                        if not pending:
                            nxt_item = self._next_photo(items, i)
                            raw = nxt_item and (ready.get(nxt_item) or render(nxt_item))
                            if raw:
                                pending = (raw, nxt_item)
                        under = pending[0] if pending else shown
                    if not self._anything_shown:
                        # The very first thing is a clip: its first picture
                        # rather than whatever fb0 held, until it plays.
                        first = self._next_poster_buf()
                        if self._render_poster(item, first):
                            self._put_photo(first)
                    self._anything_shown = True
                    self._play_video(item, under=under)
                    self._mark_shown(item)
                    if self._hold_req.is_set():
                        self._hold_overlay()     # draw the ring on revealed fb0
                    if self._menu_req.is_set():
                        self._open_menu()
                        break
                    continue
                # Photo: use a pre-rendered buffer if there is one, else render now.
                raw = ready.get(item) or render(item)
                if not raw:
                    continue
                self._put_photo(raw)           # with its clock, in one go
                shown = raw
                self._anything_shown = True
                if item != cur_item:
                    prev_item, cur_item = cur_item, item
                self._shown_i = i
                self._mark_shown(item)
                self._showing_photo = True     # enable hot-corner ring over it
                self._hold_req.clear()         # photo path draws directly, no reveal
                # While this photo is up, render the NEXT photo into a free buf.
                nxt_item = self._next_photo(items, i)
                pending = None
                if nxt_item and nxt_item != item:
                    nraw = ready.get(nxt_item) or render(nxt_item)
                    if nraw:
                        pending = (nraw, nxt_item)
                if i + 1 < len(items) and self._is_video(items[i + 1]):
                    self._caption_for_item(items[i + 1])   # its place, ahead
                self._wait_photo(self._photo_seconds(), raw)

    _POSTER_BUFS = ('/tmp/slideshow_poster_a.raw', '/tmp/slideshow_poster_b.raw')
    _poster_i = 0
    _anything_shown = False     # a round that starts with a clip after the
                                # first: fb0 still holds the last picture

    def _next_poster_buf(self):
        # Two in turn: the one under the clip now playing is redrawn with the
        # clock every minute and must not be overwritten by the next one.
        self._poster_i = (self._poster_i + 1) % len(self._POSTER_BUFS)
        return self._POSTER_BUFS[self._poster_i]

    def _render_poster(self, video, dst_raw):
        """The first picture of a converted clip, as a raw fb0 frame. The
        clips are stored at the panel's size and already turned, so this is
        one decoded picture, scaled only if the panel differs."""
        try:
            subprocess.run(
                ['ffmpeg', '-y', '-v', 'error', '-i', video, '-frames:v', '1',
                 '-vf', 'scale=%d:%d,format=%s' % (self.fb_w, self.fb_h,
                                                   self._fb_pixfmt()),
                 '-f', 'rawvideo', dst_raw],
                capture_output=True, timeout=30)
            ok = os.path.exists(dst_raw) and os.path.getsize(dst_raw) > 0
            if ok:
                self._raw_item[dst_raw] = video       # its caption, if any
            return ok
        except Exception as e:
            logger.warning("First picture of %s failed: %s", video, e)
            return False

    def _poster_later(self, video):
        """Render `video`'s first picture in the background (while the clip
        before it plays). Returns a function giving the raw path once it is
        ready, None until then."""
        buf = self._next_poster_buf()
        done = {}

        def work():
            done['ok'] = self._render_poster(video, buf)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        return lambda: buf if done.get('ok') else None

    def _wait_photo(self, seconds, base_raw):
        """Hold the current photo for `seconds`, but keep the clock current: when
        the wall-clock minute rolls over, redraw the clock from the clean base.
        Returns early on stop / menu / hold, exactly like _wait(). While the
        hot-corner hold is drawing its ring we skip the refresh so the two don't
        fight over fb0."""
        end = time.monotonic() + seconds
        last_min = time.localtime().tm_min
        while time.monotonic() < end:
            if (self._stop.is_set() or self._menu_req.is_set()
                    or self._hold_req.is_set() or self._nav):
                return
            m = time.localtime().tm_min
            if m != last_min:
                last_min = m
                clk = self._clock_cfg()
                if clk['enabled'] and self._showing_photo and not self._hold_req.is_set():
                    self._overlay_clock(base_raw, clk)
            time.sleep(0.1)

    def _step(self, items, i):
        """The playlist index to show after `i` — the next one, or, after a
        tap on the left half, the photo before the one on screen (the same
        one again if it is the first). None: the round is over."""
        nav, self._nav = self._nav, 0
        if nav < 0 and self._shown_i is not None:
            for j in range(self._shown_i - 1, -1, -1):
                if not self._is_video(items[j]) and (
                        self._all_hidden or not self._is_hidden(items[j])):
                    return j
            return self._shown_i
        return i + 1 if i + 1 < len(items) else None

    def _next_photo(self, items, i):
        for j in range(i + 1, len(items)):
            if not self._is_video(items[j]) and (
                    self._all_hidden or not self._is_hidden(items[j])):
                return items[j]
        return None


def main():
    import sys
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    config_path = sys.argv[1] if len(sys.argv) > 1 else 'config_frame.yaml'
    cfg = {}
    try:
        with open(config_path) as f:
            cfg = yaml.safe_load(f) or {}
    except Exception:
        pass
    photos_dir = (cfg.get('photos', {}) or {}).get('base_dir', '/srv/frame/photos')
    show = NativeSlideshow(photos_dir, config_path, low_memory=True)

    # Set the stop flag on SIGTERM/SIGINT so the loop (and any playing video)
    # shuts down cleanly — a hard kill would leak the MMAL decoder component.
    def _handle(signum, frame):
        logger.info("Slideshow: signal %d, stopping", signum)
        show.stop()
    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    show.run()


if __name__ == '__main__':
    main()
