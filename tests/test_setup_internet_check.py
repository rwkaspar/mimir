"""scripts/setup_pi.sh on a fresh card: is there internet, and if not, the
setup hotspot (rc3, December 2026).

"No internet" used to mean "8.8.8.8 does not answer a ping within ~65 s":
routers that drop pings, and a Wi-Fi set up in Raspberry Pi Imager that
needed longer, ended in the setup hotspot, which took the working Wi-Fi
down. And a setup server that crashed on start left the card waiting in
silence for ever. The block is run here in bash with nmcli, ping, ip and
sleep stood in for (sleep moves a clock instead of waiting).
"""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

SETUP_PI = (REPO / 'scripts' / 'setup_pi.sh').read_text()
BLOCK = SETUP_PI[SETUP_PI.index('# ---- Check internet'):
                 SETUP_PI.index('# ---- System packages')]

PRELUDE = r'''
T="$1"
SETUP_LOG=/dev/null
REPO_DIR="$T/repo"
log() { echo "LOG $*"; }
show() { echo "SHOW $*"; }
clock() { cat "$T/clock"; }
sleep() { echo $(( $(clock) + ${1%.*} )) > "$T/clock"; [ "$(clock)" -lt 3000 ] || exit 99; }
ping() { [ -f "$T/ping_ok" ]; }
rfkill() { :; }
devices() { :; }
routes() { :; }
nmcli() {
    case "$*" in
        "networking connectivity check") cat "$T/connectivity" 2>/dev/null || echo none ;;
        "-t -f DEVICE,TYPE,STATE,CONNECTION device") devices ;;
        "-t -f TYPE,NAME connection show") cat "$T/profiles" 2>/dev/null ;;
        "-t -f TYPE device status") echo wifi ;;
        *) : ;;
    esac
}
ip() {
    case "$1 $2 $3" in
        "route show default") routes | grep -qx "$5" && echo "default via 192.168.1.1 dev $5" ;;
        *) echo "wlan0: <UP>" ;;
    esac
}
python3() {
    echo run >> "$T/server_runs"
    echo "SERVER $(wc -l < "$T/server_runs")"
    server "$(wc -l < "$T/server_runs")"
}
server() { touch "$T/ping_ok"; return 0; }
'''


def run_block(tmp_path, scenario):
    (tmp_path / 'clock').write_text('0')
    script = PRELUDE + scenario + '\n' + BLOCK + '\necho "DONE at $(clock)"\n'
    (tmp_path / 'run.sh').write_text(script)
    r = subprocess.run(['bash', str(tmp_path / 'run.sh'), str(tmp_path)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'DONE' in r.stdout, r.stdout + r.stderr
    return r.stdout


def test_setup_counts_networkmanagers_word_where_pings_are_dropped(tmp_path):
    (tmp_path / 'connectivity').write_text('full\n')
    out = run_block(tmp_path, '')
    assert 'SERVER' not in out and 'hotspot' not in out


def test_setup_counts_a_wifi_with_a_default_route(tmp_path):
    out = run_block(tmp_path, '''
devices() { echo "wlan0:wifi:connected:preconfigured"; }
routes() { echo wlan0; }''')
    assert 'SERVER' not in out


def test_setup_counts_a_cable(tmp_path):
    out = run_block(tmp_path, '''
devices() { echo "eth0:ethernet:connected:Wired connection 1"; echo "wlan0:wifi:disconnected:"; }
routes() { echo eth0; }''')
    assert 'SERVER' not in out


def test_setup_waits_longer_for_a_wifi_set_up_in_the_imager(tmp_path):
    (tmp_path / 'profiles').write_text('802-11-wireless:preconfigured\n')
    out = run_block(tmp_path, '''
devices() { [ "$(clock)" -ge 90 ] && echo "wlan0:wifi:connected:preconfigured"; }
routes() { [ "$(clock)" -ge 90 ] && echo wlan0; }''')
    assert 'SERVER' not in out and 'Network available after 90 s' in out


def test_setup_never_starts_the_hotspot_over_a_connected_wifi(tmp_path):
    out = run_block(tmp_path, '''
devices() { echo "wlan0:wifi:connected:preconfigured"; }
routes() { [ "$(clock)" -ge 400 ] && echo wlan0; }''')
    assert 'SERVER' not in out and 'no hotspot' in out


def test_our_own_hotspot_is_not_a_network(tmp_path):
    (tmp_path / 'profiles').write_text('802-11-wireless:hotspot\n')
    out = run_block(tmp_path, '''
devices() { [ -f "$T/ping_ok" ] || echo "wlan0:wifi:connected:hotspot"; }
routes() { echo wlan0; }''')
    assert 'SERVER 1' in out
    assert 'Waiting up to 30 s' in out                       # no saved Wi-Fi: short wait


def test_a_crashing_setup_server_is_logged_and_started_again(tmp_path):
    out = run_block(tmp_path, '''
server() {
    if [ "$1" -lt 3 ]; then echo "Traceback: ImportError"; return 1; fi
    touch "$T/ping_ok"; return 0
}''')
    assert 'SERVER 1' in out and 'SERVER 3' in out and 'SERVER 4' not in out
    assert out.count('wifi_setup_server.py failed (exit 1)') == 2
    assert 'Internet connected!' in out
