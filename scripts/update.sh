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

# Discard local modifications (CRLF diffs from FAT32 copy, etc.)
git reset --hard origin/main 2>/dev/null || true

# Pull latest (fast-forward only to avoid merge conflicts)
echo "Pulling latest from GitHub..."
git pull --ff-only || { echo "git pull failed — skipping"; exit 0; }

# Python packages: installs only when requirements.txt changed (or an earlier
# attempt failed), and never breaks an environment that works.
bash "$REPO_DIR/scripts/ensure_venv.sh" || echo "Python packages not updated — will retry"

echo "Update complete"
