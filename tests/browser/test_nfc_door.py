"""An NFC tag (or a bookmark) with `http://mimir.local/` on the frame.

A phone sets the frame up at its IP (many Androids cannot look up `.local`
names). Once the page sees that the name answers and it is this very frame,
it moves there, and the server hands the phone a lasting cookie for the name.
From then on the tag opens the settings. A phone that never had the token
goes on to the project page on neotactiq.ai; with a wrong token, or at
/remote, the front door says how to get the QR code.

Chromium is started with `mimir.local` pointing at this machine, where a
second listener on port 80 stands in for the frame's port-80 rule.
"""
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

from harness import start_frame

playwright_api = pytest.importorskip('playwright.sync_api')


def listen_on_80(frame):
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', 80), frame.server.RequestHandlerClass)
    except OSError as e:
        pytest.skip('port 80 not free here: %s' % e)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def tagged(tmp_path, monkeypatch):
    """(frame, browser): the frame answers at its IP and as mimir.local."""
    monkeypatch.setattr(socket, 'gethostname', lambda: 'mimir')
    frame = start_frame(tmp_path)
    by_name = listen_on_80(frame)
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(args=['--host-resolver-rules=MAP mimir.local 127.0.0.1'])
        except Exception as e:
            pytest.skip('no Chromium for Playwright: %s' % str(e).splitlines()[0])
        yield frame, b, p.devices['iPhone 13']
        b.close()
    by_name.shutdown()
    by_name.server_close()
    frame.stop()


def test_after_scanning_the_qr_the_tag_opens_the_settings(tagged):
    frame, browser, device = tagged
    ctx = browser.new_context(**device, locale='de-DE')
    page = ctx.new_page()
    # The QR code on the frame: its IP, with the token.
    page.goto(frame.url('/remote'))
    page.wait_for_url('http://mimir.local/remote?token=*', timeout=10000)
    page.wait_for_load_state('networkidle')
    # Months later, with nothing the page itself stored (Safari wipes it):
    page.evaluate('localStorage.clear()')
    tag = ctx.new_page()
    tag.goto('http://mimir.local/', wait_until='networkidle')
    assert tag.title() == 'mimir \u2014 Settings'
    assert tag.url == 'http://mimir.local/'
    ctx.close()


@pytest.mark.parametrize('locale,lang', [('de-DE', 'de'), ('en-GB', 'en')])
def test_a_new_phone_at_the_tag_goes_to_the_project_page(tagged, locale, lang):
    """A phone that never had the token (a guest) is shown what Mimir is:
    the project page on neotactiq.ai, in its language, marked as coming from
    a frame (the page then says how the owner gets in). Nothing of the
    frame goes along. The site itself is not called from the test."""
    frame, browser, device = tagged
    ctx = browser.new_context(**device, locale=locale)
    asked = []

    def project(route):
        asked.append(route.request.url)
        route.fulfill(status=200, content_type='text/html', body='<title>Mimir</title>')
    ctx.route('https://neotactiq.ai/**', project)
    page = ctx.new_page()
    page.goto('http://mimir.local/')
    page.wait_for_url('https://neotactiq.ai/**', timeout=10000)
    assert asked == ['https://neotactiq.ai/%s/projects/mimir?from=frame' % lang]
    assert frame.token not in asked[0]
    ctx.close()


def test_without_a_token_the_remote_address_still_says_how_to_get_in(tagged):
    """/remote without a token: someone who knows the frame's address, most
    likely its owner. The hint stays; the project page would be a detour."""
    frame, browser, device = tagged
    ctx = browser.new_context(**device, locale='de-DE')
    ctx.route('https://neotactiq.ai/**', lambda r: r.abort())
    page = ctx.new_page()
    page.goto('http://mimir.local/remote', wait_until='networkidle')
    text = page.inner_text('body')
    assert 'QR-Code' in text and 'Zugang / QR' in text
    assert page.url == 'http://mimir.local/remote'
    assert frame.token not in page.content()
    ctx.close()


def test_a_token_kept_only_by_the_page_still_gets_in(tagged):
    """A phone set up before the lasting cookie: its token is in the page's
    own storage for the name. The door takes it from there."""
    frame, browser, device = tagged
    ctx = browser.new_context(**device, locale='en-GB')
    ctx.route('https://neotactiq.ai/**', lambda r: r.abort())
    page = ctx.new_page()
    # Any page at the name, to reach its storage (`/` would move on).
    page.goto('http://mimir.local/remote', wait_until='networkidle')
    page.evaluate('t => localStorage.setItem("pf_token", t)', frame.token)
    page.goto('http://mimir.local/', wait_until='networkidle')
    assert page.title() == 'mimir \u2014 Settings'
    # A wrong one is forgotten instead of going round in circles.
    page.context.clear_cookies()
    page.evaluate('localStorage.setItem("pf_token", "old-card")')
    page.goto('http://mimir.local/', wait_until='networkidle')
    assert 'no longer fits' in page.inner_text('body')
    assert page.evaluate('localStorage.getItem("pf_token")') is None
    ctx.close()


def test_an_old_qr_link_says_the_token_no_longer_fits(tagged):
    """A bookmark or home-screen icon from an earlier card: /remote with the
    old token. Not a bare "access restricted": the door says what to do and
    forgets the old token (23 Dec 2026)."""
    frame, browser, device = tagged
    ctx = browser.new_context(**device, locale='de-DE')
    page = ctx.new_page()
    old = frame.url('/remote', token=False) + '?token=old-card'
    page.goto(old, wait_until='networkidle')
    page.evaluate('localStorage.setItem("pf_token", "old-card")')
    page.goto(old, wait_until='networkidle')
    text = page.inner_text('body')
    assert 'passt nicht mehr' in text and 'Zugang / QR' in text
    assert page.evaluate('localStorage.getItem("pf_token")') is None
    assert frame.token not in page.content()
    ctx.close()


def test_a_name_that_is_another_frame_is_left_alone(tagged, tmp_path):
    """mimir.local answers, but it is not the frame this phone is setting up
    (a second frame in the house): the page stays at the IP."""
    frame, browser, device = tagged
    other = start_frame(tmp_path / 'other', extra={'security': {'access_token': 'Other-Token-456'}})
    try:
        ctx = browser.new_context(**device, locale='de-DE')
        page = ctx.new_page()
        page.goto(other.url('/remote'), wait_until='networkidle')
        page.wait_for_timeout(1500)
        assert page.url.startswith(other.base)
        ctx.close()
    finally:
        other.stop()
