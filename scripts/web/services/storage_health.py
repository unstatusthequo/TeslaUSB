"""Read-only storage findings for Settings. Never return paths or raw reports."""

import math
import time
from datetime import datetime, timezone

import config
from helpers import session
from services import archive_conflicts, backup_health, fsck_service, media_health, media_trends
from services import recording_status, storage_forecast

_LEVELS = ('healthy', 'unknown', 'warning', 'degraded', 'critical')
_ROLES = {'os': 'OS', 'camera': 'TeslaCam', 'lightshow': 'LightShow', 'music': 'Music'}
_ALERTS = {
    'io': ('I/O errors', 'critical'),
    'read_only': ('Read-only backing storage', 'critical'),
    'timeout': ('Storage timeouts', 'degraded'),
    'crc': ('CRC errors', 'degraded'),
    'repairs': ('Repeated filesystem repairs', 'degraded'),
    'space': ('Low free space', 'warning'),
    'latency': ('Slow writes', 'warning'),
    'power': ('Low voltage', 'warning'),
}


def _read_or_none(reader, *args):
    try:
        return reader(*args)
    except Exception:
        return None


def _finding(title, level, observation, guidance):
    return dict(title=title, level=level, observation=observation, guidance=guidance)


def _number(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _age(seconds):
    if not _number(seconds):
        return 'age unknown'
    for scale, unit in ((86400, 'd'), (3600, 'h'), (60, 'min'), (1, 's')):
        if seconds >= scale:
            return f'{int(seconds // scale)} {unit} ago'
    return 'just now'


def _mib(value):
    return f'{value / 1024**2:,.1f} MiB' if _number(value) else 'unknown'


def _capacity(data):
    camera = data.get('camera_free_bytes')
    backing = data.get('backing_free_bytes')
    archive = data.get('archive_free_bytes')
    reserve = data.get('reserve_bytes')
    holds = data.get('holds', [])
    seconds = data.get('recording_seconds')
    headroom = f'{seconds} s' if _number(seconds) else 'unknown'
    level = 'healthy' if all(map(_number, (camera, backing, archive, reserve, seconds))) else 'unknown'
    guidance = 'See Storage forecast. Rotation and concurrent copies can change recording time.'
    at_reserve = _number(reserve) and any(_number(n) and n <= reserve for n in (backing, archive))
    if camera == 0 or seconds == 0 or at_reserve:
        level = 'critical'
        guidance = 'Space is at or near the limit. Verify backups before freeing space.'
    elif 'disk' in holds or 'reserve' in holds:
        level = 'warning'
        guidance = 'Space may not cover queued copies. Check the archive reserve and verify backups.'
    return _finding('Storage pressure', level,
                    f'Free space on TeslaCam {_mib(camera)}, backing storage {_mib(backing)}, '
                    f'archive {_mib(archive)}. Reserve {_mib(reserve)}. Estimated headroom {headroom}.',
                    guidance)


def _workload(data):
    rate = data.get('recording_bytes_per_second')
    pending = data.get('pending_files')
    speed = _mib(rate) + '/s' if _number(rate) else 'unknown'
    backlog = pending if _number(pending) else 'unknown'
    holds = set(data.get('holds', []))
    draining = pending == 0 or data.get('falling_behind') is False
    level = 'healthy' if _number(rate) and _number(pending) and draining else 'unknown'
    guidance = 'Check Storage forecast for catch-up time and pauses.'
    if 'recovery' in holds:
        level = 'warning'
        guidance = 'Archive recovery is blocked. Preserve partial copies and check System Health.'
    elif 'stopped' in holds:
        level = 'warning'
        guidance = 'The copy worker has stopped. Check System Health and preserve recent clips.'
    elif pending and holds & {'source_unavailable', 'paused', 'load', 'disk', 'reserve'}:
        level = 'warning'
        guidance = 'Copies are on hold. Check Storage forecast and leave recording safeguards in place.'
    elif data.get('falling_behind'):
        level = 'warning'
        guidance = 'Copies may fall behind recording. Allow time for the queue to drain.'
    return _finding('Workload', level, f'Recording rate {speed}. Pending local copies {backlog}.', guidance)


def _roles(item):
    return ', '.join(_ROLES[role] for role in item.get('roles', []) if role in _ROLES)


def _monitor():
    sample = _read_or_none(media_health.snapshot)
    if not sample or sample.get('version') != 1:
        yield _finding('Storage monitor', 'unknown', 'No current sample.', 'Refresh after the next minute.')
        return
    mounts = sample.get('mounts') or {}
    devices = sample.get('devices') or []
    roles = ('os', 'camera', 'lightshow', 'music') if config.MUSIC_ENABLED else ('os', 'camera', 'lightshow')
    complete = (sample.get('kernel_window_complete') and _number(sample.get('age_seconds'))
                and devices and all(type((mounts.get(role) or {}).get(key)) is bool
                                    for role in roles for key in ('read_only', 'space')))
    coverage = 'complete' if sample.get('kernel_window_complete') else 'incomplete'
    yield _finding('Storage monitor', 'healthy' if complete else 'unknown',
                   f"Sampled {_age(sample.get('age_seconds'))}. Kernel log coverage {coverage}.",
                   'Check again after a minute if measurements are missing.')
    alerts = sample.get('alerts') or []
    affected = {role for alert in alerts for role in alert.get('roles', [])}
    for disk in devices:
        latency = disk.get('write_latency_ms')
        delay = f'{latency:.1f} ms' if _number(latency) else 'unknown'
        counters = [('io', 'I/O'), ('timeout', 'timeouts'), ('crc', 'CRC'), ('remounts', 'read-only remounts')]
        values = [(name, disk.get(k)) for k, name in counters]
        counts = ', '.join(f"{name} {n if _number(n) else 'unknown'}" for name, n in values)
        known = disk.get('identified') and _number(latency) and all(_number(n) for _, n in values)
        level = 'healthy' if known else 'unknown'
        if affected.intersection(disk.get('roles', [])) or any(_number(n) and n > 0 for _, n in values):
            level = 'warning'
        yield _finding(_roles(disk) or 'Storage device', level,
                       f'Mean write latency {delay}. Past five minutes of logs show {counts}.',
                       'Compare under normal recording load. Idle disks may have no latency sample.')
    for alert in alerts:
        code = alert.get('code')
        if code not in _ALERTS:
            continue
        title, level = _ALERTS[code]
        current = alert.get('evidence_current') is True
        state = 'Current evidence' if current else 'Open alert, current evidence unconfirmed'
        roles = _roles(alert)
        yield _finding(title, level if current else 'warning', f'{state} for {roles}.' if roles else state + '.',
                       media_trends._ACTIONS[code])


def _recording():
    sample = _read_or_none(recording_status.monitor.cached_health) or {}
    age = sample.get('age_seconds')
    gaps = sample.get('gaps')
    if sample.get('state') != 'active' or not _number(age) or age >= 90 or not _number(gaps):
        return _finding('Recording gaps', 'unknown', f'No reliable gap count. Observation {_age(age)}.',
                        'Check Recording Status while the car is recording.')
    return _finding('Recording gaps', 'degraded' if gaps else 'healthy',
                    f'Gaps on {gaps} camera angles. Observed {_age(age)}.',
                    'Check Recording Status and preserve recent clips.' if gaps else
                    'The observation covers recent completed clips only.')


def _previous():
    data = _read_or_none(session.status) or {}
    result = data.get('result')
    stamp = data.get('observed_at')
    timed = data.get('time_confidence') == 'synchronized' and _number(stamp) and stamp > 0
    age = _age(time.time() - stamp) if timed else 'time unverified'
    if result == 'interrupted':
        return _finding('Previous session', 'warning', f'Interrupted. Detected at startup, {age}. Cause unknown.',
                        'Check recent recordings and copy important footage to separate storage.')
    if result == 'orderly':
        return _finding('Previous session', 'healthy', f'Orderly shutdown recorded at startup, {age}.',
                        'Check the filesystem results separately.')
    return _finding('Previous session', 'unknown', 'No valid shutdown record.',
                    'Check recent recordings and preserve important clips.')


def _image(title, part, presentation):
    outcome, hours = _read_or_none(fsck_service.latest_result, part, presentation) or ('unknown', None)
    if outcome == 'pending':
        return _finding(f'{title} filesystem', 'warning',
                        'The check owed after an interrupted session has not finished.',
                        'While parked, switch to Network Sharing to finish it. '
                        'If it stays pending, verify the image offline.')
    if outcome not in (*fsck_service.OUTCOMES, 'skipped', 'never_checked'):
        outcome = 'unknown'
    age = _age(hours * 3600) if _number(hours) else 'age unknown'
    level = 'unknown'
    guidance = 'Keep the original safe. Verify the image offline with exclusive access.'
    if outcome in ('dirty', 'errors'):
        level = 'critical'
        guidance = 'When parked, stop recording and shut down safely. Preserve the original and inspect an offline copy.'
    elif outcome == 'clean' and _number(hours) and hours <= 30 * 24:
        level = 'healthy'
        guidance = 'This check describes the image at that time. Recheck after a card change.'
    result = 'No check recorded' if outcome == 'never_checked' else f'Last check {outcome}'
    return _finding(f'{title} filesystem', level, f'{result}, {age}.', guidance)


def _conflicts(forecast):
    count = _read_or_none(archive_conflicts.count, config.MAPPING_DB_PATH)
    if count or 'review' in forecast.get('holds', []):
        observation = f'{count} open archive pairs.' if count else 'Archive review pending. Count unknown.'
        return _finding('Archive conflicts', 'warning', observation,
                        'Review both copies in Archive conflicts. Preserve both until verified.')
    return _finding('Archive conflicts', 'healthy' if count == 0 else 'unknown',
                    'No open pairs.' if count == 0 else 'Conflict count unknown.',
                    'Check Archive conflicts in System Health.')


def _backup():
    proof = _read_or_none(backup_health.latest_verified)
    if proof:
        level, stamp = proof
        now = time.time()
        if level in ('hash', 'size') and _number(stamp) and 0 < stamp <= now:
            date = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            return _finding('Latest verified backup', 'healthy',
                            f'One event or clip verified by {level} on {date}, {_age(now - stamp)}.',
                            'Check Cloud for other items. Size checks can miss corruption.')
    return _finding('Latest verified backup', 'unknown',
                    'No confirmation available for the current destination.',
                    'Review recent backup checks in Cloud and keep local copies.')


def snapshot():
    forecast = _read_or_none(storage_forecast.snapshot) or {}
    findings = [_capacity(forecast), _workload(forecast), _recording(), *_monitor(), _previous()]
    presentation = _read_or_none(fsck_service.get_presentation)
    for part, name in enumerate(('TeslaCam', 'LightShow', 'Music'), 1):
        if part != 3 or config.MUSIC_ENABLED:
            findings.append(_image(name, part, presentation))
    findings.extend((_conflicts(forecast), _backup()))
    findings.sort(key=lambda item: _LEVELS.index(item['level']), reverse=True)
    return dict(overall=findings[0]['level'], findings=findings)
