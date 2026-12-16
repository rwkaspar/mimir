#!/bin/bash
# Update an already-running photo frame by hand, right now, and restart it.
# Run on the Pi: bash ~/digital_photo_frame/scripts/deploy_update.sh
#
# Moves the code exactly like the automatic update (scripts/update.sh): to
# main on a frame installed from git, to the newest release (candidate) on a
# frame from a release image — see the channel in .mimir-channel.
#
# For FIRST-TIME setup, use prepare_sd.sh on the dev machine instead.
set -e

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

echo "=== Updating Photo Frame ==="

# 1. Code: the update's own functions (channel, time limits, never broken).
# shellcheck source=update.sh
source "$REPO_DIR/scripts/update.sh"
echo "Channel: $(channel)"
update_code || { echo "update failed"; exit 1; }
echo "Code at $(git log -1 --format='%h %ci')"

# 2. Patch config: add new fields if missing
if [ -f config_frame.yaml ]; then
    if ! grep -q '^setup_complete:' config_frame.yaml; then
        sed -i '1s/^/setup_complete: true\n/' config_frame.yaml
    fi
    if ! grep -q '^energy_save:' config_frame.yaml; then
        echo -e "\nenergy_save:\n  method: ddcci" >> config_frame.yaml
    fi
    if ! grep -q '^videos:' config_frame.yaml; then
        echo -e "\nvideos:\n  enabled: true\n  max_duration: 60\n  max_filesize_mb: 4096" >> config_frame.yaml
    fi
    if grep -q 'local_api_base' config_frame.yaml; then
        sed -i '/local_api_base/d' config_frame.yaml
    fi
fi

# 2b. Install ffmpeg if missing (added 2026-05 for video support)
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "Installing ffmpeg (needed for video transcoding)..."
    sudo apt-get install -y --fix-missing ffmpeg || echo "WARNING: ffmpeg install failed"
fi

# 3. Python packages (only when requirements.txt changed)
bash "$REPO_DIR/scripts/ensure_venv.sh" || echo "WARNING: Python packages not updated"

# 4. Restart services: the server, then whichever display service runs.
sudo systemctl restart photo_frame_server
sleep 2
for unit in photo_frame_slideshow photo_frame_eink; do
    if systemctl is-active --quiet "$unit"; then
        sudo systemctl restart "$unit"
    fi
done
rm -f "$REPO_DIR/.mimir-restart-pending"
echo "Services restarted"

echo "=== Done! ==="
