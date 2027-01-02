"""Immich client for shared album links."""

import calendar
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Dict, Any
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)


class ImmichClient:
    """Client for Immich shared album links.

    Authenticates via shared link key + optional password, then lists and
    downloads assets through the Immich REST API.
    """

    def __init__(self, share_url: str, passphrase: str = ''):
        self.share_url = share_url
        self.passphrase = passphrase
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
        })
        parsed = urlparse(share_url)
        self.base_url = f"{parsed.scheme}://{parsed.netloc}"
        self.key_param, self.key = self._extract_key(share_url)
        self._album_name = ''
        self.incomplete = False   # a month of the album could not be read
        self._cookie_login = False  # 2.6+: the password went in once, at login
        # Try with proper certs first; fall back to unverified for self-signed
        self.session.verify = True

    @staticmethod
    def _extract_key(url: str):
        """How the link names its share: ('key', <key>) for /share/<key>,
        ('slug', <name>) for a link with a custom name, /s/<name>."""
        parsed = urlparse(url)
        parts = parsed.path.strip('/').split('/')
        for marker, param in (('share', 'key'), ('s', 'slug')):
            if marker in parts:
                idx = parts.index(marker)
                if idx + 1 < len(parts):
                    return param, parts[idx + 1]
        raise ValueError(f"Could not extract share key from: {url}")

    def _api(self, method: str, path: str, params: dict = None, **kwargs) -> requests.Response:
        """Make an API request, retrying with verify=False on SSL errors."""
        url = f"{self.base_url}{path}"
        # Always pass key as a proper query param (avoids encoding issues)
        if params is None:
            params = {}
        if self.key_param not in params:
            params[self.key_param] = self.key
        try:
            return self.session.request(method, url, params=params, timeout=30, **kwargs)
        except requests.exceptions.SSLError:
            logger.warning("Immich SSL error, retrying with verify=False")
            self.session.verify = False
            return self.session.request(method, url, params=params, timeout=30, **kwargs)

    def initialize_share(self) -> bool:
        """Authenticate to the shared link (login if password-protected).

        Supports both Immich v2.6+ (POST /shared-links/login) and
        v2.5.x (password as query param on GET /shared-links/me).
        """
        try:
            params = {}
            if self.passphrase:
                params['password'] = self.passphrase

            # Try GET /api/shared-links/me (works on v2.5+)
            resp = self._api('GET', '/api/shared-links/me', params=params)

            if resp.status_code == 401 and self.passphrase:
                # Try v2.6+ POST login endpoint
                resp = self._api('POST', '/api/shared-links/login',
                                 json={'password': self.passphrase})
                if resp.status_code in (200, 201):
                    token = resp.cookies.get('immich_shared_link_token')
                    if token:
                        self.session.cookies.set('immich_shared_link_token', token)
                    self._cookie_login = True
                    # Re-fetch shared link info
                    resp = self._api('GET', '/api/shared-links/me')

            if resp.status_code != 200:
                logger.error(f"Immich login failed ({resp.status_code}): {resp.text[:200]}")
                return False
            data = resp.json()

            album = data.get('album') or {}
            self._album_name = album.get('albumName', '')
            logger.info(f"Immich share initialized: album={self._album_name!r}, "
                        f"assets={len(data.get('assets', []))}")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize Immich share: {e}")
            return False

    def get_all_items(self) -> List[Dict[str, Any]]:
        """List all photo assets from the shared link."""
        params = {}
        if self.passphrase and not self._cookie_login:
            params['password'] = self.passphrase
        resp = self._api('GET', '/api/shared-links/me', params=params)
        resp.raise_for_status()
        data = resp.json()

        assets = data.get('assets', [])

        # v2.5: shared-links/me may return empty assets for ALBUM type;
        # fetch album directly to get the actual asset list
        if not assets and (data.get('album') or {}).get('id'):
            album = data.get('album', {})
            album_id = album.get('id', '')
            if album_id:
                logger.info(f"Immich: fetching album {album_id} for asset list")
                resp2 = self._api('GET', f'/api/albums/{album_id}', params=params)
                if resp2.status_code == 200:
                    assets = resp2.json().get('assets', [])
                if not assets:
                    # Immich 4 lists an album only month by month
                    assets = self._from_timeline(album_id, params)

        items = self._items_from(assets)
        logger.info(f"Immich: found {len(items)} items in shared album")
        return items

    def _from_timeline(self, album_id: str, params: dict) -> list:
        """The album's assets the way Immich 4 gives them: its months, then
        for each month columns of ids, kinds and dates (and, where the
        server has them, the place). A video's size and name come from the
        asset itself, so the size checks still work before downloading."""
        resp = self._api('GET', '/api/timeline/buckets',
                         params={**params, 'albumId': album_id})
        if resp.status_code != 200 or not isinstance(resp.json(), list):
            logger.warning(f"Immich: no timeline for the album ({resp.status_code})")
            self.incomplete = True
            return []
        months = [b['timeBucket'] for b in resp.json()
                  if isinstance(b, dict) and b.get('timeBucket')]

        def month(tb):
            r = self._api('GET', '/api/timeline/bucket',
                          params={**params, 'albumId': album_id, 'timeBucket': tb})
            return r.json() if r.status_code == 200 else None

        def details(asset_id):
            r = self._api('GET', f'/api/assets/{asset_id}', params=dict(params))
            return r.json() if r.status_code == 200 else None

        assets = []
        with ThreadPoolExecutor(4) as pool:
            for cols in pool.map(month, months):
                if not isinstance(cols, dict):
                    self.incomplete = True
                    continue
                ids = cols.get('id') or []
                col = lambda name: (cols.get(name) or [None] * len(ids)) + [None] * len(ids)
                for n, (aid, image, created, offset, lat, lon, city, country) in enumerate(zip(
                        ids, col('isImage'), col('fileCreatedAt'), col('localOffsetHours'),
                        col('latitude'), col('longitude'), col('city'), col('country'))):
                    a = {'id': aid, 'type': 'IMAGE' if image is not False else 'VIDEO',
                         'localDateTime': self._local(created, offset),
                         'exifInfo': {'latitude': lat, 'longitude': lon,
                                      'city': city, 'country': country}}
                    assets.append(a)
            videos = [a for a in assets if a['type'] == 'VIDEO']
            for a, d in zip(videos, pool.map(details, [a['id'] for a in videos])):
                if isinstance(d, dict):
                    a.update({k: v for k, v in d.items() if v})
        logger.info(f"Immich: {len(assets)} items from {len(months)} month(s) of the album")
        return assets

    @staticmethod
    def _local(created, offset_hours):
        """fileCreatedAt (UTC) moved by the camera's offset: the time the
        camera showed, as Immich writes localDateTime."""
        try:
            t = calendar.timegm(time.strptime(str(created)[:19], '%Y-%m-%dT%H:%M:%S'))
        except ValueError:
            return None
        t += int(float(offset_hours or 0) * 3600)
        return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t))

    def _items_from(self, assets) -> List[Dict[str, Any]]:
        """The frame's items for Immich assets, with when and where."""
        items = []
        for asset in assets:
            asset_type = asset.get('type', '').upper()
            media_type = 'video' if asset_type == 'VIDEO' else 'photo'
            asset_id = asset.get('id', '')
            filename = asset.get('originalFileName', asset.get('originalPath', '').split('/')[-1])
            if not filename:
                filename = f'{asset_id}.mp4' if media_type == 'video' else f'{asset_id}.jpg'
            exif = asset.get('exifInfo') or {}
            item = {
                'id': f'imm_{asset_id}',
                'filename': filename,
                'filesize': exif.get('fileSizeInByte', 0),
                'time': self._taken(asset),
                'media_type': media_type,
            }
            try:
                lat, lon = float(exif['latitude']), float(exif['longitude'])
                if (lat, lon) != (0.0, 0.0) and -90 <= lat <= 90 and -180 <= lon <= 180:
                    item['lat'], item['lon'] = lat, lon
            except (KeyError, TypeError, ValueError):
                pass
            town = exif.get('city') or exif.get('state') or ''
            parts = [p for p in (town, exif.get('country') or '') if p]
            if len(parts) == 2 and parts[0] == parts[1]:
                parts.pop()
            if parts:
                item['place'] = ', '.join(parts)
            items.append(item)
        return items

    @staticmethod
    def _taken(asset) -> int:
        """When it was taken, as the camera's clock showed it, read as UTC
        seconds (the caption's convention); 0 when unknown. Immich keeps that
        as localDateTime; dateTimeOriginal is the true UTC instant."""
        raw = asset.get('localDateTime') or (asset.get('exifInfo') or {}).get(
            'dateTimeOriginal') or ''
        try:
            t = time.strptime(str(raw)[:19], '%Y-%m-%dT%H:%M:%S')
        except ValueError:
            return 0
        return calendar.timegm(t) if t.tm_year >= 1990 else 0

    def get_album_name(self) -> str:
        return self._album_name

    @classmethod
    def resolve_album_name(cls, share_url: str, passphrase: str = '') -> str:
        """Create a temporary client, auth, and return the album name."""
        try:
            client = cls(share_url, passphrase)
            if client.initialize_share():
                return client.get_album_name()
        except Exception as e:
            logger.warning(f"Failed to resolve Immich album name: {e}")
        return ''

    def download_item(self, asset_id: str, output_path: Path) -> bool:
        """Download an asset by its UUID."""
        try:
            resp = self._api(
                'GET',
                f'/api/assets/{asset_id}/original',
                stream=True,
            )
            resp.raise_for_status()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            return True
        except Exception as e:
            logger.error(f"Failed to download Immich asset {asset_id}: {e}")
            return False
