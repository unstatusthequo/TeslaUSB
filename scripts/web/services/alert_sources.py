"""Poll existing observations without attaching alert work to any producer."""

from itertools import islice
import os
from pathlib import Path
import sqlite3

import config
from helpers import progress_status
from services import archive_queue, cloud_archive_service, incident_window, recording_status
from services.private_alerts import Event


_BATCH = 256


def _recording():
    snapshot = recording_status.monitor.snapshot()
    if not snapshot or snapshot['state'] != 'active':
        return
    age = snapshot['observation_age_seconds']
    if type(age) is not int or not 0 <= age <= recording_status.STALE_SECONDS:
        return
    for row in snapshot['angles']:
        if isinstance(row, dict) and row.get('state') == 'gap':
            stamp = row.get('gap_at')
            if isinstance(stamp, str) and stamp:
                yield Event('recording', stamp, 'gap')


def _incidents():
    for key, start, state in incident_window.request_states():
        if type(key) is not int or type(start) is not int:
            continue
        try:
            yield Event('incident', f'{key}:{start}', state, start)
        except ValueError:
            continue


def _sentry():
    mount = Path(config.RO_MNT_DIR) / 'part1-ro'
    directory = mount / 'TeslaCam' / 'SentryClips'
    if not os.path.ismount(mount):
        raise FileNotFoundError(mount)
    if directory.parent.is_symlink() or directory.is_symlink():
        raise OSError('Unexpected Sentry directory link')
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        if not os.path.ismount(mount):
            raise
        return
    with entries:
        for item in entries:
            if item.is_dir(follow_symlinks=False):
                try:
                    stamp = int(item.stat(follow_symlinks=False).st_mtime)
                except FileNotFoundError:
                    stamp = None
                yield Event('sentry', item.name, 'detected', stamp)


def _archive_key(path):
    parts = Path(path).parts
    for i, name in enumerate(parts[:-1]):
        if name in ('SentryClips', 'SavedClips'):
            return f'{name}/{parts[i + 1]}'
    return Path(path).name


def _archive():
    previous = None
    for path, state, when in archive_queue.alert_observations(config.MAPPING_DB_PATH):
        if not isinstance(path, str) or not Path(path).name:
            continue
        key = _archive_key(path)
        if key.startswith('SentryClips/') and key != previous:
            previous = key
            yield Event('sentry', key.split('/')[1], 'detected', when)
        if state == 'dead_letter':
            yield Event('archive', key, 'failed')


def _cloud():
    for path in cloud_archive_service.dead_letter_paths(config.CLOUD_ARCHIVE_DB_PATH):
        if isinstance(path, str) and Path(path).name:
            yield Event('cloud', _archive_key(path), 'failed')


def _service():
    active, held = [], []
    rows = progress_status.read_live()
    if rows is None:
        raise ValueError('Progress unavailable')
    for row in rows:
        incident = row['incident']
        if incident and incident[1] is None:
            event = Event('service', f"{row['component']}:{incident[0]}", 'action_needed')
            if row['state'] == 'action_needed' and not row['startup_grace']:
                active.append(event)
            else:
                held.append(event)
    return active, held


def collect(queue):
    """Return unavailable source names. A source failure leaves other alerts usable."""
    # Both Sentry sources must see the same baselines regardless of poll order.
    ready = queue.baselines()
    unavailable = []
    for name, read in [('recording', _recording), ('incident', _incidents),
                       ('sentry', _sentry), ('archive', _archive), ('cloud', _cloud)]:
        baseline = name not in ready
        cutoff = None
        if baseline and name == 'sentry' and os.path.ismount(Path(config.RO_MNT_DIR) / 'part1-ro'):
            cutoff = queue.start_drive_scan(ready)
        source = None
        while True:
            try:
                if source is None:
                    source = read()
                events = list(islice(source, _BATCH))
            except FileNotFoundError:
                if not baseline:
                    unavailable.append(name)
                break
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                unavailable.append(name)
                break
            if not events:
                if baseline:
                    queue.finish_baseline(name)
                break
            queue.record_many(events, source=name, ready=ready, cutoff=cutoff)
    try:
        active, held = _service()
        held_ids = {queue.event_id(event) for event in held}
        keys = queue.record_many(active)
        queue.cancel_pending('service', keys, held_ids=held_ids)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        unavailable.append('service')
    return unavailable
