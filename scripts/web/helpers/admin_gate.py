"""Dashboard administrator credentials and process-local sessions."""

import hashlib
import hmac
import os
import re
import secrets
import stat
import tempfile
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from threading import Lock
from time import monotonic

from flask import jsonify, make_response, request

from helpers.origin import normalize_origin

BOOT_FILE = Path('/boot/firmware/teslausb-admin.txt')
KEY_FILE = Path('/etc/teslausb/admin/admin.key')
_ROOT_UID = 0
COOKIE = 'teslausb_admin'
IDLE_TIMEOUT = 30 * 60
MAX_SESSIONS = 4
MAX_AGE = 12 * 60 * 60


@dataclass
class Session:
    digest: bytes
    remote_addr: str
    created: float
    last_used: float


@dataclass
class Lockout:
    failures: int = 0
    until: float = 0


_sessions = []
_lockout = Lockout()
_lock = Lock()


class Denied(Exception):
    def __init__(self, status, code, reason=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.reason = reason or code

    def response(self):
        response = jsonify(error=self.code, reason=self.reason)
        response.status_code = self.status
        response.cache_control.no_store = True
        return response


def connection_allowed(request) -> bool:
    return True


def check_request(request):
    if request.method not in ('GET', 'HEAD', 'POST'):
        raise Denied(405, 'cross_site', 'method')
    if request.method == 'POST' and request.mimetype != 'application/json':
        raise Denied(415, 'cross_site', 'json_required')
    origin = request.headers.get('Origin')
    if origin is not None:
        try:
            if normalize_origin(origin) != normalize_origin(request.host_url[:-1]):
                raise Denied(403, 'cross_site', 'origin')
        except ValueError:
            raise Denied(403, 'cross_site', 'origin') from None
    if request.headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
        raise Denied(403, 'cross_site', 'fetch_site')
    if not request.remote_addr or not connection_allowed(request):
        raise Denied(403, 'connection')


def _check_directory(enrolling=False):
    directory = KEY_FILE.parent
    parent = directory.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != _ROOT_UID
            or parent.st_mode & 0o022):
        raise ValueError
    if enrolling:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            directory.chmod(0o700)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != _ROOT_UID
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError


def _read(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError
        if path == KEY_FILE and (info.st_uid != _ROOT_UID or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError
        data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError
        return data


def _key():
    _check_directory()
    match = re.fullmatch(rb'scrypt\$16384\$8\$1\$([a-f0-9]{32})\$([a-f0-9]{64})\n?',
                         _read(KEY_FILE, 128))
    if not match:
        raise ValueError
    return tuple(bytes.fromhex(part.decode()) for part in match.groups())


def enrollment():
    with _lock:
        try:
            if BOOT_FILE.exists():
                return 'file_pending'
            _key()
            return 'enrolled'
        except (OSError, ValueError):
            return 'none'


def _derive(phrase, salt):
    return hashlib.scrypt(phrase.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)


def _consume():
    raw = _read(BOOT_FILE, 517).decode('utf-8-sig')
    phrase = raw[:-2] if raw.endswith('\r\n') else raw.removesuffix('\n')
    if not 12 <= len(phrase) <= 128 or any(c in phrase for c in '\r\n\0\ufeff'):
        raise ValueError
    salt = secrets.token_bytes(16)
    digest = _derive(phrase, salt)
    _check_directory(enrolling=True)
    tmp = tempfile.NamedTemporaryFile(dir=KEY_FILE.parent, delete=False)
    try:
        with tmp:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(f'scrypt$16384$8$1${salt.hex()}${digest.hex()}\n'.encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, KEY_FILE)
        _sessions.clear()
        fd = os.open(KEY_FILE.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        BOOT_FILE.unlink()
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _verify(phrase, *, enroll=False):
    if not isinstance(phrase, str):
        raise Denied(400, 'invalid_request')
    try:
        if enroll and BOOT_FILE.exists():
            _consume()
            _lockout.failures = 0
            _lockout.until = 0
        if monotonic() < _lockout.until:
            raise Denied(429, 'locked')
        salt, expected = _key()
    except (OSError, ValueError):
        raise Denied(403, 'not_enrolled') from None
    if (not 12 <= len(phrase) <= 128
            or re.search(r'[\ud800-\udfff]', phrase)
            or not hmac.compare_digest(_derive(phrase, salt), expected)):
        _lockout.failures += 1
        if _lockout.failures >= 5:
            delay = min(900, 60 * 2 ** min(4, _lockout.failures - 5))
            _lockout.until = monotonic() + delay
            raise Denied(429, 'locked')
        raise Denied(403, 'wrong_key')
    _lockout.failures = 0
    _lockout.until = 0


def _digest(token):
    return hashlib.sha256(token.encode()).digest()


def _expired(session, now):
    return now - session.created >= MAX_AGE or now - session.last_used >= IDLE_TIMEOUT


def _field(request, name):
    body = request.get_json(silent=True)
    return body.get(name) if isinstance(body, dict) else None


def unlock(request):
    check_request(request)
    phrase = _field(request, 'passphrase')
    with _lock:
        _verify(phrase, enroll=True)
        now = monotonic()
        token = secrets.token_urlsafe(32)
        previous = _digest(request.cookies.get(COOKIE, ''))
        _sessions[:] = [s for s in _sessions if not _expired(s, now)
                        and not hmac.compare_digest(s.digest, previous)]
        if len(_sessions) >= MAX_SESSIONS:
            _sessions.pop(0)
        _sessions.append(Session(_digest(token), request.remote_addr, now, now))
        return token


def _session(request):
    token = request.cookies.get(COOKIE)
    if not token:
        if request.headers.get('Authorization'):
            raise Denied(401, 'anonymous', 'admin_cookie_required')
        raise Denied(401, 'anonymous')
    digest = _digest(token)
    for session in _sessions:
        if hmac.compare_digest(session.digest, digest):
            if _expired(session, monotonic()):
                _sessions.remove(session)
                raise Denied(401, 'expired')
            if session.remote_addr != request.remote_addr:
                raise Denied(401, 'expired', 'wrong_address')
            return session
    raise Denied(401, 'expired', 'unknown_session')


def _require(request, *, step_up, passphrase=None):
    with _lock:
        check_request(request)
        session = _session(request)
        if step_up:
            _verify(passphrase)
        session.last_used = monotonic()


def require_admin(request):
    _require(request, step_up=False)


def require_step_up(request, passphrase):
    _require(request, step_up=True, passphrase=passphrase)


def lock(request):
    check_request(request)
    with _lock:
        _sessions.remove(_session(request))


def admin_json(step_up_field=None):
    def decorate(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            try:
                if step_up_field is None:
                    require_admin(request)
                else:
                    require_step_up(request, _field(request, step_up_field))
                response = make_response(view(*args, **kwargs))
            except Denied as error:
                return error.response()
            response.cache_control.no_store = True
            return response
        return guarded
    return decorate
