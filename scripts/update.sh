#!/bin/bash
# Auto-update: move the code to the newest version this frame follows.
#
# Called by
#   * photo_frame_update.service at boot (ordered before the web server) and,
#     through photo_frame_update.timer, every night at 04:00 (+ up to 30 min),
#   * the web server itself when the frame goes to sleep
#     (frame/energy.py, _run_update),
#   * setup_pi.sh on first boot as `update.sh --init`: set up git only.
# Exits 0 on any failure ("skipping") so the boot carries on.
#
# WHICH VERSION — the update channel in .mimir-channel (repo root, not in git).
# Ready-made images write it when they are built
# (imaging/stage-photoframe/00-photoframe/01-run-chroot.sh):
#   main        follow branch main. Also what a frame WITHOUT the file does —
#               a frame installed from git, i.e. a developer's frame.
#   release     the newest stable tag vX.Y.Z that is newer than the current one
#   prerelease  the newest tag vX.Y.Z or vX.Y.Z-rcN newer than the current one
# A release/prerelease frame never moves to main and never to an older tag.
# To move a frame to another channel, edit `channel=` in that file.
#
# NEVER BROKEN: every network call has a time limit, the checkout moves only
# once the target commit is here, local edits (CRLF from a FAT32 copy, ...)
# are discarded.
#
# NEW CODE MUST RUN: after the code changed the services are restarted
# (restart_if_needed) — except at boot, where they start after this anyway,
# and while the frame sleeps: the sleep lives only in the server process, a
# restart would forget it (a manual "sleep now" would leave a dark panel the
# server believes awake). Then .mimir-restart-pending stays behind and the
# server restarts itself a minute after the next wake (frame/energy.py).
#
# Can be sourced (tests, deploy_update.sh): then it only defines functions.

REPO_DIR="${MIMIR_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CHANNEL_FILE="${REPO_DIR}/.mimir-channel"
RESTART_MARKER="${REPO_DIR}/.mimir-restart-pending"
DEFAULT_URL="https://github.com/rwkaspar/mimir.git"
SERVER_UNIT="photo_frame_server"
DISPLAY_UNITS="photo_frame_slideshow photo_frame_eink"
# Time limits (seconds). The boot unit and the server's sleep hook each give
# the whole run 120 s, so the default list + fetch stays well below that.
LIST_TIMEOUT="${MIMIR_GIT_LIST_TIMEOUT:-30}"
FETCH_TIMEOUT="${MIMIR_GIT_FETCH_TIMEOUT:-60}"

say() { echo "$*"; }

# git over the network: bounded in time, never waits for a password, and gives
# up on a stalled link (below 1 kB/s for 30 s) instead of trickling on.
net_git() {
    local limit="$1"
    shift
    GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=30 \
        timeout -k 5 "$limit" git -C "$REPO_DIR" "$@"
}

lgit() { git -C "$REPO_DIR" "$@"; }

# ---- channel ---------------------------------------------------------------

channel_get() {   # channel_get KEY -> value from .mimir-channel ('' if none)
    [ -f "$CHANNEL_FILE" ] || return 0
    sed -n "s/^$1=//p" "$CHANNEL_FILE" | head -1 | tr -d '\r" '
}

channel() {
    local c
    c="$(channel_get channel)"
    echo "${c:-main}"
}

# ---- tags ------------------------------------------------------------------

# pick_tag CHANNEL CURRENT < tags (one per line)
# The newest tag the channel may move to that is newer than CURRENT; nothing
# if there is none or CURRENT is not a version. Only vX.Y.Z and vX.Y.Z-rcN
# count; a release sorts after its own release candidates.
pick_tag() {
    awk -v chan="$1" -v cur="$2" '
        function key(t,   p, rc, a) {
            if (t !~ /^v[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$/) return ""
            rc = 999999999
            p = index(t, "-rc")
            if (p) { rc = substr(t, p + 3) + 0; t = substr(t, 1, p - 1) }
            split(substr(t, 2), a, ".")
            return sprintf("%09d.%09d.%09d.%09d", a[1] + 0, a[2] + 0, a[3] + 0, rc)
        }
        BEGIN { floor = key(cur) }
        floor != "" {
            k = key($1)
            if (k == "") next
            if (chan == "release" && index($1, "-rc")) next
            if (k > floor && k > best_k) { best_k = k; best = $1 }
        }
        END { if (best != "") print best }'
}

# The version HEAD is at: the newest version tag on HEAD, else the tag the
# image was built from — but only while HEAD is still that very commit.
current_tag() {
    local t head
    t="$(lgit tag --points-at HEAD 2>/dev/null | pick_tag prerelease v0.0.0-rc0)"
    if [ -z "$t" ]; then
        head="$(lgit rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null)"
        if [ -n "$head" ] && [ "$head" = "$(channel_get commit)" ]; then
            t="$(channel_get ref)"
        fi
    fi
    echo "$t"
}

remote_tags() {
    local out
    out="$(net_git "$LIST_TIMEOUT" ls-remote --tags --refs origin)" || return 1
    printf '%s\n' "$out" | sed -n 's#^.*refs/tags/##p'
}

fetch_tag() {   # fetch_tag TAG -> prints its commit, or fails
    net_git "$FETCH_TIMEOUT" fetch --quiet --no-tags origin \
        "+refs/tags/$1:refs/tags/$1" || return 1
    lgit rev-parse -q --verify "refs/tags/$1^{commit}"
}

# ---- git setup -------------------------------------------------------------

# A repo without git (image, ZIP) or with git but no commit yet (a first fetch
# that failed) gets its history here. --mixed: the files on disk are the ones
# the image brought; only the next update replaces them.
init_git() {
    local chan url ref sha
    chan="$(channel)"
    if lgit rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1; then
        if [ "$chan" = main ] && [ "$(lgit symbolic-ref -q --short HEAD)" = master ] \
                && ! lgit rev-parse -q --verify refs/heads/main >/dev/null; then
            lgit branch -m master main
        fi
        [ "$chan" = main ] && lgit branch --set-upstream-to=origin/main main >/dev/null 2>&1
        return 0
    fi
    say "Setting up git (channel ${chan})"
    if [ ! -d "${REPO_DIR}/.git" ]; then
        lgit init --quiet || return 1
    fi
    # The image names the repo it was built from; otherwise an existing origin
    # stays, and a repo without one gets the project's.
    url="$(channel_get url)"
    if lgit remote get-url origin >/dev/null 2>&1; then
        [ -z "$url" ] || lgit remote set-url origin "$url" || return 1
    else
        lgit remote add origin "${url:-$DEFAULT_URL}" || return 1
    fi
    if [ "$chan" = main ]; then
        net_git "$FETCH_TIMEOUT" fetch --quiet origin main || { say "git fetch failed"; return 1; }
        sha="$(lgit rev-parse -q --verify 'refs/remotes/origin/main^{commit}')" || return 1
        lgit symbolic-ref HEAD refs/heads/main || return 1
        lgit reset --quiet --mixed "$sha" || return 1
        lgit branch --set-upstream-to=origin/main main >/dev/null 2>&1
    else
        ref="$(channel_get ref)"
        [ -n "$ref" ] || { say ".mimir-channel names no ref"; return 1; }
        sha="$(fetch_tag "$ref")" || { say "git fetch of ${ref} failed"; return 1; }
        lgit update-ref --no-deref HEAD "$sha" || return 1
        lgit reset --quiet --mixed "$sha" || return 1
    fi
    say "git ready at $(lgit rev-parse --short HEAD)"
}

# ---- update ----------------------------------------------------------------

# Move the code to what the channel wants. 0 = up to date or moved,
# 1 = could not tell or could not get there (nothing changed then).
update_code() {
    local chan cur target sha tags
    chan="$(channel)"
    # A run killed half-way (power cut, time limit) leaves index.lock behind,
    # and every later git command would refuse. Remove it if no git runs.
    if [ -f "${REPO_DIR}/.git/index.lock" ] && ! pgrep -u "$(id -u)" -x git >/dev/null 2>&1; then
        rm -f "${REPO_DIR}/.git/index.lock"
    fi
    init_git || return 1
    case "$chan" in
        main)
            net_git "$FETCH_TIMEOUT" fetch --quiet origin main || { say "git fetch failed"; return 1; }
            sha="$(lgit rev-parse -q --verify 'refs/remotes/origin/main^{commit}')" \
                || { say "origin/main missing"; return 1; }
            lgit reset --quiet --hard "$sha" || { say "git reset failed"; return 1; }
            lgit branch --set-upstream-to=origin/main main >/dev/null 2>&1
            ;;
        release|prerelease)
            cur="$(current_tag)"
            if [ -z "$cur" ]; then
                say "Cannot tell which version this is (no version tag on HEAD) — staying"
                return 1
            fi
            tags="$(remote_tags)" || { say "Could not list the versions"; return 1; }
            target="$(printf '%s\n' "$tags" | pick_tag "$chan" "$cur")"
            if [ -z "$target" ]; then
                say "Up to date (${cur}, channel ${chan})"
                return 0
            fi
            say "New version: ${cur} -> ${target}"
            sha="$(fetch_tag "$target")" || { say "git fetch of ${target} failed"; return 1; }
            if lgit symbolic-ref -q HEAD >/dev/null; then
                lgit checkout --quiet --detach || return 1
            fi
            lgit reset --quiet --hard "$sha" || { say "git reset failed"; return 1; }
            ;;
        *)
            say "Unknown update channel '${chan}' in ${CHANNEL_FILE} — not updating"
            return 1
            ;;
    esac
    return 0
}

# ---- restart ---------------------------------------------------------------

in_server_cgroup() {   # called from the server itself (sleep hook)?
    grep -q "${SERVER_UNIT}.service" /proc/self/cgroup 2>/dev/null
}

frame_state() {   # awake | asleep | unknown — asked from the server
    python3 - "${PORT:-8080}" <<'PY' 2>/dev/null || echo unknown
import json, sys, urllib.request
with urllib.request.urlopen('http://127.0.0.1:%s/schedule' % sys.argv[1], timeout=5) as r:
    print('asleep' if json.load(r).get('sleeping') else 'awake')
PY
}

restart_if_needed() {
    [ -f "$RESTART_MARKER" ] || return 0
    if [ "${MIMIR_UPDATE_RESTART:-auto}" = no ]; then
        say "New code is on disk; not restarting (MIMIR_UPDATE_RESTART=no)"
        return 0
    fi
    if ! systemctl is-active --quiet "$SERVER_UNIT"; then
        # Boot: the server starts after this unit, with the new code.
        rm -f "$RESTART_MARKER"
        return 0
    fi
    if in_server_cgroup; then
        say "New code is on disk; the server restarts after the frame wakes up"
        return 0
    fi
    case "$(frame_state)" in
        awake) ;;
        asleep)
            say "New code is on disk; the frame sleeps — the server restarts after the wake"
            return 0 ;;
        *)
            say "New code is on disk; the server did not answer — restart left for later"
            return 0 ;;
    esac
    say "Restarting the frame's services for the new code"
    rm -f "$RESTART_MARKER"
    # --no-block: at 04:00 this runs inside photo_frame_update.service, which
    # is ordered before the server; a blocking restart waited for this very
    # unit to finish — both hung until the unit's time limit killed us.
    if ! sudo -n systemctl --no-block restart "$SERVER_UNIT"; then
        say "Could not restart ${SERVER_UNIT} (sudoers rule missing?) — next boot runs the new code"
        touch "$RESTART_MARKER"
        return 0
    fi
    local unit
    for unit in $DISPLAY_UNITS; do
        if systemctl is-active --quiet "$unit"; then
            sudo -n systemctl --no-block restart "$unit" || say "Could not restart ${unit}"
        fi
    done
}

# ---- main ------------------------------------------------------------------

main() {
    cd "$REPO_DIR" || exit 0
    if [ "$1" = "--init" ]; then
        # First boot: set up git, retrying on a slow or flaky link. Longer
        # limits than the nightly run: the first fetch brings all the history.
        local attempt pause
        FETCH_TIMEOUT="${MIMIR_GIT_INIT_TIMEOUT:-900}"
        for attempt in 1 2 3 4; do
            init_git && return 0
            pause=$((attempt * 20))
            [ "$attempt" -lt 4 ] && { say "git setup failed (attempt ${attempt}/4) — again in ${pause} s"; sleep "$pause"; }
        done
        say "git setup failed 4 times — the daily update tries again"
        return 1
    fi

    local before after
    before="$(lgit rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null)"
    say "Updating (channel $(channel))..."
    if ! update_code; then
        say "Update skipped"
    fi
    after="$(lgit rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null)"
    if [ -n "$after" ] && [ "$before" != "$after" ]; then
        say "Code moved: ${before:0:7} -> ${after:0:7}"
        touch "$RESTART_MARKER"
    fi

    # Python packages: installs only when requirements.txt changed (or an
    # earlier attempt failed), and never breaks an environment that works.
    bash "$REPO_DIR/scripts/ensure_venv.sh" || say "Python packages not updated — will retry"

    restart_if_needed
    say "Update complete"
    return 0
}

# Everything runs from inside main: git may replace this very file while it
# runs, and bash reads a script as it goes.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
    exit $?
fi
