"""Google Photos client for public shared albums (no OAuth).

Parses the AF_initDataCallback JS data embedded in Google Photos shared
album pages to extract the photo URLs. The page itself holds the first 300;
the rest come page by page from the same endpoint the web page asks, no
sign-in needed.
"""

import re
import json
import hashlib
import logging
from pathlib import Path
from typing import List, Dict, Any
from urllib.parse import urlsplit, parse_qs

import requests

logger = logging.getLogger(__name__)

ORIGINAL = '=d'       # the uploaded file, with its EXIF
RENDERED = '=w0'      # Google's own full-size JPEG (no GPS), the fallback
# What the frame can open. A RAW original (DNG and the like) is not: then
# Google's own rendering is taken instead.
READABLE = ('image/jpeg', 'image/png', 'image/webp', 'image/heic',
            'image/heif', 'image/gif')
# The EXIF block sits at the very start of a JPEG/HEIC: this much of the
# original is enough to read where and when it was taken.
HEAD_BYTES = 65536
# Later pages of an album: Google's own page asks for them this way, 300 at a
# time, each answer naming the next page.
MORE_RPC = 'snAcKc'
MAX_PAGES = 200       # 60,000 pictures: past that, something is wrong


class GooglePhotosClient:
    """Client for Google Photos shared albums via public share links."""

    def __init__(self, share_url: str):
        self.share_url = share_url
        self.incomplete = False   # a later page failed: not the whole album
        self.last_error = None
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
        })

    def get_all_items(self) -> List[Dict[str, Any]]:
        """Fetch the shared album page and extract image URLs.

        Parses the AF_initDataCallback data structure which contains
        all photo entries as nested JS arrays.
        """
        resp = self.session.get(self.share_url, timeout=30)
        resp.raise_for_status()
        html = resp.text

        # Parse structured data from AF_initDataCallback for reliable extraction
        items = self._parse_af_data(html)

        # Fallback to regex if AF_initDataCallback parsing fails
        if not items:
            logger.warning("AF_initDataCallback parsing found no photos, trying regex fallback")
            items = self._regex_fallback(html)
        else:
            items += self._later_pages(html, resp.url or self.share_url,
                                       {i['id'] for i in items})

        if self.incomplete:
            logger.warning(f"Google Photos: only {len(items)} items read, the album has more "
                           f"({self.last_error})")
        else:
            logger.info(f"Google Photos: found {len(items)} images in shared album")
        return items

    @staticmethod
    def _album_block(html: str):
        """The page's data block that lists the album's pictures, parsed."""
        decoder = json.JSONDecoder()
        for m in re.finditer(r"AF_initDataCallback\(\{key:\s*'ds:\d+',[^\[{]*?data:", html):
            try:
                d = decoder.raw_decode(html, m.end())[0]
            except ValueError:
                continue
            if (isinstance(d, list) and len(d) > 1 and isinstance(d[1], list) and d[1]
                    and isinstance(d[1][0], list) and len(d[1][0]) > 1
                    and isinstance(d[1][0][1], list) and d[1][0][1]
                    and str(d[1][0][1][0]).startswith('https://')):
                return d
        return None

    def _later_pages(self, html: str, page_url: str, have: set) -> List[Dict[str, Any]]:
        """The album's pictures after the first 300, asked page by page."""
        album = self._album_block(html)
        token = album[2] if album and len(album) > 2 else None
        if not isinstance(token, str) or not token:
            return []
        u = urlsplit(page_url)
        album_key = u.path.rstrip('/').split('/')[-1]
        auth = (parse_qs(u.query).get('key') or [None])[0]
        page = dict(re.findall(r'"(cfb2h|FdrFJe)":"([^"]*)"', html))
        endpoint = f"https://{u.hostname or 'photos.google.com'}/_/PhotosUi/data/batchexecute"
        more = []
        for _ in range(MAX_PAGES):
            req = json.dumps([[[MORE_RPC, json.dumps([album_key, token, None, auth]),
                                None, 'generic']]])
            try:
                resp = self.session.post(endpoint, timeout=30, data={'f.req': req}, params={
                    'rpcids': MORE_RPC, 'source-path': u.path, 'rt': 'c',
                    'f.sid': page.get('FdrFJe', ''), 'bl': page.get('cfb2h', '')})
                resp.raise_for_status()
                line = next(x for x in resp.text.split('\n') if x.startswith('[["wrb.fr"'))
                d = json.loads(json.loads(line)[0][2])
                entries, nxt = d[1] or [], (d[2] if len(d) > 2 else None)
            except Exception as e:
                self.incomplete = True
                self.last_error = f"Google stopped answering after {len(have)} items"
                logger.warning(f"Google Photos: a later page failed: {type(e).__name__}: {e}")
                break
            new = [i for i in self._entries(json.dumps(entries, separators=(',', ':')))
                   if i['id'] not in have]
            have.update(i['id'] for i in new)
            more += new
            if not new or not isinstance(nxt, str) or not nxt or nxt == token:
                break
            token = nxt
        else:
            self.incomplete = True
            self.last_error = f"more than {MAX_PAGES} pages"
        if more:
            logger.info(f"Google Photos: {len(more)} more items from the album's later pages")
        return more

    def _parse_af_data(self, html: str) -> List[Dict[str, Any]]:
        """Extract photo URLs from AF_initDataCallback data structure.

        Google Photos embeds photo data in AF_initDataCallback({key:'ds:N', data:[...]});
        blocks. The photo data block contains nested arrays where each photo entry has:
          [0] = photo ID
          [1][0] = lh3 base URL
          [1][1] = width
          [1][2] = height
        """
        # Find all AF_initDataCallback data blocks
        pattern = r'AF_initDataCallback\(\{[^}]*key:\s*\'ds:\d+\'[^}]*data:(\[[\s\S]*?)\}\);</script>'
        blocks = re.findall(pattern, html)
        if not blocks:
            return []

        # Use the largest block (contains photo data)
        data_str = max(blocks, key=len)
        if len(data_str) < 100:
            return []
        return self._entries(data_str)

    def _entries(self, data_str: str) -> List[Dict[str, Any]]:
        """The pictures in a piece of Google's album data, as the page or a
        later page writes it."""
        # Extract lh3 photo/video URLs from the structured data.
        # Each entry looks like: ["ID",["https://lh3...com/pw/HASH",WIDTH,HEIGHT,...
        # followed by a per-entry metadata dict. Video entries carry Google's
        # video-metadata key "76647426" (duration + a direct stream URL); photo
        # entries carry "101428965" instead. We detect videos by that key within
        # the window of data belonging to the entry (bounded by the next entry
        # start so a photo never picks up a neighbouring video's marker).
        entry_pattern = r'\["([^"]{10,})",\["(https://lh3\.googleusercontent\.com/[^"]+)",(\d+),(\d+)'
        entries = list(re.finditer(entry_pattern, data_str))

        items = []
        seen = set()
        for idx, m in enumerate(entries):
            photo_id, url, width, height = m.group(1), m.group(2), m.group(3), m.group(4)
            if url in seen:
                continue
            seen.add(url)
            window_end = entries[idx + 1].start() if idx + 1 < len(entries) else len(data_str)
            window = data_str[m.end():window_end]
            is_video = '76647426' in window
            url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
            taken = self._taken(window)
            if is_video:
                # =dv yields the highest-res mp4 download (Google Photos video format)
                items.append({
                    'id': f'gph_{url_hash}',
                    'filename': f'gphoto_{url_hash}.mp4',
                    '_download_url': url + '=dv',
                    '_width': int(width),
                    '_height': int(height),
                    'media_type': 'video',
                    'time': taken,
                })
            else:
                # =d: the file as it was uploaded, with its EXIF (taken time,
                # and GPS where the album shares the location). =w0, the full
                # size Google renders itself, has no GPS.
                items.append({
                    'id': f'gph_{url_hash}',
                    'filename': f'gphoto_{url_hash}.jpg',
                    '_download_url': url + ORIGINAL,
                    '_width': int(width),
                    '_height': int(height),
                    'media_type': 'photo',
                    'time': taken,
                })

        return items

    # After the picture block of an entry: ]],TAKEN_MS,"key",TZ_OFFSET_MS,
    # UPLOADED_MS — the taken time in UTC and the camera's offset from it.
    _TAKEN = re.compile(r'\]\],(\d{11,14}),"[^"]*",(-?\d{1,9}),\d{11,14}')

    @classmethod
    def _taken(cls, window: str) -> int:
        """When the picture was taken, as the camera's clock showed it
        (seconds, read as UTC — the convention of the Synology listing the
        caption was built on). 0 when the page does not say."""
        m = cls._TAKEN.search(window[:2000])
        if not m:
            return 0
        t = (int(m.group(1)) + int(m.group(2))) // 1000
        return t if t > 0 else 0

    def _regex_fallback(self, html: str) -> List[Dict[str, Any]]:
        """Fallback: extract lh3 photo URLs via regex."""
        pattern = r'https://lh3\.googleusercontent\.com/pw/[a-zA-Z0-9_/\-]+'
        raw_urls = list(set(re.findall(pattern, html)))
        items = []
        for url in raw_urls:
            url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
            items.append({
                'id': f'gph_{url_hash}',
                'filename': f'gphoto_{url_hash}.jpg',
                '_download_url': url + ORIGINAL,
                'media_type': 'photo',
            })
        return items

    @staticmethod
    def resolve_album_name(share_url: str) -> str:
        """Fetch the shared album page and extract the album name from <title>."""
        try:
            resp = requests.get(share_url, timeout=15, headers={
                'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
            })
            match = re.search(r'<title>([^<]+)</title>', resp.text)
            if match:
                name = match.group(1).strip()
                for suffix in [' - Google Photos', ' \u2013 Google Photos']:
                    if name.endswith(suffix):
                        name = name[:-len(suffix)]
                if name and name != 'Google Photos':
                    return name
        except Exception as e:
            logger.warning(f"Failed to resolve Google album name: {e}")
        return ''

    def download_item(self, download_url: str, output_path: Path) -> bool:
        """Download a single image from Google Photos."""
        try:
            resp = self.session.get(download_url, stream=True, timeout=60)
            resp.raise_for_status()
            kind = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if download_url.endswith(ORIGINAL) and kind and kind not in READABLE:
                logger.info(f"Google original is {kind}; taking Google's rendering")
                resp.close()
                resp = self.session.get(download_url[:-len(ORIGINAL)] + RENDERED,
                                        stream=True, timeout=60)
                resp.raise_for_status()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            return True
        except Exception as e:
            logger.error(f"Failed to download Google photo: {e}")
            return False

    def read_head(self, download_url: str) -> bytes:
        """The first HEAD_BYTES of a photo's original (b'' on failure): enough
        for its EXIF, for pictures processed before the frame read it."""
        if not download_url.endswith(ORIGINAL):
            download_url = download_url.rsplit('=', 1)[0] + ORIGINAL
        try:
            with self.session.get(download_url, timeout=30, stream=True, headers={
                    'Range': 'bytes=0-%d' % (HEAD_BYTES - 1)}) as resp:
                if resp.status_code not in (200, 206):
                    return b''
                # A server that ignores the range sends it all: read no more.
                head = b''
                for chunk in resp.iter_content(chunk_size=16384):
                    head += chunk
                    if len(head) >= HEAD_BYTES:
                        break
                return head[:HEAD_BYTES]
        except Exception as e:
            logger.debug(f"Google original head failed: {e}")
            return b''
