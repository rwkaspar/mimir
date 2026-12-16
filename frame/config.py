"""Application state and configuration management."""

import json
import logging
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


def write_config(path, cfg):
    """Write the YAML config so that a power cut leaves the old file or the
    new one, never an empty one. Opening the config with 'w' truncated it
    first; a frame unplugged in that moment came back with an empty config
    and had forgotten its albums, its Wi-Fi setup and its access token.

    Written to a temporary file in the same directory, flushed to the card,
    then put in place with one rename."""
    path = str(path)
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.',
                               suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            yaml.dump(cfg, f, default_flow_style=False)
            f.flush()
            os.fsync(f.fileno())
        try:
            # mkstemp makes the file 0600; keep what the config had.
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)              # the rename itself reaches the card
        finally:
            os.close(dfd)
    except OSError:
        pass


class AppState:
    """Central application state replacing global singletons.

    Holds config, syncer, energy manager, sysinfo cache, wifi manager,
    and album name cache. Passed to the HTTP handler factory.
    """

    def __init__(self, config_path: str):
        # The web server answers requests in parallel (frame/server.py). Two
        # saves at once wrote into the same file — a config cut in half — and
        # two requests could each start a syncer. This lock guards the file
        # writes and the syncer's creation.
        self.lock = threading.RLock()
        self.config_path = config_path
        self.config = self.load_config()
        self.syncer = None
        self.energy_save = None
        self.sysinfo_cache = None
        self.wifi_manager = None
        self.mqtt_bridge = None
        self.connect_client = None
        self.album_name_cache = {}  # url -> resolved album name
        self._album_cache_path = Path(self.config_path).parent / '.album_names.json'
        self._load_album_cache()
        self.wizard_mode = False
        # Access token gates remote (non-localhost) access to the web UI/API so
        # nobody on the LAN can read album share links or control the frame.
        self.access_token = self._ensure_access_token()

    def _ensure_access_token(self) -> str:
        """Return the persistent access token, generating one on first run."""
        sec = self.config.setdefault('security', {})
        token = sec.get('access_token')
        if not token:
            token = secrets.token_urlsafe(24)
            sec['access_token'] = token
            try:
                self.save_config()
            except Exception as e:
                logger.warning(f"Could not persist access token: {e}")
        return token

    def load_config(self) -> dict:
        """Load config from YAML file."""
        with open(self.config_path, 'r') as f:
            return yaml.safe_load(f) or {}

    def save_config(self):
        """Write current config back to YAML file: whole or not at all (see
        write_config), one writer at a time — requests run in threads."""
        with self.lock:
            try:
                write_config(self.config_path, self.config)
            except OSError:
                # A folder we may not write in: in place, as before.
                with open(self.config_path, 'w') as f:
                    yaml.dump(self.config, f, default_flow_style=False)

    def _load_album_cache(self):
        """Load persisted album name cache from disk."""
        try:
            if self._album_cache_path.exists():
                with open(self._album_cache_path) as f:
                    self.album_name_cache = json.load(f)
                logger.debug(f"Loaded {len(self.album_name_cache)} cached album names")
        except Exception as e:
            logger.warning(f"Failed to load album name cache: {e}")
            self.album_name_cache = {}

    def save_album_cache(self):
        """Persist album name cache to disk."""
        try:
            with self.lock:
                text = json.dumps(dict(self.album_name_cache), ensure_ascii=False,
                                  indent=2)
                with open(self._album_cache_path, 'w') as f:
                    f.write(text)
        except Exception as e:
            logger.warning(f"Failed to save album name cache: {e}")

    def has_album_sources(self) -> bool:
        """Check if any real photo album sources are configured."""
        def has_real_urls(urls):
            return any(u for u in urls if u and 'REPLACE_ME' not in u and 'example.com' not in u)
        for key in ('synology', 'google_photos', 'immich', 'icloud', 'nextcloud',
                    'amazon_photos'):
            if has_real_urls(self.config.get(key, {}).get('share_urls', [])):
                return True
        return False

    def ensure_syncer(self):
        """The syncer, created if there is none yet — once, also when two
        requests ask at the same moment."""
        with self.lock:
            if self.syncer is None:
                self.init_syncer()
            return self.syncer

    def init_syncer(self):
        """Initialize the photo syncer (always, so cleanup works even with no albums)."""
        from frame.sync import PhotoSyncer
        self.syncer = PhotoSyncer(self.config)
        # Whether a sync that is not the night's may convert videos.
        # Evaluated at each sync so it tracks the current schedule.
        self.syncer.set_video_gate(self._should_transcode_videos_inline)
        self._start_auto_sync()

    def _should_transcode_videos_inline(self):
        """With a sleep schedule, videos are converted while the frame
        sleeps (display off, every core free). Without one, a Pi 4/5 converts
        them with the display up at low priority; a low-memory board never
        does: it had to stop the slideshow for it, and the panel stayed dark
        for the whole sync. There the videos wait until a schedule is set."""
        from frame.hardware import is_low_memory
        if getattr(getattr(self, 'energy_save', None), 'enabled', False):
            return False
        return not is_low_memory()

    # A sync used to run only on the wizard's "Start", an album change, a
    # button, Home Assistant or the start of the night. A power cut during
    # the first sync left the frame with half its pictures until the next
    # night, and a frame without a schedule never synced again by itself.
    AUTO_SYNC_DELAY_S = 90          # after start-up: the slideshow first
    AUTO_SYNC_EVERY_S = 24 * 3600   # without a sleep schedule
    AUTO_SYNC_CHECK_S = 600

    def _start_auto_sync(self):
        if getattr(self, '_auto_sync_thread', None) is not None:
            return
        self._auto_sync_thread = threading.Thread(
            target=self._auto_sync_loop, name='auto-sync', daemon=True)
        self._auto_sync_thread.start()

    def _auto_sync_due(self, started_at, now):
        """Whether to start a sync now (photos; videos as the gate allows).
        `started_at` is when this loop last started one (None: not yet)."""
        from frame.services import variant
        syncer = self.syncer
        if syncer is None or not self.config.get('setup_complete'):
            return False
        if variant(self.config) == 'eink':
            return False                # its wake cycle asks for the sync
        if not self.has_album_sources():
            return False
        es = getattr(self, 'energy_save', None)
        if es is not None and getattr(es, 'sleeping', False):
            return False                # the night's sync is the one
        status = syncer.get_status()
        if status.get('running'):
            return False
        last = max(started_at or 0, status.get('last_sync') or 0)
        if not last:
            return True                 # once after start-up (unless one ran)
        if es is not None and getattr(es, 'enabled', False):
            return False                # the nightly sync covers the day
        return now - last >= self.AUTO_SYNC_EVERY_S

    def _auto_sync_loop(self):
        time.sleep(self.AUTO_SYNC_DELAY_S)
        started_at = None
        while True:
            try:
                if self._auto_sync_due(started_at, time.time()):
                    logger.info("Auto sync: %s", 'after start-up' if started_at is None
                                else 'daily (no sleep schedule)')
                    started_at = time.time()
                    self.syncer.run_sync()
            except Exception as e:
                logger.warning(f"Auto sync check failed: {e}")
            time.sleep(self.AUTO_SYNC_CHECK_S)
