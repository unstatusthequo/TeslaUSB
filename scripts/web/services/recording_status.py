"""Observe the existing recording view without refreshing or mounting it."""

import os
import stat
import threading
import time
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import NamedTuple

import config
from services import camera_layout
from services.archive_worker import _verify_destination_complete
from utils import parse_session_from_filename

UDC = Path('/sys/class/udc')
CACHE_SECONDS = 20
SETTLE_SECONDS = 90
COMPARISON_SECONDS = 300
STALE_SECONDS = 150
CLOCK_TOLERANCE = 5
MAX_CHECKS_PER_CAMERA = 4
MAX_ENTRIES = 1024
GAP_GRACE_SECONDS = 45


class Clip(NamedTuple):
    modified: float
    path: str
    size: int


def _source_issue(mount):
    if (Path(config.STATE_FILE).read_bytes().strip() != b'present'
            or not os.path.ismount(mount)):
        return 'inaccessible'
    states = {path.read_bytes().strip() for path in UDC.glob('*/state')}
    if states and b'configured' not in states:
        return 'sleeping' if b'suspended' in states else 'inaccessible'
    return None


def _scan(mount):
    recent = mount / 'TeslaCam' / 'RecentClips'
    files = {camera: {} for camera in config.CAMERA_ANGLES}
    if recent.parent.is_symlink() or recent.is_symlink():
        raise OSError('Unexpected recording directory')
    with os.scandir(recent) as entries:
        listing = list(islice(entries, MAX_ENTRIES + 1))
    if len(listing) > MAX_ENTRIES:
        raise OSError('Incomplete recording directory scan')
    for entry in listing:
        if not entry.name.lower().endswith('.mp4'):
            continue
        info = parse_session_from_filename(entry.name)
        if not info or info['camera'] not in files:
            continue
        metadata = entry.stat(follow_symlinks=False)
        if stat.S_ISREG(metadata.st_mode):
            files[info['camera']][info['session']] = Clip(metadata.st_mtime, entry.path, metadata.st_size)
    return files


def _summarize(files, closed, unverified, now, progress):
    # The car clock can drift. Use filenames only for grouping and relative order.
    times = {}
    for clips in files.values():
        for stamp, clip in clips.items():
            times[stamp] = min(times.get(stamp, clip.modified), clip.modified)

    verified = set().union(*closed.values())
    newest = max((clip.modified for clips in files.values() for clip in clips.values()),
                 default=now)
    recent = sorted((stamp for stamp in verified if now - times[stamp] <= COMPARISON_SECONDS),
                    key=lambda stamp: (times[stamp], stamp), reverse=True)[:MAX_CHECKS_PER_CAMERA]
    if (newest > now + CLOCK_TOLERANCE or now - newest > STALE_SECONDS
            or (verified and not recent) or (times and progress == 'frozen')):
        state = 'stale'
    elif recent:
        state = 'active'
    else:
        state = 'waiting'

    confirmed = []
    if state == 'active' and progress == 'advancing':
        confirmed = [
            stamp for stamp in recent
            if any(later > stamp and times[later] - times[stamp] >= GAP_GRACE_SECONDS
                   for later in recent)
        ]
    rows = []
    for camera, clips in files.items():
        last = max(closed[camera], key=clips.get, default=None)
        gap = next((stamp for stamp in confirmed if stamp not in clips), None)
        if state == 'waiting':
            verdict = 'unverified' if unverified[camera] else 'pending'
        elif state == 'stale':
            verdict = 'unknown'
        elif gap:
            verdict = 'gap'
        elif any(now - times[stamp] <= COMPARISON_SECONDS for stamp in unverified[camera]):
            verdict = 'unverified'
        elif not closed[camera].issuperset(recent):
            verdict = 'pending'
        else:
            verdict = 'current'
        rows.append(dict(camera=camera, last_closed_clip=last,
                         state=verdict, gap_at=gap))
    return state, rows


def _recording_pace(files, closed, now):
    groups = sorted(set.intersection(*closed.values()))[-3:]
    if len(groups) < 3:
        return None
    try:
        stamps = [datetime.strptime(group, '%Y-%m-%d_%H-%M-%S') for group in groups]
    except ValueError:
        return None
    for clips in files.values():
        times = [clips[group].modified for group in groups]
        if now - times[0] > COMPARISON_SECONDS:
            return None
        for i in (1, 2):
            seconds = (stamps[i] - stamps[i - 1]).total_seconds()
            if not 45 <= seconds <= 75 or abs(times[i] - times[i - 1] - seconds) > 15:
                return None
    span = (stamps[-1] - stamps[0]).total_seconds()
    total = sum(clips[group].size for clips in files.values() for group in groups[:-1])
    return dict(bytes_per_second=total / span, files_per_second=2 * len(files) / span,
                recent_bytes=sum(clips[group].size for clips in files.values() for group in clips))


class RecordingMonitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempt = None
        self.source_checked = None
        self.observed = None
        self.observed_at = None
        self.seen = set()
        self.state = 'inaccessible'
        self.pace = None
        self.tip = None
        self.advanced = False
        self.unchanged_since = None
        self.rows = []
        self.extra_camera = False
        self.closed_group = {}
        self.newest = None
        self._apply_layout()

    def _apply_layout(self):
        self.layout = camera_layout.current()
        self.expected = self.layout.angles
        last = {row['camera']: row['last_closed_clip'] for row in self.rows}
        self.rows = [dict(camera=camera, last_closed_clip=last.get(camera),
                          state='unknown', gap_at=None)
                     for camera in self.expected]
        self.attempt = self.pace = None

    def reload_layout(self):
        """Apply a changed camera layout and keep the observation history."""
        with self.lock:
            self._apply_layout()

    def cameras(self):
        """Return copies of the observed and expected cameras."""
        with self.lock:
            return set(self.seen), set(self.expected)

    def _progress(self, files, started):
        tip = max((stamp for clips in files.values() for stamp in clips), default='')
        if self.tip is None or tip != self.tip:
            self.advanced = self.tip is not None and tip > self.tip
            self.unchanged_since = started
            self.tip = tip
        if started - self.unchanged_since >= STALE_SECONDS:
            return 'frozen'
        return 'advancing' if self.advanced else 'initial'

    def _observe(self, mount, started):
        now = time.time()
        files = _scan(mount)
        seen = {camera for camera, clips in files.items() if clips}
        self.seen |= seen
        angles = self.expected
        if self.layout.add_pillars and seen & camera_layout.PILLARS:
            angles = camera_layout.ordered({*angles, *camera_layout.PILLARS})
        expected = {camera: files[camera] for camera in angles}
        closed = {camera: set() for camera in expected}
        unverified = {camera: set() for camera in expected}
        for camera, clips in expected.items():
            settled = sorted((clip.modified, stamp, clip.path) for stamp, clip in clips.items()
                             if now - clip.modified >= SETTLE_SECONDS)
            for _, stamp, path in settled[-MAX_CHECKS_PER_CAMERA:]:
                issue = _source_issue(mount)
                if issue:
                    return issue
                results = closed if _verify_destination_complete(path) else unverified
                results[camera].add(stamp)
        issue = _source_issue(mount)
        if issue:
            return issue
        progress = self._progress(expected, started)
        state, rows = _summarize(expected, closed, unverified, now, progress)
        previous = {row['camera']: row['last_closed_clip'] for row in self.rows}
        for row in rows:
            if not row['last_closed_clip']:
                row['last_closed_clip'] = previous.get(row['camera'])
        self.pace = None
        if state == 'active' and all(row['state'] == 'current' for row in rows):
            self.pace = _recording_pace(expected, closed, now)
        # Retained camera rows may refer to previous scans. Only offer a
        # playback candidate from this scan and check newer writes for drift.
        self.newest = max((clip for clips in expected.values() for clip in clips.values()),
                          key=lambda clip: clip.modified, default=None)
        common = set.intersection(*closed.values())
        stamp = max(common, default=None)
        if not stamp:
            # Report missing angles for the latest partial recording.
            _, stamp = max(((expected[camera][s].modified, s)
                            for camera, stamps in closed.items() for s in stamps),
                           default=(None, None))
        self.extra_camera = self.layout.confirmed and any(
            stamp in files[camera] for camera in seen.difference(expected))
        self.closed_group = {camera: clips[stamp] for camera, clips in expected.items()
                             if stamp in closed[camera]}
        self.expected = angles
        self.rows = rows
        self.observed_at = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='seconds')
        self.observed = started
        return state

    def cached_health(self, *, include_source_issue=False):
        if not self.lock.acquire(blocking=False):
            return None
        try:
            if self.state in ('sleeping', 'inaccessible'):
                if (include_source_issue and self.source_checked is not None
                        and time.monotonic() - self.source_checked <= STALE_SECONDS):
                    return dict(state=self.state, age_seconds=None, gaps=None)
                return None
            if self.observed is None:
                return None
            age = int(time.monotonic() - self.observed)
            if age > STALE_SECONDS:
                return None
            states = [row['state'] for row in self.rows]
            gaps = states.count('gap') if self.state == 'active' else None
            if gaps == 0 and any(state != 'current' for state in states):
                gaps = None
            return dict(state=self.state, age_seconds=age, gaps=gaps)
        finally:
            self.lock.release()

    def snapshot(self, *, include_clip=False):
        mount = Path(config.RO_MNT_DIR) / 'part1-ro'
        if not self.lock.acquire(timeout=2 if include_clip else 0):
            return None
        try:
            now = time.monotonic()
            try:
                issue = _source_issue(mount)
                if issue:
                    self.state = issue
                elif self.attempt is None or now - self.attempt >= CACHE_SECONDS:
                    self.attempt = now
                    self.state = self._observe(mount, now)
            except OSError:
                self.state = 'inaccessible'
            self.source_checked = now
            age = None if self.observed is None else int(time.monotonic() - self.observed)
            rows = self.rows
            if self.state in ('sleeping', 'inaccessible'):
                self.attempt = self.tip = None
                rows = [dict(row, state='unknown', gap_at=None) for row in rows]
            sample = dict(state=self.state, observed_at=self.observed_at,
                          observation_age_seconds=age, angles=rows,
                          pace=self.pace if self.state == 'active' else None,
                          layout_conflict=self.layout.conflict)
            if include_clip and self.state in ('active', 'waiting', 'stale'):
                sample.update(clips=self.closed_group.copy(), newest=self.newest,
                              layout_conflict=self.layout.conflict or self.extra_camera)
            return sample
        finally:
            self.lock.release()


monitor = RecordingMonitor()
