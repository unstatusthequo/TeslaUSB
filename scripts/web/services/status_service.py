"""In-process status v1. Only trusted code may hold the owner or its WSGI callable."""

import hashlib
import json
import re
import secrets
import threading
import time
from datetime import datetime
from typing import NamedTuple

from werkzeug.wrappers import Response

from services.recorded_position import RecordedPosition


class _Grant(NamedTuple):
    grant_id: str
    scope: str
    expires_at: float


def _count(value):
    if type(value) is int and 0 <= value < 2**63:
        return value
    return None


def _timestamp(value):
    if type(value) is not str or len(value) != 25 or not value.endswith('+00:00'):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _gap_count(angles):
    if type(angles) is not list or not angles:
        return None
    gaps = 0
    for row in angles:
        state = row.get('state') if type(row) is dict else None
        if type(state) is not str or state not in ('current', 'gap', 'pending', 'unverified'):
            return None
        gaps += state == 'gap'
    return gaps


def _project(recording, forecast):
    sample = recording if type(recording) is dict else {}
    forecast = forecast if type(forecast) is dict else {}
    state = sample.get('state')
    if recording is None:
        state = 'unavailable'
    elif type(state) is not str or state not in (
            'active', 'waiting', 'stale', 'sleeping', 'inaccessible'):
        state = 'unknown'
    return dict(
        version=1,
        recording=dict(
            state=state,
            gap_count=_gap_count(sample.get('angles')) if state == 'active' else None,
            observed_at=_timestamp(sample.get('observed_at')),
            observation_age_seconds=_count(sample.get('observation_age_seconds')),
        ),
        queue=dict(pending_files=_count(forecast.get('pending_files')),
                   pending_bytes=_count(forecast.get('pending_bytes'))),
        storage=dict(archive_free_bytes=_count(forecast.get('archive_free_bytes')),
                     recording_seconds=_count(forecast.get('recording_seconds'))),
    )


def _json(status, data, headers=None):
    response = Response(json.dumps(data), status, headers, mimetype='application/json')
    response.cache_control.no_store = True
    return response


def _position_response(data, environ):
    if data is None:
        return _json(503, {'error': 'unavailable'})
    if environ.get('HTTP_ACCEPT') != 'text/plain':
        return _json(200, data)
    response = Response(
        f"Recorded position (clip SEI, not live) | {data['state']}\n"
        f"{data['latitude']}, {data['longitude']}\n"
        f"Recorded {data['recorded_at']} | Observed {data['observed_at']} | Age {data['age_seconds']} s\n",
        mimetype='text/plain',
    )
    response.cache_control.no_store = True
    return response


class StatusService:
    def __init__(self, clock=time.monotonic, *, wall_clock=time.time, trip_source=None):
        self._clock = clock
        self._lock = threading.Lock()
        self.position = RecordedPosition(self._lock, clock, wall_clock)
        self._trip_source = trip_source
        self._grants = {}
        self._snapshot = None

    def pair(self, *, scope, ttl_seconds):
        if type(scope) is not str or scope not in ('status', 'media', 'admin', 'location'):
            raise ValueError('Invalid scope')
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError('Invalid lifetime')
        grant_id = secrets.token_hex(16)
        token = secrets.token_hex(32)
        digest = hashlib.sha256(token.encode('ascii')).digest()
        with self._lock:
            now = self._clock()
            self._grants = {key: grant for key, grant in self._grants.items()
                            if now < grant.expires_at}
            self._grants[digest] = _Grant(grant_id, scope, now + ttl_seconds)
        return grant_id, token

    def revoke(self, grant_id):
        with self._lock:
            self._grants = {key: grant for key, grant in self._grants.items()
                            if grant.grant_id != grant_id}

    def _trip_access(self, location, media, vehicle):
        with self._lock:
            if self._trip_source is None or self._trip_source.vehicle != vehicle:
                raise PermissionError
            tick = self._clock()
            for token, scope in ((location, 'location'), (media, 'media')):
                if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token):
                    raise PermissionError
                grant = self._grants.get(hashlib.sha256(token.encode('ascii')).digest())
                if grant is None or grant.scope != scope or tick >= grant.expires_at:
                    raise PermissionError
            return self.position._history_policy(tick)

    def search_trips(self, location, media, *, vehicle, day=None, zone='UTC', bounds=None, event=None):
        policy = self._trip_access(location, media, vehicle)
        sessions = self._trip_source._search(policy, day, zone, bounds, event)
        cutoff, _, zones = self._trip_access(location, media, vehicle)
        if zones != policy[2] or any(session.start <= cutoff for session in sessions):
            raise PermissionError
        return sessions

    def publish(self, recording, forecast):
        data = _project(recording, forecast)
        with self._lock:
            self._snapshot = self._clock(), data

    def app(self, environ, start_response):
        return self._response(environ)(environ, start_response)

    def _response(self, environ):
        path = environ.get('PATH_INFO')
        if path not in ('/v1/status', '/v1/position'):
            return _json(404, {'error': 'not_found'})
        if environ.get('REQUEST_METHOD') != 'GET':
            return _json(405, {'error': 'method_not_allowed'}, {'Allow': 'GET'})
        if environ.get('QUERY_STRING'):
            return _json(400, {'error': 'bad_request'})

        match = re.fullmatch(r'Bearer ([0-9a-f]{64})', environ.get('HTTP_AUTHORIZATION', ''))
        digest = hashlib.sha256(match[1].encode('ascii')).digest() if match else None
        with self._lock:
            now = self._clock()
            grant = self._grants.get(digest)
            if grant is None or now >= grant.expires_at:
                return _json(401, {'error': 'unauthorized'}, {'WWW-Authenticate': 'Bearer'})
            scope = 'location' if path == '/v1/position' else 'status'
            if grant.scope != scope:
                return _json(403, {'error': 'forbidden'})
            if scope == 'location':
                return _position_response(self.position._snapshot(now), environ)
            snapshot = self._snapshot
        if snapshot is None:
            return _json(503, {'error': 'unavailable'})

        published, data = snapshot
        elapsed = int(now - published)
        recording = data['recording'].copy()
        age = recording['observation_age_seconds']
        if age is not None:
            recording['observation_age_seconds'] = _count(age + elapsed)
        return _json(200, dict(data, recording=recording, snapshot_age_seconds=elapsed))
