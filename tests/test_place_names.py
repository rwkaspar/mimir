"""Town names from OpenStreetMap where the albums give only GPS (Google,
phone clips): rounded to about 1 km before anything leaves the frame, each
spot asked once, never over a town the album gave. No network."""
import threading

from frame import geocode
from frame.database import PhotoDatabase


class Answer:
    def __init__(self, status=200, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class OSM:
    """Stands in for requests: records what the frame asks."""

    def __init__(self, answers=None, status=200):
        self.asked, self.answers, self.status = [], answers or {}, status

    def get(self, url, params=None, headers=None, timeout=None):
        self.asked.append((url, dict(params), dict(headers)))
        cell = '%s,%s' % (params['lat'], params['lon'])
        if self.status != 200:
            return Answer(self.status)
        if cell not in self.answers:
            return Answer(200, {'error': 'Unable to geocode'})
        return Answer(200, {'address': self.answers[cell]})


def photo_db(tmp_path, items):
    db = PhotoDatabase(str(tmp_path / 'p.db'))
    db.update_items(items, remove_stale=False)
    for it in items:
        db.mark_processed(it['id'], None, it['id'] + '.jpg')
    return db


def place(db, item_id):
    return db.conn.execute('SELECT place FROM photos WHERE item_id = ?',
                           (item_id,)).fetchone()[0]


def test_the_answer_becomes_town_and_country():
    assert geocode.place_from({'address': {'village': 'Pfofeld', 'county': 'Landkreis',
                                           'country': 'Deutschland'}}) == 'Pfofeld, Deutschland'
    assert geocode.place_from({'address': {'city': 'Lisboa', 'country': 'Portugal'}}) == 'Lisboa, Portugal'
    assert geocode.place_from({'address': {'country': 'Island'}}) == 'Island'
    assert geocode.place_from({}) == ''
    assert geocode.cell_of(49.12345, 10.86789) == '49.12,10.87'
    assert geocode.cell_of(-33.851, -70.649) == '-33.85,-70.65'


def test_only_a_rounded_spot_leaves_the_frame_and_the_frame_says_who_it_is():
    osm = OSM({'49.12,10.87': {'village': 'Pfofeld', 'country': 'Deutschland'}})
    assert geocode.lookup(geocode.cell_of(49.123456, 10.867891), 'de', osm) == 'Pfofeld, Deutschland'
    url, params, headers = osm.asked[0]
    assert url.startswith('https://nominatim.openstreetmap.org/')
    assert (params['lat'], params['lon']) == ('49.12', '10.87')      # not the house
    assert params['accept-language'] == 'de'
    assert headers['User-Agent'].startswith('mimir')
    assert '@' not in headers['User-Agent']                          # no person in it
    # nothing there (the sea) is an answer; a refusal is not
    assert geocode.lookup('0.50,-30.00', 'de', osm) == ''
    assert geocode.lookup('49.12,10.87', 'de', OSM(status=429)) is None


def test_a_thousand_photos_from_one_place_are_one_question(tmp_path):
    items = [{'id': 'gph_%d' % i, 'filename': '%d.jpg' % i, 'media_type': 'photo',
              'lat': 49.121 + i * 1e-6, 'lon': 10.871} for i in range(50)]
    items += [{'id': 'gph_far', 'filename': 'f.jpg', 'media_type': 'photo',
               'lat': 38.7223, 'lon': -9.1393},
              # the album named this one: its town stays
              {'id': 'syn_1', 'filename': 's.jpg', 'media_type': 'photo',
               'lat': 49.121, 'lon': 10.871, 'place': 'Absberg, Deutschland'}]
    db = photo_db(tmp_path, items)
    osm = OSM({'49.12,10.87': {'village': 'Pfofeld', 'country': 'Deutschland'},
               '38.72,-9.14': {'city': 'Lissabon', 'country': 'Portugal'}})
    slept = []
    named, asked = geocode.fill_place_names(db, 'de', threading.Event(), osm,
                                            sleep=slept.append)
    assert (named, asked) == (51, 2)
    assert slept == [geocode.SPACING_S]                  # one a second at most
    assert place(db, 'gph_7') == 'Pfofeld, Deutschland'
    assert place(db, 'gph_far') == 'Lissabon, Portugal'
    assert place(db, 'syn_1') == 'Absberg, Deutschland'

    # a new photo from a known spot: named from memory, nobody asked
    db.update_items([{'id': 'gph_new', 'filename': 'n.jpg', 'media_type': 'photo',
                      'lat': 49.1199, 'lon': 10.8702}], remove_stale=False)
    again = OSM()
    assert geocode.fill_place_names(db, 'de', None, again, sleep=slept.append) == (1, 0)
    assert again.asked == []
    assert place(db, 'gph_new') == 'Pfofeld, Deutschland'


def test_a_spot_without_a_town_is_not_asked_again_but_a_refusal_is(tmp_path):
    db = photo_db(tmp_path, [
        {'id': 'gph_sea', 'filename': 'a.jpg', 'media_type': 'photo', 'lat': 0.5, 'lon': -30.0},
        {'id': 'gph_b', 'filename': 'b.jpg', 'media_type': 'photo', 'lat': 49.121, 'lon': 10.871}])
    refused = OSM(status=429)
    assert geocode.fill_place_names(db, 'de', None, refused, sleep=lambda s: None) == (0, 1)
    assert len(refused.asked) == 1                       # stopped at the refusal
    osm = OSM({'49.12,10.87': {'village': 'Pfofeld', 'country': 'Deutschland'}})
    geocode.fill_place_names(db, 'de', None, osm, sleep=lambda s: None)
    assert len(osm.asked) == 2 and place(db, 'gph_b') == 'Pfofeld, Deutschland'
    later = OSM()
    geocode.fill_place_names(db, 'de', None, later, sleep=lambda s: None)
    assert later.asked == []                             # the sea is remembered too


def _syncer(config):
    from frame.sync import PhotoSyncer
    s = PhotoSyncer.__new__(PhotoSyncer)
    s._stop_event = threading.Event()
    s._config = config
    return s


def test_clips_give_their_own_position_and_the_owner_can_turn_it_off(tmp_path, monkeypatch):
    from frame import sync
    (tmp_path / 'vertical').mkdir()
    (tmp_path / 'vertical' / 'clip.mp4').write_bytes(b'x')
    db = PhotoDatabase(str(tmp_path / 'p.db'))
    db.update_items([{'id': 'syn_v', 'filename': 'c.mp4', 'media_type': 'video'}],
                    remove_stale=False)
    db.mark_processed('syn_v', None, 'clip.mp4')
    monkeypatch.setattr(sync, 'file_location', lambda p: (49.1204, 10.8637))
    calls = []
    monkeypatch.setattr(sync, 'fill_place_names', lambda *a, **k: calls.append(a))

    _syncer({'photo_info': {'place': True, 'osm': False}})._name_places(db, tmp_path)
    lat, lon = db.conn.execute("SELECT lat, lon FROM photos WHERE item_id='syn_v'").fetchone()
    assert (lat, lon) == (49.1204, 10.8637)              # read once from the file
    assert db.videos_unchecked() == []
    assert calls == []                                   # switched off: nobody asked
    _syncer({'photo_info': {'place': False}})._name_places(db, tmp_path)
    assert calls == []                                   # no place caption: no need
    _syncer({'photo_info': {'place': True}, 'frame': {'language': 'en'}})._name_places(db, tmp_path)
    assert len(calls) == 1 and calls[0][1] == 'en'       # on by default
