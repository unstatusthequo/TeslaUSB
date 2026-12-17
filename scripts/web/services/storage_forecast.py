import math
import os
import shutil
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import config
from services import archive_conflicts, archive_watchdog, archive_worker, recording_status


class Backlog(NamedTuple):
    files: int
    known_bytes: int
    missing_sizes: int
    oldest_seconds: int | None
    needs_review: bool


def _backlog():
    uri = Path(config.MAPPING_DB_PATH).absolute().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.2)) as conn:
            deadline = time.monotonic() + .5
            conn.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
            conn.execute("BEGIN")
            count, size, missing, oldest, newest, dated, review = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(size),0), COUNT(*) - COUNT(size),
                       MIN(stamp), MAX(stamp), COUNT(stamp), MAX(status='reviewing')
                FROM (
                    SELECT status, unixepoch(enqueued_at) AS stamp,
                           CASE WHEN typeof(expected_size)='integer' AND expected_size>0
                                THEN expected_size END AS size
                    FROM archive_queue WHERE status IN ('pending','claimed','reviewing')
                )
            """).fetchone()
            needs_review = review or conn.execute(
                'SELECT 1 ' + archive_conflicts._OPEN + ' LIMIT 1'
            ).fetchone()
    except sqlite3.Error:
        return None
    now = int(time.time())
    age = now - oldest if count and dated == count and 0 < oldest <= newest <= now else None
    return Backlog(count, size, missing, age, bool(needs_review))


def _free(path):
    try:
        return shutil.disk_usage(Path(path)).free
    except OSError:
        return None


def _holds(worker, queue, free, reserve):
    holds = []
    if not worker['worker_running']:
        holds.append('stopped')
    if (worker.get('recovery') or {}).get('status') == 'blocked':
        holds.append('recovery')
    for field in ('paused', 'source_unavailable'):
        if worker[field]:
            holds.append(field)
    for reason in ('load', 'disk'):
        if worker[reason + '_pause']['is_paused_now']:
            holds.append(reason)
    if free is None:
        holds.append('unknown_space')
    elif free <= reserve or (queue and queue.known_bytes > free - reserve):
        holds.append('reserve')
    if queue and queue.missing_sizes:
        holds.append('unknown_size')
    if queue and queue.needs_review:
        holds.append('review')
    return holds


def snapshot():
    sample = recording_status.monitor.snapshot()
    pace = None
    camera = None
    mount = Path(config.RO_MNT_DIR) / 'part1-ro'
    if (sample and sample['state'] == 'active' and sample['observation_age_seconds'] < 90
            and os.path.ismount(mount)):
        camera = _free(mount)
        pace = sample['pace']
    backing = _free(config.IMG_CAM_PATH)
    free = _free(config.ARCHIVE_DIR)
    queue = _backlog()
    worker = archive_worker.get_status(worker_only=True)
    reserve = max(0, worker['disk_pause']['critical_threshold_mb']) * 1024 ** 2
    holds = _holds(worker, queue, free, reserve)
    recording = recent = None
    if pace:
        recent = round(pace['recent_bytes'] / pace['bytes_per_second'])
        if camera is not None and backing is not None:
            budget = min(camera, max(0, backing - reserve))
            recording = int(budget / pace['bytes_per_second'])

    rate = worker['drain_rate_per_sec']
    drain = catch_up = behind = None
    if queue and queue.files and not holds and rate:
        drain = archive_worker.compute_eta_seconds(queue.files, rate)
        if pace:
            net = rate - pace['files_per_second']
            behind = net <= 0
            catch_up = archive_worker.compute_eta_seconds(queue.files, net)

    return dict(
        recording_seconds=recording, recent_seconds=recent,
        recording_bytes_per_second=pace and pace['bytes_per_second'],
        camera_free_bytes=camera, backing_free_bytes=backing,
        archive_free_bytes=free, reserve_bytes=reserve,
        cleanup_days=archive_watchdog._resolve_retention_days(),
        pending_files=queue and queue.files,
        pending_bytes=queue.known_bytes if queue and not queue.missing_sizes else None,
        missing_sizes=queue and queue.missing_sizes,
        oldest_seconds=queue and queue.oldest_seconds, holds=holds,
        copies_per_second=rate, copy_samples=worker['drain_rate_samples'],
        drain_seconds=drain, catch_up_seconds=catch_up, falling_behind=behind,
        zip_free_bytes=zip_free_bytes(),
    )


def zip_free_bytes():
    directory = Path(config.GADGET_DIR)
    try:
        for part in ('.cache', 'zip_temp'):
            child = directory / part
            try:
                info = child.lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode):
                return None
            directory = child
        return shutil.disk_usage(directory).free
    except OSError:
        return None


def zip_space(video_files):
    try:
        total = 0
        for path, _ in video_files:
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return dict(estimated_bytes=None, free_bytes=None)
            total += info.st_size
    except OSError:
        return dict(estimated_bytes=None, free_bytes=None)
    # Allow 1% for expansion and 4 KiB per entry for ZIP metadata.
    estimate = total + math.ceil(total * .01) + 4096 * (len(video_files) + 1)
    return dict(estimated_bytes=estimate, free_bytes=zip_free_bytes())
