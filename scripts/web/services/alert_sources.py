"""Poll existing observations without attaching alert work to any producer."""

from contextlib import closing
from itertools import islice
import os
from pathlib import Path
import sqlite3

import config
from services import file_safety, incident_vault, recording_status
from services.private_alerts import Event


_BATCH = 256


def _read(path, table, columns):
    path = Path(path)
    if not path.exists():
        return
    if path.is_symlink():
        raise OSError('Unexpected database link')
    uri = path.as_uri() + '?mode=ro'
    cursor = 0
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        last = db.execute(f'SELECT max(rowid) FROM {table}').fetchone()[0]
    while last and cursor < last:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            rows = db.execute(f"""
                SELECT rowid, {columns} FROM {table}
                WHERE rowid > ? AND rowid <= ? ORDER BY rowid LIMIT ?
            """, (cursor, last, _BATCH)).fetchall()
        if not rows:
            break
        cursor = rows[-1][0]
        for row in rows:
            yield row[1:]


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
    root = file_safety.incident_requests()
    if root.exists():
        incident_vault._check_root(root)
        for key, start, state in _read(root / 'requests.db', 'requests', 'id, start, state'):
            if type(key) is not int or type(start) is not int:
                continue
            try:
                event = Event('incident', f'{key}:{start}', state)
            except ValueError:
                continue
            yield event


def _sentry():
    mount = Path(config.RO_MNT_DIR) / 'part1-ro'
    directory = mount / 'TeslaCam' / 'SentryClips'
    if (not os.path.ismount(mount) or directory.parent.is_symlink()
            or directory.is_symlink() or not directory.is_dir()):
        return
    with os.scandir(directory) as entries:
        for item in entries:
            if item.is_dir(follow_symlinks=False):
                yield Event('sentry', item.name, 'detected', int(item.stat().st_mtime))


def _archive_key(path):
    parts = Path(path).parts
    for i, name in enumerate(parts[:-1]):
        if name in ('SentryClips', 'SavedClips'):
            return f'{name}/{parts[i + 1]}'
    return Path(path).name


def _archive():
    rows = _read(config.MAPPING_DB_PATH, 'archive_queue',
                 "source_path, status, CAST(strftime('%s', enqueued_at) AS INTEGER)")
    for path, state, when in rows:
        if not isinstance(path, str) or not Path(path).name:
            continue
        if state != 'dead_letter' and '/SentryClips/' not in path:
            continue
        key = _archive_key(path)
        if key.startswith('SentryClips/'):
            yield Event('sentry', key.split('/')[1], 'detected', when)
        if state == 'dead_letter':
            yield Event('archive', key, 'failed')


def _cloud():
    for path, state in _read(config.CLOUD_ARCHIVE_DB_PATH, 'cloud_synced_files', 'file_path, status'):
        if state == 'dead_letter' and isinstance(path, str) and Path(path).name:
            yield Event('cloud', _archive_key(path), 'failed')


def collect(queue):
    """Return unavailable source names. A source failure leaves other alerts usable."""
    unavailable = []
    for name, read in [('recording', _recording), ('incident', _incidents),
                       ('sentry', _sentry), ('archive', _archive), ('cloud', _cloud)]:
        baseline = queue.needs_baseline(name)
        source = read()
        while True:
            try:
                events = list(islice(source, _BATCH))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                unavailable.append(name)
                break
            if not events:
                if baseline:
                    queue.finish_baseline(name)
                break
            queue.record_many(events, baseline=baseline)
    return unavailable
