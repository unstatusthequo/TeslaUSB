#!/bin/bash
set -euo pipefail

# Legacy pre-presentation path. Current installs defer cleanup until after presentation.

# ===== BOOT PERFORMANCE TIMING =====
BOOT_START_MS=$(date +%s%3N)
log_timing() {
    local checkpoint="$1"
    local now_ms=$(date +%s%3N)
    local elapsed=$((now_ms - BOOT_START_MS))
    echo "[BOOT TIMING] +${elapsed}ms: $checkpoint"
}
# ====================================

log_timing "Script started"

# Load configuration
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
log_timing "Script dir resolved"

source "$SCRIPT_DIR/config.sh"
log_timing "Config loaded"

CLEANUP_SCRIPT="$GADGET_DIR/scripts/run_boot_cleanup.py"
LOG_FILE="$GADGET_DIR/boot_cleanup.log"

echo "===== Boot-time USB presentation with optional cleanup ====="
echo "$(date)"
log_timing "Variables initialized"

# Function to select random chime if random mode is enabled
select_random_chime() {
    log_timing "Checking random chime mode"
    echo "Checking if random chime mode is enabled..."

    RANDOM_CHIME_SCRIPT="$GADGET_DIR/scripts/select_random_chime.py"

    if [ ! -f "$RANDOM_CHIME_SCRIPT" ]; then
        echo "Random chime script not found, skipping"
        return 0
    fi

    # Mount part2 read-write so we can set the chime
    echo "Mounting part2 for random chime selection..."
    LOOP2=$(sudo losetup --find --show "$IMG_LIGHTSHOW")
    MNT_PART2="$MNT_DIR/part2"
    sudo mkdir -p "$MNT_PART2"

    # Get filesystem type
    FS_TYPE2=$(sudo blkid -o value -s TYPE "$LOOP2" 2>/dev/null || echo "unknown")

    # Mount partition 2 (Lightshows/Chimes)
    if [ "$FS_TYPE2" = "exfat" ]; then
        sudo nsenter --mount=/proc/1/ns/mnt mount -t exfat -o rw,uid=1000,gid=1000,umask=000 "$LOOP2" "$MNT_PART2"
    else
        sudo nsenter --mount=/proc/1/ns/mnt mount -t vfat -o rw,uid=1000,gid=1000,umask=000 "$LOOP2" "$MNT_PART2"
    fi

    # Run random chime selector
    /usr/bin/python3 "$RANDOM_CHIME_SCRIPT"
    RESULT=$?

    if [ $RESULT -eq 0 ]; then
        echo "Random chime selection completed successfully"
    else
        echo "Random chime selection skipped or failed (code $RESULT)"
    fi

    # Flush writes and unmount
    sync
    sleep 1
    sudo nsenter --mount=/proc/1/ns/mnt umount "$MNT_PART2" || true
    sudo losetup -d "$LOOP2" || true

    log_timing "Random chime selection complete"
    return 0  # Don't fail boot if random chime has issues
}

needs_cleanup() {
    /usr/bin/python3 "$CLEANUP_SCRIPT" --check
}

if needs_cleanup; then
    if /usr/bin/python3 "$CLEANUP_SCRIPT" 2>&1 | tee -a "$LOG_FILE"; then
        log_timing "Cleanup complete"
    else
        echo "Boot cleanup failed or skipped. Check $LOG_FILE" >&2
    fi
elif [[ $? != 1 ]]; then
    echo "Cannot check boot cleanup settings. Skipping cleanup." >&2
fi

# Select random chime if random mode is enabled
echo ""
select_random_chime

# Now run the normal present script
echo ""
log_timing "Boot wrapper complete, executing present_usb.sh"
echo "Proceeding with USB gadget presentation..."
echo "[BOOT TIMING] Total boot wrapper time: $(($(date +%s%3N) - BOOT_START_MS))ms"
exec "$SCRIPT_DIR/present_usb.sh"
