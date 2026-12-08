#!/usr/bin/env python3
"""Build frame/data/countries.json.gz — the simplified country outlines the
slideshow draws in a photo's caption (the country with a dot where the
picture was taken).

Source: Natural Earth, Admin 0 – Countries, 1:50m (public domain),
https://www.naturalearthdata.com — as GeoJSON from
https://github.com/nvkelso/natural-earth-vector (geojson/ne_50m_admin_0_countries.geojson).

    python3 scripts/build_country_shapes.py ne_50m_admin_0_countries.geojson

Only outer rings are kept (holes such as Lesotho inside South Africa are
handled by picking the smallest country that contains a point). Coordinates
are simplified (Douglas–Peucker) and stored as integers in 1/1000 degree:
the outline is drawn about 150 pixels tall, far coarser than that.
"""
import gzip
import json
import os
import sys

SCALE = 1000         # 1/1000 degree (about 100 m): tiny states need it
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'frame',
                   'data', 'countries.json.gz')


def _dist(p, a, b):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
    return ((x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2) ** 0.5


def simplify(pts, tol):
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        best, idx = 0.0, None
        for i in range(a + 1, b):
            d = _dist(pts[i], pts[a], pts[b])
            if d > best:
                best, idx = d, i
        if idx is not None and best > tol:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(pts, keep) if k]


def rings(geom):
    if geom['type'] == 'Polygon':
        return [geom['coordinates'][0]]
    if geom['type'] == 'MultiPolygon':
        return [poly[0] for poly in geom['coordinates']]
    return []


def main(src):
    data = json.load(open(src, encoding='utf-8'))
    out = []
    for f in data['features']:
        p = f['properties']
        parts = []
        all_pts = [pt for r in rings(f['geometry']) for pt in r]
        if not all_pts:
            continue
        xs = [q[0] for q in all_pts]
        ys = [q[1] for q in all_pts]
        size = max(max(xs) - min(xs), max(ys) - min(ys))
        tol = min(0.02, size / 200.0)
        for r in rings(f['geometry']):
            s = simplify([tuple(q[:2]) for q in r], tol)
            flat, last = [], None
            for x, y in s:
                q = (int(round(x * SCALE)), int(round(y * SCALE)))
                if q != last:
                    flat += q
                    last = q
            if len(flat) >= 8:            # at least a triangle, closed
                parts.append(flat)
        if parts:
            out.append({'de': p.get('NAME_DE') or p.get('NAME'),
                        'en': p.get('NAME'),
                        'iso': p.get('ISO_A2_EH') or p.get('ISO_A2'),
                        'p': parts})
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    blob = json.dumps({'scale': SCALE, 'source': 'Natural Earth 1:50m admin 0 '
                       '(public domain)', 'countries': out},
                      separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    with gzip.open(OUT, 'wb', compresslevel=9) as g:
        g.write(blob)
    print('%d countries, %d kB' % (len(out), os.path.getsize(OUT) // 1024))


if __name__ == '__main__':
    main(sys.argv[1])
