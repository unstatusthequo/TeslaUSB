"""Owner review of unresolved local TeslaCam archive pairs."""

import errno
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from services import archive_queue, archive_versions

_OPEN = """
    FROM archive_reviews r
    JOIN archive_queue a ON (a.id,a.source_path)=(r.first_id,r.first_path)
    JOIN archive_queue b ON (b.id,b.source_path)=(r.second_id,r.second_path)
    WHERE (a.status IN ('pending','claimed','reviewing')
        OR b.status IN ('pending','claimed','reviewing'))
"""
_QUEUED = 'Waiting for the archive worker. Refresh to check the result.'


class Stale(Exception):
    """The displayed evidence no longer authorizes this decision."""


def _reader(db_path):
    conn = sqlite3.connect(Path(db_path).absolute().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('BEGIN')
    return conn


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
    if sorted(paths) != list(raw) or not relative or relative.startswith('.'):
        raise Stale
    jobs = [dict(conn.execute('SELECT * FROM archive_queue WHERE source_path=?',
                              (path,)).fetchone()) for path in paths]
    mirrors = [dict(row) for row in conn.execute("""
        SELECT * FROM pipeline_queue
         WHERE legacy_table='archive_queue' AND stage IN ('archive_pending','archive_done')
           AND (source_path IN (?,?) OR legacy_id IN (?,?)) ORDER BY id
    """, (*paths, *[job['id'] for job in jobs]))]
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
        row['claimed_by'] is not None or row['claimed_at'] is not None
        for row in jobs + mirrors
    ):
        return False
    expected = {'pending': ('archive_pending', 'pending'), 'copied': ('archive_done', 'done')}
    return all(any(
        (mirror['legacy_id'], mirror['source_path']) == (job['id'], job['source_path'])
        and (mirror['stage'], mirror['status']) == expected.get(job['status'])
        for mirror in mirrors
    ) for job in jobs)


def _case(token, manifest):
    files = manifest['files']
    sources = [{key: item[key] for key in ('alias', 'status', 'size')}
               for item in files['sources']]
    jobs = [dict(id=job['id'], alias=src['alias'], status=job['status'],
                 size=job['expected_size'], mtime=job['expected_mtime'])
            for job, src in zip(manifest['jobs'], sources)]
    available = sum(s['status'] == 'available' for s in sources)
    recheck = preserve = False
    if not _ready(manifest):
        step = 'Wait for active work or queue recovery. Check Failed Jobs for failed retries.'
    elif files['active_partial']:
        step = 'Wait for the worker to finish or recover its suspended copy.'
    elif any(s['status'] == 'unsafe' for s in sources + [files['archive']]):
        step = 'Check the recording and archive locations before retrying.'
    elif not available or (manifest['hazard'] and available < 2):
        step = ('Both sources are required after a source conflict.' if manifest['hazard']
                else 'Wait for the recording drive and check for missing clips.')
    else:
        recheck = True
        preserve = files['eligible'] and all(s['status'] != 'missing' for s in sources)
        step = ('Preserve all available versions or recheck after conditions change.'
                if preserve else 'Leave pending until the missing version is available. Then recheck.')
    return dict(path=manifest['relative'], revision=_revision(token, manifest),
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
                continue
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


def _transition(conn, manifest, before, after):
    for job in manifest['jobs']:
        if job['status'] != 'pending':
            continue
        identity = job['id'], job['source_path'], before
        changed = conn.execute("""
            UPDATE archive_queue SET status=?
             WHERE id=? AND source_path=? AND status=? AND claimed_by IS NULL AND claimed_at IS NULL
        """, (after, *identity))
        stage = 'archive_done' if after == 'preserved' else 'archive_pending'
        mirror = conn.execute("""
            UPDATE pipeline_queue SET status=?,stage=?
             WHERE legacy_table='archive_queue' AND legacy_id=? AND source_path=? AND status=?
               AND stage='archive_pending' AND claimed_by IS NULL AND claimed_at IS NULL
        """, (after, stage, *identity))
        if changed.rowcount != 1 or mirror.rowcount != 1:
            raise Stale


def submit(db_path, archive_root, revision, action):
    """Reserve both readers in the same durable transaction as the owner's intent."""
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
        _transition(conn, manifest, 'pending', 'reviewing')
        conn.execute("""
            INSERT INTO archive_decisions(revision,relative,action,manifest) VALUES (?,?,?,?)
        """, (revision, manifest['relative'], action, json.dumps(manifest)))
    return _QUEUED


def _validate_reservation(conn, root, revision, manifest):
    current = _current(conn, root, revision)
    for row in current['jobs'] + current['mirrors']:
        if row['status'] == 'reviewing':
            row['status'] = 'pending'
        elif row['status'] not in ('copied', 'done'):
            raise Stale
    if current != manifest:
        raise Stale


def run_next(db_path, archive_root, checkpoint):
    """Run in the sole worker's task slot. Return a path to recheck, if requested."""
    with closing(_reader(db_path)) as conn:
        request = conn.execute("""
            SELECT * FROM archive_decisions WHERE result IS NULL ORDER BY requested_at LIMIT 1
        """).fetchone()
        if request is None:
            return None
        revision = request['revision']
        manifest = json.loads(request['manifest'])
        if checkpoint and any(j['id'] == checkpoint.row_id for j in manifest['jobs']):
            return None
        try:
            _validate_reservation(conn, archive_root, revision, manifest)
            valid = True
        except Stale:
            valid = False

    outputs = {}
    result = 'Evidence changed. Refresh and review the available versions.'
    if valid and request['action'] == 'preserve':
        paths = tuple(job['source_path'] for job in manifest['jobs'])
        try:
            outputs = archive_versions.preserve(paths, archive_root, manifest['files'], revision)
        except InterruptedError:
            # The same durable reservation resumes after a pause or restart.
            return None
        except OSError as error:
            result = ('Insufficient space. Check storage and try again.' if error.errno == errno.ENOSPC
                      else 'Preservation stopped. Check storage and refresh the evidence.')
            valid = False

    recheck = None
    with archive_queue._atomic_archive_op(db_path, durable=True) as conn:
        if valid:
            try:
                _validate_reservation(conn, archive_root, revision, manifest)
                if outputs:
                    archive_versions.verify_outputs(archive_root, outputs)
            except (Stale, OSError):
                valid = False
        if valid and outputs:
            result = 'Available versions preserved. Historical clip identity remains unverified.'
            _transition(conn, manifest, 'reviewing', 'preserved')
        else:
            _transition(conn, manifest, 'reviewing', 'pending')
            if valid and request['action'] == 'recheck':
                result = 'Returned to the worker for another check.'
                recheck = next(j['source_path'] for j in manifest['jobs'] if j['status'] == 'pending')
        conn.execute("""
            UPDATE archive_decisions SET result=?, outputs=? WHERE revision=? AND result IS NULL
        """, (result, json.dumps(list(outputs)), revision))
        conn.execute('UPDATE archive_reviews SET token=lower(hex(randomblob(16))) WHERE token=?',
                     (revision[:32],))
    return recheck
