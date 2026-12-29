"""Run one read-only image check at a time and retain manual check history."""

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import config
from helpers import image_check

logger = logging.getLogger(__name__)

FSCK_STATUS_FILE = Path(config.GADGET_DIR) / 'fsck_status.json'
FSCK_HISTORY_FILE = Path(config.GADGET_DIR) / 'fsck_history.json'
PRESENTATION_FILE = Path('/run/teslausb-image-checks.json')
IMAGE_CHECK_SCRIPT = Path(__file__).resolve().parents[1] / 'helpers' / 'image_check.py'
CHECK_TIMEOUT = 300

OUTCOMES = {
    'clean': 'The read-only check found no errors.',
    'errors': 'The checker reported errors. Verify the image offline.',
    'dirty': 'The volume is marked dirty. Verify the image offline.',
    'inconclusive': 'The image was in use. Verify it offline.',
    'busy': 'The image is busy. Try again when it is offline.',
    'timeout': 'The check timed out.',
    'unsupported': 'The checker could not identify a supported filesystem.',
    'failed': 'The filesystem check failed.',
    'cancelled': 'The check was cancelled.',
}

_lock = threading.Lock()
_process = None
_cancel_requested = False
_pending_history = None


def _is_configured_image(path):
    target = os.path.realpath(path)
    return any(target == os.path.realpath(image) for image in (
        config.IMG_CAM_PATH, config.IMG_LIGHTSHOW_PATH, config.IMG_MUSIC_PATH,
    ))


def _read_json(path, default):
    if _is_configured_image(path):
        return default
    try:
        with open(path) as file:
            return json.load(file)
    except FileNotFoundError:
        return default
    except (OSError, ValueError, RecursionError):
        logger.warning('Unable to read %s', path, exc_info=True)
        return default


def _save_json(path, value):
    if _is_configured_image(path):
        logger.error('Refusing to overwrite an image with filesystem check state: %s', path)
        return False
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=Path(path).parent, delete=False) as file:
            tmp = file.name
            json.dump(value, file)
        os.replace(tmp, path)
        return True
    except OSError:
        logger.exception('Unable to save %s', path)
        if tmp:
            with suppress(OSError):
                Path(tmp).unlink()
        return False


def get_presentation():
    """Read the latest boot or mode transition report without adding it to history."""
    report = _read_json(PRESENTATION_FILE, None)
    if (isinstance(report, dict) and report.get('context') in ('boot', 'transition', 'edit')
            and report.get('previous') in ('orderly', 'interrupted', 'unknown')
            and isinstance(report.get('checks'), list)
            and all(isinstance(item, dict) for item in report['checks'])):
        for item in report['checks']:
            if item.get('outcome') != 'skipped':
                item['outcome'] = _check_outcome(item)
        return report
    return None


def get_history():
    pending = _pending_history
    if pending is not None:
        return pending.copy()
    history = _read_json(FSCK_HISTORY_FILE, [])
    if not isinstance(history, list):
        return []
    return [item for item in history if isinstance(item, dict)]


def get_last_check(partition_num):
    for entry in reversed(get_history()):
        if entry.get('partition') == f'part{partition_num}':
            try:
                timestamp = datetime.fromisoformat(entry['timestamp'])
                age = (datetime.now() - timestamp).total_seconds() / 3600
            except (KeyError, TypeError, ValueError):
                return None
            return {
                'timestamp': entry['timestamp'],
                'result': entry.get('result', 'unknown'),
                'details': entry.get('details', ''),
                'age_hours': age,
            }
    return None


def _finish(partition, result, duration, *, details=None, mode='quick'):
    global _status, _pending_history
    entry = dict(partition=partition, mode=mode, result=result, details=details or OUTCOMES[result],
                 timestamp=datetime.now().isoformat(), duration_seconds=round(duration, 1),
                 started=_status.get('start_time'))
    _pending_history = get_history()[-19:] + [entry]
    if _save_json(FSCK_HISTORY_FILE, _pending_history):
        _pending_history = None
    _status = _completed(entry)
    _save_json(FSCK_STATUS_FILE, dict(_status, pending=_pending_history))


def _completed(entry):
    return dict(entry, running=False, progress='Complete', start_time=None,
                duration=entry.get('duration_seconds', 0))


def _restore_status():
    global _status, _pending_history
    _status = _read_json(FSCK_STATUS_FILE, {})
    if not isinstance(_status, dict) or 'running' not in _status:
        _status = dict(running=False, partition=None, mode=None, progress=None, start_time=None)
        return
    pending = _status.pop('pending', None)
    if isinstance(pending, list) and pending and all(isinstance(item, dict) for item in pending):
        if not _save_json(FSCK_HISTORY_FILE, pending):
            _pending_history = pending
    if _status['running']:
        history = get_history()
        if history and 'started' in history[-1] and history[-1]['started'] == _status.get('start_time'):
            _status = _completed(history[-1])
            _save_json(FSCK_STATUS_FILE, _status)
        else:
            _finish(_status.get('partition'), 'failed', 0, mode=_status.get('mode'),
                    details='Service restarted during filesystem check.')


_restore_status()


def get_status():
    with _lock:
        presentation = get_presentation()
        pending = image_check.load_ledger(config.USB_PARTITIONS)
        for part in list(pending):
            if _superseded(pending[part], _latest(int(part[-1]), presentation)):
                del pending[part]
        return dict(_status, presentation=presentation, pending=pending)


def _check_outcome(report):
    if not isinstance(report, dict):
        return 'failed'
    outcome = report.get('outcome')
    if not isinstance(outcome, str) or outcome not in OUTCOMES or outcome == 'cancelled':
        return 'failed'
    if outcome == 'clean' and (
        report.get('filesystem') not in ('vfat', 'exfat')
        or type(report.get('rc')) is not int or report['rc'] != 0
    ):
        return 'failed'
    return outcome


def _latest(partition_num, presentation):
    manual = get_last_check(partition_num)
    if presentation is not None:
        part = f'part{partition_num}'
        check = next((item for item in presentation['checks'] if item.get('partition') == part), None)
        stamp = presentation.get('timestamp')
        if not check or type(stamp) not in (float, int) or not 0 < stamp <= time.time():
            return 'unknown', None, None
        age = (time.time() - stamp) / 3600
        if not manual or manual['age_hours'] >= age:
            return check['outcome'], age, stamp
    if manual:
        return manual['result'], manual['age_hours'], datetime.fromisoformat(manual['timestamp']).timestamp()
    return 'never_checked', None, None


def _superseded(entry, latest):
    outcome, age, stamp = latest
    return (outcome == 'clean' and age >= 0 and entry['updated'] is not None
            and stamp > entry['updated'])


def latest_result(partition_num, presentation):
    latest = _latest(partition_num, presentation)
    entry = image_check.load_ledger(config.USB_PARTITIONS).get(f'part{partition_num}')
    if not entry or _superseded(entry, latest):
        return latest[:2]
    since = entry['since']
    age = (time.time() - since) / 3600 if since is not None else None
    outcome = entry['outcome']
    return (outcome if outcome in ('dirty', 'errors') else 'pending'), age


def _stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _wait_for_check(process, partition):
    global _process
    start = time.monotonic()
    result = 'failed'
    try:
        stdout, _ = process.communicate(timeout=CHECK_TIMEOUT)
        if process.returncode == 0:
            result = _check_outcome(json.loads(stdout))
    except subprocess.TimeoutExpired:
        _stop_group(process)
        process.wait()
        result = 'timeout'
    except (OSError, ValueError, RecursionError):
        logger.exception('Checker failed for %s', partition)
        if process.returncode is None:
            _stop_group(process)
            process.wait()
    finally:
        with _lock:
            _process = None
            _finish(partition, 'cancelled' if _cancel_requested else result, time.monotonic() - start)


def start_fsck(partition_num: int, mode: str = 'quick'):
    global _process, _status, _cancel_requested
    if mode == 'repair':
        return False, (
            'Repair is offline only. Shut down TeslaUSB and keep the original image. '
            'On a Linux recovery host run python3 scripts/web/helpers/repair_copy.py SOURCE DEST --confirm'
        )
    if mode != 'quick':
        return False, 'Only quick checks are available.'
    paths = {1: config.IMG_CAM_PATH, 2: config.IMG_LIGHTSHOW_PATH}
    if config.MUSIC_ENABLED:
        paths[3] = config.IMG_MUSIC_PATH
    if type(partition_num) is not int or partition_num not in paths:
        return False, 'Invalid or disabled partition.'

    partition = f'part{partition_num}'
    with _lock:
        if _process is not None:
            return False, f"Filesystem check already running on {_status['partition']}"
        _cancel_requested = False
        try:
            _process = subprocess.Popen(
                [sys.executable, str(IMAGE_CHECK_SCRIPT), 'quick', paths[partition_num]],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True,
            )
            threading.Thread(target=_wait_for_check, args=(_process, partition), daemon=True).start()
        except (OSError, ValueError, RuntimeError):
            logger.exception('Unable to start checker for %s', partition)
            if _process is not None:
                _stop_group(_process)
                _process.wait()
                _process = None
            _finish(partition, 'failed', 0)
            return False, OUTCOMES['failed']
        _status = dict(running=True, partition=partition, mode='quick',
                       progress='Checking image read-only...', start_time=datetime.now().isoformat())
        _save_json(FSCK_STATUS_FILE, dict(_status, pending=_pending_history))
        return True, f'Filesystem check started on {partition}'


def cancel_fsck():
    global _cancel_requested
    with _lock:
        if _process is None or _process.returncode is not None:
            return False, 'No filesystem check is currently running.'
        _stop_group(_process)
        _cancel_requested = True
        return True, 'Cancellation requested.'
