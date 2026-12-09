"""The boot logo (Plymouth splash) has to match the frame's orientation.

Re-skinning it rebuilds the initramfs, which takes minutes on a Pi Zero. Seen
on a frame: orientation set to portrait in the wizard, power pulled half a
minute later to carry the frame to its place — the rebuild died with it and
the logo stayed sideways for good. So besides rebuilding on a change, the
server checks once after every start and repairs a splash that does not match.
"""
import filecmp
import logging
import os
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / 'scripts' / 'install_bootsplash.sh'
SOURCE = REPO / 'imaging' / 'plymouth' / 'photoframe' / 'anim'
INSTALLED = Path('/usr/share/plymouth/themes/photoframe/anim')
# install_bootsplash.sh writes the orientation here only after the initramfs
# was rebuilt: the logo shown at boot comes from the initramfs, and the files
# above can be new while it is still the old one (a rebuild cut short).
BUILT_FOR = 'built-for'

_lock = threading.Lock()


def matches(orientation, installed=None, source=None):
    """True/False: the splash shown at boot is the one for `orientation`
    (the right files installed AND the initramfs rebuilt with them).
    None: cannot tell (no splash sources or nothing installed) — leave alone."""
    src = Path(source or SOURCE) / orientation
    inst = Path(installed or INSTALLED)
    try:
        last = sorted(os.listdir(src))[-1]
        if not (inst / last).exists():
            return None if not inst.exists() else False
        if not filecmp.cmp(str(src / last), str(inst / last), shallow=False):
            return False
    except (OSError, IndexError):
        return None
    try:
        return (inst.parent / BUILT_FOR).read_text().strip() == orientation
    except OSError:
        return False                 # rebuild never finished (or before the mark)


def rebuild(orientation, config_path):
    """Install the splash for `orientation`. Slow. Needs the sudoers rule
    setup_pi.sh installs; without it this logs why and nothing changes."""
    if not SCRIPT.exists():
        return False
    with _lock:                       # one initramfs rebuild at a time
        try:
            done = subprocess.run(
                ['sudo', '-n', str(SCRIPT), orientation, str(config_path)],
                capture_output=True, text=True, timeout=600)
        except Exception as e:
            logger.warning("Boot splash rebuild failed: %s", e)
            return False
    if done.returncode == 0:
        logger.info("Boot splash rebuilt for %s", orientation)
        return True
    logger.warning("Boot splash rebuild failed (%s): %s", done.returncode,
                   (done.stderr or done.stdout or '').strip()[-300:])
    return False


def repair_if_needed(orientation, config_path, delay=90):
    """Background check after server start; rebuilds only when the installed
    splash is known to be the wrong one."""
    def run():
        if matches(orientation) is False:
            logger.info("Boot splash does not match orientation %s — rebuilding",
                        orientation)
            rebuild(orientation, config_path)
    t = threading.Timer(delay, run)
    t.daemon = True
    t.start()
    return t
