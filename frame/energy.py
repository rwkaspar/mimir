"""Energy save management and system info caching."""

import os
import json
import logging
import subprocess
import threading
import time
import socket
from pathlib import Path

from .services import DISPLAY_SERVICE

logger = logging.getLogger(__name__)


class SysinfoCache:
    """Background cache for system info to avoid slow shell calls on each request."""

    def __init__(self, photos_base_dir):
        self.photos_base = Path(photos_base_dir)
        self.data = {}
        self._update()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while True:
            time.sleep(30)
            self._update()

    def _update(self):
        info = {'hostname': socket.gethostname(), 'ips': [], 'tailscale_ip': ''}
        try:
            result = subprocess.run(
                ['tailscale', 'ip', '-4'], capture_output=True, text=True, timeout=5)
            ts = result.stdout.strip()
            if ts and result.returncode == 0:
                info['tailscale_ip'] = ts
        except Exception:
            pass
        try:
            result = subprocess.run(
                ['hostname', '-I'], capture_output=True, text=True, timeout=5)
            all_ips = result.stdout.strip().split()
            ts_ip = info['tailscale_ip']
            for ip in all_ips:
                if ':' in ip:
                    continue  # skip IPv6
                if ip == ts_ip:
                    continue  # exact match
                # CGNAT fallback: if tailscale CLI failed, detect by range
                if not ts_ip and self._is_cgnat(ip):
                    info['tailscale_ip'] = ip
                    continue
                info['ips'].append(ip)
        except Exception:
            pass
        try:
            from frame.wifi import current_ssid
            info['wifi_ssid'] = current_ssid()
        except Exception:
            info['wifi_ssid'] = ''
        try:
            with open('/sys/class/thermal/thermal_zone0/temp') as f:
                info['cpu_temp'] = round(int(f.read().strip()) / 1000, 1)
        except Exception:
            info['cpu_temp'] = None
        try:
            result = subprocess.run(
                ['df', '-h', '/'], capture_output=True, text=True, timeout=5)
            lines = result.stdout.strip().split('\n')
            if len(lines) > 1:
                parts = lines[1].split()
                info['disk'] = f"{parts[2]}/{parts[1]} ({parts[4]})"
        except Exception:
            info['disk'] = ''
        h_dir = self.photos_base / 'horizontal'
        v_dir = self.photos_base / 'vertical'
        h_count = len(list(h_dir.glob('*.jpg'))) if h_dir.exists() else 0
        v_count = len(list(v_dir.glob('*.jpg'))) if v_dir.exists() else 0
        h_videos = len(list(h_dir.glob('*.mp4'))) if h_dir.exists() else 0
        v_videos = len(list(v_dir.glob('*.mp4'))) if v_dir.exists() else 0
        info['h_photos'] = h_count
        info['v_photos'] = v_count
        info['h_videos'] = h_videos
        info['v_videos'] = v_videos
        info['photo_count'] = f"H: {h_count} / V: {v_count}"
        info['video_count'] = f"H: {h_videos} / V: {v_videos}"
        # Touchscreen detection
        try:
            result = subprocess.run(
                ['lsusb'], capture_output=True, text=True, timeout=5)
            info['touchscreen'] = '27c0:0859' in result.stdout
        except Exception:
            info['touchscreen'] = False
        self.data = info

    @staticmethod
    def _is_cgnat(ip):
        """Check if IP is in Tailscale CGNAT range 100.64.0.0/10."""
        try:
            parts = ip.split('.')
            if len(parts) != 4:
                return False
            first, second = int(parts[0]), int(parts[1])
            return first == 100 and 64 <= second <= 127
        except (ValueError, IndexError):
            return False

    def get(self):
        return self.data


class EnergySaveManager:
    """Manages sleep schedule by stopping/starting the display service.

    During sleep: stops the native slideshow (frees RAM + the HW video decoder
    so videos can transcode at full power, screen shows black console).
    On wake: restarts the slideshow.
    Touch-to-wake: reads raw input events during sleep to detect touch/tap.
    """

    SCHEDULE_FILE = '/tmp/frame-schedule.json'

    SLEEP_METHODS = ('hdmi', 'ddcci', 'dpms', 'brightness', 'black_only')

    # A frame that is plugged in during its sleep hours stays awake this long
    # (counted from power-on) before the schedule puts it to sleep. Without it
    # the panel went dark about 30 s after the logo: no time to scan the
    # power-on QR code, so someone whose frame sleeps most of the day had no
    # way to its settings. Only the schedule waits; "sleep now" does not.
    BOOT_GRACE_SECONDS = 300

    # What the wizard proposes (the owner can change it or switch it off):
    # new photos and videos arrive while the frame sleeps, and a low-memory
    # board converts videos only then.
    DEFAULT_SCHEDULE = {'enabled': True, 'off_time': '23:00', 'on_time': '07:00',
                        'weekdays': [0, 1, 2, 3, 4, 5, 6]}

    # After the wizard the frame stays awake this long, also when it was set
    # up during its sleep hours: whoever just set it up wants to see that it
    # shows pictures, not a black panel the moment they tap "Start".
    SETUP_GRACE_SECONDS = 600

    def __init__(self, app_state=None):
        self.app = app_state
        self.enabled = False
        self.off_time = '22:00'
        self.on_time = '07:00'
        self.weekdays = [0, 1, 2, 3, 4, 5, 6]  # all days (JS getDay: 0=Sun)
        self.sleeping = False
        # True when the current sleep was requested on-demand (HTTP /sleep, HA
        # OFF, the wizard test) rather than by the schedule. The scheduler must
        # NOT auto-wake such a sleep just because the clock is outside the
        # configured off-window — otherwise a manual sleep is undone within one
        # 30s _check() tick. Cleared on any wake.
        self._manual_sleep = False
        self._wake_timer = None   # threading.Timer for an auto-wake sleep timer
        self._wake_hint = None    # "HH:MM" to show on the pre-sleep splash
        self._wake_event = threading.Event()
        self._check_lock = threading.Lock()
        self._grace_logged = False
        self._awake_until = 0.0   # epoch: no scheduled sleep before this
        # Nobody home (Home Assistant says so via MQTT or /api/presence): the
        # frame sleeps like at night, whatever the clock says. Not stored on
        # disk on purpose - if Home Assistant goes away, the frame shows its
        # pictures again after the next restart instead of staying dark. HA's
        # retained command brings the state back after a restart.
        self.away = False
        self._healing = False   # a wake-healer thread is retrying a dropped panel
        self._sleep_healing = False  # a sleep-healer thread is retrying DDC standby
        # Sleep method from config
        config = app_state.config if app_state else {}
        self.method = config.get('energy_save', {}).get('method', 'ddcci')
        self.brightness = int(config.get('energy_save', {}).get('brightness', 100))
        self._load()
        self._thread = None
        # Called whenever power/brightness state changes, so the MQTT bridge can
        # push the new state to Home Assistant. Set by the bridge if enabled.
        self.on_state_change = None

    def start(self):
        """Start the sleep-check loop. Call after syncer is initialized."""
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _apply_schedule(self, data):
        self.enabled = bool(data.get('enabled', False))
        self.off_time = data.get('off_time', '22:00')
        self.on_time = data.get('on_time', '07:00')
        self.weekdays = data.get('weekdays', [0, 1, 2, 3, 4, 5, 6])

    def _schedule_dict(self):
        return {'enabled': self.enabled, 'off_time': self.off_time,
                'on_time': self.on_time, 'weekdays': list(self.weekdays)}

    def _load(self):
        """The schedule lives in the config (`energy_save.schedule`). It used
        to live only in /tmp, i.e. it was gone after every reboot and the frame
        stayed awake at night until someone set it again — that file is still
        read once, as a migration."""
        config = self.app.config if self.app else {}
        saved = (config.get('energy_save', {}) or {}).get('schedule')
        if isinstance(saved, dict):
            self._apply_schedule(saved)
            return
        try:
            with open(self.SCHEDULE_FILE) as f:
                self._apply_schedule(json.load(f))
        except Exception:
            return
        self._save()

    def _save(self):
        data = self._schedule_dict()
        path = getattr(self.app, 'config_path', None) if self.app else None
        if not path:
            return
        try:
            import yaml
            with open(path) as f:
                cfg = yaml.safe_load(f) or {}
            cfg.setdefault('energy_save', {})['schedule'] = data
            from frame.config import write_config
            write_config(path, cfg)
            self.app.config.setdefault('energy_save', {})['schedule'] = data
        except Exception as e:
            logger.error(f"Error saving schedule: {e}")

    def is_sleeping(self):
        return self.sleeping

    def get_schedule(self):
        return {
            'enabled': self.enabled,
            'off_time': self.off_time,
            'on_time': self.on_time,
            'weekdays': self.weekdays,
            'sleeping': self.sleeping,
            'boot_grace': self.sleep_due_in(),
            'away': self.away,
        }

    # An explicit wake while nobody is home (a guest taps the panel, someone
    # switches it on in Home Assistant) keeps the frame awake this long before
    # it goes back to sleep.
    AWAY_WAKE_HOLD_SECONDS = 1800

    def set_away(self, away):
        """Home Assistant presence: away=True when nobody is home.

        Coming home wakes the frame (outside its sleep hours), also from a
        "sleep now" before leaving; leaving puts it to sleep. Applied
        off-thread like a schedule change."""
        away = bool(away)
        if away == self.away:
            return
        if away and ((self.app.config if self.app else {}) or {}).get('variant') == 'eink':
            # An e-ink frame draws one picture a day and has no panel to
            # switch off; the LCD sleep steps would only get in its way.
            logger.info("Presence: nobody home - ignored on an e-ink frame")
            return
        self.away = away
        logger.info("Presence: %s", 'nobody home - frame sleeps'
                    if away else 'someone is home')
        if not away and self.sleeping:
            # Coming home also ends a "sleep now" - and its timer, which
            # would otherwise light the panel later, maybe in the night.
            self._manual_sleep = False
            self._cancel_wake_timer()
        self._notify_state()
        threading.Thread(target=self._check, daemon=True).start()

    def _uptime(self):
        try:
            with open('/proc/uptime') as f:
                return float(f.read().split()[0])
        except Exception:
            return None

    def boot_grace_left(self):
        """Seconds of the power-on grace period that are left (0 = over);
        also the time a just-finished setup keeps the frame awake."""
        held = max(0, int(self._awake_until - time.time()))
        up = self._uptime()
        if up is None:
            return held
        return max(held, int(self.BOOT_GRACE_SECONDS - up))

    def hold_awake(self, seconds):
        """Let the schedule put the frame to sleep no earlier than in
        `seconds` (a manual sleep is not held back)."""
        self._awake_until = max(self._awake_until, time.time() + seconds)
        self._grace_logged = False

    def has_stored_schedule(self):
        config = self.app.config if self.app else {}
        return isinstance((config.get('energy_save', {}) or {}).get('schedule'), dict)

    def sleep_due_in(self):
        """Seconds until the schedule puts the frame to sleep because it was
        switched on during its sleep hours; 0 when that is not the case. The
        slideshow shows the phone-remote QR code for exactly this long, with
        the schedule's wake time - so "nobody home" does not count here."""
        if self.sleeping or not self._scheduled_off():
            return 0
        return self.boot_grace_left()

    def _scheduled_off(self):
        if not self.enabled:
            return False
        try:
            return self._in_off_period()
        except Exception:
            return False

    def _should_sleep(self):
        return self.away or self._scheduled_off()

    def update_schedule(self, data):
        self.enabled = data.get('enabled', self.enabled)
        self.off_time = data.get('off_time', self.off_time)
        self.on_time = data.get('on_time', self.on_time)
        if 'weekdays' in data:
            self.weekdays = data['weekdays']
        self._save()
        # Apply off-thread, never inside the request: going to sleep stops the
        # slideshow, and when the change comes from the on-panel menu the
        # slideshow is the caller, waiting for this very answer. Applied
        # inline, each waited for the other until both timed out — the frame
        # ended up frozen, lit and deaf to touch.
        threading.Thread(target=self._check, daemon=True).start()

    def wake_display(self, hold=True):
        """Wake display immediately (runs the heavy wake off-thread).

        While nobody is home an explicit wake (touch, web, HA "on") keeps the
        frame up for AWAY_WAKE_HOLD_SECONDS; the sleep timer's own wake
        (hold=False) does not."""
        self._cancel_wake_timer()   # an explicit wake cancels a pending timer
        if hold and self.away:
            self.hold_awake(self.AWAY_WAKE_HOLD_SECONDS)
        if self.sleeping:
            threading.Thread(target=lambda: self._set_sleep(False), daemon=True).start()

    def sleep_now(self, wake_after_minutes=None):
        """Put the display to sleep immediately (HA/manual 'off').

        wake_after_minutes: if given (>0), auto-wake after that many minutes (the
        on-panel sleep timer). Touch-to-wake is NOT reliable on this unit — the
        DDC standby drops the touch USB entirely — so a manual sleep arms a timer
        to come back on its own. An earlier explicit wake cancels it.
        """
        if not self.sleeping:
            # Mark this as a manual sleep so the scheduler's _check() loop does
            # not immediately wake it back up when we're outside the off-window.
            self._manual_sleep = True
            self._cancel_wake_timer()
            if wake_after_minutes and wake_after_minutes > 0:
                # Wall-clock time the auto-wake will fire, for the pre-sleep hint.
                self._wake_hint = time.strftime(
                    '%H:%M', time.localtime(time.time() + wake_after_minutes * 60))
                t = threading.Timer(float(wake_after_minutes) * 60.0,
                                    self._timed_wake)
                t.daemon = True
                self._wake_timer = t
                t.start()
                logger.info("Manual sleep, auto-wake in %s min",
                            wake_after_minutes)
            else:
                self._wake_hint = None   # untimed sleep: don't show a stale time
            threading.Thread(target=lambda: self._set_sleep(True), daemon=True).start()

    def _timed_wake(self):
        """Fired by the sleep timer: wake unless already woken."""
        self._wake_timer = None
        if not self.sleeping:
            return
        if self._should_sleep():
            # Nobody home, or the night has come meanwhile: the sleep goes on,
            # now as theirs - a wake here only flashed the panel for 30 s.
            logger.info("Sleep timer elapsed, but %s: staying asleep",
                        'nobody is home' if self.away else 'it is sleep time')
            self._manual_sleep = False
            return
        logger.info("Sleep timer elapsed — waking")
        self.wake_display(hold=False)

    def _cancel_wake_timer(self):
        t = self._wake_timer
        self._wake_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def set_brightness(self, value):
        """Set the display backlight brightness (0-100) via DDC/CI (VCP 10)."""
        value = max(0, min(100, int(value)))
        self.brightness = value
        try:
            subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', '10', str(value)],
                           capture_output=True, timeout=10)
        except Exception as e:
            logger.warning(f"Failed to set brightness: {e}")
        self._notify_state()
        return value

    def get_brightness(self):
        return self.brightness

    def _notify_state(self):
        """Tell the MQTT bridge (if any) that power/brightness state changed."""
        cb = self.on_state_change
        if cb:
            try:
                cb()
            except Exception as e:
                logger.debug(f"state-change callback failed: {e}")

    def _wayland_env(self):
        """Get environment with Wayland display vars for wlr-randr/wlopm."""
        env = os.environ.copy()
        env['XDG_RUNTIME_DIR'] = '/tmp/frame-runtime'
        env['WAYLAND_DISPLAY'] = 'wayland-0'
        return env

    def _backlight_off(self):
        """Turn off backlight using configured method."""
        method = self.method
        if method == 'ddcci':
            self._ddc_sleep()
        elif method == 'dpms':
            # Run as our own user (the compositor runs as robert too); sudo would
            # strip WAYLAND_DISPLAY/XDG_RUNTIME_DIR so wlopm couldn't connect.
            subprocess.run(['wlopm', '--off', '*'],
                         capture_output=True, timeout=5, env=self._wayland_env())
        elif method == 'brightness':
            subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', '10', '0'],
                         capture_output=True, timeout=10)
        elif method == 'hdmi':
            subprocess.run(['wlr-randr', '--output', 'HDMI-A-1', '--off'],
                         capture_output=True, timeout=5, env=self._wayland_env())
        # black_only: no additional command (framebuffer already zeroed)

    def _display_is_on(self):
        """Panel power state via DDC/CI VCP D6: True = on, False = standby/off,
        None = unreachable (panel dropped off USB/DDC — the recurring
        over-current transient on this unit)."""
        try:
            out = subprocess.run(['sudo', '-n', 'ddcutil', 'getvcp', 'd6'],
                                 capture_output=True, text=True, timeout=8)
            s = (out.stdout or '') + (out.stderr or '')
            if (out.stderr or '').lstrip().startswith('sudo:'):
                # sudo itself refused (no NOPASSWD rule for ddcutil's real path).
                # That is a configuration fault, not a panel fault — say so,
                # loudly and once, instead of reporting "panel unreachable".
                self._warn_sudo(out.stderr.strip())
                return None
            if 'Display not found' in s or 'communication failed' in s.lower():
                return None
            if 'DPM: On' in s or 'sl=0x01' in s:
                return True
            if 'DPM:' in s or 'sl=0x' in s:
                return False
        except Exception as e:
            logger.debug("getvcp d6 failed: %s", e)
        return None

    _sudo_warned = False

    def _warn_sudo(self, msg):
        if not EnergySaveManager._sudo_warned:
            EnergySaveManager._sudo_warned = True
            logger.error(
                "ddcutil cannot run: sudo refused it (%s). The frame user needs "
                "a NOPASSWD sudoers rule for the REAL path of ddcutil (see "
                "`command -v ddcutil`, usually /usr/bin/ddcutil). Until that is "
                "fixed, sleep cannot switch the backlight off and wake cannot "
                "switch it back on.", msg)

    def _ddc_wake(self, retries=3):
        """Send the DDC wake (D6=1) and VERIFY the panel reports On. A single
        blind setvcp was unreliable: if the panel was asleep/half-dropped the
        command silently did nothing and the frame stayed black until someone
        intervened. Retry a few times; if it still won't confirm, hand off to a
        background healer that keeps trying until the panel re-appears."""
        for _ in range(max(1, retries)):
            subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', 'd6', '1'],
                           capture_output=True, timeout=10)
            if self._display_is_on() is True:
                return True
            time.sleep(2)
        self._start_wake_healer()
        return False

    def _ddc_sleep(self, retries=3):
        """Send the DDC standby (D6=4) and VERIFY the panel reports Off. The
        symmetric twin of _ddc_wake: a single blind `setvcp d6 4` is unreliable
        on this unit's flaky DDC bus (DDCRC_READ_ALL_ZERO) — if the write is lost
        the backlight silently stays ON for the entire sleep (the recurring
        "backlight on in sleep" symptom). Retry until the panel confirms standby.
        _display_is_on() returns False for standby, None if the panel is
        unreachable (dropped off USB) — in which case there is no backlight to
        worry about, so we stop retrying and just warn."""
        for _ in range(max(1, retries)):
            subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', 'd6', '4'],
                           capture_output=True, timeout=10)
            state = self._display_is_on()
            if state is False:
                return True
            time.sleep(2)
        # Didn't confirm standby — either the panel still reports On (write lost
        # on the flaky bus) or it reads as unreachable (None) during a transient
        # DDC drop. Both can leave the backlight ON for the whole sleep, which is
        # the recurring symptom. A single blind retry already failed, so hand off
        # to a background healer that keeps re-issuing standby every 60s until the
        # panel confirms Off (or the frame wakes) — the symmetric twin of the
        # wake healer.
        logger.warning("Sleep: panel did not confirm DDC standby after retries "
                       "(backlight may stay on) — flaky DDC bus; starting healer")
        self._start_sleep_healer()
        return False

    def _start_wake_healer(self):
        """Background retry loop for a panel that won't wake (USB/DDC dropped).
        Re-issues the DDC wake every 60s until the panel confirms On or the frame
        is put back to sleep — so a panel that re-enumerates hours later comes
        back on its own instead of staying black until a manual wake."""
        if self._healing:
            return
        self._healing = True
        threading.Thread(target=self._wake_heal_loop, daemon=True).start()

    def _wake_heal_loop(self):
        logger.warning("Wake: panel not responding to DDC (likely USB/DDC "
                       "dropped) — healer will retry every 60s until it returns")
        try:
            for attempt in range(1, 181):   # cap ~3h of 60s ticks
                if self.sleeping:
                    return
                time.sleep(60)
                if self.sleeping:
                    return
                subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', 'd6', '1'],
                               capture_output=True, timeout=10)
                if self._display_is_on() is True:
                    logger.info("Wake healer: panel back On after %d retr%s",
                                attempt, 'y' if attempt == 1 else 'ies')
                    return
            # A frame that is supposed to be awake must never settle for a
            # black panel: after the dense phase keep trying, just less often.
            logger.warning("Wake healer: panel still not On after ~3h — "
                           "continuing every 10 min")
            while not self.sleeping:
                time.sleep(600)
                if self.sleeping:
                    return
                subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', 'd6', '1'],
                               capture_output=True, timeout=10)
                if self._display_is_on() is True:
                    logger.info("Wake healer: panel back On (late recovery)")
                    return
        finally:
            self._healing = False

    def _start_sleep_healer(self):
        """Background retry loop for a panel that won't enter DDC standby (write
        lost / bus dropped at sleep time). Re-issues the DDC standby every 60s
        until the panel confirms Off or the frame is woken — so a flaky bus at
        the moment of sleep no longer leaves the backlight ON all night (it comes
        off within ~a minute instead). Symmetric twin of _start_wake_healer."""
        if self._sleep_healing:
            return
        self._sleep_healing = True
        threading.Thread(target=self._sleep_heal_loop, daemon=True).start()

    def _sleep_heal_loop(self):
        logger.warning("Sleep: backlight not confirmed off — healer will retry "
                       "DDC standby every 60s until it goes dark")
        try:
            for attempt in range(1, 181):   # cap ~3h of 60s ticks
                if not self.sleeping:
                    return  # woken → wake path owns the panel now
                time.sleep(60)
                if not self.sleeping:
                    return
                subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', 'd6', '4'],
                               capture_output=True, timeout=10)
                if self._display_is_on() is False:
                    logger.info("Sleep healer: backlight confirmed off after "
                                "%d retr%s", attempt,
                                'y' if attempt == 1 else 'ies')
                    return
            logger.warning("Sleep healer: gave up after ~3h, panel never "
                           "confirmed standby")
        finally:
            self._sleep_healing = False

    def _backlight_on(self):
        """Turn on backlight using configured method."""
        method = self.method
        if method == 'ddcci':
            self._ddc_wake()
        elif method == 'dpms':
            subprocess.run(['wlopm', '--on', '*'],
                         capture_output=True, timeout=5, env=self._wayland_env())
        elif method == 'brightness':
            subprocess.run(['sudo', '-n', 'ddcutil', 'setvcp', '10', '100'],
                         capture_output=True, timeout=10)
        elif method == 'hdmi':
            subprocess.run(['wlr-randr', '--output', 'HDMI-A-1', '--on'],
                         capture_output=True, timeout=5, env=self._wayland_env())
        # black_only: no additional command

    def _show_sleep_hint(self, seconds=2.5):
        """Draw a brief centred 'going to sleep — back at HH:MM' splash to fb0.

        Called while the slideshow is stopped (we own the framebuffer). Reuses
        the native UI's FbCanvas so orientation/rotation match the panel. Best
        effort: any failure is swallowed and sleep continues to the black-out."""
        try:
            from frame import native_ui
            orient = 'horizontal'
            if self.app and getattr(self.app, 'config', None):
                orient = self.app.config.get('frame', {}).get('orientation', 'horizontal')
            canvas = native_ui.FbCanvas(orientation=orient)
            canvas.clear((16, 18, 22))
            canvas.paste_logo(x=48, y=40, width=150)
            d = canvas.draw()
            cx, cy = canvas.w // 2, canvas.h // 2
            big = canvas.font(max(28, canvas.h // 16))
            small = canvas.font(max(20, canvas.h // 30))
            title_y = cy if not self._wake_hint else cy - canvas.h // 20
            lang = ((self.app.config if self.app else {}).get('frame', {})
                    or {}).get('language', 'de')
            title, back = (('Frame is asleep', 'Back on at %s') if lang == 'en'
                           else ('Rahmen schläft', 'Wieder an um %s Uhr'))
            d.text((cx, title_y), title, font=big,
                   fill=(236, 238, 240), anchor='mm')
            if self._wake_hint:
                d.text((cx, cy + canvas.h // 20),
                       back % self._wake_hint, font=small,
                       fill=(150, 156, 164), anchor='mm')
            canvas.flush()
            time.sleep(seconds)
        except Exception as e:
            logger.debug('sleep hint render failed: %s', e)

    def _set_sleep(self, sleep):
        try:
            if sleep and not self.sleeping:
                self.sleeping = True
                self._notify_state()  # reflect "off" in HA immediately
                # Stop the slideshow to free RAM + the HW decoder and release the
                # display (returns to Linux console/framebuffer).
                # A slow stop must not abort the rest: systemd finishes the stop
                # on its own, and without the steps below the panel would stay
                # lit on a dead picture while we believe the frame is asleep.
                try:
                    subprocess.run(['sudo', 'systemctl', 'stop', DISPLAY_SERVICE],
                                   capture_output=True, timeout=30)
                except subprocess.TimeoutExpired:
                    logger.warning("Sleep: %s is slow to stop; going on", DISPLAY_SERVICE)
                time.sleep(1)
                # Brief splash telling the viewer WHEN the frame comes back — the
                # slideshow has released fb0, so we own it now. Touch-to-wake is
                # unreliable (ddcci drops the touch USB), so we never promise a
                # tap; we show the actual wake time instead. Then black out.
                self._show_sleep_hint()
                # Fill framebuffer with black — keeps HDMI signal active
                # (avoids ANMITE "no signal" blue screen that DPMS causes)
                subprocess.run(['sudo', 'dd', 'if=/dev/zero', 'of=/dev/fb0',
                                'bs=1M', 'count=10'],
                             capture_output=True, timeout=5)
                # Hide console cursor and prevent text from appearing
                subprocess.run(['sudo', 'sh', '-c',
                                'setterm --cursor off --blank force --powerdown 0 > /dev/tty1'],
                             capture_output=True, timeout=5)
                # Start touch-to-wake listener BEFORE backlight off
                # (DDC/CI standby may cut USB power, killing the touchscreen)
                self._wake_event.clear()
                threading.Thread(target=self._touch_wake_listener, daemon=True).start()
                time.sleep(0.2)  # let listener open FDs while devices exist
                # Turn off backlight via configured method
                self._backlight_off()
                logger.info(f"Sleep: stopped display ({self.method}), framebuffer black")
                # Auto-update from GitHub (cage stopped = more RAM for git/pip)
                self._run_update()
                # Trigger photo sync during sleep
                syncer = self.app.syncer if self.app else None
                if syncer:
                    logger.info("Sleep: triggering photo sync (videos at full power)")
                    # Display is off during sleep → transcode videos now, using
                    # all cores at normal priority.
                    syncer.run_sync(allow_videos=True, full_power=True)
                else:
                    logger.warning("Sleep: syncer not initialized, skipping sync")
            elif not sleep and self.sleeping:
                self._wake_event.set()  # stop touch listener
                # Stop any running sync before starting cage (free RAM for Chromium)
                syncer = self.app.syncer if self.app else None
                if syncer:
                    # Stopping the sync ends a conversion in progress within a
                    # second, ffmpeg included (its whole process group), BEFORE
                    # the display comes back - otherwise the slideshow's HW
                    # decoder and ffmpeg fight over the RAM. The clip is not
                    # counted as failed; it is redone on the next sleep.
                    # (Killing only ffmpeg, as before, made the conversion try
                    # the clip again with one thread and as letterbox, with
                    # the slideshow back on the screen.)
                    syncer.stop()
                    for i in range(30):
                        if not syncer.get_status().get('running'):
                            break
                        if i == 5:
                            # Still busy: an ffmpeg outside a conversion (a
                            # clip being cut) - the old way, as a last resort.
                            subprocess.run(['pkill', '-9', '-f', 'ffmpeg'],
                                           capture_output=True)
                        time.sleep(1)
                    logger.info("Wake: stopped sync (and any conversion)")
                # Start the slideshow again (it grabs DRM master + decoder)
                subprocess.run(['sudo', 'systemctl', 'start', DISPLAY_SERVICE],
                             capture_output=True, timeout=15)
                # Give it a moment to take the display before the backlight returns
                time.sleep(3)
                # Restore backlight via configured method
                self._backlight_on()
                self.sleeping = False
                self._manual_sleep = False  # any wake clears the manual override
                logger.info(f"Wake: started display service ({self.method})")
                self._notify_state()  # reflect "on" in HA
        except Exception as e:
            logger.error(f"Sleep control error: {e}")

    def _run_update(self):
        """Run update.sh during sleep — and restart the server once the frame
        is awake again if new code is waiting.

        update.sh never restarts the server it is called from, nor one that
        sleeps (the 04:00 run): the sleep lives only in this process, and a
        restarted server would forget it — after a manual "sleep now" the
        panel would stay dark while the server believes it is awake. It
        leaves .mimir-restart-pending instead. The wake starts the slideshow
        from disk (new code already); the server follows a minute later."""
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        marker = os.path.join(repo_dir, '.mimir-restart-pending')

        def restart_after_wake():
            while self.sleeping:
                time.sleep(30)
            time.sleep(60)            # let the wake settle first
            if self.sleeping or not os.path.exists(marker):
                return                # asleep again: that sleep's update re-arms
            logger.info("Update: restarting the server for the new code")
            ok = False
            try:
                os.remove(marker)
                ok = subprocess.run(
                    ['sudo', '-n', 'systemctl', 'restart', 'photo_frame_server'],
                    capture_output=True, timeout=60).returncode == 0
            except Exception as e:
                logger.warning("Update: server restart failed: %s", e)
            if not ok:
                # No restart (no sudoers rule?): keep the note; the next boot
                # runs the new code in any case.
                logger.warning("Update: could not restart the server")
                Path(marker).touch()

        watch = getattr(self, '_restart_watch', None)
        if watch is None or not watch.is_alive():
            self._restart_watch = threading.Thread(target=restart_after_wake, daemon=True)
            self._restart_watch.start()

        config = self.app.config if self.app else {}
        update_script = os.path.join(repo_dir, 'scripts', 'update.sh')
        if not os.path.exists(update_script):
            logger.warning("Sleep: update.sh not found, skipping update")
            return
        try:
            logger.info("Sleep: running git pull (update.sh)")
            result = subprocess.run(
                ['bash', update_script],
                capture_output=True, text=True, timeout=120,
                cwd=repo_dir)
            for line in result.stdout.strip().split('\n'):
                if line:
                    logger.info(f"Sleep update: {line}")
            if result.returncode != 0:
                logger.warning(f"Sleep update: exited {result.returncode}")
                if result.stderr:
                    logger.warning(f"Sleep update stderr: {result.stderr[:200]}")
        except subprocess.TimeoutExpired:
            logger.warning("Sleep update: timed out after 120s")
        except Exception as e:
            logger.error(f"Sleep update error: {e}")

    def test_sleep_method(self, method, duration=8):
        """Test a sleep method EXACTLY like real sleep does it.

        Real sleep stops the display service first, so the panel sees a static
        signal — which DDC/CI power-off (ddcci) needs to take effect; with the
        compositor still rendering, many monitors ignore it. A test that only
        toggled the backlight command (compositor running) was therefore
        misleading (ddcci looked like "no reaction"). So replicate the real
        flow: stop cage, black the framebuffer, run the method, wait, then
        restore. Does NOT run update/sync. Call from a background thread — this
        kills the kiosk, so the wizard page reloads afterwards.
        """
        saved = self.method
        self.method = method
        try:
            # Brief head start so the wizard's localStorage write (resume step)
            # is flushed to disk before cog is killed by stopping the kiosk.
            time.sleep(2)
            subprocess.run(['sudo', 'systemctl', 'stop', DISPLAY_SERVICE],
                           capture_output=True, timeout=15)
            time.sleep(1)
            subprocess.run(['sudo', 'dd', 'if=/dev/zero', 'of=/dev/fb0',
                            'bs=1M', 'count=10'], capture_output=True, timeout=5)
            subprocess.run(
                ['sudo', 'sh', '-c',
                 'setterm --cursor off --blank force --powerdown 0 > /dev/tty1'],
                capture_output=True, timeout=5)
            self._backlight_off()
            time.sleep(max(1, int(duration)))
        except Exception as e:
            logger.error(f"Sleep test error: {e}")
        finally:
            try:
                self._backlight_on()
            except Exception:
                pass
            # Always bring the display back, even if the method failed.
            subprocess.run(['sudo', 'systemctl', 'start', DISPLAY_SERVICE],
                           capture_output=True, timeout=15)
            self.method = saved

    def _touch_wake_listener(self):
        """Listen for touch/input events during sleep to trigger wake.

        Opens input devices early (before backlight off) so FDs exist even if
        DDC/CI standby later cuts USB power.  Re-scans periodically in case
        devices disappear and reappear.
        """
        import glob
        import select

        RESCAN_INTERVAL = 5  # seconds

        def open_devices():
            fds = []
            for dev in glob.glob('/dev/input/event*'):
                try:
                    fds.append(os.open(dev, os.O_RDONLY | os.O_NONBLOCK))
                except Exception:
                    pass
            return fds

        def close_fds(fds):
            for fd in fds:
                try:
                    os.close(fd)
                except Exception:
                    pass

        fds = open_devices()
        if fds:
            logger.info(f"Touch wake: listening on {len(fds)} input devices")
        else:
            logger.warning("Touch wake: no input devices found")
        last_rescan = time.time()

        try:
            while not self._wake_event.is_set():
                # Re-scan for devices if we lost them (USB power restored)
                if not fds and time.time() - last_rescan > RESCAN_INTERVAL:
                    fds = open_devices()
                    if fds:
                        logger.info(f"Touch wake: found {len(fds)} devices on rescan")
                    last_rescan = time.time()

                if not fds:
                    self._wake_event.wait(timeout=1.0)
                    continue

                try:
                    readable, _, _ = select.select(fds, [], [], 1.0)
                except (OSError, ValueError):
                    # FDs became invalid (USB disconnected by monitor standby)
                    close_fds(fds)
                    fds = []
                    logger.info("Touch wake: input devices lost, will re-scan")
                    continue

                for fd in readable:
                    try:
                        data = os.read(fd, 4096)
                        if data and self.sleeping:
                            logger.info("Touch wake: input detected, waking display")
                            self.wake_display()
                            return
                    except OSError:
                        # Single device disconnected
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                        fds.remove(fd)
        finally:
            close_fds(fds)

    def _check(self):
        # One at a time: the 30 s loop and a schedule change may both get here.
        if not self._check_lock.acquire(blocking=False):
            return
        try:
            self._check_locked()
        finally:
            self._check_lock.release()

    def _check_locked(self):
        # Asleep at night (schedule) or while nobody is home (presence). A
        # schedule that is switched off only leaves the presence.
        scheduled = self._scheduled_off()
        should_sleep = scheduled or self.away
        if should_sleep and not self.sleeping:
            left = self.boot_grace_left()
            if left > 0:
                if not self._grace_logged:
                    self._grace_logged = True
                    logger.info("%s, but just switched on, set up or woken: "
                                "staying awake for another %d s",
                                'Sleep hours' if scheduled else 'Nobody home', left)
                return
            # The splash names the wake time only when there is one: nobody
            # knows when someone comes home.
            self._wake_hint = self.on_time if scheduled and not self.away else None
            self._set_sleep(True)
        elif not should_sleep and self.sleeping and not self._manual_sleep:
            # Only auto-wake sleeps the SCHEDULE itself started. A manual/HA
            # sleep stays asleep until an explicit wake (HTTP /wake, HA ON, or a
            # touch), so an on-demand "off" isn't undone seconds later.
            self._set_sleep(False)

    def _loop(self):
        while True:
            self._check()
            time.sleep(30)

    def _in_off_period(self):
        from datetime import datetime
        now = datetime.now()
        now_mins = now.hour * 60 + now.minute
        # JS getDay(): 0=Sunday, 1=Monday, ..., 6=Saturday
        # Python weekday(): 0=Monday, ..., 6=Sunday → convert
        js_day = (now.weekday() + 1) % 7
        off_parts = self.off_time.split(':')
        on_parts = self.on_time.split(':')
        off_mins = int(off_parts[0]) * 60 + int(off_parts[1])
        on_mins = int(on_parts[0]) * 60 + int(on_parts[1])

        if off_mins > on_mins:
            # e.g. 22:00 - 07:00 (overnight)
            in_period = now_mins >= off_mins or now_mins < on_mins
            # Check weekday: if after off_time, check today; if before on_time, check yesterday
            if now_mins >= off_mins:
                day_to_check = js_day
            else:
                day_to_check = (js_day - 1) % 7
        else:
            # e.g. 01:00 - 06:00 (same day)
            in_period = off_mins <= now_mins < on_mins
            day_to_check = js_day

        if not in_period:
            return False
        return day_to_check in self.weekdays
