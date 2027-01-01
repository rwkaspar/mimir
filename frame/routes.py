"""HTTP request handler with all photo frame endpoints."""

import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import yaml

_TOKEN_IN_URL = re.compile(r'(token(?:=|%3D))[^&\s"%]+', re.I)

from frame.clients import (SynologyPhotosClient, GooglePhotosClient, ImmichClient,
                            ICloudSharedAlbumClient, NextcloudClient,
                            AmazonPhotosClient)
from frame.config import write_config
from frame.services import DISPLAY_SERVICE, display_service, variant

logger = logging.getLogger(__name__)


class PhotoFrameHandler(SimpleHTTPRequestHandler):
    """Custom HTTP handler for photo frame.

    The class attribute `app` is an AppState instance, set by the handler
    factory in frame.server.create_handler().
    """

    app = None  # Set by create_handler()

    # Requests run in parallel (frame/server.py). Two saves of the MQTT or
    # Connect settings at once each stopped the old client and started a new
    # one: one of the two kept running, connected, and was never stopped.
    _restart_lock = threading.Lock()

    def __init__(self, *args, photos_dir='/srv/frame/photos', viewer_dir='/srv/frame/viewer', slideshow_config=None, **kwargs):
        self.photos_dir = Path(photos_dir)
        self.viewer_dir = Path(viewer_dir)
        self.slideshow_config = slideshow_config or {}
        super().__init__(*args, **kwargs)

    # --- Access control ---

    LOCAL_IPS = {'127.0.0.1', '::1', '::ffff:127.0.0.1'}

    def _client_is_local(self):
        ip = self.client_address[0] if self.client_address else ''
        return ip in self.LOCAL_IPS

    def _hotspot_client(self):
        """A remote client while the frame runs its own setup hotspot."""
        wifi = getattr(self.app, 'wifi_manager', None)
        return (wifi is not None and getattr(wifi, 'mode', 'normal') == 'hotspot'
                and not self._client_is_local())

    def _presented_token(self, parsed_path):
        """Extract a token from query string, header, or cookie."""
        qs = parse_qs(parsed_path.query)
        if qs.get('token'):
            return qs['token'][0]
        hdr = self.headers.get('X-Frame-Token')
        if hdr:
            return hdr.strip()
        auth = self.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            return auth[7:].strip()
        raw_cookie = self.headers.get('Cookie')
        if raw_cookie:
            try:
                jar = SimpleCookie()
                jar.load(raw_cookie)
                if 'pf_token' in jar:
                    return jar['pf_token'].value
            except Exception:
                pass
        return None

    # How long a phone keeps the access token as a cookie. Browsers cap a
    # cookie at about 400 days; every visit with the token renews it. Set by
    # the server, not by the page: Safari deletes what a page itself stores
    # (localStorage, document.cookie) after 7 days without a visit, and a
    # phone opens the settings less often than that.
    TOKEN_COOKIE_SECONDS = 400 * 24 * 3600

    def _note_token_cookie(self, parsed_path):
        """Remember to hand a LAN phone that came with the right token a
        lasting cookie, so `http://mimir.local/` (an NFC tag, a bookmark)
        opens the settings later without it. Pages only, not API calls."""
        self._token_cookie = None
        if self._client_is_local() or parsed_path.path.startswith('/api/'):
            return
        token = getattr(self.app, 'access_token', None)
        if token and self._presented_token(parsed_path) == token:
            self._token_cookie = token

    def end_headers(self):
        token = getattr(self, '_token_cookie', None)
        if token:
            self._token_cookie = None
            self.send_header('Set-Cookie', 'pf_token=%s; Max-Age=%d; Path=/; '
                             'HttpOnly; SameSite=Lax'
                             % (token, self.TOKEN_COOKIE_SECONDS))
        super().end_headers()

    def frame_id(self):
        """Who this frame is, for a phone that wants to know whether
        `mimir.local` is the frame it is talking to (a second frame in the
        house answers as mimir-2.local, and an old one may still answer to
        the name). Made from the access token, which it does not give away."""
        import hashlib
        token = getattr(self.app, 'access_token', '') or ''
        return hashlib.sha256(('mimir-frame-id:' + token).encode()).hexdigest()[:16]

    def serve_frame_id(self):
        """`GET /api/frame-id`, open to everyone and to other web addresses
        (CORS): the page a phone has open at the frame's IP asks
        `http://mimir.local/api/frame-id` before it moves there."""
        content = json.dumps({'id': self.frame_id()}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', len(content))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(content)

    def serve_door(self, status=200):
        """`/` for a phone without the token: a page with nothing of the
        frame on it. It looks for the token the phone kept and goes on to
        the settings, or says how to get it (scan the QR code once). This is
        what an NFC tag on the frame with `http://mimir.local/` opens."""
        self._serve_html_file('door.html', cache=False, status=status)

    def _request_authorized(self, parsed_path):
        """Allow localhost (the kiosk) and hotspot-mode setup unconditionally;
        otherwise require the access token.  Protects album links and controls
        from anyone else on the LAN."""
        if self._client_is_local():
            return True
        wifi = getattr(self.app, 'wifi_manager', None)
        if wifi is not None and getattr(wifi, 'mode', 'normal') == 'hotspot':
            return True
        token = getattr(self.app, 'access_token', None)
        if not token:
            return True  # fail open if somehow unconfigured
        return self._presented_token(parsed_path) == token

    def _send_auth_required(self, path):
        """Reject an unauthorized remote request."""
        if path.startswith('/api/') or path in (
                '/config', '/list', '/sysinfo', '/brightness', '/schedule',
                '/orientation', '/sync/status'):
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(
                {'error': 'unauthorized',
                 'message': 'Access token required'}).encode())
        else:
            body = (b"<!doctype html><meta charset=utf-8>"
                    b"<title>Photo Frame</title>"
                    b"<body style='font-family:sans-serif;max-width:32em;"
                    b"margin:3em auto;padding:0 1em;line-height:1.5'>"
                    b"<h2>Access restricted</h2><p>Scan the QR code shown in "
                    b"the frame's menu (Remote access) to open this page.</p>")
            self.send_response(401)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(body)

    def do_GET(self):
        """Handle GET requests."""
        parsed_path = urlparse(self.path)
        path = parsed_path.path

        if path == '/favicon.ico':
            self.send_response(204)
            self.end_headers()
            return
        if path == '/api/frame-id':
            self.serve_frame_id()
            return
        if not self._request_authorized(parsed_path):
            # /remote too: the address of the QR code, kept as a bookmark or
            # a home-screen icon. After a new card its token is an old one,
            # and a bare "access restricted" left the phone stuck (23 Dec
            # 2026); the door says so and forgets the old token.
            if path in ('/', '/index.html'):
                self.serve_door()
            elif path == '/remote':
                self.serve_door(status=401)
            else:
                self._send_auth_required(path)
            return
        self._note_token_cookie(parsed_path)
        if path == '/' or path == '/index.html':
            if self._hotspot_client():
                # A phone on the setup hotspot: Wi-Fi comes first — the wizard
                # needs the frame on the home network (album links, sync).
                self.serve_setup()
            elif self.app and self.app.wizard_mode:
                self.serve_wizard()
            elif not self._client_is_local():
                # A phone/PC on the LAN: the settings page, not the old on-panel
                # browser viewer (nothing runs a browser on the panel any more).
                # Not cached: the same address is the door without the token.
                self._serve_html_file('remote.html', cache=False)
            else:
                self.serve_viewer()
        elif path == '/wizard':
            self.serve_wizard()
        elif path == '/config':
            self.serve_config_json()
        elif path == '/list':
            self.serve_photos_json()
        elif path == '/sysinfo':
            self.serve_sysinfo()
        elif path == '/brightness':
            self.serve_brightness()
        elif path == '/schedule':
            self.serve_schedule()
        elif path == '/orientation':
            self.serve_orientation()
        elif path == '/sync/status':
            self.serve_sync_status()
        elif path == '/remote':
            self.serve_remote()
        elif path == '/library':
            self._serve_html_file('library.html', cache=False)
        elif path == '/api/library':
            self.serve_library()
        elif path.startswith('/api/library/thumb/'):
            self.serve_library_thumb(path[len('/api/library/thumb/'):])
        elif path == '/api/synology':
            self.serve_synology_config()
        elif path == '/api/google_photos':
            self.serve_google_photos_config()
        elif path == '/api/immich':
            self.serve_immich_config()
        elif path == '/api/icloud':
            self.serve_icloud_config()
        elif path == '/api/nextcloud':
            self.serve_nextcloud_config()
        elif path == '/api/amazon_photos':
            self.serve_amazon_photos_config()
        elif path == '/api/album_names':
            self.serve_album_names()
        elif path == '/api/frame/settings':
            self.serve_frame_settings()
        elif path == '/api/qrcode':
            self.serve_qrcode(parsed_path)
        elif path == '/setup':
            self.serve_setup()
        elif path == '/api/wifi/status':
            self.serve_wifi_status()
        elif path == '/api/tailscale/status':
            self.serve_tailscale_status()
        elif path == '/api/screen/detect':
            self.serve_screen_detect()
        elif path == '/api/version':
            self.serve_version()
        elif path == '/api/access':
            self.serve_access_info()
        elif path == '/api/mqtt':
            self.serve_mqtt_config()
        elif path == '/api/ssh-password':
            self.serve_ssh_password()
        elif path == '/api/connect':
            self.serve_connect_config()
        elif path == '/api/eink':
            self.serve_eink()
        elif path == '/api/display':
            self.serve_display_choice()
        elif path == '/api/eink/preview.png':
            self.serve_eink_preview()
        elif path.startswith('/photos/'):
            photo_name = path[8:]  # Remove '/photos/' prefix
            self.serve_photo(photo_name)
        else:
            self.handle_not_found()

    def do_POST(self):
        """Handle POST requests."""
        parsed_path = urlparse(self.path)
        if not self._request_authorized(parsed_path):
            self._send_auth_required(parsed_path.path)
            return
        # Route on the path alone: with `self.path` a POST carrying its token
        # in the query string (…?token=…) matched no route and got a 404.
        path = parsed_path.path
        if path == '/shutdown':
            self.handle_shutdown()
        elif path == '/reboot':
            self.handle_reboot()
        elif path == '/schedule':
            self.handle_save_schedule()
        elif path == '/wake':
            self.handle_wake()
        elif path == '/sleep':
            self.handle_sleep()
        elif path == '/api/presence':
            self.handle_presence()
        elif path == '/api/ssh-password':
            self.handle_ssh_password()
        elif path == '/api/mqtt':
            self.handle_save_mqtt()
        elif path == '/api/connect':
            self.handle_save_connect()
        elif path == '/orientation':
            self.handle_save_orientation()
        elif path == '/api/orientation/rotate':
            self.handle_rotate_orientation()
        elif path == '/brightness':
            self.handle_set_brightness()
        elif path == '/sync/trigger':
            self.handle_sync_trigger()
        elif path == '/api/interval':
            self.handle_save_interval()
        elif path == '/api/clock':
            self.handle_save_clock()
        elif path == '/api/synology':
            self.handle_save_synology_config()
        elif path == '/api/google_photos':
            self.handle_save_google_photos_config()
        elif path == '/api/immich':
            self.handle_save_immich_config()
        elif path == '/api/icloud':
            self.handle_save_icloud_config()
        elif path == '/api/nextcloud':
            self.handle_save_nextcloud_config()
        elif path == '/api/amazon_photos':
            self.handle_save_amazon_photos_config()
        elif path == '/api/albums/detect':
            self.handle_detect_album()
        elif path == '/api/wifi/scan':
            self.handle_wifi_scan()
        elif path == '/api/wifi/connect':
            self.handle_wifi_connect()
        elif path == '/api/tailscale/install':
            self.handle_tailscale_install()
        elif path == '/api/tailscale/up':
            self.handle_tailscale_up()
        elif path == '/api/frame/settings':
            self.handle_save_frame_settings()
        elif path == '/api/sleep/test':
            self.handle_sleep_test()
        elif path == '/api/wifi/reconfigure':
            self.handle_wifi_reconfigure()
        elif path == '/api/wizard/complete':
            self.handle_wizard_complete()
        elif path == '/api/eink':
            self.handle_save_eink()
        elif path == '/api/display':
            self.handle_display_choice()
        elif path == '/api/library':
            self.handle_library()
        elif path == '/api/eink/refresh':
            self.handle_eink_refresh()
        else:
            self.send_error(404, "Not found")

    # --- Page serving ---

    def serve_viewer(self):
        """Serve the viewer HTML (no-cache so hot-corner/UI fixes deploy on update)."""
        self._serve_html_file('index.html', cache=False)

    def serve_wizard(self):
        """Serve the first-time setup wizard."""
        self._serve_html_file('wizard.html', cache=False)

    def serve_remote(self):
        """Serve the remote config HTML page."""
        self._serve_html_file('remote.html')

    def serve_setup(self):
        """Serve the WiFi setup page."""
        self._serve_html_file('setup.html', cache=False)

    def _serve_html_file(self, filename, cache=True, status=200):
        """Serve an HTML file from the viewer directory."""
        file_path = self.viewer_dir / filename
        if not file_path.exists():
            self.send_error(404, f"{filename} not found")
            return
        try:
            with open(file_path, 'rb') as f:
                content = f.read()
            self.send_response(status)
            self.send_header('Content-type', 'text/html')
            self.send_header('Content-Length', len(content))
            if not cache:
                self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(content)
        except Exception as e:
            logger.error(f"Error serving {filename}: {e}")
            self.send_error(500, str(e))

    # --- JSON data endpoints ---

    def serve_config_json(self):
        """Serve slideshow configuration as JSON."""
        content = json.dumps(self.slideshow_config).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.send_header('Content-Length', len(content))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(content)

    def _get_orientation(self):
        """Read current orientation from config."""
        try:
            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f)
            return cfg.get('frame', {}).get('orientation', 'horizontal')
        except Exception:
            return 'horizontal'

    def serve_photos_json(self):
        """Serve list of photos+videos as JSON (orientation-aware, with fallback)."""
        try:
            orientation = self._get_orientation()
            photos_subdir = self.photos_dir / orientation
            fallback_orientation = 'vertical' if orientation == 'horizontal' else 'horizontal'
            fallback_subdir = self.photos_dir / fallback_orientation

            def _list_media_urls(subdir, orient):
                if not subdir.exists():
                    return []
                # Photos only: videos (*.mp4) are played natively by the
                # NativeVideoPlayer (the WPE/cog browser can't decode them on
                # this board), so they are deliberately kept out of the kiosk's
                # slideshow list.
                from frame import library
                files = library.visible(subdir.glob('*.jpg'), self.photos_dir)
                return [f'/photos/{orient}/{p.name}' for p in files]

            photos = _list_media_urls(photos_subdir, orientation)
            used_orientation = orientation

            # Fall back to other orientation if target folder is empty
            if not photos:
                photos = _list_media_urls(fallback_subdir, fallback_orientation)
                used_orientation = fallback_orientation
                if photos:
                    logger.info(f"No {orientation} media, falling back to {fallback_orientation}")

            content = json.dumps(photos).encode('utf-8')

            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.send_header('Content-Length', len(content))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(content)

            logger.info(f"Served {len(photos)} {used_orientation} photos in JSON")

        except Exception as e:
            logger.error(f"Error serving photos JSON: {e}")
            self.send_error(500, str(e))

    # --- Library: which pictures are in the slideshow ---

    def _library_payload(self):
        from frame import library
        orientation = self._get_orientation()
        items = library.listing(self.photos_dir, orientation)
        return {'orientation': orientation, 'items': items,
                'shown': sum(1 for i in items if not i['hidden']),
                'total': len(items)}

    def serve_library(self):
        """All pictures of the current orientation, newest first, each with
        whether it is in the slideshow."""
        from frame import library
        library.sweep_thumbs(self.photos_dir)
        self._json_response(self._library_payload())

    def serve_library_thumb(self, rest):
        """A small JPEG of one picture: /api/library/thumb/<orientation>/<name>."""
        from urllib.parse import unquote
        from frame import library
        orientation, _, name = unquote(rest).partition('/')
        path = library.thumb(self.photos_dir, orientation, name)
        if not path:
            self.send_error(404, "Not found")
            return
        with open(path, 'rb') as f:
            content = f.read()
        self.send_response(200)
        self.send_header('Content-type', 'image/jpeg')
        self.send_header('Content-Length', len(content))
        self.send_header('Cache-Control', 'private, max-age=86400')
        self.end_headers()
        self.wfile.write(content)

    def handle_library(self):
        """Take pictures out of the slideshow or put them back:
        {"names": [...], "hidden": true|false}."""
        from frame import library
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = json.loads(self.rfile.read(length) or b'{}')
            names = data.get('names')
            if not isinstance(names, list) or not isinstance(data.get('hidden'), bool):
                raise ValueError('names (list) and hidden (bool) required')
            library.set_hidden(self.photos_dir, names, data['hidden'])
        except ValueError as e:
            self._json_response({'ok': False, 'error': str(e)}, 400)
            return
        except Exception as e:
            logger.error("Library save failed: %s", e)
            self._json_response({'ok': False, 'error': str(e)}, 500)
            return
        out = self._library_payload()
        del out['items']
        out['ok'] = True
        self._json_response(out)

    def serve_photo(self, photo_name):
        """Serve a photo or video file (with Range support for videos)."""
        photo_path = self.photos_dir / photo_name

        if not photo_path.exists() or not photo_path.is_file():
            self.send_error(404, "Photo not found")
            return

        # Security check: ensure file is within photos_dir
        try:
            photo_path.resolve().relative_to(self.photos_dir.resolve())
        except ValueError:
            self.send_error(403, "Forbidden")
            return

        ext = photo_path.suffix.lower()
        content_types = {
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.gif': 'image/gif',
            '.bmp': 'image/bmp',
            '.mp4': 'video/mp4',
            '.webm': 'video/webm',
        }
        content_type = content_types.get(ext, 'application/octet-stream')
        file_size = photo_path.stat().st_size
        is_video = content_type.startswith('video/')

        try:
            range_header = self.headers.get('Range', '')
            start, end = 0, file_size - 1
            partial = False

            if range_header.startswith('bytes='):
                try:
                    range_spec = range_header[6:].split(',', 1)[0]
                    s, _, e = range_spec.partition('-')
                    start = int(s) if s else 0
                    end = int(e) if e else file_size - 1
                    end = min(end, file_size - 1)
                    if start > end or start >= file_size:
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{file_size}')
                        self.end_headers()
                        return
                    partial = True
                except ValueError:
                    pass

            length = end - start + 1
            status = 206 if partial else 200

            self.send_response(status)
            self.send_header('Content-type', content_type)
            self.send_header('Content-Length', str(length))
            self.send_header('Accept-Ranges', 'bytes')
            if partial:
                self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
            self.send_header('Cache-Control', 'no-cache' if is_video else 'public, max-age=3600')
            self.end_headers()

            with open(photo_path, 'rb') as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(chunk)

        except Exception as e:
            logger.error(f"Error serving {photo_name}: {e}")
            try:
                self.send_error(500, str(e))
            except Exception:
                pass

    def serve_sysinfo(self):
        """Serve cached system info as JSON (updated every 30s in background)."""
        info = self.app.sysinfo_cache.get() if self.app and self.app.sysinfo_cache else {}
        self._json_response(info)

    def serve_access_info(self):
        """Serve the access token and ready-made remote URLs for a QR code.

        Only reachable by authorized callers (localhost kiosk or hotspot
        setup), so the token itself stays off the open LAN.
        """
        token = getattr(self.app, 'access_token', '') or ''
        info = self.app.sysinfo_cache.get() if self.app and self.app.sysinfo_cache else {}
        ips = info.get('ips', []) or []
        urls = [f"http://{ip}:8080/remote?token={token}" for ip in ips]
        try:
            import socket
            hostname = socket.gethostname().split('.')[0] or 'mimir'
        except Exception:
            hostname = 'mimir'
        setup_complete = bool(self.app.config.get('setup_complete'))
        page = 'remote' if setup_complete else 'wizard'
        # Where the setup page sends the phone once the frame is on the home
        # network: its LAN address, as the panel's QR does. `<host>.local`
        # did not resolve on many Androids, and a second frame is renamed
        # by avahi (mimir-2.local), so it led to the wrong one or nowhere.
        # The hotspot's own address is no way back; without a LAN address
        # there is no link and the page points to the panel's QR code.
        lan = [ip for ip in ips if not ip.startswith('10.42.')]
        continue_url = (f"http://{lan[0]}:8080/{page}?token={token}"
                        if lan else None)
        self._json_response({
            'token': token, 'ips': ips, 'urls': urls,
            'hostname': hostname,
            'setup_complete': setup_complete,
            'variant': variant(self.app.config),
            'continue_url': continue_url,
            'frame_id': self.frame_id(),
        })

    def handle_set_brightness(self):
        """Set the display backlight brightness via DDC/CI (VCP 10).

        Done in hardware so the whole screen dims — including the settings
        overlay — rather than a CSS filter that only dimmed the slideshow.
        ddcutil is slow (~0.5s), so apply it off the request thread; the
        viewer debounces slider changes.
        """
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            value = max(0, min(100, int(data.get('value', 100))))

            # Apply via the energy manager (shared with MQTT) off the request
            # thread; ddcutil is slow (~0.5s) and the viewer debounces.
            es = self.app.energy_save if self.app else None
            if es:
                threading.Thread(target=lambda: es.set_brightness(value),
                                 daemon=True).start()
            self._json_response({'ok': True, 'value': value})
        except Exception as e:
            logger.error(f"Error setting brightness: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def serve_brightness(self):
        """Serve auto brightness value from ambient light sensor."""
        brightness = None
        try:
            sensor_file = Path('/tmp/frame-brightness')
            if sensor_file.exists():
                val = int(sensor_file.read_text().strip())
                brightness = max(10, min(100, val))
        except Exception:
            pass
        self._json_response({'brightness': brightness})

    def serve_schedule(self):
        """Serve energy save schedule."""
        data = self.app.energy_save.get_schedule() if self.app and self.app.energy_save else {}
        self._json_response(data)

    def serve_orientation(self):
        """Serve current orientation setting."""
        orientation = self._get_orientation()
        self._json_response({'orientation': orientation})

    def serve_frame_settings(self):
        """Serve frame settings (safe subset, no passwords)."""
        cfg = self.app.config
        data = {
            'frame': cfg.get('frame', {}),
            'slideshow': cfg.get('slideshow', {}),
            'energy_save': cfg.get('energy_save', {}),
            'synology': {'share_urls': cfg.get('synology', {}).get('share_urls', [])},
            'google_photos': {'share_urls': cfg.get('google_photos', {}).get('share_urls', [])},
            'immich': {'share_urls': cfg.get('immich', {}).get('share_urls', [])},
            'icloud': {'share_urls': cfg.get('icloud', {}).get('share_urls', [])},
            'nextcloud': {'share_urls': cfg.get('nextcloud', {}).get('share_urls', [])},
            'amazon_photos': {'share_urls': cfg.get('amazon_photos', {}).get('share_urls', [])},
            'sleep_method': cfg.get('energy_save', {}).get('method', 'ddcci'),
            'clock': cfg.get('clock', {}),
            'photo_info': cfg.get('photo_info', {}),
            'variant': variant(cfg),
            'eink': cfg.get('eink', {}),
            'setup_complete': bool(cfg.get('setup_complete')),
        }
        self._json_response(data)

    def serve_sync_status(self):
        """Serve photo sync status as JSON."""
        if self.app and self.app.syncer:
            data = self.app.syncer.get_status()
        else:
            data = {'running': False, 'phase': 'idle'}
        self._json_response(data)

    # --- Config endpoints ---

    def serve_synology_config(self):
        """Serve Synology share URLs and passphrases as JSON."""
        synology = (self.app.config or {}).get('synology', {})
        data = {
            'share_urls': synology.get('share_urls', []),
            'share_passphrases': synology.get('share_passphrases', []),
        }
        self._json_response(data)

    def serve_google_photos_config(self):
        """Serve Google Photos share URLs as JSON."""
        gph = (self.app.config or {}).get('google_photos', {})
        data = {'share_urls': gph.get('share_urls', [])}
        self._json_response(data)

    def serve_immich_config(self):
        """Serve Immich share URLs and passphrases as JSON."""
        immich = (self.app.config or {}).get('immich', {})
        data = {
            'share_urls': immich.get('share_urls', []),
            'share_passphrases': immich.get('share_passphrases', []),
        }
        self._json_response(data)

    def serve_icloud_config(self):
        """Serve iCloud share URLs as JSON."""
        icloud = (self.app.config or {}).get('icloud', {})
        data = {'share_urls': icloud.get('share_urls', [])}
        self._json_response(data)

    def serve_amazon_photos_config(self):
        """Serve Amazon Photos share URLs as JSON."""
        amazon = (self.app.config or {}).get('amazon_photos', {})
        self._json_response({'share_urls': amazon.get('share_urls', [])})

    def serve_nextcloud_config(self):
        """Serve Nextcloud share URLs and passphrases as JSON."""
        nextcloud = (self.app.config or {}).get('nextcloud', {})
        data = {
            'share_urls': nextcloud.get('share_urls', []),
            'share_passphrases': nextcloud.get('share_passphrases', []),
        }
        self._json_response(data)

    def serve_album_names(self):
        """Return album names — cached instantly, refresh in background.

        First call returns cached names immediately and triggers background
        resolution. The client can poll again to pick up updated names.
        """
        import threading

        synology = (self.app.config or {}).get('synology', {})
        google = (self.app.config or {}).get('google_photos', {})
        immich = (self.app.config or {}).get('immich', {})
        icloud = (self.app.config or {}).get('icloud', {})
        nextcloud = (self.app.config or {}).get('nextcloud', {})
        amazon = (self.app.config or {}).get('amazon_photos', {})

        syn_urls = synology.get('share_urls', [])
        syn_passes = list(synology.get('share_passphrases', []))
        gph_urls = google.get('share_urls', [])
        imm_urls = immich.get('share_urls', [])
        imm_passes = list(immich.get('share_passphrases', []))
        icl_urls = icloud.get('share_urls', [])
        nc_urls = nextcloud.get('share_urls', [])
        nc_passes = list(nextcloud.get('share_passphrases', []))
        amz_urls = amazon.get('share_urls', [])
        while len(syn_passes) < len(syn_urls):
            syn_passes.append('')
        while len(imm_passes) < len(imm_urls):
            imm_passes.append('')
        while len(nc_passes) < len(nc_urls):
            nc_passes.append('')

        cache = self.app.album_name_cache

        def _fallback_name(source, index):
            labels = {'synology': 'Synology', 'google': 'Google Photos',
                      'immich': 'Immich', 'icloud': 'iCloud', 'nextcloud': 'Nextcloud',
                      'amazon': 'Amazon Photos'}
            return f'{labels.get(source, source)} Album {index + 1}'

        # Build result from cache immediately
        url_map = {
            'synology': [(url, i) for i, url in enumerate(syn_urls) if url],
            'google': [(url, i) for i, url in enumerate(gph_urls) if url],
            'immich': [(url, i) for i, url in enumerate(imm_urls) if url],
            'icloud': [(url, i) for i, url in enumerate(icl_urls) if url],
            'nextcloud': [(url, i) for i, url in enumerate(nc_urls) if url],
            'amazon': [(url, i) for i, url in enumerate(amz_urls) if url],
        }

        result = {'synology': {}, 'google': {}, 'immich': {}, 'icloud': {},
                  'nextcloud': {}, 'amazon': {}}
        uncached = []  # (source, url, index, passphrase)

        for source, entries in url_map.items():
            for url, idx in entries:
                if url in cache:
                    result[source][url] = cache[url]
                else:
                    result[source][url] = _fallback_name(source, idx)
                    # Collect for background resolution
                    pw = ''
                    if source == 'synology':
                        pw = syn_passes[idx] if idx < len(syn_passes) else ''
                    elif source == 'immich':
                        pw = imm_passes[idx] if idx < len(imm_passes) else ''
                    elif source == 'nextcloud':
                        pw = nc_passes[idx] if idx < len(nc_passes) else ''
                    uncached.append((source, url, idx, pw))

        # Return cached result immediately
        self._json_response(result)

        # Resolve ALL names in background (updates cache for next request)
        def _bg_resolve():
            changed = False
            all_entries = []
            for source, entries in url_map.items():
                for url, idx in entries:
                    pw = ''
                    if source == 'synology':
                        pw = syn_passes[idx] if idx < len(syn_passes) else ''
                    elif source == 'immich':
                        pw = imm_passes[idx] if idx < len(imm_passes) else ''
                    elif source == 'nextcloud':
                        pw = nc_passes[idx] if idx < len(nc_passes) else ''
                    all_entries.append((source, url, idx, pw))

            for source, url, idx, pw in all_entries:
                try:
                    if source == 'synology':
                        name = SynologyPhotosClient.resolve_album_name(url, pw)
                    elif source == 'google':
                        name = GooglePhotosClient.resolve_album_name(url)
                    elif source == 'immich':
                        name = ImmichClient.resolve_album_name(url, pw)
                    elif source == 'icloud':
                        name = ICloudSharedAlbumClient.resolve_album_name(url)
                    elif source == 'nextcloud':
                        name = NextcloudClient.resolve_album_name(url, pw)
                    elif source == 'amazon':
                        name = AmazonPhotosClient.resolve_album_name(url)
                    else:
                        continue

                    # Only cache real names, not empty results
                    if name and cache.get(url) != name:
                        cache[url] = name
                        changed = True
                except Exception as e:
                    logger.debug(f"Failed to resolve {source} album name: {e}")

            if changed:
                self.app.save_album_cache()

        threading.Thread(target=_bg_resolve, daemon=True).start()

    def serve_qrcode(self, parsed_path):
        """Generate QR code modules as JSON for client-side canvas rendering."""
        params = parse_qs(parsed_path.query)
        text = params.get('text', [''])[0]
        if not text:
            self.send_error(400, "Missing text parameter")
            return
        try:
            import segno
            qr = segno.make(text, error='L')
            matrix = qr.matrix
            modules = []
            for row in matrix:
                modules.append([int(bool(cell)) for cell in row])
            self._json_response({'modules': modules})
        except ImportError:
            logger.error("segno not installed — pip install segno")
            self.send_error(500, "QR library not available")
        except Exception as e:
            logger.error(f"QR generation error: {e}")
            self.send_error(500, str(e))

    def serve_wifi_status(self):
        """Serve WiFi manager status as JSON."""
        if self.app and self.app.wifi_manager:
            data = self.app.wifi_manager.get_status()
        else:
            data = {'mode': 'normal', 'ssid': '', 'ip': ''}
        self._json_response(data)

    def serve_tailscale_status(self):
        """Serve Tailscale installation and connection status."""
        status = {'status': 'not_installed', 'ip': ''}
        try:
            result = subprocess.run(
                ['tailscale', 'status', '--json'],
                capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                ts_data = json.loads(result.stdout)
                backend_state = ts_data.get('BackendState', '')
                if backend_state == 'Running':
                    status['status'] = 'connected'
                    # Get Tailscale IP
                    ip_result = subprocess.run(
                        ['tailscale', 'ip', '-4'],
                        capture_output=True, text=True, timeout=5)
                    status['ip'] = ip_result.stdout.strip()
                else:
                    status['status'] = 'not_connected'
            else:
                # tailscale binary exists but returned error
                status['status'] = 'not_connected'
        except FileNotFoundError:
            status['status'] = 'not_installed'
        except Exception:
            pass
        self._json_response(status)

    def serve_version(self):
        """Serve version info (git commit hash and date)."""
        import os
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        version = 'unknown'
        date = ''
        try:
            result = subprocess.run(
                ['git', 'log', '-1', '--format=%h %ci'],
                capture_output=True, text=True, timeout=5, cwd=repo_dir)
            if result.returncode == 0:
                parts = result.stdout.strip().split(' ', 1)
                version = parts[0]
                date = parts[1].split(' ')[0] if len(parts) > 1 else ''
        except Exception:
            pass
        self._json_response({'version': version, 'date': date})

    def serve_screen_detect(self):
        """Try to detect connected screen resolution."""
        # Method 1: wlr-randr (Wayland)
        try:
            result = subprocess.run(['wlr-randr'], capture_output=True, text=True, timeout=5)
            for line in result.stdout.split('\n'):
                line = line.strip()
                if 'current' in line and 'x' in line:
                    res = line.split()[0]  # e.g. "1920x1200"
                    w, h = res.split('x')
                    self._json_response({'width': int(w), 'height': int(h), 'method': 'wlr-randr'})
                    return
        except Exception:
            pass
        # Method 2: framebuffer
        try:
            with open('/sys/class/graphics/fb0/virtual_size') as f:
                w, h = f.read().strip().split(',')
                self._json_response({'width': int(w), 'height': int(h), 'method': 'framebuffer'})
                return
        except Exception:
            pass
        # Fallback
        self._json_response({'width': 1920, 'height': 1200, 'method': 'default'})

    # --- POST action handlers ---

    def handle_shutdown(self):
        """Handle shutdown request."""
        logger.warning("Shutdown requested via HTTP")
        try:
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'Shutdown initiated')

            def delayed_shutdown():
                time.sleep(2)
                subprocess.run(['sudo', 'shutdown', '-h', 'now'])

            threading.Thread(target=delayed_shutdown, daemon=True).start()
        except Exception as e:
            logger.error(f"Error handling shutdown: {e}")
            self.send_error(500, str(e))

    def handle_reboot(self):
        """Handle reboot request."""
        logger.warning("Reboot requested via HTTP")
        try:
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'Reboot initiated')

            def delayed_reboot():
                time.sleep(2)
                subprocess.run(['sudo', 'reboot'])

            threading.Thread(target=delayed_reboot, daemon=True).start()
        except Exception as e:
            logger.error(f"Error handling reboot: {e}")
            self.send_error(500, str(e))

    def handle_wake(self):
        """Wake display from DPMS sleep."""
        if self.app and self.app.energy_save:
            self.app.energy_save.wake_display()
        self._json_response({'ok': True})

    # SSH is on in the published image, as user `frame` with the password
    # everyone can read in the README ("photoframe"). The wizard recommends
    # changing it right away. The root-owned helper installed by setup_pi.sh
    # sets only that user's password, read from stdin.
    SSH_PASSWORD_HELPER = '/usr/local/sbin/mimir-ssh-password'

    def serve_ssh_password(self):
        import os
        cfg = self.app.config if self.app else {}
        self._json_response({
            'available': os.path.exists(self.SSH_PASSWORD_HELPER),
            'changed': bool((cfg.get('ssh') or {}).get('password_changed')),
        })

    def handle_ssh_password(self):
        """{"password": "..."}: the new SSH password of the frame user."""
        # The hotspot lets everyone in without the token, and its password is
        # public: there anybody could set a new SSH password and log in.
        wm = getattr(self.app, 'wifi_manager', None) if self.app else None
        if wm is not None and getattr(wm, 'mode', '') == 'hotspot':
            self._json_response({'ok': False, 'error': 'not on the setup hotspot'}, 403)
            return
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
            data = json.loads(self.rfile.read(length) or b'{}') if length else {}
            pw = data.get('password')
            if (not isinstance(pw, str) or len(pw) < 8
                    or len(pw.encode('utf-8')) > 128):
                raise ValueError('password: at least 8 characters, at most 128 bytes')
            if any(ord(c) < 32 or ord(c) == 127 for c in pw):
                raise ValueError('password: no control characters')
        except ValueError as e:
            self._json_response({'ok': False, 'error': str(e)}, 400)
            return
        except Exception:
            self._json_response({'ok': False, 'error': 'body must be {"password": "..."}'}, 400)
            return
        try:
            done = subprocess.run(['sudo', '-n', '/usr/local/sbin/mimir-ssh-password'],
                                  input=pw + '\n', capture_output=True,
                                  text=True, timeout=30)
            ok = done.returncode == 0
        except Exception as e:
            logger.warning("SSH password not changed: %s", e)
            ok = False
        if not ok:
            logger.warning("SSH password not changed (helper failed)")
            self._json_response({'ok': False, 'error': 'not changed'}, 500)
            return
        self.app.config.setdefault('ssh', {})['password_changed'] = True
        self.app.save_config()
        logger.info("SSH password changed")
        self._json_response({'ok': True})

    def handle_presence(self):
        """Presence from Home Assistant without MQTT: {"home": true|false}.
        Nobody home puts the frame to sleep until someone comes back. Unlike
        the MQTT switch this is not repeated after a restart of the frame."""
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
            data = json.loads(self.rfile.read(length) or b'{}') if length else {}
            home = data['home']
            if not isinstance(home, bool):
                raise ValueError('home must be true or false')
        except Exception:
            self._json_response({'ok': False,
                                 'error': 'body must be {"home": true|false}'}, 400)
            return
        es = self.app.energy_save if self.app else None
        if es is None:
            self._json_response({'ok': False, 'error': 'no energy manager'}, 503)
            return
        es.set_away(not home)
        self._json_response({'ok': True, 'home': home})

    def handle_sleep(self):
        """Put the display to sleep on demand (manual / Home Assistant 'off').

        Optional JSON body for the on-panel sleep timer:
          {"minutes": N}        -> auto-wake after N minutes
          {"until_schedule": true} -> auto-wake at the next scheduled 'on' time
        No body -> sleep until an explicit wake (touch/web/HA)."""
        minutes = None
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
            if length:
                data = json.loads(self.rfile.read(length) or b'{}')
                es = self.app.energy_save if self.app else None
                if data.get('until_schedule') and es is not None:
                    minutes = self._minutes_until(getattr(es, 'on_time', '07:00'))
                elif data.get('minutes') is not None:
                    minutes = max(1, int(data['minutes']))
        except Exception as e:
            logger.warning("sleep body parse failed: %s", e)
        if self.app and self.app.energy_save:
            self.app.energy_save.sleep_now(wake_after_minutes=minutes)
        self._json_response({'ok': True, 'wake_after_minutes': minutes})

    @staticmethod
    def _minutes_until(hhmm):
        """Whole minutes from now until the next occurrence of 'HH:MM'."""
        from datetime import datetime, timedelta
        try:
            h, m = (int(x) for x in str(hhmm).split(':'))
        except Exception:
            return None
        now = datetime.now()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max(1, int((target - now).total_seconds() // 60))

    def serve_mqtt_config(self):
        """Serve the MQTT/Home Assistant settings + live connection status."""
        m = (self.app.config or {}).get('mqtt', {}) or {}
        bridge = getattr(self.app, 'mqtt_bridge', None)
        if not m.get('enabled'):
            status, connected = 'disabled', False
        elif bridge is not None:
            status = getattr(bridge, 'status', 'connecting')
            connected = bool(getattr(bridge, 'connected', False))
        else:
            status, connected = 'connecting', False
        self._json_response({
            'enabled': bool(m.get('enabled')),
            'host': m.get('host', ''),
            'port': int(m.get('port', 1883)),
            'username': m.get('username', ''),
            'has_password': bool(m.get('password')),
            'status': status,
            'connected': connected,
        })

    def handle_save_mqtt(self):
        """Save MQTT settings and (re)start the Home Assistant bridge."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f) or {}
            m = cfg.setdefault('mqtt', {})
            m['enabled'] = bool(data.get('enabled'))
            m['host'] = (data.get('host') or '').strip()
            m['port'] = int(data.get('port') or 1883)
            m['username'] = (data.get('username') or '').strip()
            # Only overwrite the stored password when a new one is supplied.
            if data.get('password'):
                m['password'] = data['password']
            write_config(self.app.config_path, cfg)
            self.app.config['mqtt'] = m

            self._restart_mqtt_bridge()
            self._json_response({'ok': True})
        except Exception as e:
            logger.error(f"Error saving MQTT config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def _restart_mqtt_bridge(self):
        with self._restart_lock:
            old = getattr(self.app, 'mqtt_bridge', None)
            if old:
                try:
                    old.stop()
                except Exception:
                    pass
            self.app.mqtt_bridge = None
            if (self.app.config.get('mqtt', {}) or {}).get('enabled'):
                from frame.mqtt_client import MqttBridge
                bridge = MqttBridge(self.app)
                if bridge.start():
                    self.app.mqtt_bridge = bridge

    def serve_connect_config(self):
        """Serve mimir Connect settings + live status + pairing/magic link."""
        cc = (self.app.config or {}).get('connect', {}) or {}
        client = getattr(self.app, 'connect_client', None)
        if not cc.get('enabled'):
            status = 'disabled'
        elif client is not None:
            status = getattr(client, 'status', 'connecting')
        else:
            status = 'connecting'
        pairing_code = getattr(client, 'pairing_code', '') if client else cc.get('pairing_code', '')
        magic_link = client.magic_link() if client else ''
        self._json_response({
            'enabled': bool(cc.get('enabled')),
            'relay_url': cc.get('relay_url', 'https://connect.neotactiq.ai'),
            'status': status,
            'pairing_code': pairing_code,
            'magic_link': magic_link,
        })

    def handle_save_connect(self):
        """Save mimir Connect settings and (re)start the client."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f) or {}
            cc = cfg.setdefault('connect', {})
            cc['enabled'] = bool(data.get('enabled'))
            if data.get('relay_url'):
                cc['relay_url'] = data['relay_url'].strip().rstrip('/')
            cc.setdefault('relay_url', 'https://connect.neotactiq.ai')
            write_config(self.app.config_path, cfg)
            self.app.config['connect'] = cc

            self._restart_connect_client()
            self._json_response({'ok': True})
        except Exception as e:
            logger.error(f"Error saving Connect config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def _restart_connect_client(self):
        with self._restart_lock:
            old = getattr(self.app, 'connect_client', None)
            if old:
                try:
                    old.stop()
                except Exception:
                    pass
            self.app.connect_client = None
            if (self.app.config.get('connect', {}) or {}).get('enabled'):
                from frame.connect_client import ConnectClient
                client = ConnectClient(self.app)
                if client.start():
                    self.app.connect_client = client

    def handle_save_schedule(self):
        """Save energy save schedule."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            if self.app and self.app.energy_save:
                self.app.energy_save.update_schedule(data)
            self._json_response({'ok': True})
        except Exception as e:
            logger.error(f"Error saving schedule: {e}")
            self.send_error(400, str(e))

    def handle_save_interval(self):
        """Save slideshow interval to config and update in-memory config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            interval = int(data.get('interval', 300))
            if interval < 5:
                interval = 5
            if interval > 3600:
                interval = 3600

            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f)
            cfg.setdefault('slideshow', {})['interval'] = interval
            write_config(self.app.config_path, cfg)

            # Update in-memory slideshow config
            self.slideshow_config['interval'] = interval

            self._json_response({'ok': True, 'interval': interval})
        except Exception as e:
            logger.error(f"Failed to save interval: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_clock(self):
        """Save the clock/date overlay settings. Dedicated endpoint (not
        /api/frame/settings) so a clock change never touches orientation — the
        slideshow process reads config['clock'] on its next frame."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            size = data.get('size', 'm')
            if size not in ('s', 'm', 'l'):
                size = 'm'
            position = data.get('position', 'br')
            if position not in ('tl', 'tr', 'bl', 'br'):
                position = 'br'
            clock = {
                'enabled': bool(data.get('enabled', False)),
                'size': size,
                'position': position,
                'show_date': bool(data.get('show_date', True)),
            }

            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f)
            cfg['clock'] = clock
            if isinstance(data.get('photo_info'), dict):
                # Caption on each photo: when and where it was taken.
                info = {'date': bool(data['photo_info'].get('date')),
                        'place': bool(data['photo_info'].get('place')),
                        # Town names from OpenStreetMap (frame/geocode.py).
                        'osm': bool(data['photo_info'].get('osm', True))}
                cfg['photo_info'] = info
                self.app.config['photo_info'] = info
            write_config(self.app.config_path, cfg)
            self.app.config['clock'] = clock   # keep in-memory copy in sync

            self._json_response({'ok': True, 'clock': clock})
        except Exception as e:
            logger.error(f"Failed to save clock settings: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_orientation(self):
        """Save orientation setting, trigger sync if target folder is empty, restart cage."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            new_orientation = data.get('orientation', 'horizontal')
            if new_orientation not in ('horizontal', 'vertical'):
                raise ValueError('Invalid orientation')

            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f)
            old_orientation = cfg.get('frame', {}).get('orientation', 'horizontal')
            cfg.setdefault('frame', {})['orientation'] = new_orientation
            write_config(self.app.config_path, cfg)

            # Update in-memory config so syncer uses correct orientation
            self.app.config.setdefault('frame', {})['orientation'] = new_orientation

            # Check if the target orientation folder has photos
            photos_config = (self.app.config or {}).get('photos', {})
            base_dir = Path(photos_config.get('base_dir', '/srv/frame/photos'))
            target_dir = base_dir / new_orientation
            has_photos = target_dir.exists() and any(target_dir.glob('*.jpg'))

            self._json_response({'ok': True, 'sync_triggered': not has_photos})

            if new_orientation != old_orientation:
                def apply_orientation():
                    time.sleep(1)
                    subprocess.run(['sudo', 'systemctl', 'restart',
                                    display_service(self.app.config)],
                                 capture_output=True, timeout=15)
                    logger.info(f"Orientation changed to {new_orientation}, restarted display")
                    self._rebuild_boot_splash(new_orientation)
                    # Rebuild the newly-active orientation from the sources and
                    # shrink the old one back to the shipped defaults (one full
                    # library on disk at a time).
                    syncer = self.app.syncer if self.app else None
                    if syncer is not None:
                        try:
                            syncer.switch_orientation(old_orientation)
                        except Exception as e:
                            logger.warning(f"Orientation switch sync failed: {e}")
                threading.Thread(target=apply_orientation, daemon=True).start()
        except Exception as e:
            logger.error(f"Error saving orientation: {e}")
            self.send_error(400, str(e))

    def _rebuild_boot_splash(self, orientation):
        """Re-skin the Plymouth boot splash for `orientation`, so the logo at
        power-on stands upright on the next boot. Slow (rebuilds the initramfs)
        but orientation changes are rare. Needs the sudoers rule setup_pi.sh
        installs; without it this logs why and the splash stays as it was."""
        if variant(self.app.config) == 'eink':
            return False
        from frame import bootsplash
        return bootsplash.rebuild(orientation, self.app.config_path)

    def handle_rotate_orientation(self):
        """Change the mounting orientation (content-rotation, no reboot): save it
        and restart the display service, which re-renders photos + menu rotated
        for the new orientation. The Pi's GPU can't rotate the framebuffer 90°
        (vc4 HVS does only 0/180 on a linear fb), so the app rotates the content
        itself. Video needs re-processing to the rotated form; that is triggered
        separately by the sync when it sees the orientation changed."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body) if body else {}
            new_orientation = data.get('orientation', 'horizontal')
            if new_orientation not in ('horizontal', 'vertical'):
                raise ValueError('Invalid orientation')

            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f)
            old_orientation = cfg.get('frame', {}).get('orientation', 'horizontal')
            cfg.setdefault('frame', {})['orientation'] = new_orientation
            write_config(self.app.config_path, cfg)
            self.app.config.setdefault('frame', {})['orientation'] = new_orientation

            self._json_response({'ok': True})

            syncer = self.app.syncer if self.app else None
            changed = new_orientation != old_orientation

            def restart_display():
                time.sleep(1)
                subprocess.run(['sudo', 'systemctl', 'restart',
                                    display_service(self.app.config)],
                               capture_output=True, timeout=15)
                # On a real change, rebuild the newly-active orientation from the
                # sources and shrink the old one back to the shipped defaults, so
                # the device never keeps two full libraries on disk.
                if changed and syncer is not None:
                    try:
                        syncer.switch_orientation(old_orientation)
                    except Exception as e:
                        logger.error(f"Orientation switch sync failed: {e}")
                if changed:          # last: slow, and pictures matter more
                    self._rebuild_boot_splash(new_orientation)
            threading.Thread(target=restart_display, daemon=True).start()
        except Exception as e:
            logger.error(f"Error changing orientation: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_sync_trigger(self):
        """Trigger a manual photo sync."""
        if self.app and self.app.syncer:
            self.app.syncer.run_sync()
            data = {'ok': True, 'message': 'Sync started'}
        else:
            data = {'ok': False, 'message': 'Syncer not initialized'}
        self._json_response(data)

    def _restart_sync_for_album_change(self):
        """(Re)start sync so a changed album set takes effect immediately.

        Interrupts any in-progress sync (e.g. of an album the user just
        removed) and relaunches with the current config. The stale-file
        reconciliation in the sync worker then removes photos of dropped
        albums. restart() is non-blocking (it flags a restart and the worker
        relaunches itself when it stops), so this returns immediately.
        """
        syncer = self.app.ensure_syncer()
        syncer.update_defaults()        # default pictures only without albums
        syncer.restart()

    def handle_save_synology_config(self):
        """Save Synology share URLs and passphrases to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            passphrases = data.get('share_passphrases', [])
            if not isinstance(urls, list) or not isinstance(passphrases, list):
                raise ValueError('share_urls and share_passphrases must be lists')
            if len(urls) != len(passphrases):
                raise ValueError('share_urls and share_passphrases must have the same length')

            self.app.config.setdefault('synology', {})
            self.app.config['synology']['share_urls'] = urls
            self.app.config['synology']['share_passphrases'] = passphrases
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"Synology config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving synology config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_google_photos_config(self):
        """Save Google Photos share URLs to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            if not isinstance(urls, list):
                raise ValueError('share_urls must be a list')

            self.app.config.setdefault('google_photos', {})
            self.app.config['google_photos']['share_urls'] = urls
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"Google Photos config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving Google Photos config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_immich_config(self):
        """Save Immich share URLs and passphrases to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            passphrases = data.get('share_passphrases', [])
            if not isinstance(urls, list) or not isinstance(passphrases, list):
                raise ValueError('share_urls and share_passphrases must be lists')
            if len(urls) != len(passphrases):
                raise ValueError('share_urls and share_passphrases must have the same length')

            self.app.config.setdefault('immich', {})
            self.app.config['immich']['share_urls'] = urls
            self.app.config['immich']['share_passphrases'] = passphrases
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"Immich config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving Immich config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_detect_album(self):
        """Tell which service a pasted share link belongs to (changes nothing)."""
        from .album_detect import detect, LABELS, WITH_PASSPHRASE
        content_length = int(self.headers.get('Content-Length', 0))
        try:
            url = str(json.loads(self.rfile.read(content_length)).get('url', ''))
        except Exception:
            self._json_response({'ok': False, 'error': 'bad request'}, 400)
            return
        source = detect(url)
        self._json_response({
            'ok': True, 'source': source,
            'label': LABELS.get(source, ''),
            'passphrase': source in WITH_PASSPHRASE,
        })

    def handle_save_amazon_photos_config(self):
        """Save Amazon Photos share URLs to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            if not isinstance(urls, list):
                raise ValueError('share_urls must be a list')

            self.app.config.setdefault('amazon_photos', {})
            self.app.config['amazon_photos']['share_urls'] = urls
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"Amazon Photos config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving Amazon Photos config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_icloud_config(self):
        """Save iCloud share URLs to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            if not isinstance(urls, list):
                raise ValueError('share_urls must be a list')

            self.app.config.setdefault('icloud', {})
            self.app.config['icloud']['share_urls'] = urls
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"iCloud config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving iCloud config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_save_nextcloud_config(self):
        """Save Nextcloud share URLs and passphrases to config."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            urls = data.get('share_urls', [])
            passphrases = data.get('share_passphrases', [])
            if not isinstance(urls, list) or not isinstance(passphrases, list):
                raise ValueError('share_urls and share_passphrases must be lists')
            if len(urls) != len(passphrases):
                raise ValueError('share_urls and share_passphrases must have the same length')

            self.app.config.setdefault('nextcloud', {})
            self.app.config['nextcloud']['share_urls'] = urls
            self.app.config['nextcloud']['share_passphrases'] = passphrases
            self.app.save_config()

            self._restart_sync_for_album_change()

            self._json_response({'ok': True})
            logger.info(f"Nextcloud config saved: {len(urls)} album(s)")
        except Exception as e:
            logger.error(f"Error saving Nextcloud config: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def handle_wifi_scan(self):
        """Scan for WiFi networks."""
        if not (self.app and self.app.wifi_manager):
            self._json_response({'networks': []})
            return
        networks = self.app.wifi_manager.scan_networks()
        self._json_response({'networks': networks})

    def handle_wifi_connect(self):
        """Connect to a WiFi network (runs in background thread)."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            ssid = str(data.get('ssid') or '')
            password = str(data.get('password') or '')
            hidden = bool(data.get('hidden'))       # typed by hand on the page
            if not ssid:
                self._json_response({'ok': False, 'message': 'SSID required'}, 400)
                return
            wm = self.app.wifi_manager
            joining = getattr(wm, 'joining', None)
            if joining and joining():
                # Requests run in parallel now: a second tap must not start a
                # second join that takes the hotspot down under the first.
                self._json_response({'ok': False, 'message': 'busy'}, 409)
                return

            # Respond immediately (phone will lose connection when hotspot drops)
            self._json_response({'ok': True, 'message': 'Connecting...'})

            app = self.app

            def connect_background():
                success, message = app.wifi_manager.connect_to_network(
                    ssid, password, hidden=hidden)
                if success:
                    logger.info(f"WiFi connected to {ssid}, initializing syncer")
                    if app.config and app.has_album_sources():
                        app.ensure_syncer()
                else:
                    logger.warning(f"WiFi connect failed: {message}")

            threading.Thread(target=connect_background, daemon=True).start()

        except Exception as e:
            logger.error(f"WiFi connect error: {e}")
            self._json_response({'ok': False, 'message': str(e)}, 400)

    def handle_wifi_reconfigure(self):
        """Start hotspot so user can reconfigure WiFi from their phone."""
        if not (self.app and self.app.wifi_manager):
            self._json_response({'ok': False, 'error': 'WiFi manager not available'}, 500)
            return
        try:
            ok = self.app.wifi_manager.start_hotspot()
            if ok:
                self._json_response({
                    'ok': True,
                    'ssid': 'mimir-Setup',
                    'password': 'photoframe',
                })
                logger.info("WiFi reconfigure: hotspot started")
            else:
                self._json_response({
                    'ok': False,
                    'error': 'Could not start the setup hotspot (see server logs).',
                }, 500)
        except Exception as e:
            logger.error(f"WiFi reconfigure error: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    # --- Wizard / Tailscale endpoints ---

    def handle_tailscale_install(self):
        """Install Tailscale via official install script."""
        try:
            result = subprocess.run(
                ['sudo', 'sh', '-c', 'curl -fsSL https://tailscale.com/install.sh | sh'],
                capture_output=True, text=True, timeout=120)
            if result.returncode == 0:
                self._json_response({'ok': True})
            else:
                self._json_response({'ok': False, 'error': result.stderr[:500]}, 500)
        except Exception as e:
            logger.error(f"Tailscale install error: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    def handle_tailscale_up(self):
        """Start Tailscale and return auth URL if needed."""
        try:
            # Kill any previous tailscale up, then start fresh
            subprocess.run(['sudo', 'pkill', '-f', 'tailscale up'],
                          capture_output=True, timeout=3)
            time.sleep(1)
            # Start tailscale up with long timeout (background — don't block HTTP)
            subprocess.Popen(
                ['sudo', 'tailscale', 'up', '--timeout=300s'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Wait for auth URL to appear in tailscale status
            auth_url = ''
            for attempt in range(15):
                time.sleep(1)
                result = subprocess.run(
                    ['sudo', 'tailscale', 'status'],
                    capture_output=True, text=True, timeout=5)
                output = result.stdout + result.stderr
                for line in output.split('\n'):
                    if 'https://login.tailscale.com/' in line:
                        for word in line.split():
                            if word.startswith('https://login.tailscale.com/'):
                                auth_url = word
                                break
                if auth_url:
                    break
                # Already connected?
                if 'logged in' in output.lower() or result.returncode == 0 and 'login.tailscale.com' not in output:
                    # Check if actually connected with IP
                    json_result = subprocess.run(
                        ['sudo', 'tailscale', 'status', '--json'],
                        capture_output=True, text=True, timeout=5)
                    if json_result.returncode == 0:
                        status = json.loads(json_result.stdout)
                        if status.get('BackendState') == 'Running':
                            self._json_response({'ok': True, 'auth_url': ''})
                            return
            self._json_response({'ok': True, 'auth_url': auth_url,
                                'message': 'Needs authentication' if auth_url else ''})
        except Exception as e:
            logger.error(f"Tailscale up error: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    def handle_save_frame_settings(self):
        """Save frame settings (wizard step 4 + expanded settings)."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            name = data.get('name', '')
            old_orientation = self.app.config.get('frame', {}).get('orientation', 'horizontal')
            # Only a request that names the orientation changes it. The panel
            # menu and the wizard's sleep step send just {'sleep_method': ...};
            # read as 'horizontal', that turned every portrait frame sideways.
            orientation = data.get('orientation', old_orientation)
            if orientation not in ('horizontal', 'vertical'):
                raise ValueError('Invalid orientation')
            language = data.get('language')
            if language is not None and language not in ('de', 'en'):
                raise ValueError('Invalid language')

            self.app.config.setdefault('frame', {})
            if name:
                self.app.config['frame']['name'] = name
            self.app.config['frame']['orientation'] = orientation
            if language:
                # The panel (captions, clock, setup screens) reads this; the
                # language picked in the wizard or on the phone used to stay
                # in that phone's browser, and the panel stayed German.
                self.app.config['frame']['language'] = language

            # Slideshow interval
            if 'interval' in data:
                interval = max(5, min(3600, int(data['interval'])))
                self.app.config.setdefault('slideshow', {})['interval'] = interval

            # Photo processing settings
            photos = self.app.config.setdefault('photos', {})
            if 'quality' in data:
                photos['quality'] = max(50, min(100, int(data['quality'])))
            if 'blur_radius' in data:
                photos['blur_radius'] = max(10, min(80, int(data['blur_radius'])))
            if 'blur_darken' in data:
                photos['blur_darken'] = round(max(0.0, min(1.0, float(data['blur_darken']))), 2)

            # Screen resolution
            if 'screen_width' in data and 'screen_height' in data:
                sw, sh = int(data['screen_width']), int(data['screen_height'])
                if sw > 0 and sh > 0:
                    # Horizontal uses native w x h, vertical swaps
                    if sw >= sh:
                        photos.setdefault('horizontal', {}).update({'width': sw, 'height': sh})
                        photos.setdefault('vertical', {}).update({'width': sh, 'height': sw})
                    else:
                        photos.setdefault('horizontal', {}).update({'width': sh, 'height': sw})
                        photos.setdefault('vertical', {}).update({'width': sw, 'height': sh})

            # Sleep method
            if 'sleep_method' in data:
                method = data['sleep_method']
                if method in ('hdmi', 'ddcci', 'dpms', 'brightness', 'black_only'):
                    self.app.config.setdefault('energy_save', {})['method'] = method
                    if self.app.energy_save:
                        self.app.energy_save.method = method

            self.app.save_config()
            self._json_response({'ok': True})

            # Restart cage if orientation changed (triggers wlr-randr rotation)
            if orientation != old_orientation:
                syncer = self.app.syncer if self.app else None

                def restart_cage():
                    time.sleep(1)
                    subprocess.run(['sudo', 'systemctl', 'restart',
                                    display_service(self.app.config)],
                                 capture_output=True, timeout=15)
                    logger.info(f"Orientation changed to {orientation}, restarted display")
                    if syncer is not None:
                        try:
                            syncer.switch_orientation(old_orientation)
                        except Exception as e:
                            logger.warning(f"Orientation switch sync failed: {e}")
                    # The wizard sets the orientation here. Without this the
                    # logo at the next power-on still lay sideways (18 Dec
                    # 2026): only the check after a later start repaired it.
                    self._rebuild_boot_splash(orientation)
                threading.Thread(target=restart_cage, daemon=True).start()
        except Exception as e:
            logger.error(f"Error saving frame settings: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    # --- E-ink variant ---

    def _eink_state_file(self, name):
        base = (self.app.config.get('photos', {}) or {}).get(
            'base_dir', '/srv/frame/photos')
        return Path(base) / name

    def serve_eink(self):
        """E-ink settings + what the cycle last did (battery, last/next
        picture) — the cycle writes its state file, we only read it."""
        status = {}
        try:
            with open(self._eink_state_file('eink_state.json')) as f:
                st = json.load(f)
            status = {k: st.get(k) for k in (
                'battery', 'plugged', 'pisugar', 'last_draw', 'next_wake',
                'last_image')}
        except Exception:
            pass
        self._json_response({
            'variant': variant(self.app.config),
            'config': self.app.config.get('eink', {}) or {},
            'status': status,
        })

    def serve_eink_preview(self):
        """PNG of what the panel currently shows (written by the cycle)."""
        path = self._eink_state_file('eink_preview.png')
        try:
            data = path.read_bytes()
        except Exception:
            self.send_error(404, "No preview yet")
            return
        self.send_response(200)
        self.send_header('Content-Type', 'image/png')
        self.send_header('Content-Length', len(data))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def handle_save_eink(self):
        """Save the e-ink settings a user may change from the phone. Hardware
        keys (driver, palette, size) are deliberately NOT writable here — they
        describe the panel that is soldered on, not a preference."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body) if body else {}
            eink = dict(self.app.config.get('eink', {}) or {})
            if 'update_time' in data:
                h, m = (int(x) for x in str(data['update_time']).split(':')[:2])
                if not (0 <= h < 24 and 0 <= m < 60):
                    raise ValueError('Invalid update_time')
                eink['update_time'] = '%02d:%02d' % (h, m)
            if 'updates_per_day' in data:
                eink['updates_per_day'] = max(1, min(24, int(data['updates_per_day'])))
            if 'show_date' in data:
                eink['show_date'] = bool(data['show_date'])
            if 'fit' in data:
                if data['fit'] not in ('cover', 'contain'):
                    raise ValueError('Invalid fit')
                eink['fit'] = data['fit']
            with open(self.app.config_path) as f:
                cfg = yaml.safe_load(f) or {}
            cfg['eink'] = eink
            write_config(self.app.config_path, cfg)
            self.app.config['eink'] = eink
            self._json_response({'ok': True, 'eink': eink})
        except Exception as e:
            logger.error(f"Error saving e-ink settings: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 400)

    def serve_display_choice(self):
        """The wizard's "which display?" question: current variant, a
        suggestion (is a monitor on HDMI?), the panels on offer."""
        from frame import display_choice
        self._json_response(display_choice.options(self.app.config))

    def handle_display_choice(self):
        """Store the answer; a changed variant/panel reboots the frame."""
        from frame import display_choice
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body) if body else {}
            res = display_choice.apply(self.app.config, self.app.config_path, data)
            self._json_response(res, 200 if res.get('ok') else 409)
        except ValueError as e:
            self._json_response({'ok': False, 'error': str(e)}, 400)
        except Exception as e:
            logger.error(f"Error saving display choice: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    def handle_eink_refresh(self):
        """Draw a new picture now: restart the cycle (it draws on start)."""
        if variant(self.app.config) != 'eink':
            self._json_response({'ok': False, 'error': 'not an e-ink frame'}, 400)
            return
        self._json_response({'ok': True})

        def restart():
            time.sleep(0.5)
            subprocess.run(['sudo', 'systemctl', 'restart',
                            display_service(self.app.config)],
                           capture_output=True, timeout=30)
        threading.Thread(target=restart, daemon=True).start()

    def handle_sleep_test(self):
        """Test a sleep method for the wizard. Blocks for ~10 seconds."""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        try:
            data = json.loads(body)
            method = data.get('method', 'ddcci')
            duration = min(int(data.get('duration', 10)), 15)
            if method not in ('hdmi', 'ddcci', 'dpms', 'brightness', 'black_only'):
                raise ValueError(f'Invalid method: {method}')
            # The test now replicates real sleep (it stops the kiosk), so run it
            # in a background thread and answer immediately — the kiosk page will
            # vanish and reload when the frame wakes, resuming at the sleep step.
            if self.app and self.app.energy_save:
                threading.Thread(
                    target=lambda: self.app.energy_save.test_sleep_method(method, duration),
                    daemon=True).start()
            self._json_response({'ok': True, 'method': method})
        except Exception as e:
            logger.error(f"Sleep test error: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    def handle_wizard_complete(self):
        """Mark setup as complete and exit wizard mode.

        The body may carry the night schedule the wizard showed
        ({"schedule": {"enabled", "off_time", "on_time"}}). A frame finished
        without one (an older wizard page, a skipped step) gets the proposed
        23:00-07:00, unless a schedule is stored already: new pictures and
        videos arrive at night, and a frame that never sleeps gets no videos
        on a low-memory board."""
        content_length = int(self.headers.get('Content-Length', 0) or 0)
        try:
            body = self.rfile.read(content_length) if content_length else b''
            data = json.loads(body) if body else {}
        except (ValueError, OSError):
            data = {}
        try:
            es = self.app.energy_save
            if es is not None and variant(self.app.config) != 'eink':
                sched = data.get('schedule') if isinstance(data, dict) else None
                if isinstance(sched, dict):
                    sched = self._valid_schedule(sched)
                elif not es.has_stored_schedule():
                    sched = dict(es.DEFAULT_SCHEDULE)
                if sched is not None:
                    # Set up at 23:30: show pictures first, sleep later.
                    es.hold_awake(es.SETUP_GRACE_SECONDS)
                    es.update_schedule(sched)
            self.app.config['setup_complete'] = True
            self.app.save_config()
            self.app.wizard_mode = False

            # Initialize syncer if albums were configured
            if self.app.has_album_sources():
                self.app.ensure_syncer()

            # Trigger first sync
            if self.app.syncer:
                self.app.syncer.run_sync()

            self._json_response({'ok': True})
            logger.info("Setup wizard completed")
        except Exception as e:
            logger.error(f"Error completing wizard: {e}")
            self._json_response({'ok': False, 'error': str(e)}, 500)

    @staticmethod
    def _valid_schedule(sched):
        """The schedule from the wizard, checked; times as HH:MM."""
        out = {'enabled': bool(sched.get('enabled'))}
        for key, default in (('off_time', '23:00'), ('on_time', '07:00')):
            try:
                h, m = (int(x) for x in str(sched.get(key, default)).split(':')[:2])
                if not (0 <= h < 24 and 0 <= m < 60):
                    raise ValueError
                out[key] = '%02d:%02d' % (h, m)
            except ValueError:
                out[key] = default
        return out

    # --- 404 / captive portal ---

    def handle_not_found(self):
        """Handle 404 — redirect to /setup in hotspot mode (captive portal)."""
        if self.app and self.app.wifi_manager and self.app.wifi_manager.mode == 'hotspot':
            # Captive-portal probes (/generate_204, /hotspot-detect.html, ...)
            # land here: send the phone to the Wi-Fi page. Always Wi-Fi first,
            # also before setup is complete — the wizard follows once the frame
            # is on the home network.
            self.send_response(302)
            self.send_header('Location', '/setup')
            self.end_headers()
        else:
            self.send_error(404, "Not found")

    # --- Helpers ---

    def _json_response(self, data, status=200):
        """Helper to send a JSON response."""
        content = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-type', 'application/json')
        self.send_header('Content-Length', len(content))
        self.end_headers()
        self.wfile.write(content)

    # Endpoints that are polled frequently — log at DEBUG to reduce noise
    _quiet_paths = frozenset(('/sync/status', '/schedule', '/sysinfo', '/brightness', '/favicon.ico'))
    _quiet_prefixes = ('/photos/',)

    def log_message(self, format, *args):
        """Override to use Python logging. Suppress noisy polling endpoints."""
        msg = f"{self.address_string()} - {format % args}"
        # The access token must not end up in the journal (the boot QR's
        # /api/qrcode?text=…remote%3Ftoken%3D… request carried it there).
        msg = _TOKEN_IN_URL.sub(r'\1<token>', msg)
        path = self.path.split('?')[0] if hasattr(self, 'path') else ''
        if path in self._quiet_paths or any(path.startswith(p) for p in self._quiet_prefixes):
            logger.debug(msg)
        else:
            logger.info(msg)
