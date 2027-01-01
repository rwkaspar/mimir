"""Photo sync from multiple sources to local storage."""

import sys
import json
import os
import time
import shutil
import logging
import subprocess
import threading
from pathlib import Path
from typing import Dict, Any

import yaml

from frame.clients import (SynologyPhotosClient, GooglePhotosClient, ImmichClient,
                            ICloudSharedAlbumClient, NextcloudClient,
                            AmazonPhotosClient)
from frame.database import PhotoDatabase
from frame.processing import photo_facts, process_photo_in_subprocess
from frame.video import (transcode_video_in_subprocess, trim_clip, retag_clip,
                         file_location)
from frame.geocode import fill_place_names
from frame.hardware import is_low_memory

logger = logging.getLogger(__name__)


def _list_media(orient_dir: Path):
    """List all media files (photos + videos) in an orientation directory."""
    if not orient_dir.exists():
        return []
    return list(orient_dir.glob('*.jpg')) + list(orient_dir.glob('*.mp4'))


def _count_media(orient_dir: Path) -> int:
    return len(_list_media(orient_dir))


# Register HEIF opener if available
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass


def _code_version() -> str:
    """Short id of the code that is running ('' when it cannot be told)."""
    try:
        repo = Path(__file__).resolve().parent.parent
        out = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--short', 'HEAD'],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else ''
    except Exception:
        return ''


class PhotoSyncer:
    """Manages photo sync from Synology Photos to local storage."""

    def __init__(self, config: dict):
        self._config = config
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._phase = 'idle'
        self._progress = {}
        self._last_error = None
        # Albums the last run could not open: [{'source', 'album', 'reason'}].
        # A sync that skips an album still "succeeds" — without this list the
        # owner only sees that no pictures arrive.
        self._album_errors = []
        self._last_sync_at = None   # epoch of the last SUCCESSFUL sync (for the UI)
        self._thread = None
        self._restart_requested = False
        self._restart_args = (None, False)   # (allow_videos, full_power)
        self._video_gate = None
        self._allow_videos = True
        self._full_power = False
        # Videos the last run left for the night (low-memory board, display
        # on): the phone page says why they have not arrived.
        self._videos_waiting = 0
        # The last run left items for want of room on the card; shown on the
        # phone page (a full card used to show only "no new pictures").
        self._card_full = False

    def set_video_gate(self, fn):
        """Set a predicate deciding whether a normal (non-sleep) sync may
        transcode videos: True = do them inline now, False = defer until a
        sleep-triggered sync (display off, all cores free)."""
        self._video_gate = fn

    @staticmethod
    def _videos_allowed(allow_videos, full_power):
        """A low-memory board converts only with the display off. It used to
        stop the slideshow for a daytime conversion, and the panel stayed
        dark until the whole sync was over; whoever asks, its videos wait."""
        if allow_videos and not full_power and is_low_memory():
            return False
        return allow_videos

    def run_sync(self, allow_videos=None, full_power=False):
        """Start a sync in a background thread. No-op if already running.

        allow_videos: True/False forces video handling; None asks the gate.
        full_power: the display is off (sleep), so a transcode may use every
        core at normal priority.
        """
        with self._lock:
            if self._running:
                if full_power and not self._full_power:
                    # The frame went to sleep during a day sync (one started
                    # after power-on, a button): that one has no videos on a
                    # small board, and the night's would be skipped. It
                    # takes over as soon as the day sync stops.
                    logger.info("Sleep: the running sync makes way for the night's")
                    self._restart_requested = True
                    self._restart_args = (allow_videos, full_power)
                    self._stop_event.set()
                    return
                logger.info("Sync already running, skipping")
                return
            if allow_videos is None:
                try:
                    allow_videos = self._video_gate() if self._video_gate else True
                except Exception:
                    allow_videos = False
            self._allow_videos = self._videos_allowed(allow_videos, full_power)
            self._full_power = full_power
            self._running = True
            self._stop_event.clear()
            self._last_error = None

        self._thread = threading.Thread(target=self._sync_worker, daemon=True)
        self._thread.start()

    # Room always left free on the card: the database, the journal and the
    # next photo must fit, or the night ends in "database or disk is full"
    # (13 Dec 2026, a 32 GB card with 476 MB left).
    MIN_FREE_MB = 300
    # A video needs, besides its original: the scaled copy the conversion
    # works from (near lossless, a few hundred MB a minute) and the new clip.
    VIDEO_ROOM_MB = 1024
    # Size assumed for a video whose size the album does not say (Google,
    # Amazon). 1 GB kept every such video away from a card with 2 GB free,
    # though a phone minute is 100-400 MB; the real size is checked again
    # once it is downloaded (_room_after_download).
    UNKNOWN_VIDEO_MB = 300
    # Converted clips smaller than this cannot run much over a minute.
    TRIM_CHECK_MB = 40

    @classmethod
    def _room_for(cls, base_dir, media_type, filesize) -> bool:
        """Whether the card has room to download and convert this item."""
        try:
            free_mb = shutil.disk_usage(base_dir).free / (1024 * 1024)
        except OSError:
            return True
        need = cls.MIN_FREE_MB
        if media_type == 'video':
            size_mb = (filesize or 0) / (1024 * 1024) or cls.UNKNOWN_VIDEO_MB
            need += size_mb + cls.VIDEO_ROOM_MB
        return free_mb >= need

    # Clips already looked at by _trim_long_clips (name -> size): a Pi 4/5
    # keeps large clips that are a minute long, and probing every one of
    # them again each night only kept the card busy.
    TRIM_CHECKED_FILE = '.trim_checked.json'

    @classmethod
    def _room_after_download(cls, base_dir) -> bool:
        """A video is on the card: whether its conversion still fits."""
        try:
            free_mb = shutil.disk_usage(base_dir).free / (1024 * 1024)
        except OSError:
            return True
        return free_mb >= cls.MIN_FREE_MB + cls.VIDEO_ROOM_MB

    @staticmethod
    def _disk_full_error(e) -> bool:
        text = str(e).lower()
        return (getattr(e, 'errno', None) == 28 or 'disk is full' in text
                or 'no space left' in text)

    def _free_mb(self):
        base_dir = Path(self._config.get('photos', {}).get('base_dir', '/srv/frame/photos'))
        try:
            return int(shutil.disk_usage(base_dir).free / (1024 * 1024))
        except OSError:
            return None

    # Clips whose colour tags were checked by _retag_clips (name -> size).
    COLOUR_CHECKED_FILE = '.colour_checked.json'

    # Old Google photos per run: ~64 KB each, a few minutes for all of them.
    FACTS_PER_RUN = 1000

    def _backfill_google_facts(self, db, download_urls, item_client_map,
                               gph_clients) -> int:
        """Google photos processed before the frame read the originals'
        EXIF have no place: read only the head of each original (its EXIF)
        and note when and where. The picture itself stays as it is."""
        todo = db.facts_unchecked('gph_', self.FACTS_PER_RUN)
        found = 0
        for item_id in todo:
            if self._stop_event.is_set():
                break
            url = download_urls.get(item_id)
            info = item_client_map.get(item_id)
            if not url or not info or info[0] != 'google':
                continue
            head = gph_clients[info[1]].read_head(url)
            if not head:
                continue            # not reachable now: asked again next time
            taken, lat, lon = photo_facts(head)
            db.fill_facts(item_id, taken, lat, lon)
            found += lat is not None
        if todo:
            logger.info(f"Google: read when/where of {len(todo)} older photo(s), "
                        f"{found} with a place")
        return found

    def _name_places(self, db, base_dir):
        """Town names where the albums give only GPS (Google, clips): the
        clips' own positions are read once, then OpenStreetMap is asked per
        rounded grid cell (frame/geocode.py). Only with the place caption on
        and the owner not having turned the lookup off."""
        for item_id, name in db.videos_unchecked():
            if self._stop_event.is_set():
                return
            path = next((p for p in (base_dir / 'vertical' / name,
                                     base_dir / 'horizontal' / name)
                         if p.exists()), None)
            pos = file_location(str(path)) if path else None
            db.fill_facts(item_id, 0, *(pos or (None, None)))
        info = self._config.get('photo_info', {}) or {}
        if not info.get('place') or info.get('osm') is False:
            return
        lang = (self._config.get('frame', {}) or {}).get('language', 'de')
        try:
            fill_place_names(db, lang, self._stop_event)
        except Exception as e:          # a caption nicety, never the sync
            logger.warning(f"Place names: {e}")

    def _retag_clips(self, base_dir, orientation) -> int:
        """Clips converted before the standard colour tags came in (22 Dec
        2026) keep the phone's: the decoder turned many of them down at
        first. Retag them once (copied, not converted). Returns how many."""
        memo_path = base_dir / self.COLOUR_CHECKED_FILE
        try:
            checked = json.loads(memo_path.read_text()).get(orientation, {})
        except (OSError, ValueError, AttributeError):
            checked = {}
        seen, fixed = {}, 0
        for f in sorted((base_dir / orientation).glob('*.mp4')):
            if self._stop_event.is_set():
                seen.update({k: v for k, v in checked.items() if k not in seen})
                break
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if checked.get(f.name) == size:
                seen[f.name] = size
                continue
            done = retag_clip(f)
            if done is None:
                continue                   # could not be read: next night
            fixed += bool(done)
            try:
                seen[f.name] = f.stat().st_size
            except OSError:
                pass
        try:
            memo_path.write_text(json.dumps({orientation: seen}))
        except OSError:
            pass
        if fixed:
            logger.info(f"Gave {fixed} clip(s) the standard colour tags")
        return fixed

    def _trim_long_clips(self, base_dir, orientation, max_duration) -> int:
        """Cut clips converted whole before the one-minute cut came in down to
        their first minute (copied, not converted again). Returns bytes freed."""
        freed = cut = 0
        min_bytes = self.TRIM_CHECK_MB * 1024 * 1024
        memo_path = base_dir / self.TRIM_CHECKED_FILE
        try:
            memo = json.loads(memo_path.read_text())
            checked = memo.get(orientation, {}) if memo.get('max') == max_duration else {}
        except (OSError, ValueError, AttributeError):
            checked = {}
        seen = {}
        for f in sorted((base_dir / orientation).glob('*.mp4')):
            if self._stop_event.is_set():
                seen.update({k: v for k, v in checked.items() if k not in seen})
                break
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if size < min_bytes:
                continue
            if checked.get(f.name) == size:
                seen[f.name] = size
                continue
            gained = trim_clip(f, max_duration)
            if gained is None:
                continue                   # could not be read: next night
            if gained:
                freed += gained
                cut += 1
            try:
                seen[f.name] = f.stat().st_size
            except OSError:
                pass
        try:
            memo_path.write_text(json.dumps({'max': max_duration, orientation: seen}))
        except OSError:
            pass                           # a full card: probed again next time
        if cut:
            logger.info(f"Cut {cut} long clip(s) to {max_duration}s, "
                        f"{freed / 1e9:.1f} GB freed")
        return freed

    # From this day until the fix (8-13 Dec 2026) every heavy Synology clip
    # came as the server's 720p version; those files are redone.
    NAS_720P_SINCE = 1796727600      # 2026-12-08 12:00 CET

    def _upgrade_videos(self, db, base_dir, tmp_dir, orientation,
                        item_client_map, syn_clients, h_size, v_size,
                        blur_radius, max_duration, max_filesize_mb, full_power):
        """With the night's time left: convert clips that show the album
        server's 720p version again from the original, newest first. The old
        file stays on screen until the new one is complete; waking the frame
        stops this (the sync is stopped), and the next night goes on."""
        todo = db.get_video_upgrades(orientation, base_dir, self.NAS_720P_SINCE)
        if not todo:
            return
        logger.info(f"Videos in 720p to redo from the original: {len(todo)}")
        done = 0
        max_bytes = max_filesize_mb * 1024 * 1024
        refused = set()                    # albums that refuse original videos
        for row in todo:
            if self._stop_event.is_set():
                break
            if (row.get('filesize') or 0) > max_bytes:
                # The conversion would reject it: fetching gigabytes only to
                # throw them away took the night (and the card's room).
                continue
            if not self._room_for(base_dir, 'video', row.get('filesize')):
                continue                   # a smaller original may still fit
            info = item_client_map.get(row['item_id'])
            if not info or info[0] != 'synology' or info[1] in refused:
                continue
            client = syn_clients[info[1]]
            syn_id = int(row['item_id'].replace('syn_', ''))
            path = tmp_dir / row['filename']
            result = None
            try:
                if not client.download_item(syn_id, path, allow_converted=False):
                    # The network, or a share that refuses originals: not the
                    # clip's fault, so it is tried again another night. Only a
                    # conversion that fails makes the 720p version final.
                    if getattr(client, 'video_originals_refused', False):
                        refused.add(info[1])
                    logger.info(f"Video {row['filename']}: original not fetched, "
                                f"next night again")
                    continue
                if not self._stop_event.is_set():
                    result = transcode_video_in_subprocess(
                        path, base_dir, row['item_id'], row['filename'],
                        h_size, v_size, blur_radius,
                        orientations=(orientation,),
                        max_duration=max_duration,
                        max_filesize_mb=max_filesize_mb,
                        full_power=full_power,
                        stop_event=self._stop_event,
                    )
            finally:
                path.unlink(missing_ok=True)
            if self._stop_event.is_set() and not result:
                break                      # woken up: try again next night
            if result:
                db.set_video_source(row['item_id'], 'orig')
                done += 1
            else:
                logger.warning(f"Video {row['filename']}: the original could not "
                               f"be converted, the 720p version stays")
                db.set_video_source(row['item_id'], 'nas-final')
        logger.info(f"Redone from the original: {done} video(s)")

    def stop(self):
        """Request the running sync to stop (a conversion in progress ends
        within a second). A relaunch still pending runs as a day sync: after
        a wake nothing may convert at full power."""
        with self._lock:
            self._restart_args = (None, False)
        self._stop_event.set()

    def restart(self):
        """Interrupt any in-progress sync and start a fresh one with the
        current config.

        Used when the configured albums change: the running sync may be
        downloading an album the user just removed. If a sync is running we
        ask it to stop and flag a restart — the worker relaunches a fresh sync
        from its own shutdown path as soon as it reaches an interruptible point
        (a non-interruptible step like a video transcode may take a while).
        This never blocks, so it is safe to call from the request thread.
        """
        with self._lock:
            if self._running:
                self._restart_requested = True
                if self._full_power:       # the night's sync stays the night's
                    self._restart_args = (self._allow_videos, True)
                self._stop_event.set()
                return
        self.run_sync()

    def switch_orientation(self, old_orientation: str):
        """React to an orientation change: shrink the now-inactive orientation
        back to the shipped default samples and full-sync the new current one.

        We deliberately keep only ONE orientation's full library on disk; the
        other holds just the few shipped defaults. Switching rebuilds the newly-
        active orientation from the sources and prunes the old one, so the device
        never consumes double the storage for media the user isn't viewing. The
        new orientation is read from config (already updated by the caller).

        Safe to call from a request/background thread: it stops any in-flight
        sync (which was for the old orientation), prunes, then kicks off a fresh
        non-blocking sync.
        """
        photos_config = self._config.get('photos', {})
        base_dir = Path(photos_config.get('base_dir', '/srv/frame/photos'))
        db_path = photos_config.get('state_db', str(base_dir / 'state.db'))

        # Stop an in-flight sync (it targeted the old orientation) and wait,
        # capped, for it to exit so the follow-up run_sync() isn't skipped.
        self.stop()
        deadline = time.time() + 20
        while self._running and time.time() < deadline:
            time.sleep(0.2)

        # Prune the old orientation's synced media + clear its DB refs; the
        # shipped defaults come back only on a frame without albums.
        try:
            db = PhotoDatabase(db_path)
            try:
                removed = db.cleanup_orientation(old_orientation, 0, base_dir)
            finally:
                db.close()
            self.update_defaults()
            logger.info("Orientation switch: pruned %d file(s) from %s back to "
                        "shipped defaults", removed, old_orientation)
        except Exception as e:
            logger.error("Orientation switch prune failed for %s: %s",
                         old_orientation, e)

        # Full-sync the new (now current) orientation. restart() runs it fresh
        # when idle, or relaunches for the new orientation if an old sync is
        # still winding down — so the new orientation is never left un-synced.
        self.restart()

    # --- is this listing the whole album? ---
    #
    # A listing can come back short without an error: an empty answer, or a
    # client that stopped part-way. Remembered per album: how many items it
    # had. A listing that is empty, or less than half of last time, is only
    # believed when the next sync sees the same number again — an album the
    # owner really emptied loses its photos one sync later, a Wi-Fi drop
    # loses none.
    SIZES_FILE = '.album_sizes.json'

    def _load_sizes(self, base_dir):
        try:
            with open(Path(base_dir) / self.SIZES_FILE) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_sizes(self, base_dir, sizes):
        try:
            path = Path(base_dir) / self.SIZES_FILE
            tmp = path.with_suffix('.tmp')
            with open(tmp, 'w') as f:
                json.dump(sizes, f)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Album sizes not saved: %s", e)

    def _listing_ok(self, source, number, url, client, items, sizes):
        """True if `items` can be taken as the whole album."""
        if getattr(client, 'incomplete', False):
            logger.warning(f"{source} album {number}: listing cut short")
            self._album_failed(source, number, client)
            return False
        n = len(items)
        key = f"{source} {url}"
        rec = sizes.get(key) or {}
        before = rec.get('count')
        shrunk = n == 0 or (isinstance(before, int) and before >= 20 and n < before / 2)
        if not shrunk or rec.get('pending') == n:
            sizes[key] = {'count': n}
            return True
        sizes[key] = {'count': before, 'pending': n}
        logger.warning(f"{source} album {number}: {n} items (last time {before}) — "
                       f"believed once the next sync sees the same")
        return False

    def _album_failed(self, source, number, client=None):
        self._album_errors.append({
            'source': source, 'album': number,
            'reason': getattr(client, 'last_error', None) or 'failed'})

    def get_status(self) -> dict:
        """Return current sync status, including pending count from DB when idle."""
        with self._lock:
            photos_config = self._config.get('photos', {})
            base_dir = Path(photos_config.get('base_dir', '/srv/frame/photos'))

            h_count = _count_media(base_dir / 'horizontal')
            v_count = _count_media(base_dir / 'vertical')

            status = {
                'running': self._running,
                'phase': self._phase,
                'h_photos': h_count,
                'v_photos': v_count,
                'error': self._last_error,
                'last_sync': self._last_sync_at,
                'album_errors': list(self._album_errors),
                'videos_waiting': self._videos_waiting,
            }
            free_mb = self._free_mb()
            status['free_mb'] = free_mb
            status['card_full'] = bool(self._card_full or (
                free_mb is not None and free_mb < self.MIN_FREE_MB))
            status.update(self._progress)

            # When idle, query DB for pending count so settings always shows the queue
            if not self._running and 'pending' not in status:
                try:
                    db_path = photos_config.get('state_db', str(base_dir / 'state.db'))
                    if Path(db_path).exists():
                        db = PhotoDatabase(db_path)
                        counts = db.get_counts()
                        status['pending'] = counts.get('pending', 0)
                        status['total'] = counts.get('total', 0)
                        db.close()
                except Exception:
                    pass

            return status

    def _sync_worker(self):
        """Main sync logic — runs in background thread."""
        self._album_errors = []
        synology_config = self._config.get('synology', {})
        photos_config = self._config.get('photos', {})

        base_dir = Path(photos_config.get('base_dir', '/srv/frame/photos'))
        db_path = photos_config.get('state_db', str(base_dir / 'state.db'))
        tmp_dir = Path(photos_config.get('tmp_dir', '/tmp/frame_downloads'))
        if str(tmp_dir).startswith('/tmp/'):
            # /tmp is RAM on the frame (about 200 MB, taken from 415 MB of
            # memory): two large videos filled it and every download after
            # them failed with "No space left on device". Downloads in flight
            # go next to the pictures on the card instead — also on frames
            # whose config still names /tmp.
            tmp_dir = base_dir / '.downloads'

        h_size = (photos_config.get('horizontal', {}).get('width', 1920),
                  photos_config.get('horizontal', {}).get('height', 1200))
        v_size = (photos_config.get('vertical', {}).get('width', 1200),
                  photos_config.get('vertical', {}).get('height', 1920))
        blur_radius = photos_config.get('blur_radius', 40)
        blur_darken = photos_config.get('blur_darken', 0.6)
        quality = photos_config.get('quality', 85)

        video_config = self._config.get('videos', {})
        # Longer clips are cut to max_duration (not left out); the size limit
        # only keeps away what would not fit on the card. 120 s and 100 MB
        # were written into every config by the installers while 4K clips
        # still ran the frame out of memory: they count as unset.
        video_max_duration = video_config.get('max_duration', 60)
        if video_max_duration == 120:
            video_max_duration = 60
        video_max_filesize_mb = video_config.get('max_filesize_mb', 4096)
        if video_max_filesize_mb == 100:
            video_max_filesize_mb = 4096
        videos_enabled = video_config.get('enabled', True)
        allow_videos = self._allow_videos
        full_power = self._full_power

        google_config = self._config.get('google_photos', {})
        immich_config = self._config.get('immich', {})
        icloud_config = self._config.get('icloud', {})
        nextcloud_config = self._config.get('nextcloud', {})
        amazon_config = self._config.get('amazon_photos', {})

        db = None
        self._card_full = False
        try:
            # Inside the try: on a full card opening the database or writing
            # to it fails ("database or disk is full", 13 Dec 2026). Outside,
            # that ended the thread with _running still set, and no sync ran
            # again until the next restart.
            (base_dir / 'horizontal').mkdir(parents=True, exist_ok=True)
            (base_dir / 'vertical').mkdir(parents=True, exist_ok=True)
            tmp_dir.mkdir(parents=True, exist_ok=True)

            db = PhotoDatabase(db_path)
            # Three failures shelve an item for good — right for a broken file,
            # wrong when the cause was ours. New code gets a fresh try at them.
            forgiven = db.forgive_failures(_code_version())
            if forgiven:
                logger.info(f"New code version: retrying {forgiven} items that failed before")

            # --- Phase 1: Connect to albums and list all photos ---
            self._set_phase('listing')
            share_urls = synology_config.get('share_urls', [])
            share_passphrases = synology_config.get('share_passphrases', [])

            if len(share_urls) != len(share_passphrases):
                raise ValueError("share_urls and share_passphrases must have the same length")

            syn_albums = [(url, pw) for url, pw in zip(share_urls, share_passphrases) if url]
            gph_urls = [u for u in google_config.get('share_urls', []) if u]

            imm_urls = immich_config.get('share_urls', [])
            imm_passes = immich_config.get('share_passphrases', [])
            # Pad passphrases to match URLs length
            while len(imm_passes) < len(imm_urls):
                imm_passes.append('')
            imm_albums = [(url, pw) for url, pw in zip(imm_urls, imm_passes) if url]

            icl_urls = [u for u in icloud_config.get('share_urls', []) if u]

            nc_urls = nextcloud_config.get('share_urls', [])
            nc_passes = nextcloud_config.get('share_passphrases', [])
            while len(nc_passes) < len(nc_urls):
                nc_passes.append('')
            nc_albums = [(url, pw) for url, pw in zip(nc_urls, nc_passes) if url]

            amz_urls = [u for u in amazon_config.get('share_urls', []) if u]

            if (not syn_albums and not gph_urls and not imm_albums and not icl_urls
                    and not nc_albums and not amz_urls):
                logger.info("No share URLs configured — cleaning media, restoring defaults")
                for orient in ('horizontal', 'vertical'):
                    orient_dir = base_dir / orient
                    for f in _list_media(orient_dir):
                        if not f.name.startswith('default_'):
                            f.unlink(missing_ok=True)
                db.clear_all()
                self.update_defaults()
                self._set_phase('idle')
                return
            self.update_defaults()

            all_items = []
            # Albums that could not be read in full this time (no network,
            # server down, an error, or an empty listing). Their photos stay:
            # a WiFi drop at sync time once wiped every photo on a frame and
            # put the default pictures back.
            unread = []
            sizes = self._load_sizes(base_dir)
            item_client_map = {}  # item_id -> (client_type, client_index)
            syn_clients = []
            gph_clients = []
            imm_clients = []
            icl_clients = []
            amz_clients = []
            nc_clients = []

            # -- Synology albums --
            for album_idx, (share_url, passphrase) in enumerate(syn_albums):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"Synology album {album_idx + 1}/{len(syn_albums)}...")
                client = SynologyPhotosClient(
                    share_url=share_url,
                    passphrase=passphrase,
                )
                client.album_number = album_idx + 1
                client.video_original_max_mb = video_max_filesize_mb

                if not client.initialize_share():
                    logger.error(f"Failed to initialize Synology album {album_idx + 1}, skipping")
                    self._album_failed('synology', album_idx + 1, client)
                    unread.append(('synology', album_idx + 1))
                    continue

                items = client.get_all_items()
                logger.info(f"Synology album {album_idx + 1}: {len(items)} photos")
                if not self._listing_ok('synology', album_idx + 1, share_url, client, items, sizes):
                    unread.append(('synology', album_idx + 1))

                for item in items:
                    # Prefix Synology IDs so they don't collide with Google IDs
                    item['id'] = f"syn_{item['id']}"
                    item_client_map[item['id']] = ('synology', len(syn_clients))
                all_items.extend(items)
                syn_clients.append(client)

            # -- Google Photos albums --
            for gph_idx, gph_url in enumerate(gph_urls):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"Google Photos album {gph_idx + 1}/{len(gph_urls)}...")
                try:
                    client = GooglePhotosClient(share_url=gph_url)
                    items = client.get_all_items()
                    logger.info(f"Google Photos album {gph_idx + 1}: {len(items)} photos")
                    if not self._listing_ok('google', gph_idx + 1, gph_url, client, items, sizes):
                        unread.append(('google', gph_idx + 1))

                    for item in items:
                        item_client_map[item['id']] = ('google', len(gph_clients))
                    all_items.extend(items)
                    gph_clients.append(client)
                except Exception as e:
                    logger.error(f"Failed to fetch Google Photos album {gph_idx + 1}: {e}")
                    self._album_failed('google', gph_idx + 1)
                    unread.append(('google', gph_idx + 1))

            # -- Immich albums --
            for imm_idx, (imm_url, imm_pass) in enumerate(imm_albums):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"Immich album {imm_idx + 1}/{len(imm_albums)}...")
                try:
                    client = ImmichClient(share_url=imm_url, passphrase=imm_pass)
                    if not client.initialize_share():
                        logger.error(f"Failed to initialize Immich album {imm_idx + 1}, skipping")
                        self._album_failed('immich', imm_idx + 1, client)
                        unread.append(('immich', imm_idx + 1))
                        continue

                    items = client.get_all_items()
                    logger.info(f"Immich album {imm_idx + 1}: {len(items)} photos")
                    if not self._listing_ok('immich', imm_idx + 1, imm_url, client, items, sizes):
                        unread.append(('immich', imm_idx + 1))

                    for item in items:
                        item_client_map[item['id']] = ('immich', len(imm_clients))
                    all_items.extend(items)
                    imm_clients.append(client)
                except Exception as e:
                    logger.error(f"Failed to fetch Immich album {imm_idx + 1}: {e}")
                    self._album_failed('immich', imm_idx + 1)
                    unread.append(('immich', imm_idx + 1))

            # -- iCloud albums --
            for icl_idx, icl_url in enumerate(icl_urls):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"iCloud album {icl_idx + 1}/{len(icl_urls)}...")
                try:
                    client = ICloudSharedAlbumClient(share_url=icl_url)
                    if not client.initialize_share():
                        logger.error(f"Failed to initialize iCloud album {icl_idx + 1}, skipping")
                        self._album_failed('icloud', icl_idx + 1, client)
                        unread.append(('icloud', icl_idx + 1))
                        continue

                    items = client.get_all_items()
                    logger.info(f"iCloud album {icl_idx + 1}: {len(items)} photos")
                    if not self._listing_ok('icloud', icl_idx + 1, icl_url, client, items, sizes):
                        unread.append(('icloud', icl_idx + 1))

                    for item in items:
                        item_client_map[item['id']] = ('icloud', len(icl_clients))
                    all_items.extend(items)
                    icl_clients.append(client)
                except Exception as e:
                    logger.error(f"Failed to fetch iCloud album {icl_idx + 1}: {e}")
                    self._album_failed('icloud', icl_idx + 1)
                    unread.append(('icloud', icl_idx + 1))

            # -- Amazon Photos albums --
            for amz_idx, amz_url in enumerate(amz_urls):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"Amazon Photos album {amz_idx + 1}/{len(amz_urls)}...")
                try:
                    client = AmazonPhotosClient(share_url=amz_url)
                    if not client.initialize_share():
                        logger.error(f"Failed to initialize Amazon Photos album {amz_idx + 1}, skipping")
                        self._album_failed('amazon', amz_idx + 1, client)
                        unread.append(('amazon', amz_idx + 1))
                        continue

                    items = client.get_all_items()
                    logger.info(f"Amazon Photos album {amz_idx + 1}: {len(items)} photos")
                    if not self._listing_ok('amazon', amz_idx + 1, amz_url, client, items, sizes):
                        unread.append(('amazon', amz_idx + 1))

                    for item in items:
                        item_client_map[item['id']] = ('amazon', len(amz_clients))
                    all_items.extend(items)
                    amz_clients.append(client)
                except Exception as e:
                    logger.error(f"Failed to fetch Amazon Photos album {amz_idx + 1}: {e}")
                    self._album_failed('amazon', amz_idx + 1)
                    unread.append(('amazon', amz_idx + 1))

            # -- Nextcloud albums --
            for nc_idx, (nc_url, nc_pass) in enumerate(nc_albums):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    return

                logger.info(f"Nextcloud album {nc_idx + 1}/{len(nc_albums)}...")
                try:
                    client = NextcloudClient(share_url=nc_url, passphrase=nc_pass)
                    if not client.initialize_share():
                        logger.error(f"Failed to initialize Nextcloud album {nc_idx + 1}, skipping")
                        self._album_failed('nextcloud', nc_idx + 1, client)
                        unread.append(('nextcloud', nc_idx + 1))
                        continue

                    items = client.get_all_items()
                    logger.info(f"Nextcloud album {nc_idx + 1}: {len(items)} photos")
                    if not self._listing_ok('nextcloud', nc_idx + 1, nc_url, client, items, sizes):
                        unread.append(('nextcloud', nc_idx + 1))

                    for item in items:
                        item_client_map[item['id']] = ('nextcloud', len(nc_clients))
                    all_items.extend(items)
                    nc_clients.append(client)
                except Exception as e:
                    logger.error(f"Failed to fetch Nextcloud album {nc_idx + 1}: {e}")
                    self._album_failed('nextcloud', nc_idx + 1)
                    unread.append(('nextcloud', nc_idx + 1))

            self._save_sizes(base_dir, sizes)
            if not all_items and unread:
                # Every album failed or came back empty for the first time:
                # nothing to go by. Keep what the frame shows.
                logger.warning("No album could be read — keeping the photos "
                               "on the frame")
                self._set_phase('idle')
                return
            # (Empty and confirmed by a second sync: the albums really are
            # empty, and the removal below takes their photos off.)

            logger.info(f"Total photos across all albums: {len(all_items)}")

            # --- Phase 2: Update database, clean stale files ---
            self._set_phase('updating_db')
            if unread:
                logger.warning("Not all albums could be read (%s) — no photos "
                               "are removed this time",
                               ', '.join(f"{s} {n}" for s, n in unread))
            stale_files = db.update_items(all_items, remove_stale=not unread)

            # Clean up processed files for removed photos
            if stale_files:
                for h_fn, v_fn in stale_files:
                    if h_fn:
                        (base_dir / 'horizontal' / h_fn).unlink(missing_ok=True)
                    if v_fn:
                        (base_dir / 'vertical' / v_fn).unlink(missing_ok=True)
                logger.info(f"Cleaned {len(stale_files)} stale photo files")

            missing = db.forget_missing(base_dir)
            if missing:
                logger.info(f"{missing} picture(s) no longer on the card — "
                            f"they are fetched again")

            # Sweep orphan files: anything on disk not referenced by the DB —
            # e.g. a truncated .mp4 left behind by a killed transcode — would
            # otherwise be served as a broken (black) slide. This runs before
            # Phase 3, so files we are about to (re)create don't exist yet and
            # valid previously-processed files are all tracked in the DB.
            known_files = db.get_all_media_filenames()
            orphan_count = 0
            for orient in ('horizontal', 'vertical'):
                for f in _list_media(base_dir / orient):
                    if f.name.startswith('default_'):
                        continue
                    if f.name not in known_files:
                        f.unlink(missing_ok=True)
                        orphan_count += 1
            if orphan_count:
                logger.info(f"Removed {orphan_count} orphan media file(s) not tracked in DB")
            for orient in ('horizontal', 'vertical'):
                for f in (base_dir / orient).glob('*.part'):
                    f.unlink(missing_ok=True)      # a conversion cut short
            if allow_videos and videos_enabled:
                self._trim_long_clips(
                    base_dir,
                    self._config.get('frame', {}).get('orientation', 'horizontal'),
                    video_max_duration)
                self._retag_clips(
                    base_dir,
                    self._config.get('frame', {}).get('orientation', 'horizontal'))

            # --- Phase 3: Download and process new photos ---
            self._set_phase('downloading')

            # Full-sync ONLY the current orientation. The other orientation is
            # left as the handful of shipped default samples (see
            # _restore_defaults) until the user actually switches to it — then
            # switch_orientation() full-syncs the new one and prunes this one
            # back to defaults. Keeping just one full library avoids halving
            # usable storage for media the user isn't currently viewing.
            orientation = self._config.get('frame', {}).get('orientation', 'horizontal')

            logger.info(f"Sync orientation: {orientation} (other kept at shipped defaults only)")

            unprocessed = db.get_unprocessed(orientation)
            total = len(unprocessed)
            downloaded = 0
            processed = 0
            t_start = time.time()

            if total:
                logger.info(f"Processing {total} pending photos")

            self._progress = {'total': len(all_items), 'pending': total, 'downloaded': 0}

            # Build download_url lookup for Google/iCloud items
            download_urls = {}
            for ai in all_items:
                if '_download_url' in ai:
                    download_urls[ai['id']] = ai['_download_url']

            if gph_clients and not self._stop_event.is_set():
                self._backfill_google_facts(db, download_urls, item_client_map,
                                            gph_clients)

            if not self._stop_event.is_set():
                self._name_places(db, base_dir)

            # Build webdav_path lookup for Nextcloud items
            nc_webdav_paths = {}
            for ai in all_items:
                if '_webdav_path' in ai:
                    nc_webdav_paths[ai['id']] = ai['_webdav_path']

            previews_told = set()
            full_told = False
            videos_waiting = 0
            for idx, item in enumerate(unprocessed):
                if self._stop_event.is_set():
                    logger.info("Sync stopped by request")
                    break

                item_id = item['item_id']
                filename = item['filename']
                download_path = tmp_dir / filename

                # Defer videos to a sleep-triggered sync (display off, all
                # cores free) unless this run is allowed to transcode them.
                # Left pending (not failed), so the next sleep sync picks it up.
                if not allow_videos and item.get('media_type') == 'video':
                    videos_waiting += 1
                    continue

                # The card is (nearly) full: the item stays pending, not
                # failed, and comes when there is room again.
                if not self._room_for(base_dir, item.get('media_type'),
                                      item.get('filesize')):
                    self._card_full = True
                    if not full_told:
                        free = shutil.disk_usage(base_dir).free / 1e6
                        logger.warning(f"Card nearly full ({free:.0f} MB free): "
                                       f"leaving items that do not fit for later")
                        full_told = True
                    continue

                client_info = item_client_map.get(item_id)
                if client_info is None:
                    logger.warning(f"Skipping item {item_id}: no client found")
                    db.mark_failed(item_id)
                    continue

                client_type, client_idx = client_info

                # Download using the appropriate client
                if client_type in ('google', 'icloud', 'amazon'):
                    download_url = download_urls.get(item_id)
                    if not download_url:
                        logger.warning(f"Skipping {client_type} item {item_id}: no download URL")
                        db.mark_failed(item_id)
                        continue
                    if client_type == 'google':
                        client = gph_clients[client_idx]
                    elif client_type == 'amazon':
                        client = amz_clients[client_idx]
                    else:
                        client = icl_clients[client_idx]
                    ok = client.download_item(download_url, download_path)
                elif client_type == 'nextcloud':
                    webdav_path = nc_webdav_paths.get(item_id)
                    if not webdav_path:
                        logger.warning(f"Skipping Nextcloud item {item_id}: no webdav path")
                        db.mark_failed(item_id)
                        continue
                    client = nc_clients[client_idx]
                    ok = client.download_item(webdav_path, download_path)
                elif client_type == 'immich':
                    client = imm_clients[client_idx]
                    asset_uuid = item_id.replace('imm_', '')
                    ok = client.download_item(asset_uuid, download_path)
                else:
                    client = syn_clients[client_idx]
                    syn_id = int(item_id.replace('syn_', ''))
                    ok = client.download_item(syn_id, download_path)
                    if client.originals_refused and client_idx not in previews_told:
                        previews_told.add(client_idx)
                        self._album_errors.append({
                            'source': 'synology', 'album': client.album_number,
                            'reason': 'previews'})

                if not ok:
                    logger.warning(f"Skipping item {item_id}: download failed")
                    db.mark_failed(item_id)
                    download_path.unlink(missing_ok=True)
                    continue

                if (item.get('media_type') == 'video' and not item.get('filesize')
                        and not self._room_after_download(base_dir)):
                    # Its size was not known before: it is, now.
                    logger.warning(f"Video {filename} is larger than the card's "
                                   f"room; it waits")
                    download_path.unlink(missing_ok=True)
                    self._card_full = True
                    continue

                downloaded += 1

                # Only ever process the current orientation; the other is served
                # by the shipped defaults until the user switches (see above).
                process_orientations = [orientation]

                media_type = item.get('media_type', 'photo')
                if media_type == 'video':
                    if not videos_enabled:
                        logger.info(f"Skipping video {filename}: videos disabled")
                        download_path.unlink(missing_ok=True)
                        db.mark_failed(item_id)
                        continue
                    result = transcode_video_in_subprocess(
                        download_path, base_dir, item_id, filename,
                        h_size, v_size, blur_radius,
                        orientations=tuple(process_orientations),
                        max_duration=video_max_duration,
                        max_filesize_mb=video_max_filesize_mb,
                        full_power=full_power,
                        stop_event=self._stop_event,
                    )
                else:
                    # When/where from the file itself, for what the album
                    # did not say (Google: GPS lives only in the original).
                    facts = photo_facts(download_path)
                    result = process_photo_in_subprocess(
                        download_path, base_dir, item_id, filename,
                        h_size, v_size, blur_radius, blur_darken, quality,
                        orientations=tuple(process_orientations),
                    )

                if (media_type == 'video' and not result and client_type == 'synology'
                        and client.last_video_source == 'orig'
                        and not self._stop_event.is_set()):
                    # The frame could not convert the original: the album
                    # server's 720p version is better than no clip at all.
                    download_path.unlink(missing_ok=True)
                    if client.download_converted(syn_id, download_path):
                        logger.info(f"Video {filename}: taking the server's "
                                    f"720p version")
                        result = transcode_video_in_subprocess(
                            download_path, base_dir, item_id, filename,
                            h_size, v_size, blur_radius,
                            orientations=tuple(process_orientations),
                            max_duration=video_max_duration,
                            max_filesize_mb=video_max_filesize_mb,
                            full_power=full_power,
                            stop_event=self._stop_event,
                        )
                        if result:
                            client.last_video_source = 'nas-final'

                download_path.unlink(missing_ok=True)

                if result:
                    h_fn, v_fn = result
                    db.mark_processed(item_id, h_fn, v_fn)
                    if media_type != 'video':
                        db.fill_facts(item_id, *facts)
                    if media_type == 'video':
                        db.set_video_source(item_id, (
                            client.last_video_source or 'orig')
                            if client_type == 'synology' else 'orig')
                    processed += 1
                elif self._stop_event.is_set():
                    # Stopped (the frame woke up) in the middle of it: not the
                    # item's fault. Counted as a failure, three wakes during
                    # one clip shelved it for good.
                    logger.info(f"Sync stopped during {filename}; it comes next time")
                    break
                else:
                    db.mark_failed(item_id)

                self._progress = {
                    'total': len(all_items),
                    'pending': total - idx - 1,
                    'downloaded': downloaded,
                }

                if (idx + 1) % 20 == 0:
                    elapsed = time.time() - t_start
                    per_photo = elapsed / (idx + 1)
                    remaining = per_photo * (total - idx - 1)
                    logger.info(
                        f"Progress: {idx + 1}/{total} "
                        f"({processed} OK, ~{remaining:.0f}s remaining)"
                    )

                time.sleep(0.2)

            if videos_waiting:
                logger.info(f"{videos_waiting} video(s) wait for the frame's sleep "
                            f"to be converted")
            self._videos_waiting = videos_waiting if videos_enabled else 0

            if (allow_videos and videos_enabled and syn_clients
                    and not self._stop_event.is_set()):
                self._upgrade_videos(db, base_dir, tmp_dir, orientation,
                                     item_client_map, syn_clients,
                                     h_size, v_size, blur_radius,
                                     video_max_duration, video_max_filesize_mb,
                                     full_power)

            db.record_run(len(all_items), downloaded, processed, True)
            elapsed = time.time() - t_start
            logger.info(f"Sync done: {processed}/{total} new photos in {elapsed:.1f}s")
            self._last_sync_at = time.time()   # mark a clean, completed run
            self._last_error = None

            self._set_phase('idle')

        except Exception as e:
            logger.error(f"Sync failed: {e}", exc_info=True)
            self._last_error = str(e)
            if self._disk_full_error(e):
                self._card_full = True
            try:
                if db is not None:
                    db.record_run(0, 0, 0, False)
            except Exception:
                pass                       # e.g. the card is full
            self._set_phase('error')
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
            with self._lock:
                self._running = False
                relaunch = self._restart_requested
                relaunch_args = self._restart_args
                self._restart_requested = False
                self._restart_args = (None, False)
        # Relaunch outside the lock (run_sync acquires it) when an album change
        # or the night's sync asked for a fresh sync while this one was running.
        if relaunch:
            logger.info("Restarting the sync (albums changed or the night began)")
            self.run_sync(*relaunch_args)

    ALBUM_KEYS = ('synology', 'google_photos', 'immich', 'icloud', 'nextcloud',
                  'amazon_photos')

    def has_albums(self) -> bool:
        """At least one album link is set (placeholders don't count)."""
        for key in self.ALBUM_KEYS:
            for u in (self._config.get(key) or {}).get('share_urls') or []:
                if u and 'REPLACE_ME' not in u and 'example.com' not in u:
                    return True
        return False

    def update_defaults(self):
        """The four shipped pictures show only while no album is set: out of
        the slideshow the moment one is linked (also before its first photo
        is here), back once the last one is removed. They stay on the card
        either way (library.ALBUMS_FILE). Fast; called when albums change."""
        from frame import library
        base_dir = Path(self._config.get('photos', {}).get('base_dir',
                                                           '/srv/frame/photos'))
        try:
            library.set_albums(base_dir, self.has_albums())
            self._restore_defaults(base_dir)
        except OSError as e:
            logger.warning("Default pictures not updated: %s", e)

    def _restore_defaults(self, base_dir: Path):
        """Put the shipped pictures on the card if they are missing (older
        versions deleted them). Whether they are shown is library's call."""
        # Find defaults source — check relative to this file's package
        defaults_dir = Path(__file__).resolve().parent.parent / 'viewer' / 'defaults'
        if not defaults_dir.exists():
            logger.warning(f"Defaults directory not found: {defaults_dir}")
            return

        for orient in ('horizontal', 'vertical'):
            orient_dir = base_dir / orient
            orient_dir.mkdir(parents=True, exist_ok=True)

            # Check if defaults already present
            existing_defaults = list(orient_dir.glob('default_*.jpg'))
            if existing_defaults:
                continue

            # Copy defaults
            src_dir = defaults_dir / orient
            if not src_dir.exists():
                continue
            count = 0
            for src_file in src_dir.glob('*.jpg'):
                shutil.copy2(src_file, orient_dir / src_file.name)
                count += 1
            if count:
                logger.info(f"Restored {count} default photos to {orient}/")

    def _set_phase(self, phase: str):
        with self._lock:
            self._phase = phase


def main():
    """Standalone sync entry point."""
    config_path = sys.argv[1] if len(sys.argv) > 1 else 'config_frame.yaml'

    with open(config_path, 'r') as f:
        config = yaml.safe_load(f)

    log_config = config.get('logging', {})
    level = getattr(logging, log_config.get('level', 'INFO').upper())
    log_file = log_config.get('file', '')

    handlers = [logging.StreamHandler()]
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file))

    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=handlers,
    )

    syncer = PhotoSyncer(config)
    syncer.run_sync()

    # Wait for completion
    while syncer.get_status()['running']:
        time.sleep(2)

    status = syncer.get_status()
    if status.get('error'):
        logger.error(f"Sync finished with error: {status['error']}")
        sys.exit(1)
    else:
        logger.info(f"Sync complete. H: {status['h_photos']}, V: {status['v_photos']}")


if __name__ == '__main__':
    main()
