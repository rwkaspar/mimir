"""A Google album with more than 300 pictures: the album page holds the first
300, the rest come page by page, each answer naming the next. No network."""
import json
from urllib.parse import parse_qs

from frame.clients.google_photos import GooglePhotosClient

SHARE = 'https://photos.google.com/share/AF1QipAlbumKey?key=RightsKey'


def entry(n, video=False):
    meta = {'76647426': [59553, None, 1080, 1920]} if video else {'101428965': [0, 'x']}
    return [f'AF1QipPicture{n:04d}',
            [f'https://lh3.googleusercontent.com/pw/AApic{n}', 4000, 3000,
             None, None, None, None, None, None, [4000, 3000, 1], [812345]],
            1557568069000 + n * 1000, f'AF1QipKey{n:020d}', 7200000,
            1557570093103, ['x'], [[2]], 2, meta]


def page(entries, token):
    data = json.dumps([None, entries, token, [None, 'Galicien']], separators=(',', ':'))
    return ('<script>window.WIZ_global_data = {"cfb2h":"boq_photos_20270101",'
            '"FdrFJe":"-4242"};</script>'
            "<script>AF_initDataCallback({key: 'ds:0', hash: '1', data:[[\"x\"]], "
            "sideChannel: {}});</script>"
            f"<script>AF_initDataCallback({{key: 'ds:1', hash: '2', data:{data}, "
            "sideChannel: {}});</script>")


def answer(entries, token):
    inner = json.dumps([None, entries, token])
    line = json.dumps([['wrb.fr', 'snAcKc', inner, None, None, None, 'generic']])
    return f")]}}'\n\n{len(line)}\n{line}\n25\n[[\"di\",42],[\"af.httprm\",41]]\n"


class Resp:
    def __init__(self, text, url=SHARE, status=200):
        self.text, self.url, self.status_code = text, url, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Google:
    """The album page, then one answer per later page."""

    def __init__(self, first, later):
        self.first, self.later, self.asked = first, list(later), []

    def get(self, url, **kw):
        return Resp(self.first)

    def post(self, url, data=None, params=None, **kw):
        req = json.loads(data['f.req'])[0][0]
        self.asked.append((url, params, req[0], json.loads(req[1])))
        return self.later.pop(0)


def test_an_album_past_300_pictures_comes_whole():
    g = Google(page([entry(n) for n in range(300)], 'NEXT1'), [
        Resp(answer([entry(n) for n in range(300, 600)], 'NEXT2')),
        Resp(answer([entry(n) for n in range(600, 640)] + [entry(640, video=True)], None)),
    ])
    c = GooglePhotosClient('https://photos.app.goo.gl/AbCd')
    c.session = g
    items = c.get_all_items()
    assert len(items) == 641 and len({i['id'] for i in items}) == 641
    assert [i['media_type'] for i in items].count('video') == 1
    assert items[450]['_download_url'] == 'https://lh3.googleusercontent.com/pw/AApic450=d'
    assert items[450]['time'] > 0          # the date comes with the later pages too
    assert not c.incomplete
    # asked the way Google's own page asks: album, next page, the album's key
    url, params, rpc, args = g.asked[0]
    assert url == 'https://photos.google.com/_/PhotosUi/data/batchexecute'
    assert rpc == params['rpcids'] == 'snAcKc'
    assert args == ['AF1QipAlbumKey', 'NEXT1', None, 'RightsKey']
    assert params['source-path'] == '/share/AF1QipAlbumKey'
    assert (params['f.sid'], params['bl']) == ('-4242', 'boq_photos_20270101')
    assert g.asked[1][3][1] == 'NEXT2' and len(g.asked) == 2


def test_a_small_album_asks_no_later_page():
    g = Google(page([entry(n) for n in range(12)], None), [])
    c = GooglePhotosClient(SHARE)
    c.session = g
    assert len(c.get_all_items()) == 12 and g.asked == [] and not c.incomplete


def test_a_later_page_that_fails_marks_the_album_unfinished():
    """Then the sync must not take the 300 for the whole album and remove
    the rest from the frame."""
    g = Google(page([entry(n) for n in range(300)], 'NEXT1'), [
        Resp(answer([entry(n) for n in range(300, 600)], 'NEXT2')),
        Resp('', status=500),
    ])
    c = GooglePhotosClient(SHARE)
    c.session = g
    assert len(c.get_all_items()) == 600
    assert c.incomplete and '600' in c.last_error

    from frame.sync import PhotoSyncer
    s = PhotoSyncer.__new__(PhotoSyncer)
    s._album_errors = []
    assert not s._listing_ok('google', 1, SHARE, c, [], {})
    assert s._album_errors[0]['reason'] == c.last_error


def test_a_page_that_repeats_itself_ends_the_asking():
    same = answer([entry(n) for n in range(300, 310)], 'NEXT1')
    g = Google(page([entry(n) for n in range(300)], 'NEXT1'),
               [Resp(same), Resp(same), Resp(same)])
    c = GooglePhotosClient(SHARE)
    c.session = g
    assert len(c.get_all_items()) == 310 and len(g.asked) == 1
