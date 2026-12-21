"""SSH is on in the image with the public password "photoframe"; the wizard
recommends a new one (Robert, 19 Dec 2026).

The web server never sets the password itself: it hands it, on stdin, to a
root-owned helper that setup_pi.sh installs and sudoers allows.
"""
import json
import os
import shutil
import subprocess
import urllib.request
import urllib.error
from pathlib import Path

import pytest

from harness import REPO, start_frame
from frame import routes


def call(f, method, body=None):
    data = None if body is None else (body if isinstance(body, bytes)
                                      else json.dumps(body).encode())
    req = urllib.request.Request(f.url('/api/ssh-password'), data=data, method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def helper(tmp_path, monkeypatch):
    """A stand-in for the root helper: records what it got on stdin."""
    got = tmp_path / 'got'
    script = tmp_path / 'helper'
    script.write_text('#!/bin/sh\ncat > %s\nexit ${FAIL:-0}\n' % got)
    script.chmod(0o755)
    monkeypatch.setattr(routes.PhotoFrameHandler, 'SSH_PASSWORD_HELPER', str(script))
    real_run = subprocess.run

    def run(cmd, *a, **k):          # no sudo in the test: the stand-in instead
        if cmd == ['sudo', '-n', '/usr/local/sbin/mimir-ssh-password']:
            cmd = [str(script)]
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(routes.subprocess, 'run', run)
    return got


def test_without_the_helper_nothing_is_offered(tmp_path, monkeypatch):
    monkeypatch.setattr(routes.PhotoFrameHandler, 'SSH_PASSWORD_HELPER',
                        str(tmp_path / 'missing'))
    f = start_frame(tmp_path)
    try:
        assert call(f, 'GET') == (200, {'available': False, 'changed': False})
    finally:
        f.stop()


def test_a_new_password_goes_to_the_helper_on_stdin(tmp_path, helper):
    f = start_frame(tmp_path)
    try:
        assert call(f, 'GET')[1] == {'available': True, 'changed': False}
        assert call(f, 'POST', {'password': 'Sonnenblume 42'}) == (200, {'ok': True})
        assert helper.read_text() == 'Sonnenblume 42\n'
        assert call(f, 'GET')[1]['changed'] is True
        assert f.config()['ssh']['password_changed'] is True
        assert 'Sonnenblume' not in (tmp_path / 'config_frame.yaml').read_text()
    finally:
        f.stop()


@pytest.mark.parametrize('body', [
    {'password': 'kurz'}, {'password': 'x' * 129}, {'password': 'zwei\nzeilen'},
    {'password': 12345678}, {}, b'not json'])
def test_bad_passwords_never_reach_the_helper(tmp_path, helper, body):
    f = start_frame(tmp_path)
    try:
        assert call(f, 'POST', body)[0] == 400
        assert not helper.exists()
    finally:
        f.stop()


def test_a_failing_helper_is_reported(tmp_path, helper, monkeypatch):
    monkeypatch.setenv('FAIL', '1')
    f = start_frame(tmp_path)
    try:
        assert call(f, 'POST', {'password': 'Sonnenblume 42'})[0] == 500
        assert call(f, 'GET')[1]['changed'] is False
    finally:
        f.stop()


def _render_helper(path, user):
    """The helper exactly as setup_pi.sh writes it."""
    text = (REPO / 'scripts' / 'setup_pi.sh').read_text()
    start = text.index('cat > /usr/local/sbin/mimir-ssh-password << HELPER')
    end = text.index('\nHELPER\n', start) + len('\nHELPER\n')
    block = text[start:end].replace('/usr/local/sbin/mimir-ssh-password', str(path))
    subprocess.run(['bash', '-c', block], check=True, env=dict(os.environ, FRAME_USER=user))


@pytest.mark.skipif(os.geteuid() != 0 or not shutil.which('chpasswd')
                    or not shutil.which('useradd'),
                    reason='needs root and chpasswd (the test container has both)')
def test_the_real_helper_sets_only_that_users_password(tmp_path):
    user = 'mimirtest'
    subprocess.run(['useradd', '-M', user], check=False, capture_output=True)
    subprocess.run(['chpasswd'], input=f'{user}:photoframe\n', text=True, check=True)
    helper = tmp_path / 'helper'
    _render_helper(helper, user)
    helper.chmod(0o755)               # setup_pi.sh does this after writing it

    def shadow(name):
        for line in Path('/etc/shadow').read_text().splitlines():
            if line.startswith(name + ':'):
                return line.split(':')[1]
    root_before, before = shadow('root'), shadow(user)
    short = subprocess.run([str(helper)], input='kurz\n', text=True, capture_output=True)
    assert short.returncode != 0 and shadow(user) == before
    ok = subprocess.run([str(helper)], input='Sonnenblume 42\n', text=True,
                        capture_output=True)
    assert ok.returncode == 0, ok.stderr
    assert shadow(user) != before and shadow('root') == root_before


def test_the_helper_is_root_owned_and_allowed():
    setup = (REPO / 'scripts' / 'setup_pi.sh').read_text()
    assert 'NOPASSWD: /usr/local/sbin/mimir-ssh-password' in setup
    assert 'chown root:root /usr/local/sbin/mimir-ssh-password' in setup


def test_never_from_the_setup_hotspot(tmp_path, helper):
    """The hotspot lets every phone in without the token, and its password is
    public: there anybody could set a new SSH password (rc5 review)."""
    f = start_frame(tmp_path, wifi_mode='hotspot')
    try:
        assert call(f, 'POST', {'password': 'Sonnenblume 42'})[0] == 403
        assert not helper.exists()
    finally:
        f.stop()


def test_the_limit_counts_bytes_like_the_helper(tmp_path, helper):
    f = start_frame(tmp_path)
    try:
        assert call(f, 'POST', {'password': 'ä' * 65})[0] == 400      # 130 bytes
        assert call(f, 'POST', {'password': 'ä' * 64})[0] == 200
    finally:
        f.stop()
