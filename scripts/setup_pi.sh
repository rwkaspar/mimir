#!/bin/bash
# Photo Frame — First-boot setup script
# Runs as root on the Pi. Expects the repo in the user's home directory
# (copied there by photo_frame_bootstrap.sh on first boot).
# Don't use set -e — we want to log errors, not silently abort
# (clear, cat to /dev/tty1, git config etc. can fail harmlessly)
trap 'log "ERROR on line $LINENO (exit $?)"' ERR

# Detect user and paths from script location
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
FRAME_HOME="$(dirname "$REPO_DIR")"
FRAME_USER="$(basename "$FRAME_HOME")"
PHOTOS_DIR="/srv/frame/photos"

# Log to boot partition (FAT32) so it's readable from Windows for debugging
SETUP_LOG="/boot/firmware/setup_log.txt"
log() {
    echo "$(date '+%H:%M:%S') $*" | tee -a "$SETUP_LOG"
}

# Helper: abort on critical errors (replaces set -e for important commands)
die() {
    log "FATAL: $*"
    sync
    exit 1
}

log "=== Photo Frame Setup ==="
log "User: ${FRAME_USER}, Repo: ${REPO_DIR}"

# ---- Variant: lcd (HDMI panel, native slideshow) or eink (SPI e-paper) ----
# Chosen BEFORE first boot by dropping a `mimir.yaml` onto the boot partition
# (e.g. `variant: eink` plus an `eink:` section) — it is merged into the config
# further down. On a re-run the existing config wins.
BOOT_OVERRIDE="/boot/firmware/mimir.yaml"
# The ready-made images (one for HDMI, one for e-ink) carry their variant in
# this file; it seeds a freshly created config. The boot override beats it.
IMAGE_DEFAULTS="/etc/mimir/image.yaml"
read_variant() {
    local v=""
    for f in "${REPO_DIR}/config_frame.yaml" "$BOOT_OVERRIDE" "$IMAGE_DEFAULTS"; do
        if [ -z "$v" ] && [ -f "$f" ]; then
            v="$(grep -E '^variant:' "$f" 2>/dev/null | head -1 | awk '{print $2}' | tr -d "\"'\r")"
        fi
    done
    [ "$v" = "eink" ] && echo eink || echo lcd
}
VARIANT="$(read_variant)"
log "Variant: ${VARIANT}"

# ---- Verify ----
if [ "$(id -u)" -ne 0 ]; then
    die "must run as root"
fi
if [ ! -d "$REPO_DIR" ]; then
    die "repo not found at $REPO_DIR"
fi

# ---- Show setup progress on screen ----
systemctl stop getty@tty1 2>/dev/null || true
setterm --cursor off > /dev/tty1 2>/dev/null || true
# Helper: show status on both log and display
show() {
    log "$1"
    printf '\033[2J\033[H' > /dev/tty1 2>/dev/null || true
    cat > /dev/tty1 2>/dev/null << SCREEN || true

        ==========================================

           Photo Frame  -  Setup

           $1

           Please wait...

        ==========================================
SCREEN
}

# ---- Desktop display manager conflict handling ----
# On desktop-based Pi OS images a running display manager occupies DRM/seat0,
# which keeps the slideshow from taking the display ("Could not take device",
# "Found 0 GPUs"). Disable any display manager and boot to multi-user.target.
# (Contributed idea from @romanlehmann, PR #3.)
DISPLAY_MANAGERS=(
    display-manager.service lightdm.service gdm.service gdm3.service
    sddm.service lxdm.service xdm.service
)
deactivate_display_manager() {
    log "Checking for desktop display manager conflicts..."
    for dm in "${DISPLAY_MANAGERS[@]}"; do
        if systemctl is-enabled "$dm" >/dev/null 2>&1 || systemctl is-active "$dm" >/dev/null 2>&1; then
            log "Disabling conflicting service: ${dm}"
            systemctl disable --now "$dm" 2>/dev/null || log "WARNING: could not disable ${dm}"
        fi
    done
    if systemctl set-default multi-user.target >/dev/null 2>&1; then
        log "Default target set to multi-user.target (no desktop login on boot)."
    else
        log "WARNING: failed to set default target to multi-user.target"
    fi
}
assert_no_display_manager_conflict() {
    local active_dms=()
    for dm in "${DISPLAY_MANAGERS[@]}"; do
        systemctl is-active "$dm" >/dev/null 2>&1 && active_dms+=("$dm")
    done
    if [ "${#active_dms[@]}" -gt 0 ]; then
        die "desktop display manager still active (${active_dms[*]}). This blocks the display for the slideshow. Disable it (e.g. sudo systemctl disable --now lightdm) and rerun setup."
    fi
}

# ---- Check internet (needed for apt-get) ----
# "No internet" used to mean "8.8.8.8 does not answer a ping within ~65 s".
# Routers that drop pings, and a Wi-Fi set up in Raspberry Pi Imager that
# needed longer, both ended in the setup hotspot, which took the working
# Wi-Fi down. Now NetworkManager's own check counts, and so does a Wi-Fi or
# cable connection with a default route; and the hotspot never starts while
# wlan0 is on a real network.
HOTSPOT_NAMES="PhotoFrame-Hotspot hotspot Hotspot PhotoFrame-Setup"   # frame/wifi.py HOTSPOT_PROFILES
is_hotspot_name() {
    local n
    for n in $HOTSPOT_NAMES; do [ "$1" = "$n" ] && return 0; done
    return 1
}
# wlan0 or a cable connected to something that is not our hotspot. With
# "route": and the device has a default route (a way out).
on_network() {
    local dev type state con
    while IFS=: read -r dev type state con; do
        [ "$dev" = wlan0 ] || [ "$type" = ethernet ] || continue
        case "$state" in connected|"connected "*) ;; *) continue ;; esac
        is_hotspot_name "$con" && continue
        if [ "$1" = "route" ]; then
            ip route show default dev "$dev" 2>/dev/null | grep -q . || continue
        fi
        return 0
    done < <(nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device 2>/dev/null)
    return 1
}
online() {
    ping -c 1 -W 2 8.8.8.8 &>/dev/null && return 0
    [ "$(nmcli networking connectivity check 2>/dev/null)" = "full" ] && return 0
    on_network route
}
# A Wi-Fi profile NetworkManager knows (e.g. from Raspberry Pi Imager).
wifi_profile_saved() {
    local type name
    while IFS=: read -r type name; do
        [ "$type" = "802-11-wireless" ] || continue
        is_hotspot_name "$name" || return 0
    done < <(nmcli -t -f TYPE,NAME connection show 2>/dev/null)
    return 1
}

if online; then
    log "Internet already available, skipping network wait."
else
    show "Waiting for network..."
    NET_WAIT=30
    if wifi_profile_saved; then
        NET_WAIT=120     # a Wi-Fi is configured: give it time to come up
    fi
    log "Waiting up to ${NET_WAIT} s for the network..."
    waited=0
    while [ "$waited" -lt "$NET_WAIT" ]; do
        sleep 3
        waited=$((waited + 3))
        if online; then
            log "Network available after ${waited} s."
            break
        fi
    done
fi

log "Checking internet connectivity..."
if ! online; then
    # On a real Wi-Fi without a way out yet (DHCP, router still starting):
    # wait for it rather than tearing it down for the hotspot.
    n=0
    while on_network && ! online; do
        # once, then every 5 minutes: the log lives on the boot partition
        [ $((n % 30)) -eq 0 ] && log "On a network but not online yet; waiting for it (no hotspot)..."
        n=$((n + 1))
        sleep 10
    done
fi
if ! online; then
    log "No internet. Preparing WiFi hotspot..."
    # Unblock WiFi (may be soft-blocked on fresh install without WiFi config)
    rfkill unblock wifi 2>/dev/null || true
    nmcli radio wifi on 2>/dev/null || true

    # Wait for WiFi device to appear (brcmfmac can take a while on Pi Zero 2W)
    log "Waiting for WiFi device..."
    WIFI_READY=false
    for i in $(seq 1 30); do
        if nmcli -t -f TYPE device status 2>/dev/null | grep -q wifi; then
            WIFI_READY=true
            break
        fi
        log "  WiFi not ready yet ($i/30)... $(ip link show wlan0 2>&1 | head -1)"
        sleep 2
    done
    log "WiFi ready: ${WIFI_READY}"
    log "Devices: $(nmcli -t -f DEVICE,TYPE,STATE device status 2>&1)"
    # The setup server exits 0 once the internet answers. Anything else is a
    # crash (an import error, a port in use): log it and start it again —
    # it used to fall into a silent "wait for a ping" for ever.
    attempt=0
    until online; do
        attempt=$((attempt + 1))
        log "Starting wifi_setup_server.py (attempt ${attempt})..."
        python3 "${REPO_DIR}/scripts/wifi_setup_server.py" 2>&1 | tee -a "$SETUP_LOG"
        rc=${PIPESTATUS[0]}
        if [ "$rc" -eq 0 ]; then
            online && break
            log "wifi_setup_server.py ended, but no internet yet; starting it again."
        else
            log "ERROR: wifi_setup_server.py failed (exit ${rc}); see the lines above. Starting it again..."
            show "Wi-Fi setup restarting (${attempt})..."
        fi
        if [ "$attempt" -lt 5 ]; then sleep 5; else sleep 30; fi
    done
    log "Internet connected! Continuing setup..."
    sleep 2
fi

# ---- System packages (with retry) ----
# The display runs natively (frame/slideshow.py -> /dev/fb0 + GStreamer kmssink)
# under the SYSTEM python3, so its deps come from apt, not the venv: python3-gi +
# the GStreamer introspection data (seamless video loop), python3-pil/-numpy
# (menu, clock, boot splash), python3-yaml, a TrueType font and gst-launch.
# No browser, no Wayland compositor: cog/labwc/swaybg/seatd are gone.
PACKAGES_COMMON="git python3-venv python3-dev python3-yaml python3-pil python3-numpy fonts-dejavu-core network-manager iw dnsmasq-base iptables qrencode libjpeg-dev zlib1g-dev libffi-dev libheif-dev ffmpeg fake-hwclock"
PACKAGES_LCD="python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad ddcutil i2c-tools plymouth plymouth-themes"
# E-ink: SPI + GPIO bindings for the panel driver (Waveshare lib / Inky).
PACKAGES_EINK="python3-spidev python3-gpiozero python3-lgpio python3-pip"
if [ "$VARIANT" = "eink" ]; then
    PACKAGES="$PACKAGES_COMMON $PACKAGES_EINK"
    CRITICAL_PKGS="python3-dev python3-yaml python3-pil python3-numpy libheif-dev python3-spidev python3-gpiozero"
else
    PACKAGES="$PACKAGES_COMMON $PACKAGES_LCD"
    CRITICAL_PKGS="python3-dev python3-yaml python3-pil python3-numpy python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-tools gstreamer1.0-plugins-bad libheif-dev ddcutil ffmpeg fonts-dejavu-core"
fi

MISSING_PKGS=""
for pkg in $PACKAGES; do
    if ! dpkg -s "$pkg" &>/dev/null; then
        MISSING_PKGS="$MISSING_PKGS $pkg"
    fi
done

if [ -n "$MISSING_PKGS" ]; then
    # A stalled mirror must not hold first boot for ever: apt gives up on a
    # connection that stays silent for a minute and retries each download.
    # The install itself gets no outer time limit — killing dpkg half-way
    # would break the system; a failed round is repaired (dpkg --configure)
    # and repeated. The return value is apt's, not tee's.
    APT_NET=(-o Acquire::Retries=3 -o Acquire::http::Timeout=60 -o Acquire::https::Timeout=60)
    install_packages() {
        timeout -k 30 900 apt-get "${APT_NET[@]}" update -qq 2>&1 | tee -a "$SETUP_LOG"
        apt-get "${APT_NET[@]}" install -y --fix-missing $PACKAGES 2>&1 | tee -a "$SETUP_LOG"
        local rc="${PIPESTATUS[0]}"
        [ "$rc" -eq 0 ] || dpkg --configure -a 2>&1 | tee -a "$SETUP_LOG"
        return "$rc"
    }

    show "Installing packages (this takes ~15 min)..."
    if ! install_packages; then
        log "First apt attempt failed, retrying in 10s..."
        sleep 10
        if ! install_packages; then
            log "Second apt attempt failed, retrying in 30s..."
            sleep 30
            install_packages || log "ERROR: apt-get install failed after 3 attempts"
        fi
    fi
    for pkg in $CRITICAL_PKGS; do
        if ! dpkg -s "$pkg" &>/dev/null; then
            log "WARNING: $pkg missing, attempting individual install..."
            apt-get "${APT_NET[@]}" install -y "$pkg" 2>&1 | tee -a "$SETUP_LOG"
            [ "${PIPESTATUS[0]}" -eq 0 ] || log "WARNING: could not install $pkg"
        fi
    done
    log "Packages installed."
else
    log "All packages already installed, skipping."
fi

# ---- Timezone & NTP ----
# Europe/Berlin only for a system still on the default (UTC): a time zone
# chosen in Raspberry Pi Imager's OS customisation stays.
default_timezone() {
    local tz
    tz="$(timedatectl show -p Timezone --value 2>/dev/null)"
    [ -n "$tz" ] || tz="$(cat /etc/timezone 2>/dev/null)"
    case "$tz" in
        ""|UTC|Etc/UTC|Etc/Universal|Universal|Zulu|Etc/Zulu|GMT|Etc/GMT)
            log "Time zone ${tz:-unset} -> Europe/Berlin"
            timedatectl set-timezone Europe/Berlin 2>/dev/null || true ;;
        *)
            log "Time zone ${tz} (kept)" ;;
    esac
}
log "Configuring timezone and NTP..."
default_timezone
timedatectl set-ntp true 2>/dev/null || true

# ---- Persistent journal ----
# Storage=auto silently falls back to /run (RAM) when /var/log/journal is
# missing, so every reboot wiped the logs — and with them the reason for any
# overnight fault. Keep a bounded on-disk journal instead.
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
cat > /etc/systemd/journald.conf.d/persistent.conf << 'EOF'
[Journal]
Storage=persistent
SystemMaxUse=200M
MaxRetentionSec=1year
EOF
systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
systemctl restart systemd-journald 2>/dev/null || true

# ---- i2c-dev module (needed for ddcutil / DDC/CI backlight control) ----
if ! grep -q "i2c-dev" /etc/modules-load.d/i2c-dev.conf 2>/dev/null; then
    echo "i2c-dev" > /etc/modules-load.d/i2c-dev.conf
fi
modprobe i2c-dev 2>/dev/null || true

# ---- User groups ----
echo "Setting up user groups..."
usermod -aG video,input,render,netdev,i2c "${FRAME_USER}"
# spi/gpio exist on Raspberry Pi OS; needed by the e-ink panel driver.
for grp in spi gpio; do
    getent group "$grp" >/dev/null 2>&1 && usermod -aG "$grp" "${FRAME_USER}"
done

# ---- Photos directory ----
echo "Creating photos directory..."
mkdir -p "${PHOTOS_DIR}/horizontal" "${PHOTOS_DIR}/vertical"
# Copy default placeholder images only if photos directory is empty (first run)
if [ -d "${REPO_DIR}/viewer/defaults/horizontal" ] && [ -z "$(ls -A "${PHOTOS_DIR}/horizontal/" 2>/dev/null)" ]; then
    cp "${REPO_DIR}/viewer/defaults/horizontal/"*.jpg "${PHOTOS_DIR}/horizontal/" 2>/dev/null || true
    cp "${REPO_DIR}/viewer/defaults/vertical/"*.jpg "${PHOTOS_DIR}/vertical/" 2>/dev/null || true
fi
chown -R "${FRAME_USER}:${FRAME_USER}" "${PHOTOS_DIR}"

# ---- Python venv ----
# ensure_venv.sh installs from the wheels baked into the image and only
# downloads when they are missing. It records success itself; if it fails the
# web server repeats it before every start (ExecStartPre below), so a frame
# that could not get its packages now heals on its own instead of being left
# with a server that cannot start.
# The time limit only bounds a hopeless download: what is not done by then
# the server's ExecStartPre does on the next start.
show "Installing Python dependencies..."
if timeout -k 30 2700 su - "${FRAME_USER}" -c "bash ${REPO_DIR}/scripts/ensure_venv.sh" 2>&1 | tee -a "$SETUP_LOG"; [ "${PIPESTATUS[0]}" -eq 0 ]; then
    log "Python environment ready."
else
    log "ERROR: Python packages not installed yet — the frame retries on every start."
fi

# ---- Config file ----
if [ ! -f "${REPO_DIR}/config_frame.yaml" ]; then
    echo "Creating default config..."
    cat > "${REPO_DIR}/config_frame.yaml" << 'YAML'
setup_complete: false
variant: lcd          # lcd = HDMI panel + native slideshow, eink = SPI e-paper
frame:
  name: photo-frame
  orientation: horizontal
photos:
  base_dir: /srv/frame/photos
  blur_darken: 0.6
  blur_radius: 40
  horizontal:
    width: 1920
    height: 1200
  vertical:
    width: 1200
    height: 1920
  quality: 85
  state_db: /srv/frame/photos/state.db
  tmp_dir: /tmp/frame_downloads
videos:
  enabled: true
  max_duration: 60
  max_filesize_mb: 4096
slideshow:
  interval: 30
  fade_duration: 1.0
  transition: fade
  boot_splash: true   # draw the mimir logo on fb0 at cold boot (before photo 1)
clock:
  enabled: false
  size: m
  position: br
  show_date: true
synology:
  share_urls: []
  share_passphrases: []
google_photos:
  share_urls: []
immich:
  share_urls: []
  share_passphrases: []
icloud:
  share_urls: []
nextcloud:
  share_urls: []
  share_passphrases: []
energy_save:
  method: ddcci
mqtt:
  enabled: false
  host: ''
  port: 1883
  username: ''
  password: ''
connect:
  enabled: false
  relay_url: 'https://connect.neotactiq.ai'
logging:
  level: INFO
  file: /var/log/photo_frame.log
YAML
    # Ready-made image: its variant goes into the new config. Only here, on
    # creation — a later re-run must not undo a switch made by hand.
    if [ -f "$IMAGE_DEFAULTS" ]; then
        log "Applying image defaults from ${IMAGE_DEFAULTS}..."
        python3 "${REPO_DIR}/scripts/merge_config.py" "${REPO_DIR}/config_frame.yaml" "$IMAGE_DEFAULTS" 2>&1 | tee -a "$SETUP_LOG" \
            || log "WARNING: could not apply ${IMAGE_DEFAULTS}"
    fi
    chown "${FRAME_USER}:${FRAME_USER}" "${REPO_DIR}/config_frame.yaml"
fi

# ---- Merge boot-partition overrides (variant, e-ink panel, frame name, ...) ----
# `mimir.yaml` on the boot (FAT) partition is deep-merged into the config once
# and then renamed, so later edits in the UI are never overwritten by it.
if [ -f "$BOOT_OVERRIDE" ]; then
    log "Merging ${BOOT_OVERRIDE} into config..."
    if python3 "${REPO_DIR}/scripts/merge_config.py" "${REPO_DIR}/config_frame.yaml" "$BOOT_OVERRIDE" 2>&1 | tee -a "$SETUP_LOG"; then
        mv -f "$BOOT_OVERRIDE" "${BOOT_OVERRIDE}.applied" 2>/dev/null || true
    else
        log "WARNING: could not merge ${BOOT_OVERRIDE} (left in place)"
    fi
    chown "${FRAME_USER}:${FRAME_USER}" "${REPO_DIR}/config_frame.yaml"
    VARIANT="$(read_variant)"
    log "Variant after merge: ${VARIANT}"
fi

# ---- Wi-Fi power save off (mains-powered frames) ----
# The Pi's onboard Wi-Fi sleeps between packets by default. On the first frame
# set up from an image that meant ~60 kB/s and pings of up to a second on a
# weak link: downloads timed out and the phone page crawled. A frame on a
# power supply has nothing to save; the battery e-ink frame keeps the default.
if [ "$VARIANT" != "eink" ]; then
    mkdir -p /etc/NetworkManager/conf.d
    printf '[connection]\nwifi.powersave = 2\n' \
        > /etc/NetworkManager/conf.d/mimir-wifi-powersave.conf
    iw dev wlan0 set power_save off 2>/dev/null || true
fi

# ---- Systemd services ----
show "Configuring services..."

cat > /etc/systemd/system/photo_frame_server.service << EOF
[Unit]
Description=Digital Photo Frame Viewer Server
After=network.target

[Service]
Type=simple
User=${FRAME_USER}
WorkingDirectory=${REPO_DIR}
Environment="PORT=8080"
# Never start on a broken Python environment: repair it first (seconds when
# the image's wheels are there, minutes when it has to download).
ExecStartPre=/bin/bash ${REPO_DIR}/scripts/ensure_venv.sh
TimeoutStartSec=1800
ExecStart=${REPO_DIR}/venv/bin/python -m frame.server ${REPO_DIR}/config_frame.yaml
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# The display owner. Exactly one of these is enabled, by variant.
#
# LCD: the native slideshow owns the panel directly (DRM/kmssink + fbcon) — no
# browser, no compositor. It runs under the SYSTEM python3 (python3-gi/GStreamer
# for the seamless video loop are apt packages; the venv has no gi).
cat > /etc/systemd/system/photo_frame_slideshow.service << EOF
[Unit]
Description=mimir native slideshow (photos + videos, no browser)
After=network.target photo_frame_server.service
Wants=photo_frame_server.service
Conflicts=display-manager.service

[Service]
Type=simple
User=${FRAME_USER}
SupplementaryGroups=video input render
TTYPath=/dev/tty1
WorkingDirectory=${REPO_DIR}
# Quit Plymouth so it releases the DRM master before the slideshow grabs it.
# ('+' = run as root; ExecStartPre otherwise runs as User=.)
ExecStartPre=+-/usr/bin/plymouth quit
ExecStart=/usr/bin/python3 -m frame.slideshow ${REPO_DIR}/config_frame.yaml
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

# E-ink: wake -> sync -> draw one image -> set the RTC alarm -> power off.
# Stays up instead (redrawing on a timer) while in setup mode, on external power
# or without a PiSugar. See frame/eink_cycle.py.
cat > /etc/systemd/system/photo_frame_eink.service << EOF
[Unit]
Description=mimir e-ink cycle (draw one image, then sleep)
After=network.target photo_frame_server.service
Wants=photo_frame_server.service

[Service]
Type=simple
User=${FRAME_USER}
SupplementaryGroups=spi gpio i2c
WorkingDirectory=${REPO_DIR}
Environment="PYTHONPATH=/opt/mimir-eink"
ExecStart=/usr/bin/python3 -m frame.eink_cycle ${REPO_DIR}/config_frame.yaml
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

# Diagnostic logger for the USB touch panel's presence (LCD builds). Harmless
# without a touch panel.
cat > /etc/systemd/system/touch-watch.service << EOF
[Unit]
Description=Touch USB presence watchdog (diagnostic logging)
After=multi-user.target

[Service]
Type=simple
ExecStart=${REPO_DIR}/scripts/touch-watch.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Retire the old browser kiosk (labwc + cog) if an earlier setup installed it:
# it and the native slideshow both need the DRM master and must never co-run.
for old in photo_frame_cage photo_frame_cursor_hide; do
    if [ -f "/etc/systemd/system/${old}.service" ]; then
        log "Removing retired unit ${old}.service"
        systemctl disable --now "${old}.service" 2>/dev/null || true
        rm -f "/etc/systemd/system/${old}.service"
        rm -rf "/etc/systemd/system/${old}.service.d"
    fi
done

cat > /etc/systemd/system/photo_frame_update.service << EOF
[Unit]
Description=Digital Photo Frame Auto-Update
After=network-online.target
Wants=network-online.target
Before=photo_frame_server.service

[Service]
Type=oneshot
User=${FRAME_USER}
WorkingDirectory=${REPO_DIR}
ExecStart=${REPO_DIR}/scripts/update.sh
TimeoutStartSec=120
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/photo_frame_update.timer << 'EOF'
[Unit]
Description=Daily auto-update for photo frame

[Timer]
OnCalendar=*-*-* 04:00:00
RandomizedDelaySec=1800
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ---- Polkit rule (NetworkManager without sudo for frame_user) ----
echo "Setting up polkit..."
cat > /etc/polkit-1/rules.d/10-photo-frame-wifi.rules << EOF
// Allow photo frame user to manage WiFi via NetworkManager
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager.") === 0 &&
        subject.user === "${FRAME_USER}") {
        return polkit.Result.YES;
    }
});
EOF

# ---- SSH password helper ----
# SSH is on in the published image with the public password "photoframe";
# the wizard offers to change it. This root-owned helper sets the password of
# the frame user only, read as one line from stdin (never from the command
# line, where `ps` would show it). Root-owned and outside the repo, so an
# update of the repo cannot change what it does.
cat > /usr/local/sbin/mimir-ssh-password << HELPER
#!/bin/sh
set -eu
IFS= read -r pw || true
n=\$(printf '%s' "\$pw" | wc -m)
if [ "\$n" -lt 8 ] || [ "\$n" -gt 128 ]; then
    echo "password must have 8 to 128 characters" >&2
    exit 2
fi
printf '%s:%s\n' '${FRAME_USER}' "\$pw" | /usr/sbin/chpasswd
HELPER
chown root:root /usr/local/sbin/mimir-ssh-password
chmod 755 /usr/local/sbin/mimir-ssh-password

# ---- Sudoers (iptables for captive portal) ----
echo "Setting up sudoers..."
# sudo matches a rule against the command's REAL path. ddcutil is /usr/bin/ddcutil
# on Debian; an earlier version of this file named /usr/sbin/ddcutil, a path that
# does not exist — so the rule never matched and every backlight/standby call
# only worked while some earlier interactive `sudo` had left a cached password
# behind (Raspberry Pi OS sets timestamp_type=global). Unattended, sleep and
# wake then failed with "a password is required", which looked exactly like a
# flaky DDC bus. Resolve the real paths instead of guessing them.
DDCUTIL_BIN="$(command -v ddcutil 2>/dev/null || echo /usr/bin/ddcutil)"
IPTABLES_BIN="$(command -v iptables 2>/dev/null || echo /usr/sbin/iptables)"
# dd only with the exact arguments the code uses (black out / draw to
# /dev/fb0): a bare `dd` rule let the frame user write any file as root.
# ('=' must be escaped in sudoers arguments.) The server may restart itself
# after an update (scripts/update.sh, frame/energy.py _run_update).
cat > /etc/sudoers.d/photo-frame << EOF
${FRAME_USER} ALL=(ALL) NOPASSWD: ${IPTABLES_BIN}
${FRAME_USER} ALL=(ALL) NOPASSWD: ${DDCUTIL_BIN}
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart photo_frame_server
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl --no-block restart photo_frame_server
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl --no-block restart photo_frame_slideshow
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl --no-block restart photo_frame_eink
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl stop photo_frame_slideshow
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl start photo_frame_slideshow
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart photo_frame_slideshow
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl stop photo_frame_eink
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl start photo_frame_eink
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart photo_frame_eink
${FRAME_USER} ALL=(ALL) NOPASSWD: /sbin/poweroff
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/local/sbin/mimir-ssh-password
${FRAME_USER} ALL=(ALL) NOPASSWD: ${REPO_DIR}/scripts/install_bootsplash.sh
${FRAME_USER} ALL=(ALL) NOPASSWD: ${REPO_DIR}/scripts/switch_variant.sh
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/dd if\=/dev/zero of\=/dev/fb0 bs\=1M count\=10
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/dd if\=/tmp/slideshow_ring.raw of\=/dev/fb0 bs\=4M
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/dd if\=/tmp/native_ui.raw of\=/dev/fb0 bs\=4M
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/bin/setterm
${FRAME_USER} ALL=(ALL) NOPASSWD: /sbin/shutdown
${FRAME_USER} ALL=(ALL) NOPASSWD: /sbin/reboot
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/bin/tailscale up *
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/bin/tailscale status
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/bin/tailscale status --json
${FRAME_USER} ALL=(ALL) NOPASSWD: /usr/bin/pkill -f tailscale up
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/sh -c setterm --cursor off --blank force --powerdown 0 > /dev/tty1
${FRAME_USER} ALL=(ALL) NOPASSWD: /bin/sh -c curl -fsSL https\://tailscale.com/install.sh | sh
EOF
chmod 440 /etc/sudoers.d/photo-frame
visudo -c -f /etc/sudoers.d/photo-frame >/dev/null 2>&1 || log "WARNING: sudoers file failed validation"

# ---- Quiet boot ----
echo "Configuring quiet boot..."
CMDLINE="/boot/firmware/cmdline.txt"
if [ -f "$CMDLINE" ]; then
    # Add quiet boot params if not present
    for param in "quiet" "loglevel=0" "vt.global_cursor_default=0" "logo.nologo" "systemd.show_status=false"; do
        if ! grep -q "$param" "$CMDLINE"; then
            sed -i "s/$/ $param/" "$CMDLINE"
        fi
    done
    # Move the boot console off tty1 (the VT the slideshow takes over) so kernel
    # and systemd messages never appear where the frame will be — tty1 stays
    # black until the display starts. Debug console remains on tty3.
    sed -i "s/console=tty1/console=tty3/" "$CMDLINE"
fi

# Hide the firmware rainbow splash shown before the kernel loads.
CONFIG="/boot/firmware/config.txt"
if [ -f "$CONFIG" ] && ! grep -q "^disable_splash=1" "$CONFIG"; then
    printf "\n# Hide firmware rainbow splash\ndisable_splash=1\n" >> "$CONFIG"
fi

# ---- Boot splash (Plymouth: logo + spinner, rotated to the orientation) ----
if [ "$VARIANT" != "eink" ] && [ -f "${REPO_DIR}/scripts/install_bootsplash.sh" ]; then
    echo "Installing boot splash..."
    bash "${REPO_DIR}/scripts/install_bootsplash.sh" "" "${REPO_DIR}/config_frame.yaml" \
        || echo "WARNING: boot splash install failed (non-fatal)"
fi

# Disable login prompt on tty1 (permanently)
systemctl disable getty@tty1 2>/dev/null || true

# Disable desktop display managers that would otherwise take DRM/seat0.
deactivate_display_manager
assert_no_display_manager_conflict

# ---- E-ink extras: SPI on + the panel driver library ----
if [ "$VARIANT" = "eink" ]; then
    show "Preparing e-ink panel..."
    bash "${REPO_DIR}/scripts/setup_eink.sh" "${REPO_DIR}/config_frame.yaml" 2>&1 | tee -a "$SETUP_LOG" \
        || log "WARNING: e-ink setup reported errors (see above)"
fi

# ---- Enable services ----
show "Almost done..."
systemctl daemon-reload
systemctl enable photo_frame_server photo_frame_update.service photo_frame_update.timer
if [ "$VARIANT" = "eink" ]; then
    systemctl disable photo_frame_slideshow touch-watch 2>/dev/null || true
    systemctl enable photo_frame_eink
else
    systemctl disable photo_frame_eink 2>/dev/null || true
    systemctl enable photo_frame_slideshow touch-watch
fi

# ---- Set repo ownership ----
chown -R "${FRAME_USER}:${FRAME_USER}" "${REPO_DIR}"

# ---- Configure git safe directory (for auto-update as frame_user) ----
su - "${FRAME_USER}" -c "git config --global --add safe.directory ${REPO_DIR}" 2>/dev/null || true

# ---- Git for auto-update (image, ZIP download, or a first fetch that failed) ----
# update.sh --init sets git up at the version this frame follows: the tag the
# image was built from (.mimir-channel), or main for a frame without that file.
# Every fetch has a time limit and is retried; if all attempts fail, the frame
# starts anyway and the boot / nightly update tries again — first boot must
# not hang on "Almost done..." because a connection stalled.
UPDATE_CHANNEL="$(sed -n 's/^channel=//p' "${REPO_DIR}/.mimir-channel" 2>/dev/null)"
log "Setting up git for auto-update (channel ${UPDATE_CHANNEL:-main})..."
if su - "${FRAME_USER}" -c "bash ${REPO_DIR}/scripts/update.sh --init" 2>&1 | tee -a "$SETUP_LOG"; [ "${PIPESTATUS[0]}" -eq 0 ]; then
    log "Git ready."
else
    log "WARNING: git setup failed — the next boot's update tries again."
fi

# ---- Touchscreen (optional) ----
# A touch panel is NOT required: the whole setup runs from a phone (the frame
# shows a QR code), the on-panel menu is an extra for touch builds. So never
# block here — an earlier version waited for a USB replug and could hang the
# first boot for half an hour on a panel that enumerated late.
TOUCH_ID="27c0:0859"
if [ "$VARIANT" != "eink" ]; then
    if lsusb 2>/dev/null | grep -q "$TOUCH_ID"; then
        log "Touchscreen detected."
    else
        log "No touchscreen detected — continuing (setup works from the phone)."
    fi
fi

show "Setup complete!"
log "=== Setup complete! ==="

FIRST_RUN=false
if [ ! -f "${FRAME_HOME}/.photo-frame-setup-done" ]; then
    FIRST_RUN=true
fi

touch "${FRAME_HOME}/.photo-frame-setup-done"
systemctl disable photo-frame-firstboot.service 2>/dev/null || true

if [ "$FIRST_RUN" = true ]; then
    log "First run — rebooting..."
    sleep 3
    reboot
else
    log "Re-run complete — no reboot needed."
fi
