#!/bin/bash
# Make sure the frame's Python environment (venv) holds everything in
# requirements.txt. Run as the frame user:
#
#   * by setup_pi.sh on first boot,
#   * before every start of the web server (ExecStartPre),
#   * by update.sh after an update.
#
# Why this exists: on the first image that was booted on a real frame, the
# downloads timed out on a slow Wi-Fi link, setup carried on regardless, and
# the web server then crashed every ten seconds on "No module named 'yaml'"
# while the panel said "starting…" forever. So:
#
#   1. Packages come from the wheels baked into the image
#      (/opt/mimir-wheels) — no internet needed, nothing to time out.
#   2. Only if those do not cover requirements.txt (source install, or an
#      update that changed it) they are downloaded, with patience.
#   3. "Done" is recorded only after success, so a failed run is repeated on
#      the next start instead of being forgotten.
#   4. What is going on is written to .startup_status, which the panel shows
#      when the server stays away.
#
# Exit 0: environment usable. Exit 1: not usable (the caller retries).

REPO_DIR="${MIMIR_REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
VENV="${REPO_DIR}/venv"
REQ="${REPO_DIR}/requirements.txt"
STAMP="${VENV}/.requirements_ok"
STATUS="${REPO_DIR}/.startup_status"
WHEELS="${MIMIR_WHEEL_DIR:-/opt/mimir-wheels}"
PIP_LOG="${REPO_DIR}/.pip_last.log"

say() { echo "ensure_venv: $1"; }
status() { printf '%s\n' "$1" > "$STATUS" 2>/dev/null || true; }
req_hash() { md5sum "$REQ" 2>/dev/null | cut -d' ' -f1; }

if [ ! -f "$REQ" ]; then
    say "no requirements.txt in ${REPO_DIR}"
    exit 1
fi

WANT="$(req_hash)"
if [ -x "${VENV}/bin/python" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$WANT" ]; then
    rm -f "$STATUS"
    exit 0
fi

# A venv that already runs the server is never made worse by a failed attempt
# below: remember whether it works now.
usable() { "${VENV}/bin/python" -c "import yaml, PIL, requests, segno" >/dev/null 2>&1; }

if [ ! -x "${VENV}/bin/python" ] || ! "${VENV}/bin/python" -c "import sys" >/dev/null 2>&1; then
    say "creating ${VENV}"
    status "packages:creating"
    rm -rf "$VENV"
    python3 -m venv "$VENV" || { say "python3 -m venv failed"; status "packages:failed"; exit 1; }
fi

PIP="${VENV}/bin/pip"
: > "$PIP_LOG" 2>/dev/null || PIP_LOG=/dev/null

if [ -d "$WHEELS" ] && [ -n "$(ls -A "$WHEELS" 2>/dev/null)" ]; then
    say "installing from ${WHEELS} (no internet needed)"
    status "packages:local"
    if "$PIP" install --quiet --no-index --find-links "$WHEELS" -r "$REQ" >> "$PIP_LOG" 2>&1; then
        echo "$WANT" > "$STAMP"
        rm -f "$STATUS"
        say "done (from the image)"
        exit 0
    fi
    say "the baked wheels do not cover requirements.txt — downloading instead"
fi

# Download. A Pi Zero on a weak Wi-Fi link can drop to a few kB/s: wait long
# for each read and resume a broken download rather than start over.
EXTRA=()
if "$PIP" install --help 2>/dev/null | grep -q -- '--resume-retries'; then
    EXTRA+=(--resume-retries 30)
fi
for attempt in 1 2 3; do
    say "downloading packages (attempt ${attempt}/3)"
    status "packages:download:${attempt}"
    if "$PIP" install --quiet --timeout 120 --retries 10 "${EXTRA[@]}" -r "$REQ" >> "$PIP_LOG" 2>&1; then
        echo "$WANT" > "$STAMP"
        rm -f "$STATUS"
        say "done (downloaded)"
        exit 0
    fi
    tail -n 5 "$PIP_LOG" 2>/dev/null | sed 's/^/ensure_venv:   /'
    sleep 5
done

if usable; then
    # e.g. an update changed requirements.txt while the frame is offline: the
    # server still runs with what it has, and the next start tries again.
    say "WARNING: packages not up to date, but the environment works — carrying on"
    rm -f "$STATUS"
    exit 0
fi
say "ERROR: Python packages could not be installed (see ${PIP_LOG})"
status "packages:failed"
exit 1
