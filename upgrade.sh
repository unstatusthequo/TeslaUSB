#!/bin/bash
set -euo pipefail

# TeslaUSB Upgrade Script
# This script pulls the latest code from GitHub and runs setup
# Supports both git-cloned installations and manual installations

ARCHIVE_BASE_URL="https://github.com/unstatusthequo/TeslaUSB/archive/refs/heads"
# Auto-derive install directory from this script's location (run-in-place)
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BRANCH="main"
BACKUP_DIR=""
POLICY="$INSTALL_DIR/scripts/web/services/network_policy.py"
if [[ -t 0 && -t 1 ]] && ! python3 "$POLICY"; then
  python3 "${POLICY%/*}/trusted_wifi.py"
fi
python3 "$POLICY"

config_metadata() {
    python3 -c '
import os, sys
info = os.stat(sys.argv[1])
print(format(info.st_mode & 0o777, "o"), f"{info.st_uid}:{info.st_gid}")
' "$CONFIG"
}

apply_config_metadata() {
    if (( EUID == 0 )); then
        chown "$CONFIG_OWNER" "$1" || return 1
    fi
    chmod "$CONFIG_MODE" "$1"
}

config_unchanged() {
    [[ -f "$CONFIG" && ! -L "$CONFIG" ]] &&
        cmp -s "$SAVED_CONFIG" "$CONFIG" &&
        [[ "$(config_metadata)" == "$ORIGINAL_METADATA" ]]
}

cleanup_on_error() {
    local exit_code=$? staged=""
    trap '' HUP INT TERM
    set +e
    if [ $exit_code -ne 0 ] && [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
        echo ""
        echo "============================================"
        echo "ERROR: Upgrade failed with exit code $exit_code"
        echo "============================================"
        echo ""
        echo "Restoring from backup: $BACKUP_DIR"

        # Restore backed up files
        if [ -f "$BACKUP_DIR/state.txt" ]; then
            cp "$BACKUP_DIR/state.txt" "$INSTALL_DIR/" 2>/dev/null || true
        fi
        if [ -d "$BACKUP_DIR/thumbnails" ]; then
            rm -rf "$INSTALL_DIR/thumbnails"
            cp -r "$BACKUP_DIR/thumbnails" "$INSTALL_DIR/" 2>/dev/null || true
        fi

        echo "Backup restored."
        echo "Removing backup directory..."
        rm -rf "$BACKUP_DIR"
        echo "Backup directory removed."
        echo ""
    fi
    if (( exit_code != 0 && REPLACEMENT_STARTED )) && ! config_unchanged; then
        if staged=$(mktemp "$INSTALL_DIR/.config-restore.XXXXXXXX") &&
           cat "$SAVED_CONFIG" > "$staged" &&
           apply_config_metadata "$staged" &&
           [[ ! -d "$CONFIG" ]] && mv -f "$staged" "$CONFIG"; then
            echo "Restored original config.yaml." >&2
        else
            [[ -z "$staged" ]] || rm -f "$staged"
            echo "ERROR: Could not restore config.yaml. Private copy retained at $SAVED_CONFIG" >&2
            exit "$exit_code"
        fi
    fi
    [[ -z "$SAVED_CONFIG" ]] || rm -f "$SAVED_CONFIG"
    exit "$exit_code"
}

SAVED_CONFIG=""
REPLACEMENT_STARTED=0
trap cleanup_on_error EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

echo "==================================="
echo "TeslaUSB Upgrade Script"
echo "==================================="
echo ""

# Store current mode state if it exists
if [ -f "$INSTALL_DIR/state.txt" ]; then
    CURRENT_MODE=$(cat "$INSTALL_DIR/state.txt")
    echo "Current mode: $CURRENT_MODE"
else
    CURRENT_MODE="unknown"
fi
echo ""

# Read the replacement and recovery steps before the upgrade replaces this script.
{
CONFIG="$INSTALL_DIR/config.yaml"
if [[ ! -f "$CONFIG" || ! -s "$CONFIG" || -L "$CONFIG" ]]; then
    echo "Cannot save config.yaml. Upgrade cancelled." >&2
    exit 1
fi
TEMP_ROOT=$(cd -- "${TMPDIR:-/tmp}" && pwd -P)
if [[ "$TEMP_ROOT/" == "$INSTALL_DIR/"* ]]; then
    echo "Choose a temporary directory outside the installation." >&2
    exit 1
fi
ORIGINAL_METADATA=$(config_metadata)
read -r CONFIG_MODE CONFIG_OWNER <<< "$ORIGINAL_METADATA"
SAVED_CONFIG=$(mktemp "$TEMP_ROOT/teslausb-config.XXXXXXXX")
if ! cat "$CONFIG" > "$SAVED_CONFIG"; then
    echo "Cannot save config.yaml. Upgrade cancelled." >&2
    exit 1
fi

# Check if this is a git repository
if [ -d "$INSTALL_DIR/.git" ]; then
    echo "Git repository detected - using git pull method"
    echo ""

    cd "$INSTALL_DIR"

    echo "Current directory: $(pwd)"
    echo "Current branch: $(git branch --show-current)"
    echo ""

    # Fetch latest changes
    echo "Fetching latest changes from GitHub..."
    python3 "$POLICY" download git fetch origin

    # Reset any local changes to tracked files (including chmod changes)
    echo "Resetting local changes to tracked files..."
    python3 "$POLICY"
    REPLACEMENT_STARTED=1
    git reset --hard origin/$BRANCH

    # Clean up any untracked files (optional - commented out for safety)
    # git clean -fd

else
    echo "No git repository detected - using direct download method"
    echo ""

    # Create backup directory with timestamp
    BACKUP_DIR="${INSTALL_DIR}_backup_$(date +%Y%m%d_%H%M%S)"
    echo "Creating backup at: $BACKUP_DIR"

    # Backup important files
    mkdir -p "$BACKUP_DIR"
    [ -f "$INSTALL_DIR/state.txt" ] && cp "$INSTALL_DIR/state.txt" "$BACKUP_DIR/"
    [ -f "$INSTALL_DIR/usb_cam.img" ] && echo "Preserving usb_cam.img (not backed up due to size)"
    [ -f "$INSTALL_DIR/usb_lightshow.img" ] && echo "Preserving usb_lightshow.img (not backed up due to size)"
    [ -d "$INSTALL_DIR/thumbnails" ] && cp -r "$INSTALL_DIR/thumbnails" "$BACKUP_DIR/"

    echo ""
    echo "Downloading latest files from GitHub..."
    TEMP_DIR=$(mktemp -d "$TEMP_ROOT/teslausb-release.XXXXXXXX")
    ARCHIVE_FILE="$TEMP_DIR/repo.tar.gz"
    EXTRACT_DIR="$TEMP_DIR/src"
    mkdir -p "$EXTRACT_DIR"

    ARCHIVE_DOWNLOAD_URL="${ARCHIVE_BASE_URL}/${BRANCH}.tar.gz"
    echo "Downloading archive: $ARCHIVE_DOWNLOAD_URL"
    python3 "$POLICY" download curl -fsSL "$ARCHIVE_DOWNLOAD_URL" -o "$ARCHIVE_FILE" || { echo "Failed to download repository archive"; exit 1; }

    echo "Extracting archive..."
    tar -xzf "$ARCHIVE_FILE" -C "$EXTRACT_DIR" --strip-components=1 || { echo "Failed to extract repository archive"; exit 1; }

    echo "Copying files to $INSTALL_DIR..."
    mkdir -p "$INSTALL_DIR"
    REPLACEMENT_STARTED=1
    cp -a "$EXTRACT_DIR/." "$INSTALL_DIR/" || { echo "Failed to copy files to install directory"; exit 1; }

    # Restore state file if it was backed up
    if [ -f "$BACKUP_DIR/state.txt" ]; then
        cp "$BACKUP_DIR/state.txt" "$INSTALL_DIR/"
    fi

    # Clean up temp directory
    rm -rf "$TEMP_DIR"
fi

chmod "$CONFIG_MODE" "$CONFIG"
python3 "$INSTALL_DIR/scripts/web/carry_settings.py" "$SAVED_CONFIG"
apply_config_metadata "$CONFIG"
if [[ -f "$CONFIG.previous" && ! -L "$CONFIG.previous" ]]; then
    apply_config_metadata "$CONFIG.previous"
fi
trap '' HUP INT TERM
trap - EXIT
rm -f "$SAVED_CONFIG"
trap - HUP INT TERM
if [[ -n "$BACKUP_DIR" ]]; then
    rm -rf "$BACKUP_DIR"
fi

# Ensure scripts are executable
echo ""
echo "Setting execute permissions on scripts..."
chmod +x "$INSTALL_DIR/setup_usb.sh"
chmod +x "$INSTALL_DIR/cleanup.sh"
chmod +x "$INSTALL_DIR/upgrade.sh"

echo ""
echo "==================================="
echo "Code updated successfully!"
echo "==================================="
echo ""

cd "$INSTALL_DIR"
# Ask user if they want to run setup
read -p "Do you want to run setup_usb.sh now? [y/n]: " -n 1 -r
echo ""

if [[ $REPLY =~ ^[Yy]$ ]]; then
    echo ""
    echo "Running setup_usb.sh..."
    sudo ./setup_usb.sh

    echo ""
    echo "==================================="
    echo "Upgrade complete!"
    echo "==================================="

    # Restore previous mode if it was in edit mode
    if [ "$CURRENT_MODE" = "edit" ]; then
        echo ""
        echo "Previous mode was 'edit'. You may want to switch back to edit mode."
        read -p "Switch to edit mode now? [y/n]: " -n 1 -r
        echo ""
        if [[ $REPLY =~ ^[Yy]$ ]]; then
            sudo ./scripts/edit_usb.sh
        fi
    fi
else
    echo ""
    echo "Skipping setup. You can run it manually later with:"
    echo "  cd $INSTALL_DIR && sudo ./setup_usb.sh"
fi

echo ""
echo "Upgrade process finished!"
exit 0
}
