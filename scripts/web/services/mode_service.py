#!/usr/bin/env python3
"""
Mode service for TeslaUSB web control interface.

This module handles mode detection, state file management, and mode-related
UI logic. The system reports these modes:
- present: USB gadget is active (Tesla can record)
- edit: Partitions mounted read-write with Samba access
- blocked: USB presentation stopped because exclusive access was uncertain
- unknown: State cannot be determined
"""

import os
import socket
import subprocess
import glob
import logging

# Import configuration
from config import (
    IMG_CAM_PATH,
    IMG_LIGHTSHOW_PATH,
    IMG_MUSIC_PATH,
    STATE_FILE,
    MNT_DIR,
    USB_PARTITIONS,
    MODE_DISPLAY,
    PART_LABEL_MAP,
)

logger = logging.getLogger(__name__)

CONFIGFS_GADGET = '/sys/kernel/config/usb_gadget/teslausb'
# While loaded, the legacy gadget serves the images to the car outside configfs.
LEGACY_MODULE = '/sys/module/g_mass_storage'
# The host mount namespace, where the switch scripts mount the drives.
MOUNTS_FILE = '/proc/1/mounts'
_DRIVES = (('part1', 'lun.0', 'TeslaCam', IMG_CAM_PATH),
           ('part2', 'lun.1', 'Lightshow', IMG_LIGHTSHOW_PATH),
           ('part3', 'lun.2', 'Music', IMG_MUSIC_PATH))


def _configfs_gadget_present():
    """Check if the configfs mass_storage gadget is active (present mode)."""
    try:
        # Look for any mass_storage.usb0 LUN0 file path and confirm it is set
        for lun_file in glob.glob('/sys/kernel/config/usb_gadget/*/functions/mass_storage.usb0/lun.0/file'):
            try:
                with open(lun_file, 'r', encoding='utf-8') as fh:
                    backing = fh.read().strip()
                if backing:
                    return True
            except OSError:
                continue
    except Exception:
        pass
    return False


def detect_mode():
    """Attempt to infer the current mode when the state file is missing."""
    # Prefer configfs gadget detection (current path) over legacy g_mass_storage
    if _configfs_gadget_present():
        logger.debug("Detected present mode via configfs gadget")
        return "present"

    try:
        result = subprocess.run(
            ["lsmod"], capture_output=True, text=True, check=False, timeout=5
        )
        if result.stdout and "g_mass_storage" in result.stdout:
            logger.debug("Detected present mode via g_mass_storage module")
            return "present"
    except Exception as e:
        logger.warning(f"Error checking lsmod for g_mass_storage: {e}")

    try:
        for part in USB_PARTITIONS:
            mp = os.path.join(MNT_DIR, part)
            if os.path.ismount(mp):
                logger.debug(f"Detected edit mode via mounted partition {mp}")
                return "edit"
    except Exception as e:
        logger.warning(f"Error checking mount points: {e}")

    logger.debug("Could not determine mode, returning unknown")
    return "unknown"


def current_mode():
    """Read the current mode from the state file, falling back when needed."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as state_file:
            token = state_file.read().strip().lower()
            if token in MODE_DISPLAY:
                return token
            logger.warning(f"Invalid mode token in state file: {token}")
    except FileNotFoundError:
        logger.debug(f"State file not found: {STATE_FILE}, falling back to detection")
    except OSError as e:
        logger.warning(f"Error reading state file: {e}")

    return detect_mode()


def _text(path):
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            return stream.read().strip()
    except OSError:
        return ''


def _smbd_active():
    try:
        return subprocess.run(['systemctl', 'is-active', '--quiet', 'smbd'],
                              check=False, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def observe():
    """Read what the gadget, images, mounts and Samba are doing right now."""
    mounts = {}
    for line in (_text(MOUNTS_FILE) or _text('/proc/mounts')).splitlines():
        fields = line.split()
        if len(fields) >= 4:
            mounts[fields[1].replace('\\040', ' ')] = fields[3].split(',')
    drives = []
    for part, lun, label, image in _DRIVES:
        # The scripts skip a missing music image.
        if part not in USB_PARTITIONS or (part == 'part3' and not os.path.isfile(image)):
            continue
        backing = _text(os.path.join(CONFIGFS_GADGET, 'functions/mass_storage.usb0', lun, 'file'))
        drives.append(dict(
            label=label,
            held=bool(backing),
            presented=bool(backing) and os.path.realpath(backing) == os.path.realpath(image),
            writable='rw' in mounts.get(os.path.join(MNT_DIR, part), ()),
        ))
    legacy = os.path.isdir(LEGACY_MODULE)
    return dict(bound=legacy or bool(_text(os.path.join(CONFIGFS_GADGET, 'UDC'))),
                legacy=legacy, drives=drives, smbd=_smbd_active())


def classify(state):
    """Return ``('present'|'edit'|'mixed', disagreements)`` for an observation."""
    drives = state['drives']
    if not drives:
        return 'mixed', ["No configured drives were found."]
    writable = [d['label'] for d in drives if d['writable']]
    if state['bound']:
        problems = []
        if state['legacy']:
            problems.append("The legacy USB gadget module is loaded.")
        if state['smbd']:
            problems.append("Network sharing is running while the car is connected.")
        missing = [d['label'] for d in drives if not d['presented']]
        if missing:
            problems.append(f"The car is connected without: {', '.join(missing)}.")
        if writable:
            problems.append(f"Mounted for writing while the car is connected: {', '.join(writable)}.")
        return ('mixed', problems) if problems else ('present', [])

    problems = []
    unmounted = [d['label'] for d in drives if not d['writable']]
    if unmounted:
        problems.append(f"Not mounted for sharing: {', '.join(unmounted)}.")
    if not state['smbd']:
        problems.append("Network sharing is not running.")
    if any(d['held'] for d in drives):
        problems.append("The USB gadget still holds a drive image.")
    if not problems:
        return 'edit', []
    return 'mixed', ["The car has no USB drive."] + problems


def shown_mode():
    """The mode to show: what the drives are doing, not what state.txt recorded."""
    verified = classify(observe())[0]
    if verified == 'mixed' and current_mode() == 'blocked':
        return 'blocked'  # A refused connection has its own explanation.
    return verified


def mode_display(token=None):
    """Return metadata and share paths for a mode, by default the recorded one."""
    token = token or current_mode()
    label, css_class = MODE_DISPLAY.get(token, MODE_DISPLAY["unknown"])
    share_paths = []

    if token == "edit":
        hostname = socket.gethostname()
        for part in USB_PARTITIONS:
            share_name = PART_LABEL_MAP.get(part, f"gadget_{part}")
            share_paths.append(f"\\\\{hostname}\\{share_name}")

    return token, label, css_class, share_paths


def lock_chime_ui_available(mode_token):
    """Determine if the lock chime UI should be active."""
    if mode_token == "edit":
        return True
    # Check if any partitions are mounted (even in present mode with RO mounts)
    for part in USB_PARTITIONS:
        mount_path = os.path.join(MNT_DIR, part)
        if os.path.isdir(mount_path):
            return True
    return False
