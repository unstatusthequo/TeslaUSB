"""Offline, local-only incident storage. Only an authenticated administrator can release."""

from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

import config
from services import archive_versions as files, archive_worker, clip_status, file_safety
from services.archive_queue import recording_mounts

_OWNER = 0
_LIMIT = 4 * 1024**3
_MARGIN = 8 * 1024**2
_MAX_ITEMS = 256
_CHUNK = 1024**2
_ID = re.compile('[0-9a-f]{80}')


def _floor():
    size = config.config.get('setup', {}).get('reserve_size') or '5G'
    if not re.fullmatch('[0-9]+[GgMm]', size):
        raise ValueError('unknown recording reserve')
    setup = int(size[:-1]) * (1024**3 if size[-1].upper() == 'G' else 1024**2)
    return max(setup, config.ARCHIVE_MIN_FREE_SPACE_GB * 1024**3,
               config.CLOUD_ARCHIVE_DISK_SPACE_CRITICAL_MB * 1024**2)


def _free():
    fs = os.statvfs(file_safety.VAULT.parent)
    return fs.f_bavail * fs.f_frsize - _floor() - _MARGIN


def _allocation(size, block):
    return max(1, (size + block - 1) // block) * block


def _space():
    root = file_safety.VAULT
    block = os.statvfs(root.parent).f_frsize
    used = reserved = 0
    if root.is_dir():
        for path in root.iterdir():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError('unexpected vault entry')
            used += max(_allocation(info.st_size, block), info.st_blocks * 512)
            if path.suffix == '.json' and not _present(path.with_suffix('.released')):
                reserved += block
                if not _present(path.with_suffix('.failed')):
                    reserved += block
    available = min(_free(), _LIMIT - used - _MARGIN) - reserved
    return dict(limit_bytes=_LIMIT, used_bytes=used, reserve_bytes=_floor(),
                block_bytes=block, reserved_metadata_bytes=reserved,
                available_bytes=max(0, available))


def _check_root():
    if os.geteuid() != _OWNER:
        raise PermissionError('use an authenticated administrator shell')
    root = file_safety.VAULT
    for tree in (config.ARCHIVE_DIR, config.MNT_DIR, config.RO_MNT_DIR, config.GADGET_DIR):
        other = Path(tree).resolve()
        if root == other or root in other.parents or other in root.parents:
            raise OSError('vault overlaps managed storage')
    if root.resolve() != root or root.is_mount():
        raise OSError('vault requires a private local directory')
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != _OWNER
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise OSError('unsafe vault directory')


@contextmanager
def _session(create=False):
    _check_root()
    root = file_safety.VAULT
    with ExitStack() as stack:
        if create and not root.is_dir():
            if _free() <= 0:
                raise OSError('recording reserve reached')
            root.mkdir(mode=0o700)
        if create:
            os.fsync(files._directory(stack, root.parent))
        fd = files._directory(stack, root)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fsync(fd)
        yield fd


def _guard_mounts(stack, paths):
    # lock_usb_mode takes the exclusive lock before disconnecting the gadget.
    if any(name.startswith(('present/', 'edit/')) for name in paths):
        fd = files._directory(stack, config.GADGET_DIR)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)


def _open_source(stack, name):
    origin, *parts = name.split('/')
    if not 1 <= len(parts) <= 3 or any(not p or p.startswith('.') for p in parts):
        raise ValueError('use a clip or event relative to archive, present or edit')
    if origin == 'archive':
        root = Path(config.ARCHIVE_DIR)
    elif origin in ('present', 'edit'):
        mount = recording_mounts()[int(origin == 'edit')]
        if not os.path.ismount(mount):
            raise OSError('recording mount unavailable')
        root = Path(mount) / 'TeslaCam'
    else:
        raise ValueError('unknown source')
    base = files._directory(stack, root)
    parent = files._directory(stack, '/'.join(parts[:-1]), base)
    fd = files._open(stack, parent, parts[-1], os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
    if files._mount_id(fd) != files._mount_id(base):
        raise OSError('unexpected nested mount')
    return fd


def _expand(paths):
    if not 1 <= len(paths) <= _MAX_ITEMS:
        raise ValueError('select between 1 and 256 files or events')
    names = set()
    for name in paths:
        with ExitStack() as stack:
            fd = _open_source(stack, name)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                if len(name.split('/')) != 3:
                    raise ValueError('select a single event directory')
                clips = []
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if (entry.name.lower().endswith(config.VIDEO_EXTENSIONS)
                                or entry.name in ('event.json', 'thumb.png')):
                            clips.append(name + '/' + entry.name)
                            if len(clips) > _MAX_ITEMS:
                                raise ValueError('event too large')
                        elif entry.is_dir(follow_symlinks=False) or entry.name.lower().endswith('.partial'):
                            raise ValueError('incomplete or nested event')
                if not any(p.lower().endswith(config.VIDEO_EXTENSIONS) for p in clips):
                    raise ValueError('empty event')
                names.update(clips)
            elif name.lower().endswith(config.VIDEO_EXTENSIONS):
                names.add(name)
            else:
                raise ValueError('select original video files')
        if len(names) > _MAX_ITEMS:
            raise ValueError('too many clips')
    if not names:
        raise ValueError('empty selection')
    return sorted(names)


def _digest(fd, size, target=None):
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    remaining = size
    while remaining:
        chunk = os.read(fd, min(remaining, _CHUNK))
        if not chunk:
            raise OSError('short read')
        if target is not None:
            if _free() < len(chunk) or os.write(target, chunk) != len(chunk):
                raise OSError('insufficient space or short write')
        digest.update(chunk)
        remaining -= len(chunk)
        if remaining:
            time.sleep(0.25 if os.getloadavg()[0] > config.ARCHIVE_QUEUE_LOAD_PAUSE_THRESHOLD else 0.02)
    if os.read(fd, 1):
        raise OSError('file grew')
    return digest.hexdigest()


def _inspect(name, pins, lifetime):
    with ExitStack() as stack:
        fd = _open_source(stack, name)
        stamp = archive_worker._stamp(os.fstat(fd))
        folder = name.split('/')[1]
        age = config.ARCHIVE_QUEUE_STABLE_WRITE_AGE_SECONDS
        if folder == 'RecentClips':
            age = max(age, config.ARCHIVE_QUEUE_RECENT_CLIPS_STABLE_WRITE_AGE_SECONDS)
        if not stamp.size or time.time_ns() - stamp.mtime_ns < age * 1e9:
            raise ValueError('empty or still writing')
        hint = (clip_status._container_state(fd, stamp.size, folder)
                if name.lower().endswith(config.VIDEO_EXTENSIONS) else 'metadata')
        if hint == 'truncated':
            raise ValueError('incomplete clip')
        digest = _digest(fd, stamp.size)
        if archive_worker._stamp(os.fstat(fd)) != stamp:
            raise OSError('source changed')
        pins[name] = os.dup(fd)
        lifetime.callback(os.close, pins[name])
        return dict(name=name, size=stamp.size, mtime_ns=stamp.mtime_ns,
                    sha256=digest, playback=hint)


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


def _identity(prefix, items):
    return prefix + hashlib.sha256(prefix.encode() + _encode(items)).hexdigest()


def plan(paths):
    _check_root()
    with ExitStack() as lifetime:
        data, space = _preview(paths, secrets.token_hex(8), {}, lifetime)
        return dict(id=data['id'], items=data['items'], **space)


def _preview(paths, prefix, pins, lifetime):
    _guard_mounts(lifetime, paths)
    names = _expand(paths)
    items = [_inspect(name, pins, lifetime) for name in names]
    if names != _expand(paths):
        raise OSError('event changed')
    space = _space()
    data = dict(version=1, id=_identity(prefix, items), selection=list(paths), items=items,
                requested_ns=time.time_ns())
    block = space['block_bytes']
    allocation = _allocation(len(_encode(data)), block) + 2 * block
    allocation += sum(_allocation(item['size'], block) for item in items)
    return data, dict(required_bytes=sum(item['size'] for item in items),
                      allocation_bytes=allocation, fits=allocation <= space['available_bytes'], **space)


def _present(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != _OWNER
            or info.st_mode & 0o077):
        raise OSError('unsafe vault entry')
    return True


def _read(key):
    if not _ID.fullmatch(key):
        raise ValueError('invalid incident ID')
    path = file_safety.VAULT / (key + '.json')
    if not _present(path):
        raise FileNotFoundError('missing incident record')
    data = json.loads(path.read_bytes())
    if data['version'] != 1 or _identity(key[:16], data['items']) != key or data['id'] != key:
        raise ValueError('invalid selection record')
    return data


@contextmanager
def _publish(directory, name):
    # Linux discards the unnamed inode on interruption. link never replaces evidence.
    with ExitStack() as stack:
        fd = files._open(stack, directory, '.', os.O_TMPFILE | os.O_RDWR)
        yield fd
        os.fsync(fd)
        os.link(f'/proc/self/fd/{fd}', name, dst_dir_fd=directory)
        os.fsync(directory)


def _record(directory, name, data):
    encoded = _encode(data)
    block = os.fstatvfs(directory).f_frsize
    if not name.endswith('.json') and len(encoded) > block:
        raise ValueError('oversized metadata record')
    if _free() + _MARGIN < _allocation(len(encoded), block) + 65536:
        raise OSError('no room for durable metadata')
    with _publish(directory, name) as fd:
        if os.write(fd, encoded) != len(encoded):
            raise OSError('short metadata write')


def _matches(fd, item):
    stamp = archive_worker._stamp(os.fstat(fd))
    return (stamp.size == item['size'] and _digest(fd, stamp.size) == item['sha256']
            and stamp == archive_worker._stamp(os.fstat(fd)))


def _copy(directory, name, item, pinned):
    with ExitStack() as stack:
        src = pinned if pinned is not None else _open_source(stack, item['name'])
        stamp = archive_worker._stamp(os.fstat(src))
        if (stamp.size, stamp.mtime_ns) != (item['size'], item['mtime_ns']):
            raise OSError('different original')
        with _publish(directory, name) as dst:
            if _digest(src, stamp.size, dst) != item['sha256']:
                raise OSError('original changed')
            os.fsync(dst)
            if not _matches(dst, item):
                raise OSError('copy verification failed')
            current = os.fstat(src)
            if current.st_nlink and archive_worker._stamp(current) != stamp:
                raise OSError('source changed during copy')


def _payloads(data):
    for index, item in enumerate(data['items']):
        yield file_safety.VAULT / f"{data['id']}-{index}.clip", item


def _verify(path, item):
    with ExitStack() as stack:
        fd = files._open(stack, None, path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if (info.st_nlink != 1 or info.st_uid != _OWNER or info.st_mode & 0o077
                or not _matches(fd, item)):
            raise OSError('invalid protected copy')


def _report(data):
    root = file_safety.VAULT
    key = data['id']
    release = root / (key + '.released')
    receipt = None
    if _present(release):
        receipt = json.loads(release.read_bytes())
        if receipt['id'] != key or not isinstance(receipt['released_ns'], int):
            raise ValueError('invalid release record')
    items = []
    failed = _present(root / (key + '.failed'))
    for path, item in _payloads(data):
        try:
            _verify(path, item)
            state = 'protected'
        except FileNotFoundError:
            state = 'released' if receipt else ('failed' if failed else 'pending')
        except OSError:
            state = 'failed'
        items.append(dict(item, state=state, payload=path.name))
    states = {i['state'] for i in items}
    state = states.pop() if len(states) == 1 else 'partial'
    if receipt and state == 'protected':
        state = 'release_pending'
    return dict(data, items=items, state=state, release=receipt, independently_verified=False)


def _retry(directory, data):
    with ExitStack() as lifetime:
        _guard_mounts(lifetime, [item['name'] for item in data['items']])
        return _run(directory, data, {})


def _run(directory, data, pins):
    key = data['id']
    if _present(file_safety.VAULT / (key + '.released')):
        return _report(data)
    for path, item in _payloads(data):
        if _present(path):
            continue
        try:
            space = _space()
            if _allocation(item['size'], space['block_bytes']) > space['available_bytes']:
                raise OSError('vault full')
            _copy(directory, path.name, item, pins.get(item['name']))
        except OSError:
            if _present(path):
                raise
            marker = key + '.failed'
            if not _present(file_safety.VAULT / marker):
                _record(directory, marker, dict(failed_ns=time.time_ns()))
    return _report(data)


def lock(key, paths):
    if not _ID.fullmatch(key):
        raise ValueError('confirm a preview ID')
    with _session(create=True) as directory, ExitStack() as lifetime:
        if _present(file_safety.VAULT / (key + '.json')):
            data = _read(key)
            if data['selection'] != list(paths):
                raise ValueError('incident ID already used for another selection')
            return _retry(directory, data)
        pins = {}
        data, preview = _preview(paths, key[:16], pins, lifetime)
        if data['id'] != key or not preview['fits']:
            raise ValueError('selection changed or insufficient space')
        _record(directory, key + '.json', data)
        return _run(directory, data, pins)


def resume(key):
    with _session() as directory:
        return _retry(directory, _read(key))


def status(key):
    with _session():
        return _report(_read(key))


def release(key, *, confirm):
    if confirm != key:
        raise ValueError('confirm the exact incident ID')
    with _session() as directory:
        data = _read(key)
        report = _report(data)
        if any(item['state'] == 'failed' and _present(file_safety.VAULT / item['payload'])
               for item in report['items']):
            raise OSError('cannot release an unverified copy')
        if not report['release']:
            receipt = dict(id=key, released_ns=time.time_ns(), uid=os.getuid(),
                           sudo_uid=os.getenv('SUDO_UID'))
            _record(directory, key + '.released', receipt)
        for path, item in _payloads(data):
            try:
                _verify(path, item)
            except FileNotFoundError:
                continue
            path.unlink()
            os.fsync(directory)
        return _report(data)


def inventory():
    _check_root()
    root = file_safety.VAULT
    ids = sorted(p.stem for p in root.iterdir() if p.suffix == '.json') if root.is_dir() else []
    return dict(ids=ids, **_space())
