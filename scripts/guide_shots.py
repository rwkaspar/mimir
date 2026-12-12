#!/usr/bin/env python3
"""Pictures for the setup guide in the README (docs/guide/).

Everything is drawn by the real code: the frame's screens by the same
functions the frame uses, the phone pages in a real mobile browser against
the real server (the test harness). Re-run after a change to a screen or
page, then look at the pictures:

    docker run --rm -v "$PWD":/repo mimir-test-full python scripts/guide_shots.py

(the image scripts/test.sh builds; it has Chromium, ffmpeg and the fonts).
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / 'tests'))
OUT = REPO / 'docs' / 'guide'

PANEL = (1920, 1200)            # a 10-14" HDMI panel, landscape
FRAME_W = 960                   # frame screens are saved at half size
PHONE_DPR = 2


def qr(text):
    import segno
    return [[int(bool(c)) for c in row] for row in segno.make(text, error='L').matrix]


def save_screen(img, name, jpeg=False):
    """A frame screen, as on the panel, with a thin bezel so it reads as a
    screen on GitHub's white and dark pages alike."""
    from PIL import Image
    small = img.convert('RGB').resize((FRAME_W, FRAME_W * img.height // img.width),
                                      Image.LANCZOS)
    b = 14
    out = Image.new('RGB', (small.width + 2 * b, small.height + 2 * b), (28, 28, 30))
    out.paste(small, (b, b))
    if jpeg:                     # a photo: a PNG would be 1 MB
        out.save(OUT / (name + '.jpg'), quality=86, optimize=True)
    else:
        out.save(OUT / (name + '.png'), optimize=True)
    print('wrote', name)


def frame_screens():
    from PIL import Image
    from frame import setup_screen

    # 1. Power on: the boot logo.
    anim = REPO / 'imaging' / 'plymouth' / 'photoframe' / 'anim' / 'horizontal'
    last = sorted(anim.glob('f*.png'), key=lambda p: int(p.stem[1:]))[-1]
    logo = Image.open(last).convert('RGBA')
    boot = Image.new('RGB', PANEL, (0, 0, 0))
    boot.paste(logo, ((PANEL[0] - logo.width) // 2, (PANEL[1] - logo.height) // 2), logo)
    save_screen(boot, '01-boot')

    # 2. No Wi-Fi yet: join the frame's own network.
    img, _ = setup_screen.render(PANEL, 'wifi', qr(setup_screen.wifi_qr_payload(
        'mimir-Setup', 'photoframe')), lang='en', touch=True)
    save_screen(img, '02-frame-wifi')

    # 3. On the home Wi-Fi: open the setup on the phone.
    img, _ = setup_screen.render(
        PANEL, 'phone', qr('http://192.168.1.50:8080/wizard?token=example'),
        {'ssid': 'Home'}, lang='en', touch=True)
    save_screen(img, '04-frame-phone')

    # 4. Done: a picture with the clock and where it was taken.
    from frame.slideshow import NativeSlideshow, Caption
    tmp = Path(tempfile.mkdtemp())
    (tmp / 'c.yaml').write_text(
        'frame: {orientation: horizontal, language: en}\n'
        'clock: {enabled: true, position: br, size: m}\n')
    s = NativeSlideshow(str(tmp), str(tmp / 'c.yaml'))
    s.fb_w, s.fb_h, s.fb_bpp = PANEL[0], PANEL[1], 16
    photo = Image.open(REPO / 'viewer' / 'defaults' / 'horizontal' / 'default_lake.jpg')
    photo = photo.convert('RGB').resize(PANEL, Image.LANCZOS)
    s._clock_lines = lambda cfg: ['10:30', 'Sun, 14 Jul']
    s._draw_clock(photo, s._clock_cfg())
    # The sample photo is the Lago di Braies in South Tyrol.
    s._draw_caption(photo, Caption('12 July 2024', 46.694, 12.085, 'Braies', 'IT'),
                    s._clock_cfg())
    save_screen(photo, '08-slideshow', jpeg=True)
    shutil.rmtree(tmp, ignore_errors=True)


def phone_pages():
    from playwright.sync_api import sync_playwright
    from harness import start_frame

    def shoot(page, name, jpeg=False):
        """The phone screen, without the empty page below the content."""
        from PIL import Image, ImageChops
        path = OUT / (name + '.png')
        page.screenshot(path=str(path))
        im = Image.open(path).convert('RGB')
        bg = Image.new('RGB', im.size, im.getpixel((im.width - 2, im.height - 2)))
        box = ImageChops.difference(im, bg).getbbox()
        if box:
            bottom = min(im.height, box[3] + 32 * PHONE_DPR)
            im = im.crop((0, 0, im.width, max(bottom, im.width)))
        if jpeg:                 # mostly photos: much smaller as JPEG
            path.unlink()
            im.save(path.with_suffix('.jpg'), quality=86, optimize=True)
        else:
            im.save(path, optimize=True)
        print('wrote', name)

    with sync_playwright() as p:
        browser = p.chromium.launch()
        device = dict(p.devices['Pixel 7'], device_scale_factor=PHONE_DPR)

        def tab():
            ctx = browser.new_context(**device, locale='en-US')
            return ctx, ctx.new_page()

        # The frame's Wi-Fi page, as a phone meets it on the setup hotspot.
        root = Path(tempfile.mkdtemp())
        f = start_frame(root, setup_complete=False, wifi_mode='hotspot')
        try:
            ctx, page = tab()
            page.goto(f.url('/', token=False), wait_until='networkidle')
            shoot(page, '03-phone-wifi')
            ctx.close()
        finally:
            f.stop()

        # The setup wizard of the HDMI image (it knows its display).
        root = Path(tempfile.mkdtemp())
        f = start_frame(root, setup_complete=False,
                        extra={'display_confirmed': False, 'variant_fixed': True})
        try:
            ctx, page = tab()
            page.goto(f.url('/'), wait_until='networkidle')
            shoot(page, '05-wizard-language')
            page.evaluate("setLanguage('en')")
            page.wait_for_selector('#step-2.active')
            shoot(page, '06-wizard-orientation')
            ctx.close()
        finally:
            f.stop()

        # Adding an album: paste the share link, mimir knows the service.
        root = Path(tempfile.mkdtemp())
        f = start_frame(root)
        try:
            ctx, page = tab()
            page.goto(f.url('/remote'), wait_until='networkidle')
            page.wait_for_function("() => document.getElementById('sec-albums').open")
            page.locator('#album-add').tap()
            page.fill('#add-url', 'https://photos.app.goo.gl/AbCdEf0123456789')
            page.locator('#add-go').tap()
            page.wait_for_function(
                "() => document.getElementById('add-found').textContent.trim().length > 0")
            shoot(page, '07-phone-album')
            ctx.close()
        finally:
            f.stop()

        # Later: the settings on the phone, and choosing pictures.
        root = Path(tempfile.mkdtemp())
        f = start_frame(root, photos=0, videos=0)
        d = Path(f.photos_dir) / 'horizontal'
        for i, src in enumerate(sorted((REPO / 'viewer' / 'defaults' / 'horizontal').glob('*.jpg')) * 2):
            shutil.copy(src, d / ('gph_%02d_%s' % (i, src.name)))
        try:
            ctx, page = tab()
            page.goto(f.url('/remote'), wait_until='networkidle')
            page.locator('#sec-display > summary').tap()
            page.wait_for_timeout(300)
            shoot(page, '09-phone-settings')
            page.goto(f.url('/library'), wait_until='networkidle')
            page.wait_for_function(
                "() => { const i = [...document.querySelectorAll('.cell img')];"
                " return i.length && i.every(x => x.complete && x.naturalWidth); }",
                timeout=30000)
            shoot(page, '10-phone-pictures', jpeg=True)
            ctx.close()
        finally:
            f.stop()
        browser.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    frame_screens()
    phone_pages()


if __name__ == '__main__':
    main()
