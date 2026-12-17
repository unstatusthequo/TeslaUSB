"""Owner review of unresolved local TeslaCam archive jobs."""

import errno
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from services import archive_queue, archive_versions, archive_worker

_OPEN = """
    FROM archive_reviews r
    JOIN archive_queue a ON (a.id,a.source_path)=(r.first_id,r.first_path)
    JOIN archive_queue b ON (b.id,b.source_path)=(r.second_id,r.second_path)
    WHERE (a.status IN ('pending','claimed','reviewing')
        OR b.status IN ('pending','claimed','reviewing'))
"""
_QUEUED = 'Waiting for the archive worker. Refresh to check the result.'


class Stale(Exception):
    pass


def _reader(db_path):
    conn = sqlite3.connect(Path(db_path).absolute().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('BEGIN')
    return conn


def has_open(conn):
    return conn.execute('SELECT 1 ' + _OPEN + ' LIMIT 1').fetchone() is not None


def count(db_path):
    with closing(_reader(db_path)) as conn:
        return conn.execute('SELECT COUNT(*) ' + _OPEN).fetchone()[0]


def _manifest(conn, review, root):
    mounts = archive_queue.recording_mounts()
    raw = review['first_path'], review['second_path']
    location = archive_queue.recording_location(raw[0], mounts)
    if not location:
        raise Stale
    relative = location[1]
    paths = tuple(os.path.join(m, 'TeslaCam', relative) for m in mounts)
    ids = dict(zip(raw, (review['first_id'], review['second_id'])))
    if (raw[0] == raw[1]) != (review['first_id'] == review['second_id']):
        raise Stale
    if not ids.keys() <= set(paths) or not relative or relative.startswith('.'):
        raise Stale
    jobs = [dict(row) for row in conn.execute(
        'SELECT * FROM archive_queue WHERE source_path IN (?,?) ORDER BY source_path=? DESC',
        (*paths, paths[0]))]
    if {job['source_path']: job['id'] for job in jobs} != ids:
        raise Stale
    mirrors = [dict(row) for row in conn.execute("""
        SELECT * FROM pipeline_queue
         WHERE legacy_table='archive_queue' AND stage IN ('archive_pending','archive_done')
           AND (source_path IN (?,?) OR legacy_id IN (?,?)) ORDER BY id
    """, (*paths, review['first_id'], review['second_id']))]
    hazard = conn.execute("""
        SELECT 1 FROM archive_mount_conflicts WHERE first_path=? AND second_path=?
    """, raw).fetchone() is not None
    return dict(relative=relative, jobs=jobs, mirrors=mirrors, hazard=hazard,
                reason=review['reason'], files=archive_versions.snapshot(paths, root))


def _revision(token, manifest):
    encoded = json.dumps(manifest, sort_keys=True).encode()
    return token + hashlib.sha256(encoded).hexdigest()[:32]


def _ready(manifest):
    jobs, mirrors = manifest['jobs'], manifest['mirrors']
    if len(mirrors) != len(jobs) or any(
        row['status'] == 'pending' and (row['claimed_by'] is not None or row['claimed_at'] is not None)
        for row in jobs + mirrors
    ):
        return False
    expected = {'pending': ('archive_pending', 'pending'), 'copied': ('archive_done', 'done'),
                'preserved': ('archive_done', 'preserved')}
    return all(any(
        (mirror['legacy_id'], mirror['source_path']) == (job['id'], job['source_path'])
        and (mirror['stage'], mirror['status']) == expected.get(job['status'])
        for mirror in mirrors
    ) for job in jobs)


def _storage_id(manifest):
    # Worker attempts and browser tokens change on retry. Always verify existing bytes.
    files = manifest['files']
    key = [manifest['relative'], [j['id'] for j in manifest['jobs']],
           [f.get('stamp') for f in files['sources'] + [files['archive']]]]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _covered(manifest):
    if len(manifest['jobs']) == 1:
        job, = manifest['jobs']
        available = any(s['status'] == 'available' for s in manifest['files']['sources'])
        return [job['id']] if job['status'] == 'pending' and available else []
    return [job['id'] for job, source in zip(manifest['jobs'], manifest['files']['sources'])
            if job['status'] == 'pending' and source['status'] == 'available']


def _case(token, manifest):
    files = manifest['files']
    sources = [{key: item[key] for key in ('alias', 'status', 'size')}
               for item in files['sources']]
    aliases = {os.path.join(mount, 'TeslaCam', manifest['relative']): source['alias']
               for mount, source in zip(archive_queue.recording_mounts(), sources)}
    jobs = [dict(id=job['id'], alias=aliases[job['source_path']], status=job['status'],
                 size=job['expected_size'], mtime=job['expected_mtime'])
            for job in manifest['jobs']]
    available = sum(s['status'] == 'available' for s in sources)
    recheck = preserve = False
    if not _ready(manifest):
        step = 'Wait for active work or queue recovery. Check Failed Jobs for failed retries.'
    elif files['active_partial']:
        step = 'Wait for the worker to finish or recover its suspended copy.'
    elif any(s['status'] == 'unsafe' for s in sources + [files['archive']]):
        step = 'Check the recording and archive locations before retrying.'
    elif not _covered(manifest) or (manifest['hazard'] and available < 2):
        step = ('Both sources are required after a source conflict.' if manifest['hazard']
                else 'Wait for the pending job’s drive. Check for missing clips.')
    else:
        continuation = any(job['status'] == 'preserved' for job in jobs)
        recheck = not continuation
        versions = available + (files['archive']['status'] == 'available')
        preserve = files['eligible'] and (versions >= 2 or continuation)
        step = ('Preserve the available versions or leave the jobs pending.' if preserve
                else 'Leave pending until the missing version is available.')
    return dict(path=manifest['relative'], revision=_revision(token, manifest),
                directory='.conflicts/' + _storage_id(manifest), covered=_covered(manifest),
                reason=manifest['reason'], jobs=jobs, sources=sources,
                archive={k: files['archive'][k] for k in ('status', 'size')},
                partials=files['partials'], next_step=step,
                can_recheck=recheck, can_preserve=preserve)


def report(db_path, archive_root):
    with closing(_reader(db_path)) as conn:
        cases = []
        for review in conn.execute('SELECT r.* ' + _OPEN + ' ORDER BY r.first_path'):
            try:
                cases.append(_case(review['token'], _manifest(conn, review, archive_root)))
            except Stale:
                ids = dict.fromkeys((review['first_id'], review['second_id']))
                jobs = [dict(id=job_id, alias='unknown', status='unavailable',
                             size=None, mtime=None) for job_id in ids]
                cases.append(dict(path='Unrecognized recording location', jobs=jobs,
                                  reason='The saved paths do not match the current recording mounts.',
                                  next_step='Check the mount configuration and refresh.',
                                  can_preserve=False, can_recheck=False, sources=[], partials=[],
                                  archive=dict(status='unknown', size=None)))
        history = [dict(path=row['relative'], action=row['action'], result=row['result'] or _QUEUED,
                        when=row['requested_at'] + ' UTC', outputs=json.loads(row['outputs']))
                   for row in conn.execute("""
                       SELECT relative,action,result,requested_at,outputs FROM archive_decisions
                       ORDER BY rowid DESC LIMIT 30
                   """)]
        return dict(count=len(cases), cases=cases, history=history)


def _current(conn, root, revision):
    row = conn.execute('SELECT r.* ' + _OPEN + ' AND r.token=?', (revision[:32],)).fetchone()
    if row is None:
        raise Stale
    return _manifest(conn, row, root)


def _transition(conn, manifest, revision, action):
    reserve = action == 'reserve'
    before = 'pending' if reserve else 'reviewing'
    owner = 'review:' + revision
    covered = _covered(manifest) if action == 'preserve' else []
    for job in manifest['jobs']:
        if job['status'] != 'pending':
            continue
        after = 'reviewing' if reserve else ('preserved' if job['id'] in covered else 'pending')
        identity = job['id'], job['source_path'], before, None if reserve else owner
        changed = conn.execute("""
            UPDATE archive_queue SET status=?,claimed_by=?
             WHERE id=? AND source_path=? AND status=? AND claimed_by IS ? AND claimed_at IS NULL
        """, (after, owner if reserve else None, *identity))
        stage = 'archive_done' if after == 'preserved' else 'archive_pending'
        mirror = conn.execute("""
            UPDATE pipeline_queue SET status=?,stage=?,claimed_by=?
             WHERE legacy_table='archive_queue' AND legacy_id=? AND source_path=? AND status=?
               AND stage='archive_pending' AND claimed_by IS ? AND claimed_at IS NULL
        """, (after, stage, owner if reserve else None, *identity))
        if action == 'release' and changed.rowcount and not mirror.rowcount:
            archive_queue.restore_pending_mirrors(conn, job['id'])
        if action != 'release' and (changed.rowcount != 1 or mirror.rowcount != 1):
            raise Stale


def submit(db_path, archive_root, revision, action):
    with archive_queue._atomic_archive_op(db_path, durable=True) as conn:
        previous = conn.execute('SELECT action,result FROM archive_decisions WHERE revision=?',
                                (revision,)).fetchone()
        if previous:
            if previous['action'] != action:
                raise Stale
            return previous['result'] or _QUEUED
        manifest = _current(conn, archive_root, revision)
        case = _case(revision[:32], manifest)
        if (case['revision'] != revision or action not in ('preserve', 'recheck')
                or not case['can_' + action]):
            raise Stale
        _transition(conn, manifest, revision, 'reserve')
        conn.execute("""
            INSERT INTO archive_decisions(revision,relative,action,manifest) VALUES (?,?,?,?)
        """, (revision, manifest['relative'], action, json.dumps(manifest)))
    return _QUEUED


def _validate_reservation(conn, root, revision, manifest):
    current = _current(conn, root, revision)
    for row in current['jobs'] + current['mirrors']:
        if row['status'] == 'reviewing' and row['claimed_by'] == 'review:' + revision:
            row.update(status='pending', claimed_by=None)
        elif row['status'] not in ('copied', 'done', 'preserved'):
            raise Stale
    if current != manifest:
        raise Stale


def run_next(db_path, archive_root, checkpoint, progress=None):
    with closing(_reader(db_path)) as conn:
        request = conn.execute("""
            SELECT * FROM archive_decisions WHERE result IS NULL ORDER BY requested_at LIMIT 1
        """).fetchone()
        if request is None:
            if progress:
                progress.close()
            return None
        archive_worker._record_active('Archive review')
        if archive_worker._pause_event.is_set() or archive_worker._stop_event.is_set():
            return None
        revision = request['revision']
        if progress and progress.revision != revision:
            progress.close()
            progress.revision = revision
        manifest = json.loads(request['manifest'])
        try:
            if checkpoint and any(j['id'] == checkpoint.row_id for j in manifest['jobs']):
                raise Stale
            _validate_reservation(conn, archive_root, revision, manifest)
            valid = True
        except Stale:
            valid = False

    outputs = {}
    directory = _storage_id(manifest)
    result = 'Evidence changed. Refresh and review the available versions.'
    if valid and request['action'] == 'preserve':
        paths = tuple(os.path.join(m, 'TeslaCam', manifest['relative'])
                      for m in archive_queue.recording_mounts())
        try:
            if progress:
                progress.worked = True
            outputs = archive_versions.preserve(paths, archive_root, manifest['files'], directory, progress)
        except archive_worker._CopyTimeBudgetExceeded:
            return None
        except InterruptedError:
            if progress:
                progress.close()
            return None
        except OSError as error:
            result = ('Insufficient space. Check storage and try again.' if error.errno == errno.ENOSPC
                      else 'Preservation stopped. Check storage and refresh the evidence.')
            valid = False

    if progress:
        progress.close()
    recheck = None
    with archive_queue._atomic_archive_op(db_path, durable=True) as conn:
        if valid:
            try:
                _validate_reservation(conn, archive_root, revision, manifest)
                if request['action'] == 'preserve':
                    files = manifest['files']
                    expected = {s['alias'] for s in files['sources'] if s['status'] == 'available'}
                    if files['archive']['status'] == 'available':
                        expected.add('archive')
                    if set(outputs) != {f'.conflicts/{directory}/{name}.clip' for name in expected}:
                        raise Stale
                    archive_versions.verify_outputs(archive_root, outputs)
            except (Stale, OSError):
                valid = False
        if valid and outputs:
            result = 'Available versions preserved. Historical clip identity remains unverified.'
            _transition(conn, manifest, revision, 'preserve')
            if len(_covered(manifest)) < sum(j['status'] == 'pending' for j in manifest['jobs']):
                result += ' The unavailable job remains pending.'
        else:
            _transition(conn, manifest, revision, 'release')
            if request['action'] == 'preserve':
                outputs = archive_versions.published(archive_root, directory)
                if outputs:
                    result += ' Prior outputs are unverified. Retry with unchanged evidence to reuse them.'
            if valid and request['action'] == 'recheck':
                result = 'Returned to the worker for another check.'
                recheck = next(j['source_path'] for j in manifest['jobs'] if j['id'] in _covered(manifest))
        conn.execute("""
            UPDATE archive_decisions SET result=?, outputs=? WHERE revision=? AND result IS NULL
        """, (result, json.dumps(list(outputs)), revision))
        conn.execute('UPDATE archive_reviews SET token=lower(hex(randomblob(16))) WHERE token=?',
                     (revision[:32],))
    return recheck
