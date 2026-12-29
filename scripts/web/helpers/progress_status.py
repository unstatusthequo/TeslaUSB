"""Read gadget_web progress without contacting the service."""
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

PATH = Path('/run/teslausb/progress.json')
BOOT = Path('/proc/sys/kernel/random/boot_id')
COMPONENTS = ('web', 'archive', 'indexer')
State = Literal['action_needed', 'degraded', 'recovering', 'recovered',
                'paused', 'starting', 'ok', 'idle']
PRIORITY = get_args(State)
REASONS = ('startup', 'empty', 'watching', 'usb_mode_change', 'source_unavailable',
           'load', 'disk', 'reserve', 'coordinator_busy', 'pause_flag', 'recovery',
           'recovery_blocked', 'worker_down', 'no_progress', 'all_handlers_busy',
           'slow_handler', 'stuck_in_operation', 'active_claim', 'monitor_gap')


def boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else time.monotonic()


def _stamp(value):
    if datetime.fromisoformat(value).isoformat(timespec='seconds') != value:
        raise ValueError
    return value


def _component(row, name):
    if (row['component'] != name or row['state'] not in PRIORITY or row['reason'] not in REASONS):
        raise ValueError
    grace = row.get('startup_grace', False)
    if type(grace) is not bool:
        raise ValueError
    incident = row['incident']
    if incident is not None:
        start, end, reason = incident
        if reason not in REASONS:
            raise ValueError
        incident = [_stamp(start), None if end is None else _stamp(end), reason]
    last = row['last_progress_at']
    return dict(component=name, startup_grace=grace, state=row['state'], reason=row['reason'], since=_stamp(row['since']),
                last_progress_at=None if last is None else _stamp(last), incident=incident)


def read(*, missing=None):
    """Only return known fields, including when used in a shared diagnostics report."""
    try:
        try:
            stream = PATH.open('rb')
        except FileNotFoundError:
            return missing
        with stream:
            data = json.loads(stream.read(8192))
        stamp = data['boottime_s']
        if type(stamp) not in (int, float) or stamp < 0:
            return None
        age = boottime() - stamp
        if (type(data['version']) is not int or data['version'] != 1
                or data['boot_id'] != BOOT.read_text().strip()
                or data['monitor'] not in ('running', 'stopping') or not 0 <= age < float('inf')
                or len(data['components']) != len(COMPONENTS)):
            return None
        return dict(monitor=data['monitor'], written_at=_stamp(data['written_at']),
                    silent=data['monitor'] == 'running' and age > 180,
                    components=[_component(row, name) for row, name in zip(data['components'], COMPONENTS)])
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None


def read_live(snapshot=None):
    """Live rows, an empty list for shutdown or fresh boot, or None if unavailable."""
    if snapshot is None:
        snapshot = read(missing={'monitor': 'stopping'})
    if not snapshot or snapshot.get('silent'):
        return None
    if snapshot.get('monitor') == 'stopping':
        return []
    if snapshot.get('monitor') == 'running':
        return snapshot['components']
    return None


def _utc(stamp):
    return stamp.replace('+00:00', 'Z')


def health():
    data = read()
    if not data:
        return dict(severity='unknown', message='Progress unavailable')
    rows = data['components']
    if data['silent']:
        severity, message = 'error', 'monitor silent since ' + _utc(data['written_at'])
    elif data['monitor'] == 'stopping':
        severity, message = 'unknown', 'monitor stopping at ' + _utc(data['written_at'])
    else:
        worst = min(rows, key=lambda row: PRIORITY.index(row['state']))
        severity = {'action_needed': 'error', 'degraded': 'warn'}.get(worst['state'], 'ok')
        message = f"{worst['component'].title()} {worst['state']} ({worst['reason']})".replace('_', ' ')
        data['details'] = ' · '.join(
            f"{r['component'].title()} {r['state']} since {_utc(r['since'])} ({r['reason']})"
            for r in rows).replace('_', ' ')
    return dict(data, severity=severity, message=message)


if __name__ == '__main__':
    result = health()
    print(result.get('details', result['message']))
    sys.exit({'ok': 0, 'warn': 1, 'error': 2, 'unknown': 3}[result['severity']])
