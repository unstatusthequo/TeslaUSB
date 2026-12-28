"""The mode-switch record and the systemd unit that runs a switch.

The record is written only by present_usb.sh and edit_usb.sh. Its shape and
writer are defined in scripts/config.sh. ``interrupted`` is derived here and is
never stored.
"""

import fcntl
import json
import os
import subprocess
import time

from config import GADGET_DIR

TARGETS = ('present', 'edit')
UNIT = 'teslausb-mode@{}.service'

# step -> (what the switch was doing, how to recover when it stops there)
STEPS = {
    'lock': ('waiting for file operations',
             'Nothing changed. A file operation may still be running. Wait a minute, then retry.'),
    'stop_samba': ('stopping network sharing',
                   'Network sharing did not stop. Retry.'),
    'unmount': ('unmounting the drives',
                'A drive is still in use. Close open files and network shares, then retry.'),
    'detach': ('releasing the drive images',
               'The drive images were not released. Retry. If it fails again, restart the Pi.'),
    'teardown': ('removing the old USB connection',
                 'The old USB connection was not removed. Restart the Pi, then retry.'),
    'image_check': ('checking the drive images',
                    'A drive image is still in use or could not be checked, so the car was not '
                    'connected. Close open files on the drives, then retry.'),
    'bind': ('connecting to the car',
             'The car connection did not start. Check the USB data cable, then retry.'),
    'mount_ro': ('mounting the drives for browsing', 'Retry.'),
    'unbind': ('disconnecting from the car',
               'The Pi did not disconnect from the car, so no drive was mounted for writing. '
               'Retry, or restart the Pi.'),
    'mount_rw': ('mounting the drives for sharing',
                 'A drive did not mount. The car is disconnected. Retry, or reconnect to Tesla.'),
    'start_samba': ('starting network sharing',
                    'Network sharing did not start. Retry, or reconnect to Tesla.'),
    'done': ('finishing', 'Retry.'),
}


def _path(name):
    return os.path.join(GADGET_DIR, name)


def _load(name):
    try:
        with open(_path(name), encoding='utf-8') as stream:
            record = json.load(stream)
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or not isinstance(record.get('attempt'), int)
            or record.get('target') not in TARGETS or record.get('step') not in STEPS
            or record.get('outcome') not in ('running', 'succeeded', 'failed')):
        return None
    return record


def _describe(record, running=False):
    """Add the derived outcome and the text an operator needs."""
    if not record:
        return None
    record = dict(record)
    if record.get('outcome') == 'running' and not running:
        record['outcome'] = 'interrupted'
    record['step_label'], recovery = STEPS[record['step']]
    record['error'] = None
    if record['outcome'] == 'interrupted' or record.get('exit_code') == 143:
        record['error'] = 'The switch stopped before it finished. Retry to complete it.'
    elif record['outcome'] == 'failed':
        record['error'] = recovery
    if record['error'] and record.get('holders') and record['step'] == 'unmount':
        record['error'] += f" In use by: {', '.join(record['holders'])}."
    return record


def _probe_lock():
    """Return ``(running, fd)``. The fd is None before the first switch."""
    try:
        lock = os.open(_path('.mode-switch.lock'), os.O_RDONLY)
    except OSError:
        return False, None
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True, lock
    except OSError:
        pass
    return False, lock


def read():
    """Return ``(running, latest attempt, last failure)``.

    A shared lock is held while reading, so a script that starts meanwhile
    cannot make its own fresh record look interrupted.
    """
    running, lock = _probe_lock()
    try:
        current = _load('mode-switch.json')
        if lock is None and current and current['outcome'] == 'running':
            # The first switch can create its lock file just after the probe.
            running, lock = _probe_lock()
            current = _load('mode-switch.json')
        record = _describe(current, running)
        failure = _describe(_load('mode-switch.last-failure.json'))
    finally:
        if lock is not None:
            os.close(lock)
    return running, record, failure


def start(target):
    """Run one switch in its own unit. Return True when it succeeded.

    ``systemctl start`` waits for the oneshot unit, whose TimeoutStartSec bounds
    it. There is deliberately no timeout here: killing this client would not
    stop the switch.
    """
    if target not in TARGETS:
        raise ValueError(target)
    systemctl = ['sudo', '-n', 'systemctl']
    started = subprocess.run(systemctl + ['start', UNIT.format(target)],
                             capture_output=True, check=False).returncode == 0
    if started:
        # This switch replaces an earlier failed one in the other direction in
        # the shutdown accounting. Until then that failure must stay visible.
        other = TARGETS[1 - TARGETS.index(target)]
        subprocess.run(systemctl + ['reset-failed', UNIT.format(other)],
                       capture_output=True, check=False)
    return started


def wait():
    """Block while a switch script is alive."""
    while read()[0]:
        time.sleep(1)
