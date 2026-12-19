"""The ready-made image on first boot: what it leaves to the owner, and that
it cannot hang.

  * a time zone chosen in Raspberry Pi Imager stays (setup used to force
    Europe/Berlin over it)
  * SSH is off: the image's password is public
  * the frame user's root rights stay as narrow as the code needs
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SETUP = REPO / 'scripts' / 'setup_pi.sh'
WORKFLOW = REPO / '.github/workflows/build-image.yml'


# --------------------------------------------------------------------------
# Time zone: Pi Imager's choice stays
# --------------------------------------------------------------------------

@pytest.mark.parametrize('current,expected', [
    ('UTC', 'Europe/Berlin'), ('Etc/UTC', 'Europe/Berlin'), ('', 'Europe/Berlin'),
    ('America/New_York', None), ('Europe/Berlin', None), ('Europe/Vienna', None),
])
def test_berlin_only_replaces_the_default_time_zone(tmp_path, current, expected):
    text = SETUP.read_text()
    fn = text[text.index('default_timezone() {'):]
    fn = fn[:fn.index('\n}\n') + 3]
    stub = tmp_path / 'stub'
    stub.mkdir()
    (stub / 'timedatectl').write_text(
        '#!/bin/sh\ncase "$1" in show) echo "%s";; set-timezone) echo "$2" > "%s";; esac\n'
        % (current, tmp_path / 'set'))
    (stub / 'timedatectl').chmod(0o755)
    (stub / 'cat').write_text('#!/bin/sh\nexit 1\n')    # no /etc/timezone either
    (stub / 'cat').chmod(0o755)
    r = subprocess.run(['bash', '-c', 'log() { echo "$*"; }\n%sdefault_timezone' % fn],
                       capture_output=True, text=True,
                       env=dict(os.environ, PATH='%s:%s' % (stub, os.environ['PATH'])))
    assert r.returncode == 0, r.stderr
    got = (tmp_path / 'set').read_text().strip() if (tmp_path / 'set').exists() else None
    assert got == expected


def test_network_steps_of_first_boot_have_time_limits():
    setup = SETUP.read_text()
    assert 'Acquire::http::Timeout' in setup and 'timeout -k 30 900 apt-get' in setup
    assert 'timeout -k 30 2700 su - "${FRAME_USER}" -c "bash ${REPO_DIR}/scripts/ensure_venv.sh"' in setup
    # apt's own result decides about a retry, not tee's
    fn = setup[setup.index('install_packages() {'):]
    assert 'PIPESTATUS[0]' in fn[:fn.index('\n    }\n')]


# --------------------------------------------------------------------------
# SSH on (wizard offers a new password), root rights narrow
# --------------------------------------------------------------------------

def test_ssh_is_on_and_the_wizard_offers_a_new_password():
    """Off until 19 Dec 2026; Robert: on by default, with the public
    password, and the wizard recommends changing it (test_ssh_password.py)."""
    steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['build-image']['steps']
    build = next(s for s in steps if s.get('id') == 'build')
    assert build['with']['enable-ssh'] == 1
    wizard = (REPO / 'viewer' / 'wizard.html').read_text()
    assert "fetch('/api/ssh-password'" in wizard


def test_dd_is_allowed_only_onto_the_framebuffer():
    setup = SETUP.read_text()
    dd = re.findall(r'NOPASSWD: /bin/dd(.*)$', setup, re.M)
    assert dd and all(' of\\=/dev/fb0 ' in rule for rule in dd), dd
