#!/bin/bash -e
# Runs inside the image chroot. Bakes the photo-frame app and a first-boot
# bootstrap into the image. The heavy apt packages are already installed by
# 00-packages, so first boot only has to build the venv and wire up services
# (via the existing scripts/setup_pi.sh), which is fast.
#
# We deliberately reuse the proven provisioning flow instead of hardcoding a
# user at build time: photo_frame_bootstrap.sh detects whatever user Pi Imager
# created on first boot and sets everything up for it.

REPO_URL="${PHOTOFRAME_REPO_URL:-https://github.com/rwkaspar/mimir.git}"
REPO_REF="${PHOTOFRAME_REPO_REF:-main}"
# Update channel the frame follows (scripts/update.sh): main, release (built
# from a vX.Y.Z tag: newer releases only) or prerelease (built from vX.Y.Z-rcN:
# newer release candidates and releases). The workflow sets it from the ref.
REPO_CHANNEL="${PHOTOFRAME_CHANNEL:-main}"
case "$REPO_CHANNEL" in
    main) ;;
    release)
        [[ "$REPO_REF" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
            || { echo "channel release needs a vX.Y.Z tag, got '${REPO_REF}'"; exit 1; } ;;
    prerelease)
        [[ "$REPO_REF" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$ ]] \
            || { echo "channel prerelease needs a vX.Y.Z(-rcN) tag, got '${REPO_REF}'"; exit 1; } ;;
    *) echo "unknown update channel: $REPO_CHANNEL"; exit 1 ;;
esac
# Which display this image is for: lcd (HDMI screen) or eink (SPI e-paper) —
# and for e-ink, which panel (eink.driver, e.g. waveshare:epd7in3e or inky).
# One image per display (see .github/workflows/build-image.yml): the frame
# never installs software or switches services at the owner's home, and an
# e-ink panel shows the setup screen from its first start. The packages each
# variant needs are packages-lcd / packages-eink next to this script; the
# workflow appends the right one to 00-packages.
VARIANT="${PHOTOFRAME_VARIANT:-lcd}"
EINK_DRIVER="${PHOTOFRAME_EINK_DRIVER:-}"
case "$VARIANT" in lcd|eink) ;; *) echo "unknown variant: $VARIANT"; exit 1 ;; esac
if [ "$VARIANT" = "eink" ]; then
    case "$EINK_DRIVER" in
        waveshare:?*) EINK_LIB=waveshare ;;
        inky) EINK_LIB=inky ;;
        *) echo "e-ink image needs a panel (PHOTOFRAME_EINK_DRIVER), got '${EINK_DRIVER}'"; exit 1 ;;
    esac
fi
BOOT_DIR="/boot/firmware"
BOOT_REPO="${BOOT_DIR}/photo_frame"

echo "Baking photo-frame app from ${REPO_URL}@${REPO_REF} (variant: ${VARIANT} ${EINK_DRIVER}, channel: ${REPO_CHANNEL})"

# App repo onto the boot partition; the bootstrap copies it to the detected
# user's home on first boot.
rm -rf "${BOOT_REPO}"
git clone --depth 1 --branch "${REPO_REF}" "${REPO_URL}" "${BOOT_REPO}"
# Python packages into the image. First boot used to download them, on
# whatever Wi-Fi the owner has: on the first frame that booted an image the
# downloads timed out and the frame never got past "starting…". Now they are
# fetched here, at build time, and first boot installs them offline
# (scripts/ensure_venv.sh). The trial install makes the build fail if the set
# is incomplete — better here than in someone's living room.
WHEEL_DIR="/opt/mimir-wheels"
rm -rf "${WHEEL_DIR}" /tmp/mimir-wheel-venv
mkdir -p "${WHEEL_DIR}"
python3 -m venv /tmp/mimir-wheel-venv
/tmp/mimir-wheel-venv/bin/pip download --only-binary=:all: \
    -d "${WHEEL_DIR}" -r "${BOOT_REPO}/requirements.txt"
/tmp/mimir-wheel-venv/bin/pip install --no-index --find-links "${WHEEL_DIR}" \
    -r "${BOOT_REPO}/requirements.txt"
rm -rf /tmp/mimir-wheel-venv
chmod -R a+rX "${WHEEL_DIR}"
echo "Baked $(ls "${WHEEL_DIR}" | wc -l) wheels into ${WHEEL_DIR}"

# ---- Update channel ----
# Drop the .git dir to keep the boot (FAT32) partition small; setup_pi.sh
# re-initialises git on first boot (scripts/update.sh --init) — at the ref the
# image was built from, which .mimir-channel records together with the channel.
REPO_COMMIT="$(git -C "${BOOT_REPO}" rev-parse HEAD)"
rm -rf "${BOOT_REPO}/.git"
cat > "${BOOT_REPO}/.mimir-channel" <<CHANNEL
# Written when the image was built. scripts/update.sh reads it.
channel=${REPO_CHANNEL}
ref=${REPO_REF}
commit=${REPO_COMMIT}
url=${REPO_URL}
CHANNEL
echo "Update channel: ${REPO_CHANNEL} (${REPO_REF} @ ${REPO_COMMIT})"
# ---- end update channel ----

cp "${BOOT_REPO}/scripts/photo_frame_bootstrap.sh" "${BOOT_DIR}/photo_frame_bootstrap.sh"
chmod +x "${BOOT_DIR}/photo_frame_bootstrap.sh"

# ---- Variant ----
# setup_pi.sh reads this on first boot (before any mimir.yaml the owner put on
# the boot partition, which still wins). `variant_fixed` tells the wizard not
# to ask which display the frame has.
mkdir -p /etc/mimir
cat > /etc/mimir/image.yaml <<YAML
variant: ${VARIANT}
variant_fixed: true
YAML

if [ "$VARIANT" = "eink" ]; then
    cat >> /etc/mimir/image.yaml <<YAML
eink:
  driver: "${EINK_DRIVER}"
YAML
    # SPI (panel) and I2C (PiSugar, Inky EEPROM) on from the first boot.
    CONFIG_TXT="${BOOT_DIR}/config.txt"
    grep -qE '^\s*dtparam=spi=on' "$CONFIG_TXT" \
        || printf "\n# mimir e-ink panel\ndtparam=spi=on\n" >> "$CONFIG_TXT"
    grep -qE '^\s*dtparam=i2c_arm=on' "$CONFIG_TXT" \
        || printf "dtparam=i2c_arm=on\n" >> "$CONFIG_TXT"
    # The panel's library. A failure here fails the build rather than
    # shipping an image that cannot drive its panel.
    bash "${BOOT_REPO}/scripts/install_eink_libs.sh" "$EINK_LIB"
    if [ "$EINK_LIB" = "waveshare" ] && [ -d /opt/mimir-eink/waveshare_epd ] \
            && [ ! -f "/opt/mimir-eink/waveshare_epd/${EINK_DRIVER#waveshare:}.py" ]; then
        echo "waveshare_epd has no driver ${EINK_DRIVER#waveshare:}"; exit 1
    fi
fi

# i2c-dev is needed for ddcutil (DDC/CI backlight control).
echo "i2c-dev" > /etc/modules-load.d/i2c-dev.conf

# WiFi regulatory domain: without a country the domain is world/00, which makes
# the onboard brcmfmac AP (Pi Zero 2 W) restrict channels and fail client
# association. Pin it so the setup hotspot works out of the box. The runtime
# WIFI_COUNTRY env / `iw reg set` still apply; this is the persistent default.
echo "options cfg80211 ieee80211_regdom=${PHOTOFRAME_WIFI_COUNTRY:-DE}" \
    > /etc/modprobe.d/cfg80211.conf

# Default hostname so the frame is reachable at mimir.local out of the box.
# (Pi Imager's own hostname customization still overrides this if set.)
echo "mimir" > /etc/hostname
sed -i 's/127\.0\.1\.1.*/127.0.1.1\tmimir/' /etc/hosts 2>/dev/null || \
    echo "127.0.1.1	mimir" >> /etc/hosts

# Run the bootstrap once on first boot. It copies the repo to the user's home,
# installs the full setup service (setup_pi.sh), and reboots into the frame.
cat > /etc/systemd/system/photo-frame-bootstrap.service <<'UNIT'
[Unit]
Description=Photo Frame Bootstrap (first boot)
After=multi-user.target
ConditionPathExists=/boot/firmware/photo_frame_bootstrap.sh

[Service]
Type=oneshot
ExecStart=/bin/bash /boot/firmware/photo_frame_bootstrap.sh
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

systemctl enable photo-frame-bootstrap.service

# ---- Runtime trim: disable background services the frame doesn't need, so a
# 512 MB Pi Zero 2 W keeps RAM/CPU for the slideshow. avahi is kept on purpose
# (hostname.local for SSH). NetworkManager is required (WiFi/hotspot).
for unit in bluetooth hciuart triggerhappy ModemManager \
            apt-daily.timer apt-daily-upgrade.timer \
            man-db.timer fstrim.timer; do
    systemctl disable "$unit" 2>/dev/null || true
    systemctl mask "$unit" 2>/dev/null || true
done

# ---- zram swap: a compressed RAM swap gives the Zero headroom against OOM
# without hammering the SD card.
cat > /etc/default/zramswap <<'ZRAM'
# Compressed RAM swap for low-memory boards (zram-tools).
ALGO=lz4
PERCENT=50
PRIORITY=100
ZRAM
systemctl enable zramswap.service 2>/dev/null || true

echo "photo-frame bake complete (variant: ${VARIANT}, runtime trims applied)"
