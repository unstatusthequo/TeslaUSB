"""Durable, local incident requests. Only the collector accesses recordings."""

from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config
from services import archive_versions as files, camera_layout, file_safety, incident_evidence
from services import incident_vault as vault
from services.archive_queue import recording_mounts

_WAKE = threading.Event()
_ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error)
REQUEST_MIN_FREE = 1024 * 1024
_SEGMENT = 60
_GRACE = 120


def request_states():
    """Yield request number, window start and state without opening a writer."""
    from services.sqlite_observations import read_pages

    root = file_safety.incident_requests()
    root.lstat()
    vault._check_root(root)
    yield from read_pages(root / 'requests.db', 'SELECT max(rowid) FROM requests', """
        SELECT rowid, id, start, state FROM requests
        WHERE rowid > ? AND rowid <= ? ORDER BY rowid LIMIT ?
    """)


@contextmanager
def _database(create=False):
    root = file_safety.incident_requests()
    vault._check_root(root)
    path = root / 'requests.db'
    if create:
        if vault._free() < REQUEST_MIN_FREE:
            raise OSError('recording reserve reached')
        root.mkdir(mode=0o700, exist_ok=True)
        vault._check_root(root)
        with ExitStack() as stack:
            os.fsync(files._directory(stack, root.parent))
        # SQLite's default creation mode can allow group and other reads.
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    _existing_database(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=EXTRA')
        if create:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY, start INTEGER, end INTEGER, zone TEXT,
                    angles TEXT, taps INTEGER DEFAULT 1, state TEXT DEFAULT 'received',
                    missing TEXT DEFAULT '[]', problem TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS clips (
                    request INTEGER, stamp INTEGER, angle TEXT, vault_id TEXT, sealed INTEGER,
                    PRIMARY KEY(request, stamp, angle)
                );
                CREATE TABLE IF NOT EXISTS access (id INTEGER PRIMARY KEY, digest BLOB);
            """)
            with ExitStack() as stack:
                os.fsync(files._directory(stack, root))
        db.execute('''CREATE TABLE IF NOT EXISTS archive_recovery_attempts (
                       vault_id TEXT PRIMARY KEY, source TEXT NOT NULL)''')
        yield db


def _existing_database(path):
    # The 0700 root-owned parent guards mode bits; older installs created 0644 files.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != vault._OWNER:
        raise OSError('unsafe incident request database')
    return True


def has_web_token():
    root = file_safety.incident_requests()
    vault._check_root(root)
    path = root / 'requests.db'
    if not _existing_database(path):
        return False
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT typeof(digest), length(digest) FROM access WHERE id=1').fetchone()
        if row is not None and row != ('blob', 32):
            raise ValueError('invalid incident token record')
        return row is not None


def web_token(*, replace=True):
    vault.public_key()
    token = secrets.token_hex(32)
    with _database(create=True) as db:
        insert = 'INSERT OR REPLACE' if replace else 'INSERT'
        db.execute(insert + ' INTO access VALUES (1, ?)',
                   (hashlib.sha256(token.encode()).digest(),))
    return {'token': token}


def authorized(token):
    if len(token) != 64 or not file_safety.incident_requests().exists():
        return False
    with _database() as db:
        saved = db.execute('SELECT digest FROM access WHERE id=1').fetchone()
        return saved is not None and secrets.compare_digest(
            saved['digest'], hashlib.sha256(token.encode()).digest())


def filename_instants(local, zone):
    """A wall time can occur twice at rollback or never at spring-forward."""
    first = local.replace(tzinfo=zone, fold=0)
    second = first.replace(fold=1)
    if first.utcoffset() == second.utcoffset():
        return (first,)
    return tuple(t for t in (first, second)
                 if datetime.fromtimestamp(t.timestamp(), zone).replace(tzinfo=None) == local)


def _report(db, row):
    if row is None:
        return None
    result = dict(row)
    zone = ZoneInfo(row['zone'])
    for stamp in (row['start'] - _SEGMENT + 1, row['start'], row['end'] - 1):
        local = datetime.fromtimestamp(stamp, zone).replace(tzinfo=None)
        if len(filename_instants(local, zone)) == 2:
            result['warning'] = 'Repeated local hour. Filenames cannot distinguish the two times. Check the saved clips.'
            break
    result['missing'] = json.loads(row['missing'])
    result['angles'] = row['angles'].split(',')
    result['ids'] = [r[0] for r in db.execute(
        'SELECT vault_id FROM clips WHERE request=? AND sealed ORDER BY stamp, angle', (row['id'],))]
    result['archive_recovery_attempts'] = dict(db.execute(
        '''SELECT vault_id, source FROM clips JOIN archive_recovery_attempts USING (vault_id)
           WHERE request=?''', (row['id'],)))
    return result


def lookup(request_id):
    with _database() as db:
        db.execute('BEGIN')
        return _report(db, db.execute('SELECT * FROM requests WHERE id=?', (request_id,)).fetchone())


def latest():
    with _database() as db:
        db.execute('BEGIN')
        return _report(db, db.execute('SELECT * FROM requests ORDER BY id DESC LIMIT 1').fetchone())


def preserve():
    now = int(time.time())
    settings = config.config.get('incident', {})
    if not isinstance(settings, dict):
        raise ValueError('invalid incident settings')
    before = settings.get('before_seconds', 120)
    after = settings.get('after_seconds', 60)
    if any(type(v) is not int or not 0 <= v <= 900 for v in (before, after)) or not before + after:
        raise ValueError('set a nonempty incident window of 0 to 900 seconds on each side')
    zone = settings.get('timezone', 'UTC')
    try:
        ZoneInfo(zone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError('unknown camera timezone') from exc
    layout = camera_layout.current()
    if layout.invalid:
        raise ValueError('invalid expected cameras')
    angles = layout.angles
    start, end = now - before, now + after
    with _database(create=True) as db, db:
        db.execute('BEGIN IMMEDIATE')
        active = db.execute("""
            SELECT id, angles FROM requests WHERE state IN ('received','collecting')
            AND start <= ? AND end >= ? AND zone=? ORDER BY id DESC LIMIT 1
        """, (end, start, zone)).fetchone()
        if active:
            key = active['id']
            required = set(active['angles'].split(',')) | set(angles)
            db.execute("""UPDATE requests SET start=min(start, ?), end=max(end, ?),
                          taps=taps+1, angles=? WHERE id=?""",
                       (start, end, ','.join(sorted(required)), key))
        else:
            key = db.execute('INSERT INTO requests(start,end,zone,angles) VALUES (?,?,?,?)',
                             (start, end, zone, ','.join(angles))).lastrowid
        report = _report(db, db.execute('SELECT * FROM requests WHERE id=?', (key,)).fetchone())
    _WAKE.set()
    return report


def _entries(fd, depth):
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            if entry.is_file(follow_symlinks=False):
                if entry.name.lower().endswith('.mp4'):
                    yield entry.name
            elif depth and entry.is_dir(follow_symlinks=False):
                try:
                    with ExitStack() as stack:
                        child = files._directory(stack, entry.name, fd)
                        if files._mount_id(child) == files._mount_id(fd):
                            for name in _entries(child, depth - 1):
                                yield entry.name + '/' + name
                except BlockingIOError:
                    raise
                except OSError:
                    continue


def _candidates(row):
    zone = ZoneInfo(row['zone'])
    found = {}

    def scan(origin, root):
        try:
            with ExitStack() as stack:
                fd = files._directory(stack, root)
                for relative in _entries(fd, 2):
                    name = origin + '/' + relative
                    info = incident_evidence.source(name, config.CAMERA_ANGLES)
                    if not info['angle'] or not info['filename_time']:
                        continue
                    local = datetime.fromisoformat(info['filename_time'])
                    for instant in filename_instants(local, zone):
                        stamp = int(instant.timestamp())
                        if row['start'] - _SEGMENT < stamp < row['end']:
                            found.setdefault((stamp, info['angle']), []).append(name)
        except BlockingIOError:
            raise
        except OSError:
            return

    scan('archive', Path(config.ARCHIVE_DIR))
    # Both mount points can be absent during the same mode switch.
    with ExitStack() as stack:
        vault.guard_recording_mounts(stack)
        for origin, mount in zip(('present', 'edit'), recording_mounts()):
            if os.path.ismount(mount):
                scan(origin, Path(mount) / 'TeslaCam')
    return found


def _gaps(row, angles, sealed):
    missing = []
    for angle in sorted(angles):
        cursor = row['start']
        for stamp in sorted(t for t, a in sealed if a == angle):
            if stamp > cursor:
                missing.append(dict(angle=angle, start=cursor, end=stamp))
            cursor = max(cursor, stamp + _SEGMENT)
        if cursor < row['end']:
            missing.append(dict(angle=angle, start=cursor, end=row['end']))
    return missing


def _protect(db, request, slot, prior, names, final):
    bound = False

    def remember(key):
        nonlocal bound
        bound = True
        db.execute('INSERT OR REPLACE INTO clips VALUES (?,?,?,?,0)', (request, *slot, key))

    def record_attempt(key, source):
        db.execute('INSERT OR REPLACE INTO archive_recovery_attempts VALUES (?,?)', (key, source))

    if prior:
        key = prior['vault_id']
        if prior['sealed']:
            if not final or vault.status(key)['state'] == 'protected':
                return key
            return None
        report = vault.resume_clip(key, names, record_attempt)
        if report is not None:
            return key if report['state'] == 'protected' else None
    for name in names:
        try:
            report = vault.protect_clip(name, remember)
            return report['id'] if report['state'] == 'protected' else None
        except BlockingIOError:
            raise
        except (ValueError, OSError):
            if bound:
                raise
    return None


def _record_angles(db, request, observed):
    # A tap can change required cameras while the directory scan is running.
    with db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT angles FROM requests WHERE id=?', (request,)).fetchone()
        required = set(current['angles'].split(','))
        angles = required | observed
        if angles != required:
            db.execute('UPDATE requests SET angles=? WHERE id=?', (','.join(sorted(angles)), request))
    return angles


def _collect(db, row, ready):
    request = row['id']
    db.execute("UPDATE requests SET state='collecting' WHERE id=? AND state='received'", (request,))
    clips = {(c['stamp'], c['angle']): c for c in db.execute(
        'SELECT * FROM clips WHERE request=?', (request,))}
    settle = max(config.ARCHIVE_QUEUE_STABLE_WRITE_AGE_SECONDS,
                 config.ARCHIVE_QUEUE_RECENT_CLIPS_STABLE_WRITE_AGE_SECONDS)
    final = ready and time.time() >= row['end'] + _SEGMENT + settle + _GRACE
    found = _candidates(row)
    slots = clips.keys() | found.keys()
    angles = _record_angles(db, request, {angle for _, angle in slots})
    verified = {}
    for slot in sorted(slots):
        try:
            key = _protect(db, request, slot, clips.get(slot), found.get(slot, []), final)
        except BlockingIOError:
            raise
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if key:
            verified[slot] = key

    keys = set(verified.values())
    guard = vault.confirm_protections(keys) if final and keys else nullcontext(keys)
    with guard as current, db:
        sealed = {slot for slot, key in verified.items() if key in current}
        db.execute('BEGIN IMMEDIATE')
        _finish(db, row, slots, angles, sealed, final)


def _finish(db, row, slots, angles, sealed, final):
    request = row['id']
    missing = _gaps(row, angles, sealed)
    problem = ''
    state = 'collecting'
    if final:
        if missing or slots - sealed:
            state = 'partial' if sealed else 'failed'
            problem = 'Missing, overwritten or unclosed footage. Check clock, mounts, key and vault space.'
        else:
            state = 'protected'
    # A tap during a copy invalidates this scan's coverage decision.
    updated = db.execute("""UPDATE requests SET state=?, missing=?, problem=?
                            WHERE id=? AND taps=?""",
                         (state, json.dumps(missing), problem, request, row['taps']))
    if updated.rowcount:
        db.executemany('UPDATE clips SET sealed=? WHERE request=? AND stamp=? AND angle=?',
                       ((slot in sealed, request, *slot) for slot in slots))


def collect(*, ready=True):
    if not file_safety.incident_requests().exists():
        return
    with _database() as db, ExitStack() as stack:
        directory = files._directory(stack, file_safety.incident_requests())
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for row in db.execute("SELECT * FROM requests WHERE state IN ('received','collecting')").fetchall():
            try:
                _collect(db, row, ready)
            except BlockingIOError:
                # A mode switch or vault operation makes this scan inconclusive.
                continue


def run():
    # An overdue request can outlive a reboot and race recording mounts.
    finish_after = time.monotonic() + _GRACE
    while True:
        _WAKE.clear()
        try:
            collect(ready=time.monotonic() >= finish_after)
        except _ERRORS:
            logging.exception('Incident collection interrupted, will retry')
        _WAKE.wait(15)
