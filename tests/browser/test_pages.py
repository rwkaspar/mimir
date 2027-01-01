"""The phone pages in a real mobile browser against the real server.

Nobody had opened these pages in a browser before they shipped; the first
phone found that every thumbnail was a 404. Each test here loads a page the
way a phone does (access token, touch, small screen), fails on any script
error, failed request or missing picture, and saves a screenshot to
tests/browser/shots/ so a human can look at what was built.
"""
import json
import re
import time

import pytest

from harness import start_frame
from test_guards import PAGES, top_level_names

RAW_KEY = re.compile(r'^[a-z]+(_[a-z0-9]+)+$')      # looks like an untranslated key


@pytest.fixture
def frame(tmp_path):
    f = start_frame(tmp_path)
    yield f
    f.stop()


def visible_text_problems(page):
    """Texts that are clearly not meant for a person."""
    return page.evaluate('''() => {
        const bad = [];
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const n = walker.currentNode, el = n.parentElement;
            if (!el || ['SCRIPT', 'STYLE'].includes(el.tagName)) continue;
            if (!el.getClientRects().length) continue;            // not shown
            const s = n.textContent.trim();
            if (/\\bundefined\\b|\\bNaN\\b|\\[object |^null$/.test(s)) bad.push(s);
            if (/^[a-z]+(_[a-z0-9]+)+$/.test(s)) bad.push('raw key: ' + s);
        }
        return bad;
    }''')


def overflow(page):
    """Horizontal overflow: the page is wider than the phone."""
    return page.evaluate(
        '() => document.documentElement.scrollWidth - document.documentElement.clientWidth')


def check_clean(ph, name):
    ph.shot(name)
    problems = list(ph.problems) + visible_text_problems(ph.page)
    wide = overflow(ph.page)
    if wide > 2:
        problems.append('page is %dpx wider than the screen' % wide)
    assert not problems, '%s:\n  %s' % (name, '\n  '.join(problems))


SECTIONS = ['albums', 'display', 'pictures', 'sleep', 'more']


def open_section(page, name):
    if page.evaluate("n => document.getElementById('sec-' + n).open", name):
        return
    page.locator('#sec-%s > summary' % name).tap()
    page.wait_for_function("n => document.getElementById('sec-' + n).open", arg=name)


# --- every page, both languages ------------------------------------------

@pytest.mark.parametrize('locale', ['de-DE', 'en-US'])
def test_settings_page(frame, phone, locale):
    ph = phone(locale)
    page = ph.open(frame.url('/remote'))
    assert page.locator('.brand svg.logo').is_visible()
    assert page.locator('#r-title').inner_text() == 'mimir'
    # Light is the default look.
    assert page.evaluate('() => getComputedStyle(document.body).backgroundColor') == 'rgb(245, 243, 238)'
    # Every section starts folded and says in its header what is set …
    label = 'Bilder auswählen' if locale == 'de-DE' else 'Choose pictures'
    assert not page.get_by_role('button', name=label).is_visible()
    page.wait_for_function("() => document.getElementById('sum-display').textContent.includes('20 s')")
    # … except the albums while there are none: that is what the page is for then.
    page.wait_for_function("() => document.getElementById('sec-albums').open")
    assert page.locator('#album-add').is_visible()
    check_clean(ph, 'settings-' + locale[:2])
    # … and unfolds on a tap. Albums come first, the technical part last.
    for name in SECTIONS:
        open_section(page, name)
    assert page.get_by_role('button', name=label).is_visible()
    order = page.evaluate('''() => {
        const y = id => document.getElementById(id).getBoundingClientRect().top;
        return [y('album-add'), y('set-interval'), y('sync-btn'), y('sleep-enabled'), y('r-ha-header')];
    }''')
    assert order == sorted(order), 'sections out of place: %s' % order
    check_clean(ph, 'settings-open-' + locale[:2])


def test_settings_page_eink(tmp_path, phone):
    f = start_frame(tmp_path, variant='eink', videos=0)
    try:
        ph = phone()
        page = ph.open(f.url('/remote'))
        hidden = page.evaluate(
            "() => [...document.querySelectorAll('.lcd-only')]"
            ".filter(e => e.getClientRects().length).map(e => e.textContent.trim().slice(0, 30))")
        assert not hidden, 'LCD-only settings shown on an e-ink frame: %s' % hidden
        open_section(page, 'display')
        assert page.locator('#eink-time').is_visible()
        assert not page.locator('#set-interval').is_visible()
        check_clean(ph, 'settings-eink')
    finally:
        f.stop()


def test_wizard_page(tmp_path, phone):
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone()
        ph.open(f.url('/'))
        check_clean(ph, 'wizard')
    finally:
        f.stop()


def test_wizard_proposes_the_night_and_sends_what_the_owner_chose(tmp_path, phone):
    """Owner's decision (Dec 2026): sleep 23:00-07:00 is proposed, visible,
    changeable; the language chosen reaches the frame's config."""
    f = start_frame(tmp_path, setup_complete=False,
                    extra={'energy_save': {'method': 'ddcci'}})
    try:
        ph = phone()
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('en')")
        page.wait_for_selector('.step.active:not(#step-1)')
        deadline = time.time() + 5
        while time.time() < deadline and (f.config().get('frame') or {}).get('language') != 'en':
            time.sleep(0.05)
        assert f.config()['frame']['language'] == 'en'
        page.evaluate('showStep(4)')
        assert page.is_checked('#wiz-sleep-enabled')
        assert page.input_value('#wiz-sleep-off') == '23:00'
        assert page.input_value('#wiz-sleep-on') == '07:00'
        check_clean(ph, 'wizard-sleep')
        page.fill('#wiz-sleep-off', '22:30')
        page.dispatch_event('#wiz-sleep-off', 'change')
        page.evaluate('showStep(6)')
        assert '22:30' in page.inner_text('#summary')
        page.locator('#step-6 .btn-primary').tap()
        deadline = time.time() + 5
        while time.time() < deadline and not f.config().get('setup_complete'):
            time.sleep(0.05)
        sched = f.config()['energy_save']['schedule']
        assert (sched['enabled'], sched['off_time'], sched['on_time']) == (True, '22:30', '07:00')
    finally:
        f.stop()


def wizard_after_language(tmp_path, phone, **cfg):
    f = start_frame(tmp_path, setup_complete=False,
                    extra=dict({'display_confirmed': False}, **cfg))
    ph = phone()
    ph.open(f.url('/'))
    ph.page.evaluate("setLanguage('en')")
    ph.page.wait_for_selector('.step.active:not(#step-1)')
    return f, ph


def shown(ph, selector):
    return ph.page.is_visible(selector)


def test_wizard_asks_for_the_display_on_a_source_install(tmp_path, phone):
    f, ph = wizard_after_language(tmp_path, phone)
    try:
        assert shown(ph, '#step-display.active')
        assert shown(ph, '#display-card-lcd') and shown(ph, '#display-card-eink')
        check_clean(ph, 'wizard-display')
    finally:
        f.stop()


def test_wizard_skips_the_display_on_the_hdmi_image(tmp_path, phone):
    f, ph = wizard_after_language(tmp_path, phone, variant_fixed=True)
    try:
        assert shown(ph, '#step-2.active') and not shown(ph, '#step-display')
    finally:
        f.stop()


def test_wizard_asks_only_for_the_battery_board_on_an_eink_image(tmp_path, phone):
    f, ph = wizard_after_language(tmp_path, phone, variant='eink', variant_fixed=True,
                                  eink={'driver': 'waveshare:epd7in3e'})
    try:
        assert shown(ph, '#step-display.active')
        assert not shown(ph, '#display-card-lcd') and not shown(ph, '#display-card-eink')
        assert not shown(ph, '#display-panel') and shown(ph, '#display-pisugar')
        assert 'battery board' in ph.page.inner_text('#display-title')
        check_clean(ph, 'wizard-eink-battery')
        ph.page.click('#display-next')                      # "none": straight on
        ph.page.wait_for_selector('#step-2.active')
        assert f.config()['eink'] == {'driver': 'waveshare:epd7in3e'}
    finally:
        f.stop()


def test_wifi_setup_page(tmp_path, phone):
    """As a phone meets it: on the frame's own setup hotspot, without a token."""
    f = start_frame(tmp_path, setup_complete=False, wifi_mode='hotspot')
    try:
        ph = phone()
        ph.open(f.url('/', token=False))
        assert 'TestNet' in ph.page.inner_text('body')        # the scanned network
        check_clean(ph, 'wifi-setup')
    finally:
        f.stop()


def test_wifi_setup_with_odd_names_typed_names_and_no_storage(tmp_path, phone):
    """A network called Tom's "Wi:Fi" <b> used to break the inline onclick
    built from its name; a hidden one could not be chosen at all; a browser
    that refuses storage threw before the page came up; and "Connect" was
    answered with "Connected!" before the frame had even tried."""
    odd = 'Tom\'s "Wi:Fi" <b>\\'
    f = start_frame(tmp_path, setup_complete=False, wifi_mode='hotspot')
    try:
        f.app.wifi_manager.networks = [
            {'ssid': odd, 'signal': 70, 'security': 'WPA2', 'secured': True},
            {'ssid': 'Nachbar', 'signal': 30, 'security': 'WPA2', 'secured': True}]
        ph = phone()
        ph.context.add_init_script(
            "Object.defineProperty(window, 'localStorage', "
            "{get() { throw new Error('storage blocked'); }});")
        page = ph.open(f.url('/', token=False))
        assert odd in page.inner_text('#networks')
        page.locator('.network-card[data-i="0"]').tap()
        assert page.inner_text('.pw-ssid') == odd
        page.fill('#wifi-password', 'geheim123')
        page.locator('[data-act="connect"]').tap()
        page.wait_for_function("() => document.getElementById('status-bar').textContent.includes('2')")
        status = page.inner_text('#status-bar')
        assert 'versucht' in status and 'Verbunden!' not in status
        assert f.app.wifi_manager.joins == [(odd, 'geheim123', False)]
        check_clean(ph, 'wifi-setup-trying')

        # A name typed by hand (hidden network)
        page = ph.open(f.url('/', token=False))
        page.locator('.network-card[data-i="other"]').tap()
        page.fill('#wifi-ssid', 'Versteckt')
        page.fill('#wifi-password', 'geheim456')
        page.locator('[data-act="connect"]').tap()
        page.wait_for_function("() => document.getElementById('status-bar').textContent.includes('2')")
        assert f.app.wifi_manager.joins[-1] == ('Versteckt', 'geheim456', True)
        check_clean(ph, 'wifi-setup-other')
    finally:
        f.stop()


def test_without_the_token_a_phone_sees_only_the_notice(frame, phone):
    ph = phone()
    page = ph.open(frame.url('/remote', token=False))
    # The front door, with how to get the QR code (and nothing of the frame).
    text = page.inner_text('body')
    assert 'QR' in text and frame.token not in page.content()
    assert 'HTTP 401 %s/remote' % frame.base in ph.problems
    assert all('401' in p for p in ph.problems), ph.problems


# --- the pictures page ----------------------------------------------------

def thumbs(page):
    return page.evaluate(
        "() => [...document.querySelectorAll('.cell img')]"
        ".map(i => ({src: i.src.split('?')[0], ok: i.complete && i.naturalWidth > 0}))")


def wait_thumbs(page):
    page.wait_for_function(
        "() => { const i = [...document.querySelectorAll('.cell img')];"
        " return i.length && i.every(x => x.complete); }", timeout=30000)


@pytest.mark.parametrize('orientation', ['horizontal', 'vertical'])
def test_pictures_page_shows_every_picture(tmp_path, phone, orientation):
    f = start_frame(tmp_path, orientation=orientation)
    try:
        ph = phone()
        page = ph.open(f.url('/library'))
        page.evaluate('() => window.scrollTo(0, document.body.scrollHeight)')   # lazy images
        wait_thumbs(page)
        got = thumbs(page)
        want = json.loads(__import__('urllib.request').request.urlopen(
            f.url('/api/library')).read())['total']
        assert len(got) == want >= 5
        broken = [t['src'] for t in got if not t['ok']]
        assert not broken, 'thumbnails that did not load: %s' % broken
        page.evaluate('() => window.scrollTo(0, 0)')
        check_clean(ph, 'pictures-' + orientation)
    finally:
        f.stop()


def test_ticking_a_picture_off_and_on(frame, phone):
    ph = phone()
    page = ph.open(frame.url('/library'))
    wait_thumbs(page)
    total = page.locator('.cell').count()
    first = page.locator('.cell').first
    name = first.get_attribute('aria-label')
    assert first.get_attribute('aria-checked') == 'true'
    assert '%d von %d' % (total, total) in page.locator('#count').inner_text()

    first.tap()
    page.wait_for_function("() => document.querySelector('.cell').classList.contains('off')")
    deadline = time.time() + 5
    hidden_file = frame.photos_dir / 'hidden.json'
    while time.time() < deadline and not hidden_file.exists():
        time.sleep(0.05)
    assert json.loads(hidden_file.read_text()) == {'hidden': [name]}
    assert '%d von %d' % (total - 1, total) in page.locator('#count').inner_text()

    page.reload(wait_until='networkidle')                       # it was saved, not just shown
    assert page.locator('.cell').first.get_attribute('aria-checked') == 'false'
    page.get_by_role('button', name='Herausgenommen').tap()
    assert page.locator('.cell').count() == 1
    ph.shot('pictures-one-off')

    page.get_by_role('button', name='Alle anhaken').tap()
    page.wait_for_function("() => !document.querySelector('.cell.off')")
    assert json.loads(hidden_file.read_text()) == {'hidden': []}
    assert not ph.problems, ph.problems


def test_from_settings_to_pictures_and_back(frame, phone):
    """The link carries the token; arriving without it showed 'Access restricted'."""
    ph = phone()
    page = ph.open(frame.url('/remote'))
    open_section(page, 'pictures')
    page.get_by_role('button', name='Bilder auswählen').tap()
    page.wait_for_url('**/library**')
    wait_thumbs(page)
    assert all(t['ok'] for t in thumbs(page))
    page.locator('#back').tap()
    page.wait_for_url('**/remote**')
    assert page.locator('#r-title').is_visible()
    assert not ph.problems, ph.problems


# --- settings actually reach the config -----------------------------------

def test_a_setting_changed_on_the_phone_lands_in_the_config(frame, phone):
    ph = phone()
    page = ph.open(frame.url('/remote'))
    def interval():        # the server rewrites the file in place: may be mid-write
        return (frame.config().get('slideshow') or {}).get('interval')
    assert interval() == 20
    open_section(page, 'display')
    page.select_option('#set-interval', '10')
    deadline = time.time() + 5
    while time.time() < deadline and interval() != 10:
        time.sleep(0.05)
    assert interval() == 10
    assert not ph.problems, ph.problems


# --- names the browser owns ----------------------------------------------

def test_page_scripts_do_not_reuse_names_of_this_browser(browser):
    """`var orientation` in a page is window.orientation on a phone: read-only,
    always 0. Ask the real browser which names it owns."""
    b, device = browser
    ctx = b.new_context(**device)
    page = ctx.new_page()
    page.goto('about:blank')
    owned = set(page.evaluate('''() => {
        const names = new Set();
        for (let o = window; o; o = Object.getPrototypeOf(o))
            Object.getOwnPropertyNames(o).forEach(n => names.add(n));
        return [...names];
    }'''))
    ctx.close()
    assert 'location' in owned and len(owned) > 500
    clashes = {p.name: sorted(set(top_level_names(p)) & owned) for p in PAGES}
    clashes = {k: v for k, v in clashes.items() if v}
    assert not clashes, 'page scripts declare names the browser owns: %s' % clashes


def test_an_album_that_asks_for_a_password_is_named_on_the_phone(frame, phone):
    """Seen on a frame: the Synology share was password-protected, the sync
    skipped it and reported success. The phone just showed no pictures."""
    import json
    ph = phone('de-DE')
    status = {'running': False, 'phase': 'idle', 'error': None, 'h_photos': 2,
              'v_photos': 2, 'album_errors': [
                  {'source': 'synology', 'album': 1, 'reason': 'password'}]}
    ph.page.route('**/sync/status', lambda route: route.fulfill(
        status=200, content_type='application/json', body=json.dumps(status)))
    page = ph.open(frame.url('/remote'))
    bar = page.locator('#status-bar')
    bar.wait_for(state='visible')
    text = bar.inner_text()
    assert 'Synology-Album 1' in text and 'Passwort' in text
    check_clean(ph, 'settings-album-password')


# --- albums: one list, the service comes from the link ---------------------

def test_an_album_is_added_from_its_link_alone(frame, phone):
    """Paste a link, the service is recognised, the album is saved at once —
    no choosing a service first, no separate save button."""
    ph = phone('de-DE')
    page = ph.open(frame.url('/remote'))
    page.wait_for_function("() => document.getElementById('sec-albums').open")
    assert 'Noch kein Album' in page.locator('#album-list').inner_text()
    page.locator('#album-add').tap()
    page.fill('#add-url', 'https://www.amazon.de/photos/share/AbCdEf0123456789xyz')
    page.locator('#add-go').tap()
    page.wait_for_function("() => document.getElementById('add-found').textContent.includes('Amazon Photos')")
    assert not page.locator('#add-source').is_visible()      # recognised: no question
    assert not page.locator('#add-pass-wrap').is_visible()   # Amazon shares have no password
    check_clean(ph, 'settings-album-add')
    page.locator('#add-go').tap()
    deadline = time.time() + 5
    def saved():
        return (frame.config().get('amazon_photos') or {}).get('share_urls')
    while time.time() < deadline and not saved():
        time.sleep(0.05)
    assert saved() == ['https://www.amazon.de/photos/share/AbCdEf0123456789xyz']
    assert 'Amazon Photos' in page.locator('#album-list').inner_text()
    assert page.locator('#album-add').is_visible()


def test_a_link_that_is_not_recognised_asks_for_the_service(frame, phone):
    ph = phone('de-DE')
    page = ph.open(frame.url('/remote'))
    page.wait_for_function("() => document.getElementById('sec-albums').open")
    page.locator('#album-add').tap()
    page.fill('#add-url', 'http://127.0.0.1:9/irgendwas/abc')
    page.locator('#add-go').tap()
    page.locator('#add-source').wait_for(state='visible')
    assert 'Von welchem Dienst' in page.locator('#add-found').inner_text()
    page.select_option('#add-source', 'nextcloud')
    assert page.locator('#add-pass-wrap').is_visible()       # Nextcloud shares can have one
    assert not ph.problems, ph.problems


def test_dark_look_is_a_choice_that_stays(frame, phone):
    ph = phone('de-DE')
    page = ph.open(frame.url('/remote'))
    open_section(page, 'more')
    page.get_by_role('button', name='Dunkel').tap()
    assert page.evaluate('() => getComputedStyle(document.body).backgroundColor') == 'rgb(17, 17, 17)'
    page.reload()
    assert page.evaluate('() => getComputedStyle(document.body).backgroundColor') == 'rgb(17, 17, 17)'
    check_clean(ph, 'settings-dark')


class _FullCardSyncer:
    def get_status(self):
        return {'running': False, 'phase': 'idle', 'h_photos': 5, 'v_photos': 0,
                'album_errors': [], 'card_full': True, 'free_mb': 120,
                'videos_waiting': 3}


@pytest.mark.parametrize('locale', ['de-DE', 'en-US'])
def test_a_full_card_and_waiting_videos_are_said_on_the_phone(tmp_path, phone, locale):
    """A full card showed only "no new pictures" (13 Dec 2026)."""
    f = start_frame(tmp_path, extra={'energy_save': {'method': 'ddcci'}})
    f.app.syncer = _FullCardSyncer()
    try:
        ph = phone(locale)
        page = ph.open(f.url('/remote'))
        full = 'Speicherkarte ist voll' if locale == 'de-DE' else 'memory card is full'
        page.wait_for_function("t => document.getElementById('status-bar').textContent.includes(t)",
                               arg=full)
        open_section(page, 'pictures')
        assert full in page.inner_text('#note-card-full')
        videos = page.inner_text('#note-videos')
        assert videos.startswith('3 ')
        # No sleep schedule on this frame: the note says how they come.
        assert ('Nachts ausschalten' if locale == 'de-DE' else 'Switch off at night') in videos
        check_clean(ph, 'settings-card-full-' + locale[:2])
    finally:
        f.stop()


# --- the wizard's album step -------------------------------------------------
# Tapping "Fotoalben hinzufügen" opened the settings page in a new tab, in a
# different look and with the albums folded away (Dec 2026). Now the album is
# added inside the wizard.

def test_the_wizard_adds_an_album_itself(tmp_path, phone):
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        # The test browser is on 127.0.0.1, where the wizard thinks it is the
        # panel itself; a phone has the frame's LAN address.
        page.evaluate('onPanel = false; showStep(5)')
        assert page.locator('#albums-next-btn').is_disabled()
        assert not page.locator('a[target=_blank]').count(), 'no new tab any more'
        page.locator('#album-add').tap()
        page.fill('#add-url', 'https://www.icloud.com/sharedalbum/de-de/#B0aBcDeFgHiJkL')
        page.locator('#add-go').tap()
        page.wait_for_function("() => document.getElementById('add-found').textContent.includes('iCloud')")
        check_clean(ph, 'wizard-album-add')
        page.locator('#add-go').tap()
        deadline = time.time() + 5
        def saved():
            return (f.config().get('icloud') or {}).get('share_urls')
        while time.time() < deadline and not saved():
            time.sleep(0.05)
        assert saved() == ['https://www.icloud.com/sharedalbum/de-de/#B0aBcDeFgHiJkL']
        page.wait_for_function("() => !document.getElementById('albums-next-btn').disabled")
        assert 'iCloud' in page.locator('#album-list').inner_text()
        check_clean(ph, 'wizard-albums')
    finally:
        f.stop()


def test_adding_in_the_wizard_keeps_the_albums_already_there(tmp_path, phone):
    f = start_frame(tmp_path, setup_complete=False, extra={'synology': {
        'share_urls': ['https://nas.example/mo/sharing/old'], 'share_passphrases': ['geheim']}})
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        # The test browser is on 127.0.0.1, where the wizard thinks it is the
        # panel itself; a phone has the frame's LAN address.
        page.evaluate('onPanel = false; showStep(5)')
        page.wait_for_function("() => document.getElementById('album-list').textContent.includes('Synology')")
        page.locator('#album-add').tap()
        page.fill('#add-url', 'https://nas.example/mo/sharing/new')
        page.locator('#add-go').tap()
        page.locator('#add-go').wait_for(state='visible')
        page.wait_for_function("() => document.getElementById('add-go').textContent === 'Hinzufügen'")
        if page.locator('#add-source').is_visible():
            page.select_option('#add-source', 'synology')
        page.fill('#add-pass', 'neu')
        page.locator('#add-go').tap()
        deadline = time.time() + 5
        while time.time() < deadline and len((f.config().get('synology') or {}).get('share_urls', [])) < 2:
            time.sleep(0.05)
        syn = f.config()['synology']
        assert syn['share_urls'] == ['https://nas.example/mo/sharing/old',
                                     'https://nas.example/mo/sharing/new']
        assert syn['share_passphrases'] == ['geheim', 'neu']
    finally:
        f.stop()


def test_the_settings_page_opens_at_the_album_form(frame, phone):
    """The frame's own setup shows a QR code to /remote#albums."""
    ph = phone('de-DE')
    page = ph.open(frame.url('/remote') + '#albums')
    page.wait_for_function("() => document.getElementById('sec-albums').open")
    page.locator('#add-url').wait_for(state='visible')
    check_clean(ph, 'settings-albums-deeplink')


def test_the_wizard_interval_reaches_the_frame(tmp_path, phone):
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        page.evaluate('showStep(3)')
        page.select_option('#wiz-interval', '15')
        check_clean(ph, 'wizard-settings')
        page.evaluate('saveFrameSettings()')
        deadline = time.time() + 5
        while time.time() < deadline and (f.config().get('slideshow') or {}).get('interval') != 15:
            time.sleep(0.05)
        assert f.config()['slideshow']['interval'] == 15
    finally:
        f.stop()


def test_the_wizard_summary_names_the_wifi_it_is_on(tmp_path, phone):
    """It said "WLAN: Nicht konfiguriert" to everyone (Dec 2026): the flag it
    read belonged to a Wi-Fi step the wizard no longer has."""
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        page.evaluate('showStep(6)')
        page.wait_for_function("() => document.getElementById('sum-wifi').textContent === 'TestNet'")
    finally:
        f.stop()


def test_the_wizard_recommends_a_new_ssh_password(tmp_path, phone, monkeypatch):
    """SSH is on with the public password; the last step offers a new one."""
    from frame import routes
    helper = tmp_path / 'helper'
    helper.write_text('#!/bin/sh\ncat > /dev/null\n')
    helper.chmod(0o755)
    monkeypatch.setattr(routes.PhotoFrameHandler, 'SSH_PASSWORD_HELPER', str(helper))
    real_run = routes.subprocess.run
    monkeypatch.setattr(routes.subprocess, 'run', lambda cmd, *a, **k: real_run(
        [str(helper)] if cmd == ['sudo', '-n', '/usr/local/sbin/mimir-ssh-password']
        else cmd, *a, **k))
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        page.evaluate('onPanel = false; showStep(6)')
        page.wait_for_selector('#ssh-box', state='visible')
        assert 'photoframe' in page.inner_text('#ssh-hint')
        page.fill('#ssh-pw1', 'Sonnenblume 42')
        page.fill('#ssh-pw2', 'Sonnenblume 43')
        page.locator('#ssh-go').tap()
        assert 'nicht gleich' in page.inner_text('#ssh-msg')
        page.fill('#ssh-pw2', 'Sonnenblume 42')
        page.locator('#ssh-go').tap()
        page.wait_for_function("() => document.getElementById('ssh-msg').textContent.includes('geändert')")
        assert not page.is_visible('#ssh-form')
        assert f.config()['ssh']['password_changed'] is True
    finally:
        f.stop()


def test_without_the_ssh_helper_neither_page_offers_it(tmp_path, phone, monkeypatch):
    from frame import routes
    monkeypatch.setattr(routes.PhotoFrameHandler, 'SSH_PASSWORD_HELPER',
                        str(tmp_path / 'missing'))
    f = start_frame(tmp_path, setup_complete=False)
    try:
        ph = phone('de-DE')
        page = ph.open(f.url('/'))
        page.evaluate("setLanguage('de')")
        page.wait_for_selector('.step.active:not(#step-1)')
        page.evaluate('onPanel = false; showStep(6)')
        page.wait_for_timeout(800)
        assert not page.is_visible('#ssh-box')
        page = ph.open(f.url('/remote'))
        page.wait_for_timeout(800)
        assert page.locator('#ssh-sec').get_attribute('hidden') is not None
    finally:
        f.stop()


@pytest.mark.parametrize('dbm,quality,hint', [(-64, 'good', False), (-79, 'weak', True)])
def test_the_wizard_says_how_well_the_frame_hears_its_wifi(tmp_path, phone, dbm, quality, hint):
    """A setup once failed at a spot with poor reception, and nobody could
    tell. The wizard shows the frame's own reception all the way through."""
    f = start_frame(tmp_path, setup_complete=False)
    try:
        f.app.wifi_manager.signal_dbm = dbm
        ph = phone()
        page = ph.open(f.url('/'))
        page.wait_for_function("() => document.getElementById('rx').style.display === 'block'")
        assert page.evaluate("() => document.getElementById('rx').className") == 'rx ' + quality
        text = page.inner_text('#rx')
        # (the wizard may switch to the frame's language meanwhile)
        assert re.search(r'^(WLAN am Rahmen|Wi-Fi at the frame): ', text)
        assert '%d dBm' % dbm in text
        assert page.locator('#rx-hint').is_visible() == hint
        check_clean(ph, 'wizard-reception-%s' % quality)
    finally:
        f.stop()


def test_the_hotspot_page_warns_before_joining_a_weak_network(tmp_path, phone):
    f = start_frame(tmp_path, setup_complete=False, wifi_mode='hotspot')
    try:
        f.app.wifi_manager.networks.append({'ssid': 'FarAway', 'signal': 38,
                                            'security': 'WPA2', 'secured': True})
        ph = phone()
        page = ph.open(f.url('/', token=False))
        assert page.locator('#rx').count() == 0 or not page.locator('#rx').is_visible()
        page.locator('.network-card', has_text='TestNet').tap()
        assert page.locator('.weak-hint').count() == 0           # 80 %: fine
        page.locator('[data-act="cancel"]').tap()
        page.locator('.network-card', has_text='FarAway').tap()
        assert 'Schwaches Signal an diesem Platz (38 %)' in page.inner_text('.weak-hint')
        check_clean(ph, 'wifi-setup-weak')
    finally:
        f.stop()
