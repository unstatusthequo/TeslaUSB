"""Manual shutdown. Only systemd and the session service stop writers and detach USB."""

import fcntl
import json
import os
import subprocess
from contextlib import ExitStack
from threading import Timer
from typing import NamedTuple

from services import fsck_service, mode_service, recording_status


class State(NamedTuple):
    phase: str
    error: str = ''


state = State('idle')
SWITCH = dict(code='switch', action='Wait for the mode switch to finish.')
BUSY = dict(code='busy', action='Storage is busy or unavailable. Wait and retry.')
WORKERS = dict(code='workers', action='Clips are being copied. Retry shortly.')


def _run(*args):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=5)


def _shares_busy():
    try:
        result = _run('smbstatus', '--json', '-b')
        sessions = json.loads(result.stdout)['sessions']
        return result.returncode != 0 or not isinstance(sessions, dict) or bool(sessions)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return True


def _checks(control):
    blockers = []
    boot = _run('systemctl', 'is-system-running').stdout.strip()
    if boot in ('initializing', 'starting'):
        blockers.append(dict(code='starting', action='Still starting. Wait.'))
    elif boot not in ('running', 'degraded'):
        blockers.append(dict(code='system', action='Cannot verify startup. Wait and retry.'))
    if control.check_operation_in_progress()['in_progress']:
        blockers.append(dict(code='quick_edit', action='Wait for the file operation to finish.'))
    if fsck_service.get_status()['running']:
        blockers.append(dict(code='fsck', action='Wait for the filesystem check to finish.'))

    observed = mode_service.observe()
    _, warnings = mode_service.classify(observed)
    if observed['bound'] and any(path.read_bytes().strip() == b'configured'
                                 for path in recording_status.UDC.glob('*/state')):
        blockers.append(dict(code='host', action=(
            'The car is using the drive. Stop recording and wait until the car sleeps, '
            'or disconnect USB data while keeping the Pi powered.')))
    if observed['smbd'] and _shares_busy():
        blockers.append(dict(code='shares', action=(
            'Eject the shares on your computer, or switch to Tesla USB first.')))
    return blockers, warnings


def _report(snapshot, blockers=(), warnings=()):
    return dict(phase=snapshot.phase, error=snapshot.error, blockers=blockers, warnings=warnings)


def preview():
    from blueprints import mode_control as control

    snapshot = state
    if snapshot.phase not in ('idle', 'failed'):
        return _report(snapshot)
    # switch_pending probes a file lock. Only POST does that authoritative check.
    try:
        blockers, warnings = _checks(control)
    except (OSError, subprocess.SubprocessError, ValueError):
        blockers, warnings = [BUSY], []
    if control._pending:
        blockers.append(SWITCH)
    return _report(state, blockers, warnings)


def _poweroff(resources):
    global state
    try:
        if _run('systemctl', 'poweroff', '--no-block').returncode == 0:
            # Keep the raw directory descriptor and mode lock until process exit.
            state = State('shutting_down')
            return
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    resources.close()
    state = State('failed', 'Shutdown failed. Keep power connected and try again.')


def _prepare(control, resources):
    if not control._mode_lock.acquire(timeout=1):
        return [BUSY], []
    resources.callback(control._mode_lock.release)
    fd = os.open(control.GADGET_DIR, os.O_RDONLY | os.O_DIRECTORY)
    resources.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    blockers, warnings = _checks(control)
    if blockers:
        return blockers, warnings
    if not control._pause_worker_for_mode_switch(before_start=True):
        return [WORKERS], warnings
    resources.callback(control._resume_worker_after_mode_switch)
    # A host can wake or a share can open while workers finish a file.
    return _checks(control)


def start():
    from blueprints import mode_control as control
    global state

    with control._switch_guard:
        if state.phase not in ('idle', 'failed'):
            return _report(state), 409
        if control.switch_pending():
            state = State('idle')
            return _report(state, [SWITCH]), 409
        state = State('checking')

    resources = ExitStack()
    scheduled = False
    try:
        blockers, warnings = _prepare(control, resources)
        if not blockers:
            state = State('confirmed')
            timer = Timer(1, _poweroff, args=(resources,))
            state = accepted = State('accepted')
            timer.start()
            scheduled = True
            return _report(accepted, warnings=warnings), 202
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        blockers, warnings = [BUSY], []
    finally:
        if not scheduled:
            resources.close()
            state = State('idle')
    return _report(State('idle'), blockers, warnings), 409
