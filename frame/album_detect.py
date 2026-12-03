"""Which album service does a share link belong to?

The phone remote and the setup wizard take one pasted link instead of making
the user pick a service first. Rules, in order:

  1. Services with their own addresses are recognised from the link alone
     (Google Photos, iCloud, Amazon Photos, Synology's ``…/sharing/…``).
  2. Self-hosted ones (Immich, Nextcloud) can live on any address, and both
     use short ``/s/…`` links — so the server is asked what it is.
  3. Anything else is "unknown" and the caller lets the user choose. A wrong
     guess would be worse than a question.
"""

import logging
from urllib.parse import urlparse

import requests

from .clients.amazon_photos import parse_share_url as _amazon

logger = logging.getLogger(__name__)

LABELS = {
    'synology': 'Synology Photos',
    'google_photos': 'Google Photos',
    'immich': 'Immich',
    'icloud': 'iCloud',
    'nextcloud': 'Nextcloud',
    'amazon_photos': 'Amazon Photos',
}

# Services whose shares can carry a password
WITH_PASSPHRASE = ('synology', 'immich', 'nextcloud')


def _json(url, get):
    try:
        resp = get(url, timeout=6, headers={'Accept': 'application/json'})
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception as e:
        logger.debug(f"album detect: {url}: {e}")
        return None


def _is_immich(base, get):
    data = _json(base + '/api/server/ping', get)
    return isinstance(data, dict) and data.get('res') == 'pong'


def _is_nextcloud(base, get):
    data = _json(base + '/status.php', get)
    return isinstance(data, dict) and 'installed' in data and 'versionstring' in data


def detect(url, get=None):
    """Config key of the service ('synology', 'google_photos', …) or None."""
    get = get or requests.get
    url = (url or '').strip()
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or not host:
        return None
    path = parsed.path or ''
    parts = [p for p in path.split('/') if p]

    if _amazon(url):
        return 'amazon_photos'
    if host == 'photos.app.goo.gl' or (host == 'photos.google.com' and 'share' in parts):
        return 'google_photos'
    if host == 'icloud.com' or host.endswith('.icloud.com'):
        return 'icloud'
    if 'sharing' in parts and parts[-1] != 'sharing':
        return 'synology'

    root = '%s://%s' % (parsed.scheme, parsed.netloc)
    if 's' in parts and parts[-1] != 's':
        # /s/TOKEN, /index.php/s/TOKEN, /cloud/s/TOKEN: Nextcloud — or an
        # Immich link with a custom name. Ask the server.
        before = parts[:parts.index('s')]
        if before and before[-1] == 'index.php':
            before = before[:-1]
        nc_base = root + ''.join('/' + p for p in before)
        if _is_nextcloud(nc_base, get):
            return 'nextcloud'
        if not before and _is_immich(root, get):
            return 'immich'
        return None
    if len(parts) == 2 and parts[0] == 'share':
        return 'immich' if _is_immich(root, get) else None
    return None
