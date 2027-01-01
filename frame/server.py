"""HTTP server entry point for the digital photo frame."""

import os
import sys
import logging
from pathlib import Path
from http.server import ThreadingHTTPServer

import yaml

from frame.config import AppState
from frame.energy import SysinfoCache, EnergySaveManager
from frame.wifi import WiFiManager
from frame.routes import PhotoFrameHandler
from frame.services import variant

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def create_handler(app, photos_dir, viewer_dir, slideshow_config=None):
    """Create a handler class bound to the given AppState."""
    class Handler(PhotoFrameHandler):
        pass
    Handler.app = app

    def factory(*args, **kwargs):
        return Handler(
            *args,
            photos_dir=photos_dir,
            viewer_dir=viewer_dir,
            slideshow_config=slideshow_config,
            **kwargs,
        )
    return factory


class FrameHTTPServer(ThreadingHTTPServer):
    """A phone that drops the connection (screen off, out of Wi-Fi range,
    a scanner that opens a socket and resets it) is no error of ours. The
    stock server prints a full traceback for it, which then looks like a
    crash in the journal. One short line instead; real errors still get
    their traceback."""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, ConnectionError):
            logger.info('Connection from %s dropped: %s',
                        client_address[0], type(exc).__name__)
            return
        super().handle_error(request, client_address)


def make_server(handler, port):
    """The web server: one thread per request. With one thread a phone on
    a weak hotspot link that stalled mid-request (or a slow Wi-Fi scan) held
    up everybody else, the panel's own status polls included, and the setup
    page seemed dead. Daemon threads: a hanging request never blocks exit."""
    FrameHTTPServer.allow_reuse_address = True
    server = FrameHTTPServer(('0.0.0.0', port), handler)
    server.daemon_threads = True
    return server


def main():
    """Main entry point."""
    config_path = sys.argv[1] if len(sys.argv) > 1 else 'config_frame.yaml'

    app = AppState(config_path)
    config = app.config

    photos_config = config.get('photos', {})
    photos_dir = photos_config.get('base_dir', '/srv/frame/photos')
    # Resolve viewer dir relative to the repo root (parent of frame/)
    viewer_dir = str(Path(__file__).parent.parent / 'viewer')
    port = int(os.environ.get('PORT', 8080))

    # Ensure directories exist
    Path(photos_dir).mkdir(parents=True, exist_ok=True)
    (Path(photos_dir) / 'horizontal').mkdir(parents=True, exist_ok=True)
    (Path(photos_dir) / 'vertical').mkdir(parents=True, exist_ok=True)

    slideshow_config = config.get('slideshow', {})

    # E-ink frames show stills only and have no backlight to manage: no video
    # (so the sync never transcodes one) and no sleep/wake scheduler. The
    # wake-draw-sleep cycle (frame/eink_cycle.py) is their whole power story.
    eink = variant(config) == 'eink'
    if eink:
        config.setdefault('videos', {})['enabled'] = False
        logger.info("Variant: e-ink (stills only, no backlight scheduler)")

    # Detect wizard mode: setup not yet completed
    if not config.get('setup_complete'):
        app.wizard_mode = True
        logger.info("Setup not complete — entering wizard mode")

    # Start background services
    app.sysinfo_cache = SysinfoCache(photos_dir)
    app.energy_save = EnergySaveManager(app_state=app)

    # Check WiFi connectivity and start hotspot if needed
    app.wifi_manager = WiFiManager()
    if app.wifi_manager.wait_for_wifi():
        logger.info("WiFi connected — normal mode")
        app.init_syncer()
    else:
        logger.warning("No WiFi connectivity — starting hotspot")
        app.wifi_manager.start_hotspot()

    def _back_on_wifi():
        if app.has_album_sources():
            app.ensure_syncer()
    app.wifi_manager.start_rejoin_watch(_back_on_wifi)

    # Start energy-save loop AFTER syncer is ready (avoids race where
    # _set_sleep triggers before syncer is initialized)
    if not eink:
        app.energy_save.start()
        # A splash rebuild that was cut short (power pulled) is redone here.
        from frame import bootsplash
        bootsplash.repair_if_needed(
            app.config.get('frame', {}).get('orientation', 'horizontal'),
            app.config_path)

    # LEGACY, off unless videos.native_enabled is set: the slideshow
    # (frame/slideshow.py) plays videos itself. This was for the old browser
    # kiosk, whose service and sudo rules setup_pi.sh no longer installs —
    # left on by default it would cut into the slideshow every 10 minutes.
    # Native video interludes: the cog/WPE kiosk can't decode video on this
    # board, so a scheduler briefly drops the kiosk and plays videos straight to
    # the panel via the HW decoder, then restarts the kiosk. Videos live in
    # <photos_dir>/<orientation>/*.mp4 but are excluded from the kiosk's /list.
    video_cfg = config.get('videos', {}) or {}
    app.native_video = None
    if (not eink and video_cfg.get('enabled', True)
            and video_cfg.get('native_enabled', False)):
        from frame.native_video import NativeVideoPlayer, VideoScheduler
        app.native_video = NativeVideoPlayer(app, photos_dir)
        interval_s = int(video_cfg.get('native_interval_minutes', 10)) * 60
        app.video_scheduler = VideoScheduler(app, app.native_video, interval_s)
        app.video_scheduler.start()

    # Home Assistant integration over MQTT (optional).
    app.mqtt_bridge = None
    if (config.get('mqtt', {}) or {}).get('enabled'):
        from frame.mqtt_client import MqttBridge
        app.mqtt_bridge = MqttBridge(app)
        app.mqtt_bridge.start()

    # mimir Connect: remote photo-sending via the hosted relay (optional).
    app.connect_client = None
    if (config.get('connect', {}) or {}).get('enabled'):
        from frame.connect_client import ConnectClient
        app.connect_client = ConnectClient(app)
        app.connect_client.start()

    handler = create_handler(app, photos_dir, viewer_dir, slideshow_config)
    server = make_server(handler, port)
    if port == 8080:
        # http://mimir.local/ without :8080 (frame/wifi.py, ensure_port80).
        import threading
        from frame.wifi import ensure_port80
        threading.Thread(target=ensure_port80, daemon=True,
                         name='port80').start()

    logger.info(f"Starting photo frame server on port {port}")
    logger.info(f"Photos directory: {photos_dir}")
    logger.info(f"Viewer directory: {viewer_dir}")
    if app.wifi_manager.mode == 'hotspot':
        logger.info(f"Hotspot mode: connect to '{app.wifi_manager.get_status()['hotspot_ssid']}'")
    else:
        logger.info(f"Open http://localhost:{port}/ to view")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server stopped by user")


if __name__ == '__main__':
    main()
