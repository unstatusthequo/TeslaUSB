"""Observe the existing recording view without refreshing or mounting it."""

import os
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import config
from services.archive_worker import _verify_destination_complete
from utils import parse_session_from_filename

UDC = Path('/sys/class/udc')
CACHE_SECONDS = 20
SETTLE_SECONDS = 90
STALE_SECONDS = 300
MAX_CHECKS_PER_CAMERA = 4
MAX_ENTRIES = 1024
GAP_GRACE_SECONDS = 45


def _source_issue(mount):
    if (Path(config.STATE_FILE).read_bytes().strip() != b'present'
            or not os.path.ismount(mount)):
        return 'inaccessible'
    try:
        if any(path.read_bytes().strip() == b'suspended' for path in UDC.glob('*/state')):
            return 'sleeping'
    except OSError:
        pass
    return None


def _scan(mount):
    recent = mount / 'TeslaCam' / 'RecentClips'
    files = {camera: {} for camera in config.CAMERA_ANGLES}
    if recent.parent.is_symlink() or recent.is_symlink():
        raise OSError('Unexpected recording directory')
    with os.scandir(recent) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ENTRIES:
                raise OSError('Incomplete recording directory scan')
            if not entry.name.lower().endswith('.mp4'):
                continue
            info = parse_session_from_filename(entry.name)
            if not info or info['camera'] not in files:
                continue
            metadata = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(metadata.st_mode):
                files[info['camera']][info['session']] = (metadata.st_mtime, entry.path)
    return files


def _summarize(files, now):
    # Filename clocks can drift. Match angles by name, order by file times.
    times = {}
    closed = {}
    unverified = {}
    for camera, clips in files.items():
        for stamp, (modified, _) in clips.items():
            times[stamp] = min(times.get(stamp, modified), modified)
        settled = sorted((modified, stamp, path) for stamp, (modified, path) in clips.items()
                         if now - modified >= SETTLE_SECONDS)
        candidates = settled[-MAX_CHECKS_PER_CAMERA:]
        closed[camera] = {stamp for _, stamp, path in candidates
                          if _verify_destination_complete(path)}
        unverified[camera] = {stamp for _, stamp, _ in candidates} - closed[camera]

    verified = set().union(*closed.values())
    newest = max((mtime for clips in files.values() for mtime, _ in clips.values()),
                 default=now)
    recent = sorted((stamp for stamp in verified if now - times[stamp] <= STALE_SECONDS),
                    key=times.get, reverse=True)
    if newest > now or now - newest > STALE_SECONDS or (verified and not recent):
        state = 'stale'
    elif recent:
        state = 'active'
    else:
        state = 'waiting'

    confirmed = [stamp for stamp in recent
                 if times[recent[0]] - times[stamp] >= GAP_GRACE_SECONDS]
    rows = []
    for camera, clips in files.items():
        last = max(closed[camera], key=times.get, default=None)
        gap = next((stamp for stamp in confirmed if stamp not in clips), None)
        if state == 'waiting':
            verdict = 'unverified' if unverified[camera] else 'pending'
        elif state == 'stale':
            verdict, gap = 'unknown', None
        elif gap:
            verdict = 'gap'
        elif any(now - times[stamp] <= STALE_SECONDS for stamp in unverified[camera]):
            verdict = 'unverified'
        elif not closed[camera].issuperset(recent):
            verdict = 'pending'
        else:
            verdict = 'current'
        rows.append(dict(camera=camera, last_closed_clip=last,
                         state=verdict, gap_at=gap))
    return state, rows


class RecordingMonitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempt = None
        self.observed = None
        self.observed_at = None
        count = config.config['web'].get('recording_cameras')
        self.fixed_count = int(count) if count in (4, 6) else None
        self.count = self.fixed_count or 4
        self.state = 'inaccessible'
        self.rows = []

    def _observe(self, mount, started):
        now = time.time()
        files = _scan(mount)
        if not self.fixed_count and any(files[camera] for camera in config.CAMERA_ANGLES[4:]):
            self.count = 6
        expected = {camera: files[camera] for camera in config.CAMERA_ANGLES[:self.count]}
        state, rows = _summarize(expected, now)
        issue = _source_issue(mount)
        if issue:
            return issue
        self.rows = rows
        self.observed_at = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='seconds')
        self.observed = started
        return state

    def snapshot(self):
        mount = Path(config.RO_MNT_DIR) / 'part1-ro'
        with self.lock:
            now = time.monotonic()
            try:
                issue = _source_issue(mount)
                if issue:
                    self.state = issue
                    self.attempt = None
                elif self.attempt is None or now - self.attempt >= CACHE_SECONDS:
                    self.attempt = now
                    self.state = self._observe(mount, now)
            except OSError:
                self.state = 'inaccessible'
            age = None if self.observed is None else int(time.monotonic() - self.observed)
            rows = self.rows
            if self.state in ('sleeping', 'inaccessible'):
                previous = {row['camera']: row['last_closed_clip'] for row in rows}
                rows = [dict(camera=camera, last_closed_clip=previous.get(camera),
                             state='unknown', gap_at=None)
                        for camera in config.CAMERA_ANGLES[:self.count]]
            return dict(state=self.state, observed_at=self.observed_at,
                        observation_age_seconds=age, angles=rows)


monitor = RecordingMonitor()
