"""Amazon Photos client for shared albums (no login).

Amazon has no public API for Photos. A share page (``…/photos/share/<id>``)
loads its content from the same JSON endpoints this client calls:

    /drive/v1/shares/<id>                 -> the shared node (album or folder)
    /drive/v1/nodes/<node>/children       -> its content, 200 per page

Each file comes with a ``tempLink`` — a direct download address that works
without cookies but expires. A long sync can outlive it, so a failed download
asks for a fresh link once before giving up.

These endpoints are undocumented and Amazon can change them at any time.
"""

import re
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional

import requests

logger = logging.getLogger(__name__)

SHARE_RE = re.compile(
    r'^https?://(?:www\.)?(amazon\.[a-z.]{2,6})/(?:photos|clouddrive)/share/([A-Za-z0-9_-]{10,})',
    re.IGNORECASE)

PAGE = 200
MAX_DEPTH = 3            # share -> collection -> (folder) -> files
CONTAINERS = ('FOLDER', 'VISUAL_COLLECTION', 'SHARED_COLLECTION')


def parse_share_url(url: str):
    """(host, share id) of an Amazon Photos share link, or None."""
    m = SHARE_RE.match((url or '').strip())
    if not m:
        return None
    return 'www.' + m.group(1).lower(), m.group(2)


class AmazonPhotosClient:
    """Client for one Amazon Photos share link."""

    def __init__(self, share_url: str):
        self.share_url = share_url
        self.last_error = ''
        self.album_name = ''
        self._host = ''
        self._share_id = ''
        self._root = ''
        self._node_of_url = {}
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
            'Accept': 'application/json',
        })

    # -- plumbing ---------------------------------------------------------

    def _get(self, path: str, **params) -> Dict[str, Any]:
        params.update({'resourceVersion': 'V2', 'ContentType': 'JSON'})
        resp = self.session.get('https://%s/drive/v1/%s' % (self._host, path),
                                params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def initialize_share(self) -> bool:
        parsed = parse_share_url(self.share_url)
        if not parsed:
            self.last_error = 'not an Amazon Photos share link'
            return False
        self._host, self._share_id = parsed
        try:
            data = self._get('shares/' + self._share_id, asset='ALL')
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Amazon Photos: share could not be opened: {e}")
            return False
        node = data.get('nodeInfo') or {}
        if not node.get('id'):
            self.last_error = 'share has no content (link withdrawn?)'
            logger.error("Amazon Photos: share answered without a node")
            return False
        self._root = node['id']
        self.album_name = node.get('name') or ''
        return True

    def _children(self, node_id: str) -> List[Dict[str, Any]]:
        out, offset = [], 0
        while True:
            data = self._get('nodes/%s/children' % node_id, asset='ALL',
                             limit=PAGE, offset=offset, tempLink='true',
                             searchOnFamily='false', shareId=self._share_id)
            page = data.get('data') or []
            out.extend(page)
            offset += len(page)
            if not page or offset >= int(data.get('count') or 0):
                return out

    # -- listing ----------------------------------------------------------

    def get_all_items(self) -> List[Dict[str, Any]]:
        items, seen = [], set()

        def walk(node_id, depth):
            for node in self._children(node_id):
                kind = node.get('kind')
                if kind in CONTAINERS:
                    if depth < MAX_DEPTH:
                        walk(node['id'], depth + 1)
                    continue
                item = self._item(node)
                if item and item['id'] not in seen:
                    seen.add(item['id'])
                    items.append(item)

        walk(self._root, 1)
        logger.info(f"Amazon Photos: found {len(items)} items in shared album")
        return items

    def _item(self, node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        props = node.get('contentProperties') or {}
        ctype = (props.get('contentType') or '').lower()
        link = node.get('tempLink')
        if node.get('kind') != 'FILE' or not link:
            return None
        if ctype.startswith('video/'):
            media, ext = 'video', '.mp4'
            dims = props.get('video') or {}
        elif ctype.startswith('image/'):
            media, ext = 'photo', '.jpg'
            dims = props.get('image') or {}
            if ctype not in ('image/jpeg', 'image/jpg', 'image/png'):
                # HEIC and the like: let Amazon hand out a JPEG rendition
                # instead of a file the frame cannot open.
                link = link + '?viewBox=%d' % max(
                    int(dims.get('width') or 0), int(dims.get('height') or 0), 1920)
        else:
            return None
        self._node_of_url[link] = node['id']
        item = {
            'id': 'amz_' + node['id'],
            'filename': 'amazon_%s%s' % (node['id'], ext),
            '_download_url': link,
            'media_type': media,
        }
        if dims.get('width') and dims.get('height'):
            item['_width'] = int(dims['width'])
            item['_height'] = int(dims['height'])
        return item

    # -- download ---------------------------------------------------------

    def _fresh_link(self, old_url: str) -> str:
        node_id = self._node_of_url.get(old_url)
        if not node_id:
            return ''
        try:
            node = self._get('nodes/' + node_id, asset='ALL', tempLink='true',
                             shareId=self._share_id)
        except Exception as e:
            logger.warning(f"Amazon Photos: no fresh link for {node_id}: {e}")
            return ''
        link = node.get('tempLink') or ''
        if link and '?' in old_url:
            link += '?' + old_url.split('?', 1)[1]
        if link:
            self._node_of_url[link] = node_id
        return link

    def _fetch(self, url: str, output_path: Path) -> None:
        resp = self.session.get(url, stream=True, timeout=120,
                                headers={'Accept': '*/*'})
        resp.raise_for_status()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)

    def download_item(self, download_url: str, output_path: Path) -> bool:
        try:
            self._fetch(download_url, output_path)
            return True
        except Exception as first:
            fresh = self._fresh_link(download_url)
            if fresh:
                try:
                    self._fetch(fresh, output_path)
                    return True
                except Exception as e:
                    first = e
            logger.error(f"Failed to download Amazon photo: {first}")
            return False

    @staticmethod
    def resolve_album_name(share_url: str) -> str:
        try:
            client = AmazonPhotosClient(share_url)
            if client.initialize_share():
                return client.album_name
        except Exception as e:
            logger.warning(f"Failed to resolve Amazon album name: {e}")
        return ''

