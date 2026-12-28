"""The real web server over HTTP, seen the way a phone on the LAN sees it.

Why this exists: checks made from the frame itself (localhost) skip the
access token, and code that was only ever called as a function was never
routed. These tests go through the socket.
"""
import json
import time
import urllib.error
import urllib.request

import pytest

from harness import start_frame
from test_guards import server_routes


def call(frame, path, data=None, token=True, headers=None):
    req = urllib.request.Request(
        frame.url(path, token=token),
        data=None if data is None else json.dumps(data).encode(),
        headers=dict({'Content-Type': 'application/json'}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def frame(tmp_path):
    f = start_frame(tmp_path)
    yield f
    f.stop()


def get_paths():
    exact, prefixes = server_routes()['GET']
    paths = sorted(exact - {'/favicon.ico', '/'}) + ['/']
    return paths


# Open on purpose, and nothing of the frame in them: the front door (`/`, what
# an NFC tag with http://mimir.local/ opens) and who-is-this for the move from
# the IP to that name. (`/remote` without it: 401, with the door as its page.)
OPEN = {'/', '/index.html', '/api/frame-id'}


def test_a_phone_without_the_token_gets_nothing(frame):
    open_paths = []
    for path in get_paths() + ['/photos/horizontal/gph_00_gphoto_00.jpg',
                               '/api/library/thumb/horizontal/gph_00_gphoto_00.jpg']:
        status, _ = call(frame, path, token=False)
        if status != (200 if path in OPEN else 401):
            open_paths.append('%s -> %s' % (path, status))
    assert not open_paths, 'readable without the access token:\n  ' + '\n  '.join(open_paths)


def test_a_phone_without_the_token_cannot_change_anything(frame):
    before = frame.config()
    exact, _ = server_routes()['POST']
    open_paths = []
    for path in sorted(exact):
        status, _ = call(frame, path, data={}, token=False)
        if status != 401:
            open_paths.append('%s -> %s' % (path, status))
    assert not open_paths, 'writable without the access token:\n  ' + '\n  '.join(open_paths)
    assert frame.config() == before


def test_the_token_works_as_query_header_and_cookie(frame):
    path = '/api/library/thumb/horizontal/gph_00_gphoto_00.jpg'
    assert call(frame, path)[0] == 200
    assert call(frame, path, token=False, headers={'X-Frame-Token': frame.token})[0] == 200
    assert call(frame, path, token=False,
                headers={'Cookie': 'a=b; pf_token=%s; c=d' % frame.token})[0] == 200
    assert call(frame, path, token=False, headers={'Cookie': 'pf_token=wrong'})[0] == 401


def test_every_page_and_data_address_answers(frame):
    """With the token, nothing a page loads may crash the server."""
    expected_other = {'/api/qrcode': 400,            # needs ?text=
                      '/api/eink/preview.png': 404}  # no preview on an LCD frame
    bad = []
    for path in get_paths():
        status, _ = call(frame, path)
        if status != expected_other.get(path, 200):
            bad.append('%s -> %s' % (path, status))
    assert not bad, 'unexpected answers:\n  ' + '\n  '.join(bad)


def test_the_kiosk_on_the_frame_itself_needs_no_token(tmp_path):
    f = start_frame(tmp_path, remote=False)
    try:
        assert call(f, '/api/library', token=False)[0] == 200
    finally:
        f.stop()


def test_unticking_a_picture_goes_through_to_the_lists(frame):
    status, body = call(frame, '/api/library')
    data = json.loads(body)
    assert status == 200 and data['total'] == data['shown'] >= 5
    newest = data['items'][0]['name']
    status, body = call(frame, '/api/library', {'names': [newest], 'hidden': True})
    assert status == 200 and json.loads(body)['shown'] == data['total'] - 1
    listed = json.loads(call(frame, '/list')[1])
    assert not any(newest in url for url in listed)
    assert call(frame, '/api/library', {'names': newest, 'hidden': True})[0] == 400
    assert call(frame, '/api/library/thumb/horizontal/..%2Fhidden.json')[0] == 404
    assert call(frame, '/api/library/thumb/0/' + newest)[0] == 404


@pytest.mark.parametrize('endpoint', ['/api/orientation/rotate', '/orientation',
                                      '/api/frame/settings'])   # the wizard's
def test_every_way_of_rotating_also_rotates_the_boot_logo(frame, endpoint, monkeypatch):
    """The phone and the touch menu use one endpoint, an older page another.
    Only one of them used to rebuild the boot splash."""
    from frame import routes
    ran = []

    class Done:
        returncode, stdout, stderr = 0, '', ''

    def fake_run(cmd, *a, **k):
        ran.append([str(c) for c in cmd])
        return Done()

    monkeypatch.setattr(routes.subprocess, 'run', fake_run)
    status, _ = call(frame, endpoint, {'orientation': 'vertical'})
    assert status == 200
    deadline = time.time() + 10
    while time.time() < deadline and not any('install_bootsplash.sh' in ' '.join(c) for c in ran):
        time.sleep(0.1)
    splash = [c for c in ran if 'install_bootsplash.sh' in ' '.join(c)]
    assert splash, 'boot splash not rebuilt; ran: %s' % ran
    assert 'vertical' in splash[0] and splash[0][:2] == ['sudo', '-n']
    assert frame.config()['frame']['orientation'] == 'vertical'
    assert any(c[:3] == ['sudo', 'systemctl', 'restart'] for c in ran)


def test_without_the_token_the_front_door_says_how_to_get_in(frame):
    """http://mimir.local/ on a phone the frame does not know: a page that
    says to scan the QR code, nothing of the frame (no albums, no token)."""
    status, body = call(frame, '/', token=False)
    assert status == 200
    body = body.decode()
    assert 'QR' in body and 'Zugang / QR' in body
    assert frame.token not in body and 'album' not in body.lower()
    # Every other address stays shut.
    assert call(frame, '/remote', token=False)[0] == 401


def headers_of(frame, path, token=True, headers=None):
    req = urllib.request.Request(frame.url(path, token=token), headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.headers, r.read()


def test_a_phone_that_came_with_the_token_keeps_it_as_a_lasting_cookie(frame):
    """Safari wipes what a page stores itself after 7 days without a visit,
    so the server hands out the cookie: the tag works months later too."""
    _, h, _ = headers_of(frame, '/remote')
    cookie = h['Set-Cookie']
    assert cookie.startswith('pf_token=%s;' % frame.token)
    assert 'Max-Age=34560000' in cookie and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    # With that cookie alone the front door is the settings page.
    status, _, body = headers_of(frame, '/', token=False,
                                 headers={'Cookie': 'pf_token=' + frame.token})
    assert status == 200 and b'mimir \xe2\x80\x94 Settings' in body
    # Data calls do not hand out cookies; a wrong token gets none.
    _, h, _ = headers_of(frame, '/api/library')
    assert h['Set-Cookie'] is None
    assert call(frame, '/remote?token=wrong', token=False)[0] == 401


def test_the_frame_on_the_frame_gets_no_cookie(tmp_path):
    from harness import start_frame as start
    f = start(tmp_path, remote=False)
    try:
        _, h, _ = headers_of(f, '/remote')
        assert h['Set-Cookie'] is None
    finally:
        f.stop()


def test_the_frame_tells_who_it_is_without_giving_the_token_away(frame):
    _, h, body = headers_of(frame, '/api/frame-id', token=False)
    assert h['Access-Control-Allow-Origin'] == '*'
    frame_id = json.loads(body)['id']
    assert len(frame_id) == 16 and frame.token not in body.decode()
    status, access = call(frame, '/api/access')
    assert json.loads(access)['frame_id'] == frame_id


def test_the_request_log_never_holds_the_access_token(caplog):
    """The boot QR asks /api/qrcode for its picture with the remote URL in the
    query; the journal kept the full token until 28.12."""
    import logging
    from frame import routes

    class Fake:
        path = '/api/qrcode?text=x'
        _quiet_paths = routes.PhotoFrameHandler._quiet_paths
        _quiet_prefixes = routes.PhotoFrameHandler._quiet_prefixes

        def address_string(self):
            return '127.0.0.1'
    with caplog.at_level(logging.INFO, logger='frame.routes'):
        for line in ('"GET /api/qrcode?text=http%3A%2F%2F10.0.0.2%3A8080%2Fremote'
                     '%3Ftoken%3DAb-c_9XyZ HTTP/1.1" 200 -',
                     '"GET /remote?token=Ab-c_9XyZ&x=1 HTTP/1.1" 401 -'):
            routes.PhotoFrameHandler.log_message(Fake(), '%s', line)
    assert 'Ab-c_9XyZ' not in caplog.text
    assert caplog.text.count('<token>') == 2
