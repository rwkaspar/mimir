"""Immich 4 gives a shared album's pictures no longer as a list, only month
by month as columns (timeline buckets). No network."""
import time

from frame.clients.immich import ImmichClient

ALBUM = 'a1b2c3d4-0000-4000-8000-000000000001'
VIDEO = 'f0000000-0000-4000-8000-000000000003'


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.text, self.cookies = data, status, '', {}

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Immich4:
    """What Immich 4.0.1 answers for a shared album link."""

    def __init__(self, broken_month=None):
        self.asked, self.broken_month = [], broken_month

    def request(self, method, url, params=None, **kw):
        path = url.split('/api', 1)[1]
        self.asked.append((path, dict(params or {})))
        if path == '/shared-links/me':
            return Resp({'type': 'ALBUM', 'assets': [],
                         'album': {'id': ALBUM, 'albumName': 'Ostsee'}})
        if path == f'/albums/{ALBUM}':
            return Resp({'id': ALBUM, 'albumName': 'Ostsee'})     # no "assets" any more
        if path == '/timeline/buckets':
            return Resp([{'timeBucket': '2026-07-01', 'count': 2},
                         {'timeBucket': '2026-08-01', 'count': 1}])
        if path == '/timeline/bucket':
            if params['timeBucket'] == self.broken_month:
                return Resp({'message': 'nope'}, 500)
            if params['timeBucket'] == '2026-07-01':
                return Resp({'id': ['p0000000-0000-4000-8000-000000000001',
                                    'p0000000-0000-4000-8000-000000000002'],
                             'isImage': [True, True],
                             'fileCreatedAt': ['2026-07-14T09:47:49.000Z',
                                               '2026-07-15T18:00:00.000Z'],
                             'localOffsetHours': [2, 2],
                             'latitude': [54.18, None], 'longitude': [12.08, None],
                             'city': ['Warnemünde', None], 'country': ['Germany', None]})
            return Resp({'id': [VIDEO], 'isImage': [False],
                         'fileCreatedAt': ['2026-08-02T10:00:00.000Z'],
                         'localOffsetHours': [0]})
        if path == f'/assets/{VIDEO}':
            return Resp({'id': VIDEO, 'type': 'VIDEO', 'originalFileName': 'Wellen.mp4',
                         'localDateTime': '2026-08-02T12:00:00.000Z',
                         'exifInfo': {'fileSizeInByte': 52428800}})
        return Resp({'message': 'Not found'}, 404)


def client(url='https://immich.example/share/ShareKey123', server=None):
    c = ImmichClient(url)
    c.session = server or Immich4()
    return c


def test_an_immich_4_album_is_read_month_by_month():
    c = client()
    items = c.get_all_items()
    assert [i['id'] for i in items] == ['imm_p0000000-0000-4000-8000-000000000001',
                                        'imm_p0000000-0000-4000-8000-000000000002',
                                        f'imm_{VIDEO}']
    first, second, video = items
    assert time.gmtime(first['time'])[:6] == (2026, 7, 14, 11, 47, 49)   # camera clock
    assert (first['lat'], first['lon'], first['place']) == (54.18, 12.08,
                                                            'Warnemünde, Germany')
    assert 'lat' not in second and second['media_type'] == 'photo'
    # a video's size is known before downloading, for the size checks
    assert video['media_type'] == 'video' and video['filesize'] == 52428800
    assert video['filename'] == 'Wellen.mp4'
    assert not c.incomplete
    # every request carries the share's key
    assert all(p.get('key') == 'ShareKey123' for _, p in c.session.asked)
    assert ('/timeline/bucket', {'key': 'ShareKey123', 'albumId': ALBUM,
                                 'timeBucket': '2026-08-01'}) in c.session.asked


def test_a_month_that_fails_marks_the_album_unfinished():
    c = client(server=Immich4(broken_month='2026-07-01'))
    items = c.get_all_items()
    assert [i['media_type'] for i in items] == ['video']
    assert c.incomplete          # the sync keeps July's pictures on the frame


def test_a_link_with_a_custom_name_asks_by_slug():
    c = client('https://immich.example/s/ostsee-2026')
    assert len(c.get_all_items()) == 3
    assert all(p.get('slug') == 'ostsee-2026' and 'key' not in p
               for _, p in c.session.asked)


def test_an_older_immich_with_the_list_is_not_asked_by_month():
    class Old(Immich4):
        def request(self, method, url, params=None, **kw):
            if url.endswith('/shared-links/me'):
                self.asked.append(('/shared-links/me', dict(params or {})))
                return Resp({'type': 'ALBUM', 'album': {'id': ALBUM}, 'assets': [
                    {'id': 'u1', 'type': 'IMAGE', 'originalFileName': 'a.jpg'}]})
            return super().request(method, url, params, **kw)
    c = client(server=Old())
    assert [i['filename'] for i in c.get_all_items()] == ['a.jpg']
    assert [p for p, _ in c.session.asked] == ['/shared-links/me']
