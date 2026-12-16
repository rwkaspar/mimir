"""The frame's web server answers requests in parallel (rc3, December 2026).

On the setup hotspot a phone on a weak link that stalled mid-request, or a
Wi-Fi scan that takes seconds, held up every other request with the old
single-threaded server, the panel's own status polls included: the setup
page seemed dead. With one thread per request, what the requests share is
guarded where it matters: the config file (two saves wrote into the same
file), the syncer (two requests could each create one), and the MQTT /
Connect clients (two saves left one running for good). The Wi-Fi join's own
lock is tested in test_wifi_onboarding.py.
"""
import threading
import time
import types
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def test_the_frame_answers_requests_in_parallel():
    from frame.server import make_server
    release = threading.Event()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/slow':
                release.wait(10)          # a phone that stalls on a weak link
            else:
                release.set()
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *a):
            pass

    server = make_server(H, 0)
    assert isinstance(server, ThreadingHTTPServer) and server.daemon_threads
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = 'http://127.0.0.1:%d' % server.server_port
        slow = threading.Thread(target=urllib.request.urlopen, args=(base + '/slow',))
        slow.start()
        time.sleep(0.2)
        t0 = time.time()
        urllib.request.urlopen(base + '/fast', timeout=5).read()
        assert time.time() - t0 < 3       # not stuck behind /slow
        slow.join(5)
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_two_requests_make_one_syncer(tmp_path):
    from frame.config import AppState
    cfg = tmp_path / 'config_frame.yaml'
    cfg.write_text('security: {access_token: t}\n')
    app = AppState(str(cfg))
    made = []

    def init():
        made.append(1)
        time.sleep(0.2)
        app.syncer = object()
    app.init_syncer = init
    ts = [threading.Thread(target=app.ensure_syncer) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert len(made) == 1


def test_two_saves_of_the_mqtt_settings_leave_one_client(monkeypatch):
    import frame.mqtt_client
    from frame.routes import PhotoFrameHandler
    alive = []

    class Bridge:
        def __init__(self, app):
            pass

        def start(self):
            alive.append(self)
            time.sleep(0.2)               # connecting to the broker
            return True

        def stop(self):
            alive.remove(self)
    monkeypatch.setattr(frame.mqtt_client, 'MqttBridge', Bridge)
    app = types.SimpleNamespace(config={'mqtt': {'enabled': True}}, mqtt_bridge=None)
    me = types.SimpleNamespace(app=app, _restart_lock=PhotoFrameHandler._restart_lock)
    ts = [threading.Thread(target=PhotoFrameHandler._restart_mqtt_bridge, args=(me,))
          for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert alive == [app.mqtt_bridge]


def test_saves_at_the_same_time_leave_a_whole_config(tmp_path):
    import yaml
    from frame.config import AppState
    cfg = tmp_path / 'config_frame.yaml'
    cfg.write_text('security: {access_token: t}\n')
    app = AppState(str(cfg))
    app.config['big'] = {'k%d' % i: 'v' * 50 for i in range(2000)}

    def save():
        for _ in range(10):
            app.save_config()
    ts = [threading.Thread(target=save) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert yaml.safe_load(cfg.read_text())['big']['k1999'] == 'v' * 50
    assert not (tmp_path / 'config_frame.yaml.tmp').exists()
