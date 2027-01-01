"""Town names for places the albums give only as GPS (Google, clips).

Synology and Immich name the town themselves; Google's shared albums and the
phones' clips carry only the coordinates. The frame asks OpenStreetMap's
Nominatim for the town, and only ever in a rounded form:

- the position is rounded to a grid of 0.01° (about 1 km) before it leaves
  the frame, so OpenStreetMap learns the quarter, never the house;
- each grid cell is asked once and remembered for good (table `places`), so a
  thousand photos from home are one question, not a thousand;
- at most one question a second (Nominatim's rule), a run stops at the first
  failure and tries again at the next sync;
- the frame names itself only as "mimir" with the project's address;
- the owner can turn it off (photo_info.osm in the settings).
"""

import logging
import time

import requests

logger = logging.getLogger(__name__)

URL = 'https://nominatim.openstreetmap.org/reverse'
USER_AGENT = 'mimir-photo-frame/1.0 (+https://github.com/rwkaspar/mimir)'
GRID = 2                 # decimals kept: 0.01° ≈ 1.1 km
SPACING_S = 1.1          # Nominatim: no more than one request a second
PER_RUN = 300            # questions at most per sync
TIMEOUT_S = 15

# Nominatim's address keys from the town down to the thing nearest a town.
_TOWN_KEYS = ('city', 'town', 'village', 'municipality', 'hamlet',
              'suburb', 'county')


def cell_of(lat, lon):
    """The grid cell a position falls in, as the text key of `places`."""
    return '%.*f,%.*f' % (GRID, round(lat, GRID), GRID, round(lon, GRID))


def place_from(data):
    """'Town, Country' (or 'Country', or '') from a Nominatim answer."""
    addr = (data or {}).get('address') or {}
    town = next((addr[k] for k in _TOWN_KEYS if addr.get(k)), '')
    country = addr.get('country') or ''
    return ', '.join(p for p in (town, country) if p)


def lookup(cell, lang='de', session=None):
    """The place name of a grid cell: a name, '' when OpenStreetMap knows no
    place there (the sea), None when it could not be asked now."""
    lat, lon = (float(x) for x in cell.split(','))
    try:
        r = (session or requests).get(URL, params={
            'format': 'jsonv2', 'lat': '%.*f' % (GRID, lat),
            'lon': '%.*f' % (GRID, lon), 'zoom': 10, 'addressdetails': 1,
            'accept-language': lang or 'de',
        }, headers={'User-Agent': USER_AGENT}, timeout=TIMEOUT_S)
    except requests.RequestException as e:
        logger.info('Place names: OpenStreetMap not reachable (%s)', type(e).__name__)
        return None
    if r.status_code != 200:
        logger.info('Place names: OpenStreetMap answered %d', r.status_code)
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if data.get('error'):           # "Unable to geocode": nothing there
        return ''
    return place_from(data)


def fill_place_names(db, lang='de', stop=None, session=None,
                     per_run=PER_RUN, sleep=time.sleep):
    """Give every picture with GPS but no town the town of its grid cell.
    Returns (pictures named, questions asked)."""
    cells = db.cells_without_place()
    if not cells:
        return 0, 0
    known = db.known_places(cells)
    asked = 0
    for cell in cells:
        if cell in known:
            continue
        if asked >= per_run or (stop is not None and stop.is_set()):
            break
        if asked:
            sleep(SPACING_S)
        place = lookup(cell, lang, session)
        asked += 1
        if place is None:
            break                   # offline or refused: the rest next time
        db.remember_place(cell, place)
        known[cell] = place
    named = db.name_places({c: p for c, p in known.items() if p})
    if named or asked:
        logger.info('Place names: %d picture(s) named, %d place(s) asked at '
                    'OpenStreetMap', named, asked)
    return named, asked
