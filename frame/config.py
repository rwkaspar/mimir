"""Application state and configuration management."""

import json
import logging
import os
import secrets
import tempfile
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
        """Write current config back to YAML file."""
        write_config(self.config_path, self.config)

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
            with open(self._album_cache_path, 'w') as f:
                json.dump(self.album_name_cache, f, ensure_ascii=False, indent=2)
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

    def init_syncer(self):
        """Initialize the photo syncer (always, so cleanup works even with no albums)."""
        from frame.sync import PhotoSyncer
        self.syncer = PhotoSyncer(self.config)
        # Defer video transcoding to the sleep window while a sleep schedule is
        # active (display off = all cores free, no UI impact); do it inline if
        # sleep is disabled so videos are not stuck forever. Evaluated lazily
        # at each sync so it tracks the current schedule state.
        self.syncer.set_video_gate(self._should_transcode_videos_inline)

    def _should_transcode_videos_inline(self):
        return not getattr(getattr(self, 'energy_save', None), 'enabled', False)
