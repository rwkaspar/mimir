"""A small map for the photo caption: the outline of the country a picture
was taken in, with a dot where.

Outlines: frame/data/countries.json.gz (Natural Earth 1:50m, simplified —
built by scripts/build_country_shapes.py). Everything runs on the frame; no
coordinates leave it.
"""
import array
import gzip
import json
import logging
import math
import os

logger = logging.getLogger(__name__)

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data',
                    'countries.json.gz')

_countries = None        # [(name_de, name_en, [(bbox, [(x, y), ...]), ...])]


class _Ring:
    """An outline as one flat array of doubles: about 1 MB for the world,
    where tuples of floats took ten times that in the slideshow process."""
    __slots__ = ('a',)

    def __init__(self, a):
        self.a = a

    def __len__(self):
        return len(self.a) // 2

    def __getitem__(self, i):
        if i < 0:
            i += len(self)
        return self.a[2 * i], self.a[2 * i + 1]

    def __iter__(self):
        a = self.a
        for i in range(0, len(a) - 1, 2):
            yield a[i], a[i + 1]


def _load():
    global _countries
    if _countries is None:
        out = []
        try:
            with gzip.open(DATA, 'rb') as f:
                data = json.load(f)
            sc = float(data['scale'])
            for c in data['countries']:
                parts = []
                for flat in c['p']:
                    pts = _Ring(array.array('d', (v / sc for v in flat)))
                    xs, ys = pts.a[0::2], pts.a[1::2]
                    parts.append(((min(xs), min(ys), max(xs), max(ys)), pts))
                out.append((c.get('de') or c.get('en'), c.get('en'), parts))
        except Exception as e:
            logger.warning('country outlines unavailable: %s', e)
        _countries = out
    return _countries


def _inside(x, y, pts):
    hit = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            hit = not hit
        j = i
    return hit


def _area(b):
    return (b[2] - b[0]) * (b[3] - b[1])


def locate(lat, lon):
    """(country, index of the part the point lies in) or None.

    The smallest containing part wins (Lesotho inside South Africa, the
    Vatican inside Rome). A point just off the coast (harbour, beach,
    simplified outline, small islands the outlines leave out, such as
    Heligoland) takes the country whose outline is nearest within about
    50 km."""
    if lat is None or lon is None:
        return None
    best = None
    for c in _load():
        for k, (b, pts) in enumerate(c[2]):
            if b[0] <= lon <= b[2] and b[1] <= lat <= b[3] and _inside(lon, lat, pts):
                if best is None or _area(b) < _area(best[0][2][best[1]][0]):
                    best = (c, k)
    if best:
        return best
    near, near_d = None, 0.5
    for c in _load():
        for k, (b, pts) in enumerate(c[2]):
            if not (b[0] - near_d <= lon <= b[2] + near_d
                    and b[1] - near_d <= lat <= b[3] + near_d):
                continue
            for x, y in pts:
                d = math.hypot((x - lon) * math.cos(math.radians(lat)), y - lat)
                if d < near_d:
                    near, near_d = (c, k), d
    return near


def _shape(country, k):
    """The parts to draw: the mainland, the part the point is in, and the
    parts close to those (islands off the coast) — not overseas territories
    half a world away (French Guiana for a photo in Paris, Alaska for one in
    New York). A part counts as close when its middle lies in the box around
    mainland and point part, widened by a quarter."""
    parts = country[2]
    main = max(parts, key=lambda p: _area(p[0]))[0]
    here = parts[k][0]
    b = (min(main[0], here[0]), min(main[1], here[1]),
         max(main[2], here[2]), max(main[3], here[3]))
    m = max(0.5, 0.25 * max(b[2] - b[0], b[3] - b[1]))
    box = (b[0] - m, b[1] - m, b[2] + m, b[3] + m)
    keep = []
    for pb, pts in parts:
        cx, cy = (pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0
        if pb is here or pb is main or (
                box[0] <= cx <= box[2] and box[1] <= cy <= box[3]
                # Tiny specks only add noise.
                and _area(pb) > 0.005 * _area(main)):
            keep.append(pts)
    return keep


def render(lat, lon, height, max_width=None):
    """RGBA image `height` pixels tall (narrower or wider to the country's
    shape, at most `max_width`), or None when the place is in no country."""
    hit = locate(lat, lon)
    if not hit:
        return None
    from PIL import Image, ImageDraw
    rings = _shape(*hit)
    xs = [p[0] for r in rings for p in r] + [lon]     # the dot is always inside
    ys = [p[1] for r in rings for p in r] + [lat]
    lat0 = (min(ys) + max(ys)) / 2.0
    kx = math.cos(math.radians(max(-80.0, min(80.0, lat0))))
    x0, x1 = min(xs) * kx, max(xs) * kx
    y0, y1 = min(ys), max(ys)
    w_deg, h_deg = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    max_width = max_width or int(height * 1.8)
    pad = max(3, int(height * 0.06))
    scale = min((height - 2 * pad) / h_deg, (max_width - 2 * pad) / w_deg)
    W = int(w_deg * scale) + 2 * pad
    H = int(h_deg * scale) + 2 * pad
    ss = 3                                     # supersampling for smooth edges
    big = Image.new('RGBA', (W * ss, H * ss), (0, 0, 0, 0))
    shadow = Image.new('RGBA', big.size, (0, 0, 0, 0))
    d, sd = ImageDraw.Draw(big), ImageDraw.Draw(shadow)

    def xy(x, y):
        return ((pad + (x * kx - x0) * scale) * ss, (pad + (y1 - y) * scale) * ss)

    line = max(ss, int(height * 0.018 * ss))
    for r in rings:
        poly = [xy(x, y) for x, y in r]
        sd.polygon([(px + ss * 2, py + ss * 2) for px, py in poly], fill=(0, 0, 0, 90))
        d.polygon(poly, fill=(255, 255, 255, 95), outline=(255, 255, 255, 235),
                  width=line)
    px, py = xy(lon, lat)
    rad = max(4, height * 0.065) * ss
    ring = max(2, height * 0.022) * ss
    sd.ellipse((px - rad - ring + 2 * ss, py - rad - ring + 2 * ss,
                px + rad + ring + 2 * ss, py + rad + ring + 2 * ss), fill=(0, 0, 0, 110))
    d.ellipse((px - rad - ring, py - rad - ring, px + rad + ring, py + rad + ring),
              fill=(255, 255, 255, 255))
    d.ellipse((px - rad, py - rad, px + rad, py + rad), fill=(232, 72, 52, 255))
    out = Image.alpha_composite(shadow, big)
    return out.resize((W, H), Image.LANCZOS)


# How people call a country in a caption, where the official name is stiff.
_EVERYDAY = {
    'Volksrepublik China': 'China',
    'United States of America': 'United States',
}

# Shorter still, for when the name does not fit next to a large clock.
_SHORT = {
    'Vereinigte Staaten': 'USA',
    'United States': 'USA',
    'Vereinigtes Königreich': 'Großbritannien',
    'Vereinigte Arabische Emirate': 'VAE',
    'United Arab Emirates': 'UAE',
    'Dominikanische Republik': 'Dom. Republik',
    'Bosnien und Herzegowina': 'Bosnien',
    'Bosnia and Herz.': 'Bosnia',
    'Demokratische Republik Kongo': 'DR Kongo',
    'Zentralafrikanische Republik': 'ZAR',
    'Türkische Republik Nordzypern': 'Nordzypern',
    'Föderierte Staaten von Mikronesien': 'Mikronesien',
    'St. Vincent und die Grenadinen': 'St. Vincent',
    'Amerikanische Jungferninseln': 'Jungferninseln',
    'Britische Jungferninseln': 'Jungferninseln',
    'Trinidad und Tobago': 'Trinidad',
    'Trinidad and Tobago': 'Trinidad',
    'Papua New Guinea': 'Papua NG',
}


def country_name(lat, lon, lang='de'):
    hit = locate(lat, lon)
    if not hit:
        return ''
    name = hit[0][0] if lang == 'de' else hit[0][1]
    return _EVERYDAY.get(name, name)


def short_name(name):
    """A shorter form of a country's name ('USA'), or the name itself."""
    return _SHORT.get(name, name)
