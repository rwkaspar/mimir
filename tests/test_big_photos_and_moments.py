"""Large phone photos on a Pi Zero, and moments that never end.

- A photo was decoded at full size and turned upright (a second full-size
  copy) before it was made smaller: a 48 MP photo took about 400 MB, a
  108 MP one 860 MB, on a frame with 415 MB in all.
- Photos taken within 20 s of the one before counted as one moment, chained
  without end: a party or a timelapse became one moment.
"""
import calendar
import subprocess
import sys
from pathlib import Path

from PIL import Image

from test_moments_and_clips import _db, show

REPO = Path(__file__).resolve().parent.parent


def _big_jpeg(path, size=(8000, 6000), orientation=None):
    im = Image.new('RGB', size, (80, 120, 160))
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    im.save(path, 'JPEG', quality=85, exif=exif.tobytes())


def test_a_big_jpeg_is_decoded_small(tmp_path, monkeypatch):
    from PIL.JpegImagePlugin import JpegImageFile
    from frame import processing
    src = tmp_path / 'big.jpg'
    _big_jpeg(src)
    asked = []
    real = JpegImageFile.draft

    def spy(self, mode, size):
        asked.append(size)
        return real(self, mode, size)
    monkeypatch.setattr(JpegImageFile, 'draft', spy)
    im = Image.open(src)
    processing._shrink_early(im)
    assert asked[0] == (2560, 1920)              # what the photo is needed at
    assert im.size == (2560, 1920)


def test_the_photo_is_still_turned_upright(tmp_path):
    from PIL import ImageOps
    from frame import processing
    src = tmp_path / 'portrait.jpg'
    _big_jpeg(src, (6000, 4000), orientation=6)  # taken holding the phone upright
    im = Image.open(src)
    processing._shrink_early(im)
    assert ImageOps.exif_transpose(im).size == (1707, 2560)


def test_a_48_mp_photo_fits_in_a_zero(tmp_path):
    src = tmp_path / 'big.jpg'
    _big_jpeg(src)
    (tmp_path / 'horizontal').mkdir()
    code = (
        "import sys\n"
        "sys.path.insert(0, %r)\n"
        "from pathlib import Path\n"
        "from frame.processing import process_photo\n"
        "r = process_photo(Path(%r), Path(%r), 'x', 'big.jpg', (1920, 1200), (1200, 1920),"
        " 40, 0.6, 85, ('horizontal',))\n"
        "assert r == ('x_big.jpg', None), r\n"
        # VmHWM, not ru_maxrss: that one keeps the test process's own peak
        # across exec.
        "print([int(l.split()[1]) // 1024 for l in open('/proc/self/status')"
        " if l.startswith('VmHWM')][0])\n"
    ) % (str(REPO), str(src), str(tmp_path))
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr
    peak_mb = int(out.stdout.split()[-1])
    # Decoded whole it peaked at ~385 MB (measured); drafted ~110 MB.
    assert peak_mb < 200, peak_mb


def test_a_long_series_is_cut_into_moments_of_three_minutes(tmp_path):
    d = tmp_path / 'horizontal'
    d.mkdir()
    t0 = calendar.timegm((2025, 12, 31, 22, 0, 0))
    # A timelapse: a picture every 10 s for an hour.
    items = [('t%d' % k, 'tl_%03d.jpg' % k, 'photo', t0 + 10 * k, {}) for k in range(360)]
    _db(tmp_path, items).close()
    paths = [str(d / name) for _, name, *_ in items]
    moments = show(tmp_path)._moments(paths)
    assert 18 <= len(moments) <= 21                  # 3600 s / 180 s
    for m in moments:
        assert len(m) <= 19                          # 180 s at 10 s apart
    # A short series is still one moment.
    short = [('s%d' % k, 's_%d.jpg' % k, 'photo', t0 + 3 * k, {}) for k in range(10)]
    (tmp_path / 'state.db').unlink()
    _db(tmp_path, short).close()
    assert len(show(tmp_path)._moments([str(d / n) for _, n, *_ in short])) == 1
