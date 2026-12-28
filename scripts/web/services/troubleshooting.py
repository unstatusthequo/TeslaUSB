"""Read-only, bounded projection for the Settings download."""

import re
import subprocess
import threading
from pathlib import Path

import config
from helpers import session
from services import archive_worker, cloud_archive_service, media_health, recording_status, storage_forecast
from services.storage_health import _ALERTS, _read_or_none

_collecting = threading.Lock()
TIMEOUT = 4
_CLOUD_PAUSES = {
    'Waiting for trusted Wi-Fi or metered upload budget': 'network_or_budget',
    'Waiting for trusted unmetered Wi-Fi': 'unmetered_required',
    'Network changed during transfer': 'network_changed',
    'Metered upload budget too small': 'budget',
    'Metered uploads disabled': 'metered_disabled',
    'Unknown upload size': 'unknown_size',
    'Invalid metered upload accounting': 'accounting',
    'Metered upload accounting unavailable': 'accounting',
}


def _command(*args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=.6,
                                       text=True).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _mode():
    with open(config.STATE_FILE, 'rb') as state:
        return state.read(16).strip().decode('ascii').lower()


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _state(value, *allowed):
    return value if type(value) is type(allowed[0]) and value in allowed else 'unavailable'


def _alerts(media):
    if not media:
        return None
    states = {}
    for alert in media.get('alerts', []):
        code = alert.get('code')
        if code in _ALERTS:
            if alert.get('evidence_current') is True:
                states[code] = 'current'
            else:
                states.setdefault(code, 'stale')
    return states


def _collect():
    previous = _read_or_none(session.status) or {}
    camera = _read_or_none(recording_status.monitor.cached_health) or {}
    media = _read_or_none(media_health.snapshot) or {}
    worker = _read_or_none(lambda: archive_worker.get_status(worker_only=True)) or {}
    cloud = _read_or_none(cloud_archive_service.get_sync_status) or {}
    free = storage_forecast._free(config.ARCHIVE_DIR)
    holds = None
    if worker:
        reserve = max(0, worker['disk_pause']['critical_threshold_mb']) * 1024**2
        holds = storage_forecast._holds(worker, None, free, reserve)
    revision = _command('git', '--git-dir', str(Path(config.GADGET_DIR) / '.git'),
                        'rev-parse', '--verify', 'HEAD')
    service = _command('systemctl', 'show', 'gadget_web.service', '-p', 'ActiveState', '--value')
    sync = _command('timedatectl', 'show', '-p', 'NTPSynchronized', '--value')
    rate = 'current' if worker.get('drain_rate_per_sec') else 'unavailable'
    if worker.get('drain_rate_stale'):
        rate = 'stale'
    return dict(
        revision=revision if re.fullmatch('[0-9a-f]{40}', revision or '') else 'unavailable',
        previous_session=_state(previous.get('result'), 'interrupted', 'orderly'),
        web_service=_state(service, 'active', 'inactive', 'failed', 'activating', 'deactivating'),
        usb_mode=_state(_read_or_none(_mode), 'present', 'edit', 'blocked'),
        clock_synchronized=_state(sync, 'yes', 'no'),
        recording=dict(state=_state(camera.get('state'), 'active', 'waiting', 'stale'),
                       age_seconds=_count(camera.get('age_seconds')),
                       camera_gaps=_count(camera.get('gaps'))),
        storage=dict(backing_free_bytes=_count(storage_forecast._free(config.IMG_CAM_PATH)),
                     archive_free_bytes=_count(free),
                     age_seconds=_count(media.get('age_seconds')),
                     alerts=_alerts(media)),
        archive=dict(worker_running=_state(worker.get('worker_running'), True, False),
                     copying=bool(worker.get('active_file')) if worker else None,
                     completed_this_session=_count(worker.get('files_done_session')),
                     rate=rate, holds=holds),
        cloud=dict(running=_state(cloud.get('running'), True, False),
                   files_done=_count(cloud.get('files_done')) if cloud.get('running') else None,
                   files_total=_count(cloud.get('files_total')) if cloud.get('running') else None,
                   last_pause=_CLOUD_PAUSES.get(cloud.get('progress'), 'unavailable'),
                   error_present=bool(cloud.get('error')) if cloud else None),
    )


def snapshot():
    """Bound request latency and prevent a stalled device from piling up collectors."""
    result = []

    def collect():
        try:
            result.append(_read_or_none(_collect))
        finally:
            _collecting.release()

    thread = threading.Thread(target=collect, daemon=True)
    if not _collecting.acquire(blocking=False):
        return None
    try:
        thread.start()
    except RuntimeError:
        _collecting.release()
        return None
    thread.join(TIMEOUT)
    return result[0] if result else None
