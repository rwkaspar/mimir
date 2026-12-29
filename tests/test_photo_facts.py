"""When and where a picture was taken, for the caption, from sources whose
listing does not say it all: Google (date on the album page, GPS only in the
uploaded original) and Immich (both in its listing). No network."""
import io
import time

from PIL import Image

from frame import processing
from frame.clients import google_photos
from frame.clients.google_photos import GooglePhotosClient
from frame.clients.immich import ImmichClient
from frame.database import PhotoDatabase


def jpeg(taken=None, gps=None, size=(64, 48)):
    """A small JPEG with the EXIF a phone writes."""
    exif = Image.Exif()
    if taken:
        exif[0x8769] = {36867: taken}
    if gps:
        exif[0x8825] = gps
    buf = io.BytesIO()
    Image.new('RGB', size, (120, 80, 40)).save(buf, 'JPEG', exif=exif.tobytes())
    return buf.getvalue()


BERLIN = {1: 'N', 2: (52.0, 30.0, 23.78), 3: 'E', 4: (13.0, 27.0, 6.16)}
SOUTH_WEST = {1: 'S', 2: (33.0, 51.0, 0.0), 3: 'W', 4: (70.0, 39.0, 0.0)}


def test_the_file_says_when_and_where(tmp_path):
    p = tmp_path / 'a.jpg'
    p.write_bytes(jpeg('2019:05:11 11:47:49', BERLIN))
    taken, lat, lon = processing.photo_facts(p)
    assert time.gmtime(taken)[:6] == (2019, 5, 11, 11, 47, 49)   # the camera's clock
    assert abs(lat - 52.50661) < 1e-4 and abs(lon - 13.45171) < 1e-4
    # the same from only the first bytes of the file
    assert processing.photo_facts(p.read_bytes()[:65536]) == (taken, lat, lon)
    _, lat, lon = processing.photo_facts(jpeg(gps=SOUTH_WEST))
    assert lat < 0 and lon < 0
    assert processing.photo_facts(jpeg()) == (0, None, None)
    assert processing.photo_facts(b'not a picture') == (0, None, None)
    assert processing.photo_facts(jpeg(gps={1: 'N', 2: (0.0, 0.0, 0.0),
                                            3: 'E', 4: (0.0, 0.0, 0.0)}))[1] is None


PAGE = ('<script>AF_initDataCallback({key: \'ds:1\', hash: \'2\', data:[null,['
        '["AF1QipPhotoId0001",["https://lh3.googleusercontent.com/pw/AAAphoto1",3120,4160,'
        'null,null,null,null,null,null,[3120,4160,1,null,["ZUK","Z2",null,4.2,1.8,100,0.0008,null,1]],'
        '[8157556]],1557568069000,"AF1QipKeyAAAAAAAAAAAAAAAAAAA",7200000,1557570093103,["x"],[[2]],2,'
        '{"101428965":[0,"x"]}],'
        '["AF1QipVideoId0001",["https://lh3.googleusercontent.com/pw/AAAvideo1",1080,1920,'
        'null,null,null,null,null,null,[null,null,1],[3355693]],1557580692000,"AF1QipKeyBBBBBBBBBBBB",'
        '7200000,1557722121586,["x"],[[2]],2,{"76647426":[59553,null,1080,1920]}]'
        ']]});</script>')


def test_google_takes_the_date_from_the_album_page_and_asks_for_originals():
    items = GooglePhotosClient('https://photos.app.goo.gl/x')._parse_af_data(PAGE)
    photo, video = items
    assert photo['media_type'] == 'photo' and video['media_type'] == 'video'
    # 09:47:49 UTC, camera two hours ahead: 11:47:49 as the camera showed it
    assert time.gmtime(photo['time'])[:6] == (2019, 5, 11, 11, 47, 49)
    assert time.gmtime(video['time'])[:5] == (2019, 5, 11, 15, 18)
    assert photo['_download_url'].endswith('=d')      # the original, with GPS
    assert video['_download_url'].endswith('=dv')
    # the item id does not depend on the suffix: pictures on the frame stay
    assert photo['id'] == 'gph_' + __import__('hashlib').md5(
        b'https://lh3.googleusercontent.com/pw/AAAphoto1').hexdigest()[:12]


class Resp:
    def __init__(self, body, ctype='image/jpeg', status=200):
        self.body, self.status_code = body, status
        self.headers = {'Content-Type': ctype}
        self.raw = io.BytesIO(body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def iter_content(self, chunk_size=0):
        yield self.body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Session:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get(self, url, **kw):
        self.asked.append((url, (kw.get('headers') or {}).get('Range')))
        return self.answers[url.rsplit('=', 1)[1]]


def test_a_raw_original_is_replaced_by_googles_own_rendering(tmp_path):
    c = GooglePhotosClient('https://photos.app.goo.gl/x')
    c.session = Session({'d': Resp(b'RAWDATA', 'image/x-adobe-dng'),
                         'w0': Resp(b'JPEGDATA')})
    out = tmp_path / 'p.jpg'
    assert c.download_item('https://lh3.example/pw/A=d', out)
    assert out.read_bytes() == b'JPEGDATA'
    c.session = Session({'d': Resp(b'ORIGINAL')})
    assert c.download_item('https://lh3.example/pw/A=d', out)
    assert out.read_bytes() == b'ORIGINAL'


def test_only_the_head_of_an_original_is_read():
    big = jpeg('2019:05:11 11:47:49', BERLIN) + b'\0' * 500000
    c = GooglePhotosClient('https://photos.app.goo.gl/x')
    c.session = Session({'d': Resp(big, status=200)})     # range ignored
    head = c.read_head('https://lh3.example/pw/A=w0')
    assert len(head) == google_photos.HEAD_BYTES
    assert c.session.asked == [('https://lh3.example/pw/A=d',
                                'bytes=0-%d' % (google_photos.HEAD_BYTES - 1))]
    assert processing.photo_facts(head)[1] is not None
    c.session = Session({'d': Resp(b'', status=403)})
    assert c.read_head('https://lh3.example/pw/A=d') == b''


def test_the_file_never_overrides_the_album_and_is_read_once(tmp_path):
    db = PhotoDatabase(str(tmp_path / 'p.db'))
    db.update_items([
        {'id': 'gph_a', 'filename': 'a.jpg', 'media_type': 'photo', 'time': 0},
        {'id': 'gph_b', 'filename': 'b.jpg', 'media_type': 'photo', 'time': 100,
         'lat': 1.0, 'lon': 2.0},
        {'id': 'gph_c', 'filename': 'c.jpg', 'media_type': 'photo', 'time': 0},
        {'id': 'gph_v', 'filename': 'v.mp4', 'media_type': 'video', 'time': 0},
        {'id': 'syn_1', 'filename': 's.jpg', 'media_type': 'photo', 'time': 0},
    ], remove_stale=False)
    for i in ('gph_a', 'gph_b', 'gph_c', 'gph_v', 'syn_1'):
        db.mark_processed(i, None, i + '.jpg')
    assert sorted(db.facts_unchecked('gph_')) == ['gph_a', 'gph_c']
    db.fill_facts('gph_a', 500, 52.5, 13.4)
    db.fill_facts('gph_b', 999, 9.0, 9.0)            # the album said it already
    db.fill_facts('gph_c', 0, None, None)            # a photo without GPS
    row = lambda i: tuple(db.conn.execute(
        'SELECT taken_time, lat, lon FROM photos WHERE item_id = ?', (i,)).fetchone())
    assert row('gph_a') == (500, 52.5, 13.4)
    assert row('gph_b') == (100, 1.0, 2.0)
    assert row('gph_c') == (0, None, None)
    assert db.facts_unchecked('gph_') == []          # nobody is asked twice


def test_old_google_photos_get_their_place_without_a_new_download(tmp_path):
    from frame.sync import PhotoSyncer as PhotoSync
    db = PhotoDatabase(str(tmp_path / 'p.db'))
    db.update_items([{'id': 'gph_a', 'filename': 'a.jpg', 'media_type': 'photo'},
                     {'id': 'gph_b', 'filename': 'b.jpg', 'media_type': 'photo'}],
                    remove_stale=False)
    db.mark_processed('gph_a', None, 'a.jpg')
    db.mark_processed('gph_b', None, 'b.jpg')

    class Client:
        asked = []

        def read_head(self, url):
            self.asked.append(url)
            return jpeg('2019:05:11 11:47:49', BERLIN) if url.endswith('A=d') else b''

    s = PhotoSync.__new__(PhotoSync)
    import threading
    s._stop_event = threading.Event()
    found = s._backfill_google_facts(
        db, {'gph_a': 'https://x/A=d', 'gph_b': 'https://x/B=d'},
        {'gph_a': ('google', 0), 'gph_b': ('google', 0)}, [Client()])
    assert found == 1
    lat = db.conn.execute("SELECT lat FROM photos WHERE item_id='gph_a'").fetchone()[0]
    assert abs(lat - 52.5066) < 1e-3
    # b could not be read (Google said no): it is asked again next time
    assert db.facts_unchecked('gph_') == ['gph_b']


def test_immich_hands_over_date_and_place_from_its_listing():
    c = ImmichClient.__new__(ImmichClient)
    assets = [{'id': 'u1', 'type': 'IMAGE', 'originalFileName': 'IMG_1.jpg',
               'localDateTime': '2019-05-11T11:47:49.000Z',
               'exifInfo': {'fileSizeInByte': 10, 'latitude': 52.5, 'longitude': 13.4,
                            'city': 'Berlin', 'country': 'Germany',
                            'dateTimeOriginal': '2019-05-11T09:47:49.000Z'}},
              {'id': 'u2', 'type': 'VIDEO', 'originalFileName': 'VID.mp4',
               'exifInfo': {'dateTimeOriginal': '2020-01-02T03:04:05.000Z'}},
              {'id': 'u3', 'type': 'IMAGE', 'originalFileName': 'x.jpg'}]
    items = c._items_from(assets)
    a, v, n = items
    assert time.gmtime(a['time'])[:6] == (2019, 5, 11, 11, 47, 49)
    assert (a['lat'], a['lon'], a['place']) == (52.5, 13.4, 'Berlin, Germany')
    assert time.gmtime(v['time'])[:3] == (2020, 1, 2) and 'lat' not in v
    assert n['time'] == 0 and 'place' not in n
