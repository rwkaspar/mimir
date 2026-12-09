"""A frame that cannot get its Python packages must heal itself and say so.

First boot of the first image on a real frame (1 Dec 2026): the Wi-Fi link was
slow, pip timed out twice, setup wrote "done" anyway. The web server then
crashed every ten seconds on `No module named 'yaml'` and the panel showed
"mimir is starting…" for ever.
"""
import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / 'scripts' / 'ensure_venv.sh'


def fake_frame(tmp_path, pip_ok='', usable=False, wheels=True):
    """A repo dir with a venv whose python/pip are stand-ins.
    pip_ok: 'local' = only the offline install works, 'online' = only the
    download works, '' = nothing works."""
    repo = tmp_path / 'repo'
    (repo / 'venv' / 'bin').mkdir(parents=True)
    (repo / 'requirements.txt').write_text('PyYAML==6.0.3\n')
    py = repo / 'venv' / 'bin' / 'python'
    py.write_text('#!/bin/sh\ncase "$2" in "import sys") exit 0;; esac\nexit %d\n'
                  % (0 if usable else 1))
    pip = repo / 'venv' / 'bin' / 'pip'
    pip.write_text(
        '#!/bin/sh\necho "$@" >> "%s"\n'
        'case "$*" in *--help*) echo "  --resume-retries"; exit 0;; esac\n'
        'case "$*" in *--no-index*) [ "%s" = local ] && exit 0; exit 1;; esac\n'
        '[ "%s" = online ] && exit 0\necho "Read timed out"; exit 1\n'
        % (repo / 'pip_calls', pip_ok, pip_ok))
    for f in (py, pip):
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    wheel_dir = tmp_path / 'wheels'
    wheel_dir.mkdir()
    if wheels:
        (wheel_dir / 'PyYAML-6.0.3-py3-none-any.whl').write_text('x')
    return repo, wheel_dir


def run(repo, wheel_dir):
    env = dict(os.environ, MIMIR_REPO_DIR=str(repo), MIMIR_WHEEL_DIR=str(wheel_dir))
    # no real waiting between the download attempts
    shim = repo / 'shim'
    shim.mkdir(exist_ok=True)
    (shim / 'sleep').write_text('#!/bin/sh\nexit 0\n')
    (shim / 'sleep').chmod(0o755)
    env['PATH'] = '%s:%s' % (shim, env['PATH'])
    return subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True,
                          text=True, timeout=60)


def calls(repo):
    f = repo / 'pip_calls'
    return [c for c in f.read_text().splitlines() if '--help' not in c] if f.exists() else []


def test_packages_come_from_the_image_without_internet(tmp_path):
    repo, wheels = fake_frame(tmp_path, pip_ok='local')
    r = run(repo, wheels)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(calls(repo)) == 1 and '--no-index' in calls(repo)[0]
    assert (repo / 'venv' / '.requirements_ok').exists()
    assert not (repo / '.startup_status').exists()
    # second start: nothing to do, pip is not even called
    assert run(repo, wheels).returncode == 0 and len(calls(repo)) == 1


def test_without_baked_wheels_it_downloads_with_patience(tmp_path):
    repo, wheels = fake_frame(tmp_path, pip_ok='online', wheels=False)
    r = run(repo, wheels)
    assert r.returncode == 0, r.stdout + r.stderr
    only = calls(repo)
    assert len(only) == 1 and '--no-index' not in only[0]
    assert '--timeout 120' in only[0] and '--resume-retries' in only[0]


def test_a_failed_install_is_not_recorded_as_done(tmp_path):
    repo, wheels = fake_frame(tmp_path, pip_ok='')
    r = run(repo, wheels)
    assert r.returncode == 1
    assert not (repo / 'venv' / '.requirements_ok').exists()
    assert (repo / '.startup_status').read_text().strip() == 'packages:failed'
    assert len(calls(repo)) == 4           # the wheels once, the download three times
    # next start tries again — and when the network is back, it works
    (repo / 'venv' / 'bin' / 'pip').write_text('#!/bin/sh\nexit 0\n')
    assert run(repo, wheels).returncode == 0
    assert (repo / 'venv' / '.requirements_ok').exists()
    assert not (repo / '.startup_status').exists()


def test_a_working_frame_is_never_stopped_by_a_failed_update(tmp_path):
    """Offline after an update that changed requirements.txt: the server still
    starts with what it has; the stamp stays unset so the next start retries."""
    repo, wheels = fake_frame(tmp_path, pip_ok='', usable=True)
    r = run(repo, wheels)
    assert r.returncode == 0 and 'WARNING' in r.stdout
    assert not (repo / 'venv' / '.requirements_ok').exists()
    assert not (repo / '.startup_status').exists()


def test_setup_server_and_update_all_go_through_it():
    setup = (REPO / 'scripts' / 'setup_pi.sh').read_text()
    unit = setup.split('photo_frame_server.service << EOF')[1].split('\nEOF')[0]
    assert 'ExecStartPre=/bin/bash ${REPO_DIR}/scripts/ensure_venv.sh' in unit
    assert 'TimeoutStartSec=1800' in unit        # a download may take minutes
    assert 'scripts/ensure_venv.sh' in setup.split('photo_frame_server.service')[0]
    assert 'pip install' not in setup, 'install only through ensure_venv.sh'
    update = (REPO / 'scripts' / 'update.sh').read_text()
    assert 'ensure_venv.sh' in update and 'pip' not in update.replace('ensure_venv', '')


def test_the_image_carries_the_wheels():
    bake = (REPO / 'imaging/stage-photoframe/00-photoframe/01-run-chroot.sh').read_text()
    assert 'WHEEL_DIR="/opt/mimir-wheels"' in bake
    assert 'pip download' in bake and '--no-index --find-links "${WHEEL_DIR}"' in bake
    assert bake.index('pip download') < bake.index('rm -rf "${BOOT_REPO}/.git"')
    assert 'MIMIR_WHEEL_DIR:-/opt/mimir-wheels' in SCRIPT.read_text()


def test_iw_is_installed_because_the_setup_calls_it():
    """`iw` was missing from the image: the hotspot's `iw reg set` and
    `power_save off` silently did nothing."""
    pk = (REPO / 'imaging/stage-photoframe/00-photoframe/00-packages').read_text().split()
    assert 'iw' in pk
    setup = (REPO / 'scripts' / 'setup_pi.sh').read_text()
    assert ' iw ' in setup.split('PACKAGES_COMMON="')[1].split('"')[0]
    assert 'wifi.powersave = 2' in setup


def test_the_panel_says_why_the_server_stays_away(tmp_path):
    from frame import setup_screen
    assert setup_screen.startup_trouble(tmp_path) == 'unknown'
    note = tmp_path / '.startup_status'
    for text, why in (('packages:local', 'loading'), ('packages:download:2', 'loading'),
                      ('packages:failed', 'failed'), ('something else', 'unknown')):
        note.write_text(text + '\n')
        assert setup_screen.startup_trouble(tmp_path) == why
    shots = REPO / 'tests' / 'browser' / 'shots'
    shots.mkdir(exist_ok=True)
    for lang in ('de', 'en'):
        for why in ('loading', 'failed', 'unknown'):
            img, _ = setup_screen.render((1920, 1200), 'trouble', None, {'why': why},
                                         theme='dark', lang=lang, touch=False)
            assert img.size == (1920, 1200)
            if lang == 'de':
                img.save(str(shots / ('panel_trouble_%s.png' % why)))
    vertical, _ = setup_screen.render((1200, 1920), 'trouble', None, {'why': 'failed'},
                                      theme='dark', lang='de', touch=False)
    assert vertical.size == (1200, 1920)


def test_the_starting_screen_has_limited_patience():
    from frame.slideshow import NativeSlideshow
    assert 30 <= NativeSlideshow.STARTING_PATIENCE_SECONDS <= 120
    src = (REPO / 'frame' / 'slideshow.py').read_text()
    assert "stage = 'trouble'" in src and 'startup_trouble(' in src


def test_update_works_on_a_repo_whose_first_fetch_failed(tmp_path):
    """Setup does `git init` + fetch. When that fetch failed, the frame had a
    branch without commits or upstream and `git pull` refused for ever."""
    def git(cwd, *a):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                       cwd=cwd, check=True, capture_output=True)
    origin = tmp_path / 'origin'
    origin.mkdir()
    git(origin, 'init', '-b', 'main')
    (origin / 'scripts').mkdir()
    (origin / 'scripts' / 'update.sh').write_text((REPO / 'scripts' / 'update.sh').read_text())
    (origin / 'scripts' / 'ensure_venv.sh').write_text('#!/bin/bash\nexit 0\n')
    (origin / 'version.txt').write_text('new\n')
    git(origin, 'add', '-A')
    git(origin, 'commit', '-m', 'x')
    frame = tmp_path / 'frame'
    (frame / 'scripts').mkdir(parents=True)
    (frame / 'scripts' / 'update.sh').write_text((REPO / 'scripts' / 'update.sh').read_text())
    (frame / 'version.txt').write_text('old\n')
    git(frame, 'init', '-b', 'main')
    git(frame, 'remote', 'add', 'origin', str(origin))      # ...and no fetch
    shim = tmp_path / 'shim'
    shim.mkdir()
    (shim / 'ping').write_text('#!/bin/sh\nexit 0\n')
    (shim / 'ping').chmod(0o755)
    env = dict(os.environ, PATH='%s:%s' % (shim, os.environ['PATH']))
    r = subprocess.run(['bash', str(frame / 'scripts' / 'update.sh')], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and 'Update complete' in r.stdout, r.stdout + r.stderr
    assert (frame / 'version.txt').read_text() == 'new\n'


def test_synology_says_when_the_share_wants_a_password(monkeypatch):
    from frame.clients.synology import SynologyPhotosClient

    class Resp:
        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d
    c = SynologyPhotosClient('https://nas.example/mo/sharing/abc', '')
    monkeypatch.setattr(c.session, 'post', lambda *a, **k: Resp(
        {'error': {'code': 1001, 'errors': 'Execute Error: wrong protect passwd'},
         'success': False}))
    assert c.initialize_share() is False and c.last_error == 'password'

    def down(*a, **k):
        raise OSError('no route')
    monkeypatch.setattr(c.session, 'post', down)
    assert c.initialize_share() is False and c.last_error == 'unreachable'


def test_a_skipped_album_shows_up_in_the_sync_status(tmp_path):
    from frame.sync import PhotoSyncer

    class Client:
        last_error = 'password'
    s = PhotoSyncer({'photos': {'base_dir': str(tmp_path)}})
    assert s.get_status()['album_errors'] == []
    s._album_failed('synology', 1, Client())
    s._album_failed('icloud', 2, object())
    assert s.get_status()['album_errors'] == [
        {'source': 'synology', 'album': 1, 'reason': 'password'},
        {'source': 'icloud', 'album': 2, 'reason': 'failed'}]


def test_a_boot_logo_for_the_wrong_orientation_is_noticed(tmp_path):
    """The rebuild takes minutes; on a frame it was cut short by pulling the
    plug and never redone. The server now compares after every start."""
    from frame import bootsplash
    src = tmp_path / 'src'
    for o, byte in (('horizontal', b'h'), ('vertical', b'v')):
        (src / o).mkdir(parents=True)
        (src / o / 'frame-001.png').write_bytes(byte)
        (src / o / 'frame-002.png').write_bytes(byte * 2)
    inst = tmp_path / 'installed'
    assert bootsplash.matches('vertical', inst, src) is None      # nothing installed
    inst.mkdir()
    (inst / 'frame-002.png').write_bytes(b'hh')
    (tmp_path / 'built-for').write_text('horizontal\n')
    assert bootsplash.matches('horizontal', inst, src) is True
    assert bootsplash.matches('vertical', inst, src) is False


def test_new_logo_files_with_the_old_initramfs_are_noticed(tmp_path):
    """Seen on a frame: switched to portrait, the logo files were copied, the
    initramfs rebuild was killed halfway — the logo at boot stayed sideways
    while the installed files looked right."""
    from frame import bootsplash
    src = tmp_path / 'src' / 'vertical'
    src.mkdir(parents=True)
    (src / 'f1.png').write_bytes(b'v')
    inst = tmp_path / 'theme' / 'anim'
    inst.mkdir(parents=True)
    (inst / 'f1.png').write_bytes(b'v')
    assert bootsplash.matches('vertical', inst, tmp_path / 'src') is False   # no mark
    (tmp_path / 'theme' / 'built-for').write_text('horizontal\n')
    assert bootsplash.matches('vertical', inst, tmp_path / 'src') is False   # old build
    (tmp_path / 'theme' / 'built-for').write_text('vertical\n')
    assert bootsplash.matches('vertical', inst, tmp_path / 'src') is True


def test_the_splash_rebuild_runs_in_a_unit_of_its_own():
    script = (REPO / 'scripts' / 'install_bootsplash.sh').read_text()
    detach = script.index('exec systemd-run')
    assert detach < script.index('plymouth-set-default-theme -R')
    # The mark is removed before the files change and set after the rebuild.
    assert (script.index('rm -f "$DEST/built-for"') < script.index('cp "$SRC/photoframe.plymouth"')
            < script.index('plymouth-set-default-theme -R')
            < script.index('> "$DEST/built-for"'))
    server = (REPO / 'frame' / 'server.py').read_text()
    assert 'bootsplash.repair_if_needed(' in server
