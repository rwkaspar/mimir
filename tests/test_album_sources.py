"""Album link detection and the Amazon Photos client (no network)."""

import pytest

from frame import album_detect
from frame.clients import amazon_photos
from frame.clients.amazon_photos import AmazonPhotosClient


class Resp:
    def __init__(self, data=None, status=200, body=b''):
        self._data, self.status_code, self._body = data, status, body

    def json(self):
        if self._data is None:
            raise ValueError('no json')
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError('http %d' % self.status_code)

    def iter_content(self, chunk_size=0):
        yield self._body


def server(kind):
    """A fake requests.get that answers like an Immich or Nextcloud server."""
    asked = []

    def get(url, **kw):
        asked.append(url)
        if kind == 'immich' and url.endswith('/api/server/ping'):
            return Resp({'res': 'pong'})
        if kind == 'nextcloud' and url.endswith('/status.php'):
            return Resp({'installed': True, 'versionstring': '30.0.1'})
        return Resp(None, 404)
    get.asked = asked
    return get


def no_network(url, **kw):
    raise AssertionError('must be recognised without asking a server: ' + url)


@pytest.mark.parametrize('url, want', [
    ('https://www.amazon.de/photos/share/y0gHayxlLdquj9lGjywYJOdi', 'amazon_photos'),
    ('https://www.amazon.com/clouddrive/share/AbCdEf0123456789', 'amazon_photos'),
    ('https://photos.app.goo.gl/AbCdEf123', 'google_photos'),
    ('https://photos.google.com/share/AF1Qip?key=x', 'google_photos'),
    ('https://www.icloud.com/sharedalbum/#B0abc', 'icloud'),
    ('https://share.icloud.com/photos/0abc', 'icloud'),
    ('https://nas.example.org/mo/sharing/AbCdEf', 'synology'),
    ('https://nas.example.org:5001/photo/mo/sharing/AbCdEf', 'synology'),
    ('http://quickconnect.to/x/mo/sharing/AbCdEf', 'synology'),
])
def test_known_addresses_need_no_question(url, want):
    assert album_detect.detect(url, get=no_network) == want


def test_short_link_is_decided_by_the_server_itself():
    assert album_detect.detect('https://cloud.example.org/s/AbCdEf', get=server('nextcloud')) == 'nextcloud'
    assert album_detect.detect('https://cloud.example.org/index.php/s/AbCdEf', get=server('nextcloud')) == 'nextcloud'
    assert album_detect.detect('https://photos.example.org/s/holiday', get=server('immich')) == 'immich'
    assert album_detect.detect('https://photos.example.org/share/LongKey123', get=server('immich')) == 'immich'


def test_nextcloud_in_a_subfolder():
    get = server('nextcloud')
    assert album_detect.detect('https://example.org/cloud/index.php/s/AbC', get=get) == 'nextcloud'
    assert get.asked[0] == 'https://example.org/cloud/status.php'


@pytest.mark.parametrize('url', [
    '', 'not a link', 'ftp://example.org/s/abc', 'https://example.org/',
    'https://example.org/s/abc', 'https://example.org/share/abc',
    'https://www.amazon.de/dp/B000000000', 'https://example.org/sharing',
])
def test_unclear_links_are_not_guessed(url):
    # No server answers as Immich or Nextcloud: the caller has to ask the user.
    assert album_detect.detect(url, get=server('none')) is None


def test_every_detectable_service_has_a_label():
    for key in ('synology', 'google_photos', 'immich', 'icloud', 'nextcloud', 'amazon_photos'):
        assert album_detect.LABELS[key]


# -- Amazon Photos client -----------------------------------------------------

class FakeAmazon:
    """Answers like the share page's JSON endpoints: share -> album -> files."""

    def __init__(self, files=450, expired=False):
        self.files, self.expired, self.calls = files, expired, []
        self.headers = {}

    def get(self, url, params=None, **kw):
        self.calls.append((url, dict(params or {})))
        p = params or {}
        if '/drive/v1/shares/' in url:
            return Resp({'nodeInfo': {'id': 'ROOT', 'name': 'Urlaub'}})
        if url.endswith('/nodes/ROOT/children'):
            return Resp({'count': 1, 'data': [{'id': 'ALB', 'kind': 'VISUAL_COLLECTION'}]})
        if url.endswith('/nodes/ALB/children'):
            off, lim = int(p['offset']), int(p['limit'])
            data = [self.node(i) for i in range(off, min(off + lim, self.files))]
            return Resp({'count': self.files, 'data': data})
        if '/drive/v1/nodes/' in url:
            return Resp({'tempLink': 'https://content.example/fresh'})
        if url.startswith('https://content.example/t') and self.expired:
            return Resp(None, 403)
        return Resp(None, 200, b'JPEGDATA')

    @staticmethod
    def node(i):
        kinds = [('image/jpeg', 'image'), ('video/mp4', 'video'), ('image/heic', 'image'),
                 ('application/pdf', None)]
        ctype, key = kinds[i % 4] if i < 4 else kinds[0]
        props = {'contentType': ctype}
        if key:
            props[key] = {'width': 4000, 'height': 3000}
        return {'id': 'N%d' % i, 'kind': 'FILE', 'contentProperties': props,
                'tempLink': 'https://content.example/t%d' % i}


def client(**kw):
    c = AmazonPhotosClient('https://www.amazon.de/photos/share/AbCdEf0123456789')
    c.session = FakeAmazon(**kw)
    return c


def test_amazon_lists_every_page_and_only_pictures_and_videos():
    c = client()
    assert c.initialize_share() and c.album_name == 'Urlaub'
    items = c.get_all_items()
    assert len(items) == 449                       # 450 files, one of them a PDF
    assert len({i['id'] for i in items}) == 449
    assert items[0]['media_type'] == 'photo' and items[0]['filename'].endswith('.jpg')
    assert items[1]['media_type'] == 'video' and items[1]['filename'].endswith('.mp4')
    # HEIC is asked for as a JPEG rendition, a plain JPEG is taken as it is
    assert '?viewBox=4000' in items[2]['_download_url']
    assert '?' not in items[0]['_download_url']
    pages = [p['offset'] for u, p in c.session.calls if u.endswith('/nodes/ALB/children')]
    assert pages == [0, 200, 400]


def test_amazon_asks_for_a_fresh_link_when_the_old_one_expired(tmp_path):
    c = client(files=3, expired=True)
    assert c.initialize_share()
    items = c.get_all_items()
    out = tmp_path / 'a.jpg'
    assert c.download_item(items[0]['_download_url'], out) is True
    assert out.read_bytes() == b'JPEGDATA'


def test_amazon_rejects_other_links():
    c = AmazonPhotosClient('https://photos.app.goo.gl/AbCdEf')
    assert c.initialize_share() is False and c.last_error
    assert amazon_photos.parse_share_url('https://www.amazon.de/dp/B000000000') is None


# --------------------------------------------------------------------------
# Synology: a share that refuses the original photos
# --------------------------------------------------------------------------
# Seen on a frame: 5715 photos, none arrived. The server answered every photo
# download with HTTP 200 and {"error":{"code":804},"success":false}; the frame
# saved that text as IMG_….jpg and then could not open it.

class _SynResp:
    def __init__(self, body=b'', ctype='image/jpeg', data=None):
        self._body, self._data = body, data
        self.headers = {'content-type': ctype}

    def raise_for_status(self):
        pass

    def json(self):
        return self._data

    def iter_content(self, chunk_size=1):
        yield self._body

    def close(self):
        pass


REFUSAL = _SynResp(b'{"error":{"code":804},"success":false}', 'application/json')


def _syn_client(monkeypatch, original, calls):
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')

    def post(url, data=None, **k):
        calls.append(data['api'])
        if data['api'] == 'SYNO.Foto.Browse.Item':
            return _SynResp(data={'success': True, 'data': {'list': [
                {'id': 7, 'filename': 'a.jpg', 'type': 'photo', 'additional': {
                    'thumbnail': {'unit_id': 70, 'cache_key': '70_1'}}},
                {'id': 8, 'filename': 'b.HEIC', 'type': 'photo', 'additional': {
                    'thumbnail': {'unit_id': 80, 'cache_key': '80_1'}}},
                {'id': 9, 'filename': 'c.mp4', 'type': 'video'}]}})
        return original

    def get(url, params=None, **k):
        calls.append('thumb:%s:%s:%s' % (params['id'], params['cache_key'], params['size']))
        return _SynResp(b'\xff\xd8preview')
    monkeypatch.setattr(c.session, 'post', post)
    monkeypatch.setattr(c.session, 'get', get)
    assert len(c.get_all_items()) == 3
    del calls[:]
    return c


def test_synology_refusal_is_not_saved_as_a_picture(monkeypatch, tmp_path):
    calls = []
    c = _syn_client(monkeypatch, REFUSAL, calls)
    out = tmp_path / 'a.jpg'
    assert c.download_item(7, out) is True
    assert out.read_bytes() == b'\xff\xd8preview'
    assert c.originals_refused is True
    assert calls == ['SYNO.Foto.Download', 'thumb:70:70_1:xl']


def test_synology_asks_for_the_original_only_until_it_is_refused(monkeypatch, tmp_path):
    calls = []
    c = _syn_client(monkeypatch, REFUSAL, calls)
    c.download_item(7, tmp_path / 'a.jpg')
    del calls[:]
    assert c.download_item(8, tmp_path / 'b.HEIC') is True
    assert calls == ['thumb:80:80_1:xl']


def test_synology_refused_video_fails_without_leaving_a_file(monkeypatch, tmp_path):
    calls = []
    c = _syn_client(monkeypatch, REFUSAL, calls)
    out = tmp_path / 'c.mp4'
    assert c.download_item(9, out) is False
    assert not out.exists()
    assert c.originals_refused is False


def test_synology_original_is_taken_when_the_server_hands_it_out(monkeypatch, tmp_path):
    calls = []
    c = _syn_client(monkeypatch, _SynResp(b'\xff\xd8original'), calls)
    out = tmp_path / 'a.jpg'
    assert c.download_item(7, out) is True
    assert out.read_bytes() == b'\xff\xd8original'
    assert c.originals_refused is False and calls == ['SYNO.Foto.Download']


def test_failed_items_get_one_new_try_per_code_version(tmp_path):
    from frame.database import PhotoDatabase
    db = PhotoDatabase(str(tmp_path / 'state.db'))
    db.update_items([{'id': 'syn_1', 'filename': 'a.jpg'}])
    for _ in range(3):
        db.mark_failed('syn_1')
    assert db.get_unprocessed('horizontal') == []
    assert db.forgive_failures('') == 0
    assert db.forgive_failures('abc1234') == 1
    assert len(db.get_unprocessed('horizontal')) == 1
    db.mark_failed('syn_1')
    assert db.forgive_failures('abc1234') == 0      # same code: no endless retries
    assert db.forgive_failures('def5678') == 1


# --------------------------------------------------------------------------
# Synology: the NAS's converted video instead of a 4K HEVC original
# --------------------------------------------------------------------------
# Seen on a frame: phone clips of 300–900 MB (4K HEVC) were downloaded every
# night, then skipped as too large or killed by the kernel while converting
# (126 out-of-memory kills in six days). The NAS keeps a 720p H.264 version.

def _video(id_, mb, w, h, convs):
    return {'id': id_, 'filename': 'v%d.mp4' % id_, 'type': 'video',
            'filesize': mb * 1024 * 1024,
            'additional': {'resolution': {'width': w, 'height': h},
                           'video_convert': [
                               {'quality': q, 'metadata': {'video_codec': 'h264'}}
                               for q in convs]}}


def test_synology_takes_the_converted_video_when_the_original_is_too_much():
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')
    q = c._converted_quality
    assert q(_video(1, 292, 2160, 3840, ['high'])) == 'high'               # 4K HEVC
    assert q(_video(2, 119, 1080, 1920, ['high'])) == 'high'               # HEVC
    assert q(_video(3, 148, 1080, 1920, ['orig_h264', 'high'])) == 'high'  # too large
    assert q(_video(4, 63, 1080, 1920, ['orig_h264', 'high'])) == ''       # fine as it is
    assert q(_video(5, 292, 2160, 3840, [])) == ''                         # nothing converted


def test_synology_downloads_the_converted_video_and_falls_back(monkeypatch, tmp_path):
    from frame.clients.synology import SynologyPhotosClient
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')
    c._streams[9] = 'high'
    calls = []

    def get(url, params=None, **k):
        calls.append((params['api'], params['quality'], params['id']))
        return answers.pop(0)

    def post(url, data=None, **k):
        calls.append((data['api'],))
        return _SynResp(b'original-bytes', 'video/mp4')
    monkeypatch.setattr(c.session, 'get', get)
    monkeypatch.setattr(c.session, 'post', post)
    out = tmp_path / 'v.mp4'
    answers = [_SynResp(b'converted-bytes', 'video/mp4')]
    assert c.download_item(9, out) is True and out.read_bytes() == b'converted-bytes'
    assert calls == [('SYNO.Foto.Streaming', '"high"', 9)]
    del calls[:]
    answers = [REFUSAL]
    assert c.download_item(9, out) is True and out.read_bytes() == b'original-bytes'
    assert calls == [('SYNO.Foto.Streaming', '"high"', 9), ('SYNO.Foto.Download',)]
