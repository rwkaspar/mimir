#!/bin/bash
# Auto-update: pull latest code from GitHub on boot.
# Designed to be run as a systemd oneshot before the server starts.
# Exits cleanly on any failure so boot continues.

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
cd "$REPO_DIR"

# Skip if no network
if ! timeout 5 ping -c1 github.com &>/dev/null; then
    echo "No network — skipping update"
    exit 0
fi

# Fetch, then move to exactly what GitHub has. Not `git pull`: a frame whose
# first fetch failed during setup has a branch without commits and without an
# upstream, and pull then refuses for ever ("no tracking information") — seen
# on the first frame set up from an image. Resetting to origin/main needs
# neither, and also discards local modifications (CRLF diffs from a FAT32
# copy, etc.).
echo "Pulling latest from GitHub..."
git fetch --quiet origin main || { echo "git fetch failed — skipping"; exit 0; }
git reset --hard origin/main || { echo "git reset failed — skipping"; exit 0; }
git branch --set-upstream-to=origin/main main >/dev/null 2>&1 || true

# Python packages: installs only when requirements.txt changed (or an earlier
# attempt failed), and never breaks an environment that works.
bash "$REPO_DIR/scripts/ensure_venv.sh" || echo "Python packages not updated — will retry"

echo "Update complete"
