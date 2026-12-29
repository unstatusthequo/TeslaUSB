"""Manual shutdown. Only systemd and the session service stop writers and detach USB."""

import fcntl
import json
import logging
import os
import subprocess
import time
from contextlib import ExitStack
from threading import Timer
from typing import NamedTuple

from config import GADGET_DIR
from services.partition_mount_service import check_operation_in_progress
from services import fsck_service, mode_service, recording_status


class State(NamedTuple):
    phase: str
    error: str = ''


logger = logging.getLogger(__name__)
state = State('idle')
SWITCH = dict(code='switch', action='Wait for the mode switch to finish.')
BUSY = dict(code='busy', action='Storage is busy or unavailable. Wait and retry.')
WORKERS = dict(code='workers', action='Clips are being copied. Retry shortly.')


def is_active():
    # Caller holds mode_control._switch_guard.
    return state.phase in ('checking', 'accepted', 'shutting_down')


def _run(*args, timeout=5):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)


def _shares_busy():
    try:
        result = _run('smbstatus', '--json', '-b')
        sessions = json.loads(result.stdout)['sessions']
        return result.returncode != 0 or not isinstance(sessions, dict) or bool(sessions)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return True


def _checks():
    blockers = []
    boot = _run('systemctl', 'is-system-running').stdout.strip()
    if boot in ('initializing', 'starting'):
        blockers.append(dict(code='starting', action='Still starting. Wait.'))
    elif boot not in ('running', 'degraded'):
        blockers.append(dict(code='system', action='Cannot verify startup. Wait and retry.'))
    if check_operation_in_progress()['in_progress']:
        blockers.append(dict(code='quick_edit', action='Wait for the file operation to finish.'))
    if fsck_service.get_status()['running']:
        blockers.append(dict(code='fsck', action='Wait for the filesystem check to finish.'))

    observed = mode_service.observe()
    _, warnings = mode_service.classify(observed)
    if observed['bound'] or observed['legacy']:
        states = list(recording_status.UDC.glob('*/state'))
        if not states:
            blockers.append(BUSY)
        elif any(path.read_bytes().strip() == b'configured' for path in states):
            blockers.append(dict(code='host', action=(
                'The car is using the drive. Stop recording and wait until the car sleeps, '
                'or disconnect USB data while keeping the Pi powered.')))
    if observed['smbd'] and _shares_busy():
        blockers.append(dict(code='shares', action=(
            'Eject the shares on your computer, or switch to Tesla USB first.')))
    return blockers, warnings


def _report(snapshot, blockers=(), warnings=()):
    return dict(phase=snapshot.phase, error=snapshot.error,
                blockers=[b.copy() for b in blockers], warnings=warnings)


def preview():
    from blueprints import mode_control as control

    with control._switch_guard:
        if is_active():
            return _report(state)
    try:
        blockers, warnings = _checks()
        running = control.mode_switch.read()[0]
    except (OSError, subprocess.SubprocessError, ValueError):
        blockers, warnings, running = [BUSY], [], False
    with control._switch_guard:
        if is_active():
            return _report(state)
        if control._pending or running:
            blockers.append(SWITCH)
        return _report(state, blockers, warnings)


def _cleanup(control, resources, next_state):
    global state
    try:
        resources.close()
    except Exception:
        logger.exception('Shutdown cleanup failed')
    finally:
        with control._switch_guard:
            state = next_state


def _wait_for_stop():
    deadline = time.monotonic() + 30
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = _run('systemctl', 'is-system-running', timeout=min(5, remaining))
            if result.stdout.strip() == 'stopping':
                return True
        except (OSError, subprocess.SubprocessError, ValueError):
            logger.exception('Cannot check shutdown progress')
        time.sleep(max(0, min(1, deadline - time.monotonic())))
    logger.error('System did not report stopping within 30 seconds')
    return False


def _poweroff(resources):
    from blueprints import mode_control as control
    global state

    error = 'Shutdown failed. Keep power connected and try again.'
    try:
        blockers, _ = _checks()
        if blockers:
            error = ' '.join(b['action'] for b in blockers)
        else:
            try:
                result = _run('systemctl', 'poweroff', '--no-block')
            except subprocess.TimeoutExpired:
                # The request may already be queued. Keep writers paused while checking.
                logger.exception('Poweroff timed out')
                result = None
            if result is not None and result.returncode:
                logger.error('Poweroff exited %s: %s', result.returncode, result.stderr)
            else:
                with control._switch_guard:
                    state = State('shutting_down')
                if _wait_for_stop():
                    # Keep the raw directory descriptor and mode lock until process exit.
                    return
    except Exception:
        logger.exception('Shutdown failed')
    _cleanup(control, resources, State('failed', error))


def _prepare(control, resources):
    if not control._mode_lock.acquire(timeout=1):
        return [BUSY], []
    resources.callback(control._mode_lock.release)
    fd = os.open(GADGET_DIR, os.O_RDONLY | os.O_DIRECTORY)
    resources.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    blockers, warnings = _checks()
    if blockers:
        return blockers, warnings
    if not control._pause_worker_for_mode_switch(before_start=True):
        return [WORKERS], warnings
    resources.callback(control._resume_worker_after_mode_switch)
    # A host can wake or a share can open while workers finish a file.
    return _checks()


def start():
    from blueprints import mode_control as control
    global state

    with control._switch_guard:
        if is_active():
            return _report(state), 409
        state = State('idle')
        try:
            pending = control.switch_pending()
        except OSError:
            return _report(state, [BUSY]), 409
        if pending:
            return _report(state, [SWITCH]), 409
        state = State('checking')

    resources = ExitStack()
    scheduled = False
    try:
        blockers, warnings = _prepare(control, resources)
        if not blockers:
            timer = Timer(1, _poweroff, args=(resources,))
            with control._switch_guard:
                timer.start()
                state = accepted = State('accepted')
                scheduled = True
            return _report(accepted, warnings=warnings), 202
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        blockers, warnings = [BUSY], []
    finally:
        if not scheduled:
            _cleanup(control, resources, State('idle'))
    return _report(State('idle'), blockers, warnings), 409
