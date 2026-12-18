"""Owner controls for one short-lived, recorded clip position."""

import math
import threading
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

from services.sei_parser import SeiSidecar


_MAX_ZONE_RADIUS_M = math.pi * 6_371_000
# Both WGS84 curvature radii are at least a(1-f)^2. Round down to err toward hiding a fix.
_MIN_CURVATURE_RADIUS_M = 6_335_439
_ZONE_ROUNDING_MARGIN_M = 1
_STALE_SECONDS = 300


class _Fix(NamedTuple):
    recorded: datetime
    observed: datetime
    tick: float
    latitude: float
    longitude: float


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _coordinates(lat, lon):
    return _number(lat, -90, 90) and _number(lon, -180, 180)


def _inside(lat, lon, zone):
    center_lat, center_lon, meters = zone
    a = (math.sin(math.radians(lat - center_lat) / 2) ** 2
         + math.cos(math.radians(lat)) * math.cos(math.radians(center_lat))
         * math.sin(math.radians(lon - center_lon) / 2) ** 2)
    distance = 2 * _MIN_CURVATURE_RADIUS_M * math.asin(math.sqrt(min(1, a)))
    return distance <= meters + _ZONE_ROUNDING_MARGIN_M


def validated_zones(zones):
    result = []
    for lat, lon, radius in zones:
        if not _coordinates(lat, lon) or not _number(radius, 1, _MAX_ZONE_RADIUS_M):
            raise ValueError('Invalid private zone')
        result.append((lat, lon, radius))
    return tuple(result)


def shareable_position(lat, lon, zones):
    """Check a fix against validated private zones before disclosing it."""
    return (_coordinates(lat, lon) and (lat, lon) != (0, 0)
            and not any(_inside(lat, lon, zone) for zone in zones))


def _latest(clip):
    start = clip.mvhd_creation_time_utc
    if not isinstance(start, datetime) or start.utcoffset() != timedelta(0):
        return None
    frame = None
    for message in clip.messages:
        if not _number(message.timestamp_ms, 0, 60000):
            return None
        if frame is None or message.timestamp_ms > frame.timestamp_ms:
            frame = message
        elif message.timestamp_ms == frame.timestamp_ms and (
                message.latitude_deg != frame.latitude_deg or message.longitude_deg != frame.longitude_deg):
            return None
    if frame is None:
        return None
    return start + timedelta(milliseconds=frame.timestamp_ms), frame.latitude_deg, frame.longitude_deg


class RecordedPosition:
    """The status owner serializes reads, permissions and privacy changes on one lock."""

    def __init__(self, lock, clock, wall_clock):
        self._lock = lock
        self._clock = clock
        self._wall_clock = wall_clock
        self._retention = None
        self._zones = ()
        self._paused = False
        self._ignore_through = datetime.min.replace(tzinfo=timezone.utc)
        self._last_wall = self._ignore_through
        self._history_floor = self._ignore_through
        self._history_time = None
        self._fix = None
        self._timer = None

    def _check_clock(self):
        now = datetime.fromtimestamp(self._wall_clock(), timezone.utc)
        if now < self._last_wall:
            self._clear()
            self._ignore_through = max(self._ignore_through, self._last_wall)
            self._history_floor = max(self._history_floor, self._last_wall)
        self._last_wall = now
        return now

    def _clear(self):
        self._fix = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expire(self):
        with self._lock:
            if self._timer is threading.current_thread():
                self._clear()

    def enable(self, *, retention_seconds, private_zones=()):
        with self._lock:
            self._clear()
            self._retention = None
            self._zones = ()
            if type(retention_seconds) is not int or not 1 <= retention_seconds <= 86400:
                raise ValueError('Retention must be 1 to 86400 seconds')
            self._zones = validated_zones(private_zones)
            if self._paused:
                self._discard_history()
            self._retention = retention_seconds
            self._paused = False

    def disable(self):
        with self._lock:
            self._clear()
            self._retention = None
            self._zones = ()
            self._paused = True

    def pause(self):
        with self._lock:
            self._clear()
            self._paused = True

    def resume(self):
        with self._lock:
            if self._paused and self._retention is not None:
                self._discard_history()
                self._paused = False

    def purge(self):
        with self._lock:
            self._discard_history()

    def _discard_history(self):
        self._clear()
        now = self._check_clock()
        self._ignore_through = max(self._ignore_through, now)
        self._history_floor = max(self._history_floor, now)

    def _history_policy(self, tick):
        """Read under the owner's lock. Publishing a newer fix does not purge the diary."""
        if self._paused or self._retention is None:
            raise PermissionError
        now = self._check_clock()
        if self._history_time is not None:
            previous, then = self._history_time
            now_for_age = max(now, previous + timedelta(seconds=tick - then))
        else:
            now_for_age = now
        self._history_time = now_for_age, tick
        cutoff = max(self._history_floor, now_for_age - timedelta(seconds=self._retention))
        return cutoff, now, self._zones

    def publish(self, clip: Optional[SeiSidecar]):
        with self._lock:
            if self._retention is None or self._paused:
                return
            observed = self._check_clock()
            tick = self._clock()
            try:
                sample = _latest(clip) if clip is not None else None
            except (TypeError, AttributeError, ValueError, OverflowError):
                sample = None
            if sample is None or sample[0] > observed:
                self._clear()
                self._ignore_through = max(self._ignore_through, observed)
                return
            recorded, lat, lon = sample
            if recorded <= self._ignore_through:
                fix = self._fix
                if fix and recorded == fix.recorded and (lat, lon) != (fix.latitude, fix.longitude):
                    self._clear()
                return
            self._clear()
            self._ignore_through = recorded
            remaining = self._retention - (observed - recorded).total_seconds()
            if remaining <= 0 or not shareable_position(lat, lon, self._zones):
                return
            self._timer = threading.Timer(remaining, self._expire)
            self._timer.daemon = True
            self._timer.start()
            self._fix = _Fix(recorded, observed, tick, lat, lon)

    def _snapshot(self, tick):
        """Called only under the owner's lock after checking the location grant."""
        now = self._check_clock()
        fix = self._fix
        if fix is None:
            return None
        age = max((now - fix.recorded).total_seconds(),
                  (fix.observed - fix.recorded).total_seconds() + tick - fix.tick)
        if age >= self._retention:
            self._clear()
            return None
        return dict(version=1, source='clip_sei', live=False,
                    state='stale' if age >= _STALE_SECONDS else 'recorded',
                    recorded_at=fix.recorded.isoformat(), observed_at=fix.observed.isoformat(),
                    age_seconds=int(age), latitude=fix.latitude, longitude=fix.longitude)
