"""Local, read-only diary for one vehicle's geodata and archive."""

import os
import re
import shlex
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import config
from services.recorded_position import _coordinates, _inside, _number
from services.sei_parser import extract_mvhd_creation_time, read_sei_sidecar

_STAMP = r'[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}'
_FRONT = re.compile(rf'(?:(RecentClips|SavedClips|SentryClips)/(?:{_STAMP}/)?)?({_STAMP})-front\.mp4')
_KINDS = {'RecentClips': 'recent', 'SavedClips': 'saved', 'SentryClips': 'sentry', None: 'recent'}


@dataclass(frozen=True)
class Camera:
    angle: str
    path: str
    identity: tuple


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class Window:
    trip: int
    start: datetime
    end: datetime
    seek: float
    state: str
    events: tuple
    files: tuple[Camera, ...]

    @property
    def paths(self):
        return tuple(camera.path for camera in self.files)

    @property
    def cameras(self):
        return tuple(camera.angle for camera in self.files)


@dataclass
class Session:
    start: datetime
    end: datetime
    state: str
    windows: list[Window]


def _diary(windows):
    sessions = []
    covered = None
    for window in sorted(windows, key=lambda w: w.start):
        if sessions:
            last = sessions[-1]
            if window.start - covered > timedelta(seconds=5):
                sessions.append(Session(covered, window.start, 'Gap in matches', []))
            elif (window.state == last.state and window.trip == last.windows[-1].trip
                  and timedelta(0) <= window.start - last.end <= timedelta(seconds=5)):
                last.windows.append(window)
                last.end = window.end
                covered = max(covered, window.end)
                continue
        sessions.append(Session(window.start, window.end, window.state, [window]))
        covered = max(covered, window.end) if covered else window.end
    return sessions


def _state(messages, confirmed):
    if any(not _number(m.vehicle_speed_mps, -0.5, 0.5) for m in messages):
        return 'Activity'
    if confirmed:
        return 'Confirmed parking'
    if all(m.gear_state == 'PARK' for m in messages):
        # Proto3 also returns PARK for an absent field.
        return 'Park reported (unconfirmed)'
    if messages[-1].timestamp_ms - messages[0].timestamp_ms >= 30000:
        return 'Inferred stop'
    return 'Activity'


def _within(frame, bounds):
    south, west, north, east = bounds
    lon = frame.longitude_deg
    return south <= frame.latitude_deg <= north and (
        west <= lon <= east if west <= east else lon >= west or lon <= east)


def _indexed(db, archive):
    # The index flattens archive paths. Reject ambiguous basenames instead of picking a folder.
    files = {}
    for path, size, modified in db.execute(
            "SELECT file_path, file_size, file_mtime FROM indexed_files WHERE file_path LIKE '%-front.mp4'"):
        path = Path(path)
        if archive in path.parents:
            files[path.name] = None if path.name in files else (path, size, modified)
    for name, trip in db.execute("""
            SELECT w.video_path, min(t.id) FROM waypoints w JOIN trips t ON t.id=w.trip_id
            WHERE w.video_path LIKE 'ArchivedClips/%-front.mp4'
            GROUP BY w.video_path HAVING count(DISTINCT t.id)=1"""):
        source = files.get(name.removeprefix('ArchivedClips/'))
        if source:
            yield trip, name, source


def _valid(frames, zones):
    previous = -1
    for frame in frames:
        lat, lon = frame.latitude_deg, frame.longitude_deg
        if (not _number(frame.timestamp_ms, 0, 60000) or frame.timestamp_ms <= previous
                or not _coordinates(lat, lon) or (lat == 0 and lon == 0)
                or any(_inside(lat, lon, zone) for zone in zones)):
            return False
        previous = frame.timestamp_ms
    return bool(frames)


@dataclass(frozen=True)
class _Query:
    day: Optional[date]
    zone: ZoneInfo
    bounds: Optional[tuple]
    event: Optional[str]

    def matches(self, start, frame, kind, events):
        if self.day:
            instant = start + timedelta(milliseconds=frame.timestamp_ms)
            if instant.astimezone(self.zone).date() != self.day:
                return False
        if self.bounds and not _within(frame, self.bounds):
            return False
        return self.event is None or self.event == kind or (self.event, frame.frame_index) in events


@dataclass(frozen=True)
class TripSource:
    vehicle: str
    archive: Path
    database: Path
    confirmed_park: Optional[Callable[[int, datetime, datetime], bool]] = None

    def _search(self, policy, day, zone, bounds, event):
        local = ZoneInfo(zone)
        if day is not None:
            day = date.fromisoformat(day)
        if bounds is not None:
            south, west, north, east = bounds
            if not (_coordinates(south, west) and _coordinates(north, east) and south <= north):
                raise ValueError('Invalid rectangle')
        query = _Query(day, local, bounds, event)
        windows = []
        with closing(sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True)) as db:
            version = db.execute('PRAGMA data_version').fetchone()
            db.execute('BEGIN')
            for trip, name, source in _indexed(db, self.archive):
                try:
                    window = self._match(db, trip, name, source, policy, query)
                except (OSError, ValueError, OverflowError, TypeError):
                    continue
                if window is not None:
                    windows.append(window)
            db.commit()
            if db.execute('PRAGMA data_version').fetchone() != version:
                raise PermissionError('Index changed during search')
        return _diary(windows)

    def _match(self, db, trip, name, source, policy, query):
        front, size, modified = source
        match = _FRONT.fullmatch(front.relative_to(self.archive).as_posix())
        if not match or front.resolve() != front or not front.is_file():
            return
        stat = front.stat()
        if stat.st_size != size or stat.st_mtime != modified:
            return
        cutoff, now, zones = policy
        start = extract_mvhd_creation_time(str(front))
        if not start or not cutoff < start <= now:
            return
        if Path(str(front) + '.sei.json').is_symlink():
            return
        clip = read_sei_sidecar(str(front))
        if (not clip or clip.mvhd_creation_time_utc != start or clip.no_gps_count
                or clip.sei_count != len(clip.messages) or not _valid(clip.messages, zones)):
            return
        end = start + timedelta(milliseconds=clip.messages[-1].timestamp_ms)
        if end > now:
            return
        samples = {(m.frame_index, m.latitude_deg, m.longitude_deg) for m in clip.messages}
        indexed = db.execute('SELECT frame_offset, lat, lon FROM waypoints '
                             'WHERE trip_id=? AND video_path=?', (trip, name))
        if samples != set(indexed):
            return
        kind = _KINDS[match[1]]
        events = db.execute('SELECT event_type, frame_offset FROM detected_events '
                            'WHERE trip_id=? AND video_path=?', (trip, name)).fetchall()
        hit = next((m for m in clip.messages if query.matches(start, m, kind, events)), None)
        if hit is None:
            return

        files = self._cameras(front, match[2], start, zones)
        if not files or files[0].angle != 'front' or files[0].identity != _identity(stat):
            return
        confirmed = self.confirmed_park and self.confirmed_park(trip, start, end) is True
        labels = {kind}
        labels.update(e for e, offset in events
                      if offset == hit.frame_index and re.fullmatch('[a-z_]+', e))
        return Window(trip, start, end, hit.timestamp_ms / 1000, _state(clip.messages, confirmed),
                      tuple(sorted(labels)), files)

    def _cameras(self, front, stamp, start, zones):
        files = []
        for angle in config.CAMERA_ANGLES:
            path = front.with_name(f'{stamp}-{angle}.mp4')
            if path.is_symlink() or not path.is_file() or extract_mvhd_creation_time(str(path)) != start:
                continue
            if angle != 'front':
                sidecar = Path(str(path) + '.sei.json')
                if sidecar.is_symlink():
                    continue
                if sidecar.exists():
                    other = read_sei_sidecar(str(path))
                    if not other or other.mvhd_creation_time_utc != start:
                        continue
                    if other.messages and not _valid(other.messages, zones):
                        return
            files.append(Camera(angle, 'archive/' + path.relative_to(self.archive).as_posix(),
                                _identity(path.stat())))
        return tuple(files)


def review(owner, location, media, **filters):
    """One interactive selection on the trusted local console."""
    local = ZoneInfo(filters.get('zone', 'UTC'))
    sessions = owner.search_trips(location, media, **filters)
    print(filters['vehicle'], local.key)
    choices = {}
    for session in sessions:
        print(session.start.astimezone(local).isoformat(), 'to',
              session.end.astimezone(local).isoformat(), session.state)
        for window in session.windows:
            number = str(len(choices) + 1)
            choices[number] = window
            hit = window.start + timedelta(seconds=window.seek)
            print(f'  {number}  {hit.astimezone(local).isoformat()}  '
                  f'{", ".join(window.events)}  |  {" ".join(window.cameras)}')
    if not choices:
        print('No matching recordings.')
        return
    choice = input('Enter number and camera, number and plan, or Return to leave: ').split()
    if not choice:
        return
    if len(choice) != 2 or choice[0] not in choices:
        raise ValueError('Choose a listed recording and camera or plan')
    selected = choices[choice[0]]
    action = choice[1]
    current = owner.search_trips(location, media, **filters)
    if not any(selected in session.windows for session in current):
        raise PermissionError('Recording no longer available')
    archive = owner._trip_source.archive
    if action == 'plan':
        if archive != Path(config.ARCHIVE_DIR):
            raise PermissionError('Use the matching vehicle archive for preservation')
        print(shlex.join(['sudo', 'python3', 'scripts/web/incident.py', 'plan', *selected.paths]))
        return
    camera = next((c for c in selected.files if c.angle == action), None)
    if not camera:
        raise ValueError('Choose a listed camera')
    path = archive / camera.path.removeprefix('archive/')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if _identity(os.fstat(fd)) != camera.identity:
            raise PermissionError('Recording changed')
        subprocess.run(['ffplay', '-autoexit', '-loglevel', 'error', '-protocol_whitelist', 'file',
                        '-f', 'mov', '-ss', str(selected.seek), f'/proc/self/fd/{fd}'],
                       pass_fds=(fd,), check=True)
    finally:
        os.close(fd)
