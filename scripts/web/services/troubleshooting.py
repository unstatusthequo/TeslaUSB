"""Read-only, bounded projection for the Settings download."""

import re
import subprocess
import threading
from pathlib import Path

import config
from helpers import progress_status, session
from services import archive_worker, cloud_archive_service, media_health, recording_status, storage_forecast
from services.storage_health import _ALERTS, _read_or_none

_collecting = threading.Lock()
TIMEOUT = 4
_HOLD_CODES = frozenset({
    'stopped', 'recovery', 'paused', 'source_unavailable', 'load', 'disk',
    'unknown_space', 'reserve', 'unknown_size', 'review',
})
_UNITS = ('gadget_web.service', 'present_usb_on_boot.service',
          'teslausb-session.service', 'teslausb-safe-mode.service')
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


def _services():
    output = _command('systemctl', 'show', *_UNITS, '-p', 'Id,ActiveState,SubState,Result,NRestarts')
    units = {}
    for block in (output or '').split('\n\n'):
        fields = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if fields.get('Id') in _UNITS:
            units[fields['Id']] = fields
    services = {}
    for unit in _UNITS:
        fields = units.get(unit, {})
        restarts = fields.get('NRestarts', '')
        services[unit] = dict(
            active_state=_state(fields.get('ActiveState'), 'active', 'inactive', 'failed',
                                'activating', 'deactivating', 'reloading'),
            sub_state=_state(fields.get('SubState'), 'running', 'dead', 'failed', 'exited',
                             'auto-restart', 'start', 'start-pre', 'start-post', 'stop',
                             'stop-post', 'stop-sigterm', 'stop-sigkill', 'reload'),
            result=_state(fields.get('Result'), 'success', 'exit-code', 'signal', 'core-dump',
                          'timeout', 'watchdog', 'start-limit-hit', 'resources', 'protocol',
                          'oom-kill', 'exec-condition'),
            n_restarts=_count(int(restarts)) if re.fullmatch('[0-9]{1,19}', restarts) else None,
        )
    return services


def _mapping(reader):
    value = _read_or_none(reader)
    return value if isinstance(value, dict) else {}


def _alerts(media):
    alerts = media.get('alerts')
    if not isinstance(alerts, list):
        return None
    states = {}
    for alert in alerts:
        if not isinstance(alert, dict) or not isinstance(alert.get('code'), str):
            continue
        code = alert['code']
        if code in _ALERTS:
            if alert.get('evidence_current') is True:
                states[code] = 'current'
            else:
                states.setdefault(code, 'stale')
    return states if states or not alerts else None


def _holds(worker, free):
    threshold = _count(worker['disk_pause']['critical_threshold_mb'])
    if threshold is None:
        return None
    flags = (worker['worker_running'], worker['paused'], worker['source_unavailable'],
             worker['disk_pause']['is_paused_now'], worker['load_pause']['is_paused_now'])
    if not all(type(flag) is bool for flag in flags):
        return None
    holds = storage_forecast._holds(worker, None, free, threshold * 1024**2)
    return [code for code in holds if isinstance(code, str) and code in _HOLD_CODES]


def _present(source, key):
    if key in source and (source[key] is None or isinstance(source[key], str)):
        return bool(source[key])
    return None


def _collect():
    previous = _mapping(session.status)
    camera = _mapping(lambda: recording_status.monitor.cached_health(include_source_issue=True))
    media = _mapping(media_health.snapshot)
    worker = _mapping(lambda: archive_worker.get_status(worker_only=True))
    cloud = _mapping(cloud_archive_service.get_sync_status)
    running = cloud.get('running') is True
    progress = cloud.get('progress')
    pause = _CLOUD_PAUSES.get(progress) if isinstance(progress, str) else None
    free = _count(_read_or_none(storage_forecast._free, config.ARCHIVE_DIR))
    backing = _count(_read_or_none(storage_forecast._free, config.IMG_CAM_PATH))
    revision = _command('git', '--git-dir', str(Path(config.GADGET_DIR) / '.git'),
                        'rev-parse', '--verify', 'HEAD')
    sync = _command('timedatectl', 'show', '-p', 'NTPSynchronized', '--value')
    speed = worker.get('drain_rate_per_sec')
    rate = 'current' if type(speed) in (int, float) and 0 < speed < float('inf') else 'unavailable'
    if worker.get('drain_rate_stale') is True:
        rate = 'stale'
    return dict(
        revision=revision if re.fullmatch('[0-9a-f]{40}', revision or '') else 'unavailable',
        previous_session=_state(previous.get('result'), 'interrupted', 'orderly'),
        services=_services(),
        progress=_read_or_none(progress_status.read),
        usb_mode=_state(_read_or_none(_mode), 'present', 'edit', 'blocked'),
        clock_synchronized=_state(sync, 'yes', 'no'),
        recording=dict(state=_state(camera.get('state'), 'active', 'waiting', 'stale',
                                    'sleeping', 'inaccessible'),
                       age_seconds=_count(camera.get('age_seconds')),
                       camera_gaps=_count(camera.get('gaps'))),
        storage=dict(backing_free_bytes=backing,
                     archive_free_bytes=free,
                     age_seconds=_count(media.get('age_seconds')),
                     alerts=_alerts(media)),
        archive=dict(worker_running=_state(worker.get('worker_running'), True, False),
                     copying=_present(worker, 'active_file'),
                     completed_this_session=_count(worker.get('files_done_session')),
                     rate=rate, holds=_read_or_none(_holds, worker, free)),
        cloud=dict(running=_state(cloud.get('running'), True, False),
                   files_done=_count(cloud.get('files_done')) if running else None,
                   files_total=_count(cloud.get('files_total')) if running else None,
                   last_pause=pause or 'unavailable',
                   error_present=_present(cloud, 'error')),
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
