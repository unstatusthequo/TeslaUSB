"""Admission and rescan rules for opaque originals in the SD archive."""
import errno
import json
import logging
import os
import sqlite3
import stat
from contextlib import closing

from services import archive_queue, archive_versions, archive_worker

logger = logging.getLogger(__name__)


def candidate(path: str, info: os.stat_result) -> bool:
    """Keep recognizable MP4 fragments on the strict recording-completeness path."""
    if not path.lower().endswith('.mp4') or info.st_size < 16:
        return False
    with open(path, 'rb', buffering=0, opener=archive_worker._open_nofollow) as stream:
        header = stream.read(16)
        if len(header) != 16 or archive_worker._stamp(os.fstat(stream.fileno())) != archive_worker._stamp(info):
            raise archive_worker._CopyDeferred('clip changed while checking its header')
    return any(header) and header[4:8] not in (
        b'ftyp', b'moov', b'mdat', b'free', b'skip', b'wide', b'uuid',
        b'styp', b'moof', b'sidx', b'mfra', b'pssh', b'pdin',
    )


def _unchanged(job, info):
    if (job['expected_size'], job['expected_mtime'], job['source_ctime']) != (
            info.st_size, info.st_mtime, info.st_ctime_ns):
        return False
    try:
        output = os.lstat(job['dest_path'])
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(output.st_mode) and output.st_size == info.st_size
            and output.st_ctime_ns == job['output_ctime'])


def revisit(paths, db_path):
    """Recover clips skipped by earlier releases and recheck changed snapshots."""
    db_path = archive_queue._resolve_db_path(db_path)
    mounts = archive_queue.recording_mounts()
    observed = {}
    for path in paths:
        observed[path] = path
        peer = archive_queue.other_mount_path(path, mounts)
        if peer:
            observed[peer] = path
    with closing(archive_queue._open_archive_conn(db_path)) as conn:
        jobs = conn.execute("""
            SELECT a.*, CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.source_ctime_ns') END AS source_ctime,
                   CASE WHEN json_valid(p.payload_json) THEN json_extract(p.payload_json, '$.output_ctime_ns') END AS output_ctime
              FROM archive_queue a LEFT JOIN pipeline_queue p
                ON p.source_path=a.source_path AND p.stage='archive_done'
               AND p.legacy_table='archive_queue' AND p.legacy_id=a.id
             WHERE a.source_path IN (SELECT value FROM json_each(?)) AND (
                 a.status='skipped_stationary' OR
                 (a.status='dead_letter' AND a.last_error LIKE 'copy: moov-incomplete%') OR
                 (a.status='preserved' AND a.dest_path GLOB '*/.opaque/*/*.clip'))
        """, (json.dumps(list(observed)),)).fetchall()

    reopened = 0
    for job in jobs:
        path = job['source_path']
        source = observed[path]
        try:
            info = os.stat(source)
            if job['status'] == 'preserved' and _unchanged(job, info):
                continue
            if not candidate(source, info):
                continue
        except OSError:
            continue
        with archive_queue._atomic_archive_op(db_path) as conn:
            peer_path = archive_queue.other_mount_path(path, mounts)
            current, peer = archive_queue._mount_pair(conn, path, peer_path)
            if (not current or peer or current['foreign_claim']
                    or any(current[k] != job[k] for k in current if k != 'foreign_claim')):
                continue
            conn.execute("""
                UPDATE archive_queue SET status='pending', claimed_at=NULL, claimed_by=NULL,
                       attempts=0, previous_last_error=last_error, last_error=NULL,
                       dest_path=NULL, copied_at=NULL, expected_size=?, expected_mtime=?
                 WHERE id=?
            """, (info.st_size, info.st_mtime, job['id']))
            conn.execute("""
                DELETE FROM pipeline_queue WHERE source_path=? AND legacy_table='archive_queue'
                   AND stage IN ('archive_done', 'archive_pending')
            """, (path,))
            archive_queue.restore_pending_mirrors(conn, job['id'])
            reopened += 1
    return reopened


def defer(row, db_path, state, max_attempts, error=None):
    if error and not isinstance(error, (archive_worker._CopyDeferred, InterruptedError,
                                        FileNotFoundError, sqlite3.Error)) and error.errno != errno.ENOSPC:
        return archive_queue.mark_failed(
            row['id'], f'archive read or verification: {error!r}', claim=row,
            max_attempts=max_attempts, db_path=db_path,
        )
    archive_queue.release_mount_claim(row, db_path=db_path)
    if state:
        state.deferred[row['source_path']] = None
    return 'pending'


def preserve(row, source, dest, root, db_path, stamp, state, max_attempts, **limits):
    path = row['source_path']
    key = (row['id'], source, dest, stamp)
    prior = None
    if state and state.opaque and state.opaque[0] == key:
        prior = state.opaque[1]
        state.opaque = None
    policy = archive_versions.CopySlice(root, prior=prior, **limits)
    try:
        output, verify = archive_versions.preserve_opaque(source, dest, root, stamp, policy=policy)
        if archive_queue.complete_opaque(row, output, verify, source_ctime=stamp.ctime_ns, db_path=db_path):
            archive_worker._reset_moov_defer_count(path)
            return 'preserved'
    except archive_worker._CopyTimeBudgetExceeded:
        if state and state.oldest() in (None, path):
            state.opaque = key, policy
    except (OSError, sqlite3.Error) as error:
        logger.warning('Opaque snapshot deferred for %s: %s', path, error)
        return defer(row, db_path, state, max_attempts, error)
    return defer(row, db_path, state, max_attempts)
