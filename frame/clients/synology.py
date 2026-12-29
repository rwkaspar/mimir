"""Synology Photos API client via public share links."""

import os
import time
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse

import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)


class SynologyPhotosClient:
    """Client for Synology Photos API via public share links."""

    def __init__(self, share_url: str, passphrase: str):
        self.share_url = share_url
        self.passphrase = passphrase
        parsed = urlparse(share_url)
        self.api_base = f"{parsed.scheme}://{parsed.netloc}"
        self.session = requests.Session()
        self.session.verify = False
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
        })
        self.share_token = self._extract_share_token(share_url)
        # Why initialize_share() failed, for the phone page: 'password' (the
        # share is protected and the passphrase is missing or wrong),
        # 'refused' (the server said no for another reason) or 'unreachable'.
        self.last_error = None
        # Some shares hand out previews and videos but refuse the original
        # photos (error 804 in a JSON body, HTTP 200). Then the largest
        # preview is taken instead, and the phone page says so.
        self.originals_refused = False
        self.album_number = 1
        self._previews = {}      # item id -> (unit id, cache key)
        self._photo_ids = set()
        # Videos the NAS has converted to 720p H.264 (id -> quality name).
        # The frame converts the original itself (sharp at full screen size,
        # see frame/video.py); the NAS's 720p version is only the way out for
        # an original that is too large to fetch (_streams) or that the frame
        # could not convert (download_converted).
        self._streams = {}
        self._converted = {}
        self.video_original_max_mb = 4096
        # Where the last video came from: 'orig' or 'nas'.
        self.last_video_source = None
        # The share refused a video's original (some refuse every download
        # but previews and the NAS's own conversions).
        self.video_originals_refused = False
        logger.info("Initialized client for a shared album")   # never the share token

    def _extract_share_token(self, share_url: str) -> str:
        parsed = urlparse(share_url)
        path_parts = parsed.path.strip('/').split('/')
        if 'sharing' in path_parts:
            idx = path_parts.index('sharing')
            if idx + 1 < len(path_parts):
                return path_parts[idx + 1]
        raise ValueError(f"Could not extract share token from: {share_url}")

    def _api_url(self, api_name: str) -> str:
        return f"{self.api_base}/webapi/entry.cgi/{api_name}"

    def initialize_share(self) -> bool:
        """Log in to the shared album to obtain a sharing_sid cookie."""
        try:
            logger.info("Initializing share session...")
            api_url = f"{self.api_base}/webapi/entry.cgi"

            login_data = {
                'api': 'SYNO.Core.Sharing.Login',
                'method': 'login',
                'version': 1,
                'sharing_id': self.share_token,
                'password': self.passphrase or '',
            }
            resp = self.session.post(api_url, data=login_data, timeout=10)
            result = resp.json()
            logger.info(f"Sharing login: {result}")

            if not result.get('success'):
                logger.error(f"Sharing login failed: {result}")
                self.last_error = ('password' if 'passwd' in str(result).lower()
                                   else 'refused')
                return False

            self.session.headers['x-syno-sharing'] = self.share_token
            return True
        except Exception as e:
            logger.error(f"Failed to initialize share: {e}")
            self.last_error = 'unreachable'
            return False

    def list_items(self, offset: int = 0, limit: int = 100) -> Optional[Dict[str, Any]]:
        """List items in the shared album."""
        api = 'SYNO.Foto.Browse.Item'
        data = {
            'api': api,
            'method': 'list',
            'version': 1,
            'offset': offset,
            'limit': limit,
            'additional': '["thumbnail","address","gps","video_convert","resolution"]',
        }
        try:
            resp = self.session.post(self._api_url(api), data=data)
            resp.raise_for_status()
            result = resp.json()
            if not result.get('success'):
                # A server that does not know 'additional': ask plainly.
                data.pop('additional')
                resp = self.session.post(self._api_url(api), data=data)
                resp.raise_for_status()
                result = resp.json()
            if result.get('success'):
                return result.get('data', {})
            logger.error(f"list_items failed: {result}")
            return None
        except Exception as e:
            logger.error(f"list_items exception: {e}")
            return None

    def get_all_items(self) -> List[Dict[str, Any]]:
        """Get all photo items from the shared album with pagination."""
        all_items = []
        offset = 0
        limit = 100

        self.incomplete = False
        while True:
            data = self.list_items(offset=offset, limit=limit)
            if data is None:
                # An error mid-way (Wi-Fi gone): what came so far is not the
                # album. Its other photos must not count as removed.
                self.incomplete = True
                break
            if not data:
                break

            items = data.get('list', [])
            if not items:
                break

            from frame.video import VIDEO_EXTENSIONS
            for item in items:
                filename = item.get('filename', '')
                ext = os.path.splitext(filename)[1].lower()
                is_video = (ext in VIDEO_EXTENSIONS or item.get('type') == 'video')
                if is_video:
                    item['media_type'] = 'video'
                elif item.get('type') == 'photo' or 'filename' in item:
                    item['media_type'] = 'photo'
                else:
                    continue
                place = self._place((item.get('additional') or {}).get('address'))
                if place:
                    item['place'] = place
                gps = (item.get('additional') or {}).get('gps') or {}
                try:
                    lat, lon = float(gps['latitude']), float(gps['longitude'])
                    if (lat, lon) != (0.0, 0.0) and -90 <= lat <= 90 and -180 <= lon <= 180:
                        item['lat'], item['lon'] = lat, lon
                except (KeyError, TypeError, ValueError):
                    pass
                if item['media_type'] == 'video':
                    if self._has_converted(item):
                        self._converted[item.get('id')] = 'high'
                    quality = self._converted_quality(item)
                    if quality:
                        self._streams[item.get('id')] = quality
                if item['media_type'] == 'photo':
                    self._photo_ids.add(item.get('id'))
                    thumb = (item.get('additional') or {}).get('thumbnail') or {}
                    if thumb.get('cache_key'):
                        self._previews[item.get('id')] = (
                            thumb.get('unit_id') or item.get('id'),
                            thumb['cache_key'])
                all_items.append(item)

            logger.info(
                f"Fetched {len(items)} items (offset={offset}), "
                f"photos so far: {len(all_items)}"
            )

            if len(items) < limit:
                break

            offset += limit
            time.sleep(0.5)

        logger.info(f"Total photos fetched: {len(all_items)}")
        return all_items

    @staticmethod
    def _has_converted(item) -> bool:
        extra = item.get('additional') or {}
        return any(c.get('quality') == 'high'
                   and (c.get('metadata') or {}).get('video_codec') == 'h264'
                   for c in (extra.get('video_convert') or []))

    def _converted_quality(self, item) -> str:
        """Which converted version to take for a video ('' = the original).

        The original, unless it is beyond the size limit. (Until December
        2026 the 720p version was taken for every 4K or HEVC clip, because
        converting those ran the frame out of memory; they looked soft on
        the screen. The conversion is lean enough now.)"""
        if not self._has_converted(item):
            return ''
        heavy = (item.get('filesize') or 0) > self.video_original_max_mb * 1024 * 1024
        return 'high' if heavy else ''

    def download_converted(self, item_id: int, output_path: Path) -> bool:
        """The NAS's own 720p version of a video, if it keeps one."""
        quality = self._converted.get(item_id)
        if not quality:
            return False
        try:
            ok = self._download_stream(item_id, quality, output_path)
        except Exception as e:
            logger.warning(f"Converted version of video {item_id}: {e}")
            return False
        if ok:
            self.last_video_source = 'nas'
        return ok

    def _download_stream(self, item_id: int, quality: str, output_path: Path) -> bool:
        api = 'SYNO.Foto.Streaming'
        resp = self.session.get(self._api_url(api), params={
            'api': api, 'method': 'streaming', 'version': 1,
            'type': 'item', 'id': item_id, 'quality': '"%s"' % quality,
        }, stream=True, timeout=120)
        resp.raise_for_status()
        return self._save(resp, output_path)

    @staticmethod
    def _place(address) -> str:
        """'Lisbon, Portugal' from the address Synology keeps for a photo
        with GPS data ('' when there is none)."""
        if not isinstance(address, dict):
            return ''
        town = next((address.get(k) for k in
                     ('city', 'town', 'village', 'county', 'state')
                     if address.get(k)), '')
        parts = [p for p in (town, address.get('country') or '') if p]
        if len(parts) == 2 and parts[0] == parts[1]:
            parts.pop()
        return ', '.join(parts)

    def get_album_name(self) -> str:
        """Get album name after share initialization.

        Tries SYNO.Foto.Browse.Album first, then SYNO.Foto.Sharing.Misc.
        """
        for api, key_path in [
            ('SYNO.Foto.Browse.Album', ('list', 0, 'name')),
            ('SYNO.Foto.Sharing.Misc', ('sharing', 'album_name')),
        ]:
            try:
                data = {
                    'api': api,
                    'method': 'get',
                    'version': 1,
                    'offset': 0,
                    'limit': 1,
                }
                resp = self.session.post(self._api_url(api), data=data)
                result = resp.json()
                if result.get('success'):
                    obj = result.get('data', {})
                    for k in key_path:
                        if isinstance(k, int):
                            obj = obj[k]
                        else:
                            obj = obj.get(k, {})
                    if isinstance(obj, str) and obj:
                        return obj
            except Exception:
                continue
        return ''

    @classmethod
    def resolve_album_name(cls, share_url: str, passphrase: str) -> str:
        """Create a temporary client, auth, and return the album name."""
        try:
            client = cls(share_url, passphrase)
            if client.initialize_share():
                return client.get_album_name()
        except Exception as e:
            logger.warning(f"Failed to resolve Synology album name: {e}")
        return ''

    @staticmethod
    def _is_refusal(resp, first: bytes) -> bool:
        """Synology answers a refused download with HTTP 200 and a JSON body
        ({"error":{"code":804},"success":false}) instead of the file."""
        ctype = (resp.headers.get('content-type') or '').lower()
        return 'json' in ctype or (first.lstrip()[:1] == b'{'
                                   and b'"success"' in first)

    def _save(self, resp, output_path: Path) -> bool:
        """Write a streamed answer to disk; False if it is a refusal."""
        chunks = resp.iter_content(chunk_size=65536)
        first = next(chunks, b'')
        if not first or self._is_refusal(resp, first):
            resp.close()
            return False
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, 'wb') as f:
            f.write(first)
            for chunk in chunks:
                if chunk:
                    f.write(chunk)
        return True

    def _download_original(self, item_id: int, output_path: Path) -> bool:
        api = 'SYNO.Foto.Download'
        resp = self.session.post(self._api_url(api), data={
            'api': api,
            'method': 'download',
            'version': 1,
            'unit_id': f'[{item_id}]',
            'force_download': 'true',
        }, stream=True, timeout=120)
        resp.raise_for_status()
        return self._save(resp, output_path)

    def _download_preview(self, item_id: int, output_path: Path) -> bool:
        """The largest preview the server keeps (1280 px on the long side)."""
        preview = self._previews.get(item_id)
        if not preview:
            return False
        unit_id, cache_key = preview
        api = 'SYNO.Foto.Thumbnail'
        resp = self.session.get(self._api_url(api), params={
            'api': api, 'method': 'get', 'version': 1, 'type': 'unit',
            'id': unit_id, 'cache_key': cache_key, 'size': 'xl',
        }, stream=True, timeout=60)
        resp.raise_for_status()
        return self._save(resp, output_path)

    def download_item(self, item_id: int, output_path: Path,
                      allow_converted: bool = True) -> bool:
        """Download a single item to the specified path.

        A photo whose original the share refuses is fetched as a preview; once
        a share has refused, the rest of its photos go that way directly. A
        video whose original is refused comes as the server's 720p version
        when it keeps one (last_video_source 'nas': redone from the original
        should the share hand it out later). allow_converted=False: the
        original or nothing (the nightly redo).
        """
        is_photo = item_id in self._photo_ids
        try:
            self.last_video_source = 'orig'
            quality = self._streams.get(item_id) if allow_converted else None
            if quality:
                if self._download_stream(item_id, quality, output_path):
                    self.last_video_source = 'nas'
                    return True
                logger.warning(f"Converted version of video {item_id} not "
                               f"available — taking the original")
            if not (is_photo and self.originals_refused):
                if self._download_original(item_id, output_path):
                    return True
                if not is_photo:
                    # On shares that refuse originals the videos used to fail
                    # here, three times each, before the 720p way out below
                    # (sync, after a failed conversion) could ever run.
                    if not self.video_originals_refused:
                        logger.warning("Synology refuses the original videos of "
                                       "this share — taking its 720p versions")
                    self.video_originals_refused = True
                    if allow_converted and self.download_converted(item_id, output_path):
                        return True
                    logger.error(f"Server refused to hand out item {item_id}")
                    return False
                if not self.originals_refused:
                    logger.warning("Synology refuses the original photos of "
                                   "this share — taking previews instead")
                self.originals_refused = True
            if self._download_preview(item_id, output_path):
                return True
            logger.error(f"Item {item_id}: neither original nor preview available")
            return False
        except Exception as e:
            logger.error(f"Failed to download item {item_id}: {e}")
            return False
