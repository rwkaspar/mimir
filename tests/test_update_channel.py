"""Which version a frame updates to, and that the new code then runs.

Until rc3 every frame — also one flashed from a release image — reset itself
to origin/main at every boot and at 04:00: an rc image ran main from its
second boot, and every push to main reached every customer. Since then an
image records its update channel (.mimir-channel) and scripts/update.sh
follows it; a frame without that file (installed from git) still follows main.

And nothing restarted after an update: the server kept the old code while
pages came from disk. Now the services are restarted — but never at boot (they
start after the update anyway) and never while the frame sleeps (the sleep
lives only in the server process).
"""
import http.server
import os
import re
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
UPDATE = REPO / 'scripts' / 'update.sh'
SETUP = REPO / 'scripts' / 'setup_pi.sh'
BAKE = REPO / 'imaging/stage-photoframe/00-photoframe/01-run-chroot.sh'
WORKFLOW = REPO / '.github/workflows/build-image.yml'

TAGS = ['v0.5.0-rc1', 'v0.5.0-rc2', 'v0.5.0', 'v0.6.0-rc1']


def git(cwd, *a):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t',
                           '-c', 'advice.detachedHead=false', *a],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def sh(script, env=None, cwd=None):
    """Run bash with update.sh's functions loaded."""
    return subprocess.run(['bash', '-c', 'source "%s"\n%s' % (UPDATE, script)],
                          capture_output=True, text=True, timeout=60, cwd=cwd,
                          env=dict(os.environ, **(env or {})))


# --------------------------------------------------------------------------
# Tag selection
# --------------------------------------------------------------------------

def pick(channel, current, tags=TAGS + ['v0.4.0', 'main', 'v1.0', 'v0.7.0-beta1']):
    r = sh('printf "%%s\\n" %s | pick_tag %s %s' % (' '.join(tags), channel, current))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.mark.parametrize('current,release,prerelease', [
    ('v0.4.0', 'v0.5.0', 'v0.6.0-rc1'),
    ('v0.5.0-rc1', 'v0.5.0', 'v0.6.0-rc1'),
    ('v0.5.0-rc2', 'v0.5.0', 'v0.6.0-rc1'),
    ('v0.5.0', '', 'v0.6.0-rc1'),        # a release never moves to a candidate
    ('v0.6.0-rc1', '', ''),              # never down to v0.5.0
    ('v0.9.0', '', ''),
    ('main', '', ''),                    # not a version: stay
    ('', '', ''),
])
def test_each_channel_picks_the_newest_allowed_tag(current, release, prerelease):
    assert pick('release', current) == release
    assert pick('prerelease', current) == prerelease


def test_versions_compare_as_numbers_and_a_release_beats_its_candidates():
    assert pick('release', 'v0.9.0', ['v0.10.0', 'v0.9.1', 'v0.11.0-rc1']) == 'v0.10.0'
    assert pick('prerelease', 'v1.0.0-rc9', ['v1.0.0-rc10', 'v1.0.0-rc2']) == 'v1.0.0-rc10'
    assert pick('prerelease', 'v1.0.0-rc10', ['v1.0.0']) == 'v1.0.0'
    assert pick('prerelease', 'v1.0.0', ['v1.0.0-rc11']) == ''


# --------------------------------------------------------------------------
# Whole runs against a local "GitHub"
# --------------------------------------------------------------------------

def make_origin(tmp_path):
    """A repo with tags v0.5.0-rc1 … v0.6.0-rc1 and main one commit further."""
    origin = tmp_path / 'origin'
    (origin / 'scripts').mkdir(parents=True)
    git(origin, 'init', '-b', 'main')
    (origin / 'scripts' / 'update.sh').write_text(UPDATE.read_text())
    (origin / 'scripts' / 'ensure_venv.sh').write_text('#!/bin/bash\nexit 0\n')
    (origin / '.gitignore').write_text((REPO / '.gitignore').read_text())
    for tag in ['v0.4.0'] + TAGS + ['main-tip']:
        (origin / 'version.txt').write_text(tag + '\n')
        git(origin, 'add', '-A')
        git(origin, 'commit', '-m', tag)
        if tag != 'main-tip':
            git(origin, 'tag', tag)
    return origin


def image_frame(tmp_path, origin, ref, channel):
    """What a frame looks like after first boot of an image: the files of
    `ref`, no .git, and the .mimir-channel the bake wrote."""
    frame = tmp_path / 'frame'
    git(tmp_path, 'clone', '-q', '--depth', '1', '--branch', ref,
        'file://%s' % origin, str(frame))
    commit = git(frame, 'rev-parse', 'HEAD')
    subprocess.run(['rm', '-rf', str(frame / '.git')], check=True)
    (frame / '.mimir-channel').write_text(
        '# Written when the image was built.\nchannel=%s\nref=%s\ncommit=%s\nurl=%s\n'
        % (channel, ref, commit, origin))
    return frame


def run_update(frame, *args, env=None):
    stub = frame.parent / 'stub'
    stub.mkdir(exist_ok=True)
    # no systemd here: the server is "not running", as at boot
    (stub / 'systemctl').write_text('#!/bin/sh\nexit 3\n')
    (stub / 'systemctl').chmod(0o755)
    e = dict(os.environ, PATH='%s:%s' % (stub, os.environ['PATH']), **(env or {}))
    r = subprocess.run(['bash', str(frame / 'scripts' / 'update.sh'), *args], env=e,
                       capture_output=True, text=True, timeout=120)
    return r


def version(frame):
    return (frame / 'version.txt').read_text().strip()


def tags_at_head(frame):
    return git(frame, 'tag', '--points-at', 'HEAD').split()


@pytest.mark.parametrize('ref,channel,after', [
    ('v0.5.0-rc1', 'prerelease', 'v0.6.0-rc1'),
    ('v0.5.0-rc2', 'prerelease', 'v0.6.0-rc1'),
    ('v0.4.0', 'release', 'v0.5.0'),
    ('v0.5.0', 'release', 'v0.5.0'),
    ('v0.6.0-rc1', 'prerelease', 'v0.6.0-rc1'),
])
def test_an_image_frame_follows_its_channel_never_main(tmp_path, ref, channel, after):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, ref, channel)

    r = run_update(frame, '--init')        # what setup_pi.sh does on first boot
    assert r.returncode == 0, r.stdout + r.stderr
    assert tags_at_head(frame) == [ref]
    assert version(frame) == ref           # --init leaves the files alone
    assert git(frame, 'status', '--porcelain') == ''
    assert (frame / '.mimir-channel').exists()

    r = run_update(frame)                  # next boot
    assert r.returncode == 0 and 'Update complete' in r.stdout, r.stdout + r.stderr
    assert version(frame) == after and after in tags_at_head(frame)
    assert git(frame, 'status', '--porcelain') == ''

    r = run_update(frame)                  # nothing newer: nothing moves
    assert 'Up to date (%s' % after in r.stdout
    assert version(frame) == after
    assert not (frame / '.mimir-restart-pending').exists()   # boot: no restart

    # main moves on: still not followed
    (origin / 'version.txt').write_text('main-2\n')
    git(origin, 'commit', '-am', 'main-2')
    run_update(frame)
    assert version(frame) == after


def test_a_new_release_reaches_a_release_frame(tmp_path):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, 'v0.5.0', 'release')
    run_update(frame, '--init')
    run_update(frame)
    git(origin, 'tag', 'v0.6.0-rc2')
    run_update(frame)
    assert version(frame) == 'v0.5.0'
    (origin / 'version.txt').write_text('v0.6.0\n')
    git(origin, 'commit', '-am', 'v0.6.0')
    git(origin, 'tag', 'v0.6.0')
    r = run_update(frame)
    assert 'v0.5.0 -> v0.6.0' in r.stdout, r.stdout
    assert version(frame) == 'v0.6.0'


def test_a_frame_without_channel_file_follows_main_as_before(tmp_path):
    """The owner's frame: installed from git, branch main, no .mimir-channel."""
    origin = make_origin(tmp_path)
    frame = tmp_path / 'frame'
    git(tmp_path, 'clone', '-q', 'file://%s' % origin, str(frame))
    git(frame, 'reset', '-q', '--hard', 'v0.5.0')
    (frame / 'version.txt').write_text('local edit\r\n')     # a CRLF diff and the like
    r = run_update(frame)
    assert r.returncode == 0 and 'channel main' in r.stdout, r.stdout + r.stderr
    assert version(frame) == 'main-tip'
    assert git(frame, 'rev-parse', '--abbrev-ref', 'HEAD') == 'main'
    assert git(frame, 'rev-parse', '--abbrev-ref', '@{u}') == 'origin/main'


def test_no_network_leaves_the_frame_as_it_is(tmp_path):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, 'v0.5.0-rc1', 'prerelease')
    run_update(frame, '--init')
    head = git(frame, 'rev-parse', 'HEAD')
    subprocess.run(['mv', str(origin), str(tmp_path / 'gone')], check=True)
    r = run_update(frame)
    assert r.returncode == 0 and 'Could not list the versions' in r.stdout, r.stdout
    assert git(frame, 'rev-parse', 'HEAD') == head
    assert git(frame, 'status', '--porcelain') == ''


def test_first_boot_without_network_retries_then_gives_up(tmp_path):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, 'v0.5.0-rc1', 'prerelease')
    subprocess.run(['mv', str(origin), str(tmp_path / 'gone')], check=True)
    stub = tmp_path / 'stub'
    stub.mkdir()
    (stub / 'sleep').write_text('#!/bin/sh\necho "slept $1" >> "%s"\n' % (tmp_path / 'slept'))
    (stub / 'sleep').chmod(0o755)
    r = run_update(frame, '--init')
    assert r.returncode == 1 and 'failed 4 times' in r.stdout, r.stdout
    assert len((tmp_path / 'slept').read_text().splitlines()) == 3
    # the next run (network back) sets git up after all
    subprocess.run(['mv', str(tmp_path / 'gone'), str(origin)], check=True)
    r = run_update(frame)
    assert version(frame) == 'v0.6.0-rc1', r.stdout + r.stderr


def test_an_unknown_version_does_not_move(tmp_path):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, 'v0.5.0-rc1', 'prerelease')
    run_update(frame, '--init')
    (frame / 'version.txt').write_text('hand-made\n')
    git(frame, 'commit', '-qam', 'by hand')
    r = run_update(frame)
    assert 'Cannot tell which version' in r.stdout
    assert version(frame) == 'hand-made'


def test_a_stale_git_lock_does_not_block_updates_for_ever(tmp_path):
    origin = make_origin(tmp_path)
    frame = image_frame(tmp_path, origin, 'v0.5.0-rc1', 'prerelease')
    run_update(frame, '--init')
    (frame / '.git' / 'index.lock').write_text('')
    run_update(frame)
    assert version(frame) == 'v0.6.0-rc1'


# --------------------------------------------------------------------------
# Restart after an update
# --------------------------------------------------------------------------

class _Schedule(http.server.BaseHTTPRequestHandler):
    sleeping = False

    def do_GET(self):
        body = b'{"sleeping": %s}' % (b'true' if self.sleeping else b'false')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def frame_server():
    srv = http.server.HTTPServer(('127.0.0.1', 0), _Schedule)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def restart(tmp_path, active, port, sudo_ok=True, extra=''):
    """restart_if_needed with systemctl/sudo stand-ins; returns (sudo calls,
    marker still there)."""
    stub = tmp_path / 'stub'
    stub.mkdir(exist_ok=True)
    calls = tmp_path / 'sudo_calls'
    (stub / 'systemctl').write_text(
        '#!/bin/sh\n# is-active --quiet UNIT\nfor u in %s; do [ "$3" = "$u" ] && exit 0; done\nexit 3\n'
        % ' '.join(active))
    (stub / 'sudo').write_text('#!/bin/sh\necho "$*" >> "%s"\nexit %d\n'
                               % (calls, 0 if sudo_ok else 1))
    for f in ('systemctl', 'sudo'):
        (stub / f).chmod(0o755)
    repo = tmp_path / 'repo'
    repo.mkdir(exist_ok=True)
    (repo / '.mimir-restart-pending').write_text('')
    r = sh(extra + 'restart_if_needed', cwd=repo,
           env={'PATH': '%s:%s' % (stub, os.environ['PATH']), 'PORT': str(port),
                'MIMIR_REPO_DIR': str(repo)})
    assert r.returncode == 0, r.stderr
    done = calls.read_text().splitlines() if calls.exists() else []
    return done, (repo / '.mimir-restart-pending').exists(), r.stdout


def test_at_boot_nothing_is_restarted(tmp_path, frame_server):
    calls, pending, _ = restart(tmp_path, [], frame_server.server_port)
    assert calls == [] and not pending


def test_an_awake_frame_restarts_server_then_display(tmp_path, frame_server):
    _Schedule.sleeping = False
    calls, pending, _ = restart(tmp_path, ['photo_frame_server', 'photo_frame_slideshow'],
                                frame_server.server_port)
    assert calls == ['-n systemctl --no-block restart photo_frame_server',
                     '-n systemctl --no-block restart photo_frame_slideshow']
    assert not pending


def test_a_sleeping_frame_is_left_asleep(tmp_path, frame_server):
    _Schedule.sleeping = True
    try:
        calls, pending, out = restart(tmp_path, ['photo_frame_server'],
                                      frame_server.server_port)
    finally:
        _Schedule.sleeping = False
    assert calls == [] and pending and 'after the wake' in out


def test_a_server_that_does_not_answer_is_not_restarted(tmp_path):
    calls, pending, _ = restart(tmp_path, ['photo_frame_server'], 1)
    assert calls == [] and pending


def test_the_server_never_restarts_itself_from_its_sleep_hook(tmp_path, frame_server):
    calls, pending, _ = restart(tmp_path, ['photo_frame_server'], frame_server.server_port,
                                extra='in_server_cgroup() { return 0; }\n')
    assert calls == [] and pending


def test_a_refused_restart_is_tried_again_later(tmp_path, frame_server):
    calls, pending, _ = restart(tmp_path, ['photo_frame_server', 'photo_frame_slideshow'],
                                frame_server.server_port, sudo_ok=False)
    assert calls == ['-n systemctl --no-block restart photo_frame_server'] and pending


def test_the_sleep_hook_restarts_the_server_after_the_wake(monkeypatch):
    from frame import energy
    em = energy.EnergySaveManager(app_state=None)
    marker = REPO / '.mimir-restart-pending'
    assert not marker.exists()
    calls, results = [], []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        rc = results.pop(0) if 'restart' in cmd else 0
        return subprocess.CompletedProcess(cmd, rc, '', '')

    real_sleep = energy.time.sleep
    monkeypatch.setattr(energy.subprocess, 'run', fake_run)
    monkeypatch.setattr(energy.time, 'sleep', lambda s: real_sleep(0.005))
    restart_cmd = ['sudo', '-n', 'systemctl', 'restart', 'photo_frame_server']
    try:
        for rc in (0, 1):
            results.append(rc)
            calls.clear()
            em.sleeping = True
            em._run_update()                     # sleep starts: update.sh runs
            marker.write_text('')                # ... and brought new code
            real_sleep(0.1)
            assert restart_cmd not in calls      # never while asleep
            em.sleeping = False                  # wake
            em._restart_watch.join(5)
            assert calls.count(restart_cmd) == 1
            assert marker.exists() == (rc != 0)  # refused: still pending
        # asleep again before the restart came: no restart, next sleep re-arms
        calls.clear()
        em.sleeping = True
        def falls_asleep_during_the_minute(s):
            if s == 60:
                em.sleeping = True
            real_sleep(0.005)
        monkeypatch.setattr(energy.time, 'sleep', falls_asleep_during_the_minute)
        em._run_update()
        em.sleeping = False
        em._restart_watch.join(5)
        assert restart_cmd not in calls and marker.exists()
    finally:
        marker.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Image: the channel is baked from the ref; first boot uses it
# --------------------------------------------------------------------------

def run_pin_step(tmp_path, ref_type, ref_name='', dispatch_ref='main'):
    """The workflow's pin step, run as GitHub would, on a copy of the bake script."""
    steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['build-image']['steps']
    run = next(s['run'] for s in steps if 'bake script' in s.get('name', ''))
    for expr, value in (("github.event.inputs.ref || 'main'", dispatch_ref),
                        ('github.ref_type', ref_type), ('github.ref_name', ref_name),
                        ('github.repository', 'someone/mimir'),
                        ('matrix.variant', 'lcd'), ('matrix.driver', '')):
        run = run.replace('${{ %s }}' % expr, value)
    assert '${{' not in run
    work = tmp_path / ('ws-%s-%s-%s' % (ref_type, ref_name, dispatch_ref))
    script = work / 'imaging/stage-photoframe/00-photoframe/01-run-chroot.sh'
    script.parent.mkdir(parents=True)
    script.write_text(BAKE.read_text())
    r = subprocess.run(['bash', '-e', '-c', run], cwd=work, capture_output=True, text=True)
    return r, script.read_text()


@pytest.mark.parametrize('ref_type,ref_name,dispatch_ref,channel,ref', [
    ('tag', 'v0.5.0', '', 'release', 'v0.5.0'),
    ('tag', 'v0.5.0-rc3', '', 'prerelease', 'v0.5.0-rc3'),
    ('branch', 'main', 'main', 'main', 'main'),
    ('branch', 'main', 'v0.5.0-rc3', 'prerelease', 'v0.5.0-rc3'),
    ('branch', 'main', 'some-branch', 'main', 'some-branch'),
])
def test_the_workflow_bakes_the_channel_from_the_ref(tmp_path, ref_type, ref_name,
                                                     dispatch_ref, channel, ref):
    r, bake = run_pin_step(tmp_path, ref_type, ref_name, dispatch_ref)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'REPO_CHANNEL="${PHOTOFRAME_CHANNEL:-%s}"' % channel in bake
    assert 'REPO_REF="${PHOTOFRAME_REPO_REF:-%s}"' % ref in bake
    assert 'https://github.com/someone/mimir.git' in bake


def test_the_workflow_refuses_a_tag_no_frame_could_order(tmp_path):
    r, _ = run_pin_step(tmp_path, 'tag', 'v0.5.0-beta1')
    assert r.returncode != 0 and 'vX.Y.Z' in r.stdout


def bake_channel(tmp_path, channel, ref):
    """The bake script's channel part, run on a fake boot partition."""
    text = BAKE.read_text()
    head = text[:text.index('BOOT_DIR=')]
    block = text[text.index('# ---- Update channel ----'):
                 text.index('# ---- end update channel ----')]
    boot_repo = tmp_path / 'photo_frame'
    boot_repo.mkdir()
    git(boot_repo, 'init', '-q')
    git(boot_repo, 'commit', '-q', '--allow-empty', '-m', 'x')
    commit = git(boot_repo, 'rev-parse', 'HEAD')
    r = subprocess.run(['bash', '-e', '-c',
                        head + 'BOOT_REPO="%s"\n' % boot_repo + block],
                       capture_output=True, text=True,
                       env=dict(os.environ, PHOTOFRAME_CHANNEL=channel,
                                PHOTOFRAME_REPO_REF=ref))
    return r, boot_repo, commit


def test_the_image_records_channel_ref_and_commit(tmp_path):
    r, boot_repo, commit = bake_channel(tmp_path, 'prerelease', 'v0.5.0-rc3')
    assert r.returncode == 0, r.stderr
    assert not (boot_repo / '.git').exists()
    text = (boot_repo / '.mimir-channel').read_text()
    assert 'channel=prerelease\nref=v0.5.0-rc3\ncommit=%s\n' % commit in text
    assert re.search(r'^url=https://github.com/.+\.git$', text, re.M)


@pytest.mark.parametrize('channel,ref', [
    ('release', 'v0.5.0-rc3'), ('release', 'main'), ('prerelease', 'main'), ('nightly', 'main'),
])
def test_the_bake_refuses_a_channel_that_does_not_fit_the_ref(tmp_path, channel, ref):
    assert bake_channel(tmp_path, channel, ref)[0].returncode != 0


def test_first_boot_sets_git_up_through_update_sh_not_at_main():
    setup = SETUP.read_text()
    assert 'scripts/update.sh --init' in setup
    assert 'origin main' not in setup and 'origin/main' not in setup
    bake = BAKE.read_text()
    assert bake.index('cat > "${BOOT_REPO}/.mimir-channel"') > bake.index('rm -rf "${BOOT_REPO}/.git"')


# --------------------------------------------------------------------------
# Every changed script is valid bash
# --------------------------------------------------------------------------

@pytest.mark.parametrize('script', [
    'scripts/update.sh', 'scripts/setup_pi.sh', 'scripts/deploy_update.sh',
    'scripts/photo_frame_bootstrap.sh',
    'imaging/stage-photoframe/00-photoframe/01-run-chroot.sh',
])
def test_script_syntax(script):
    r = subprocess.run(['bash', '-n', str(REPO / script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
