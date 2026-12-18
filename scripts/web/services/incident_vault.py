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
from services import incident_evidence as evidence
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
                if not _present(path.with_suffix('.protected')):
                    reserved += block
                if not _present(path.with_suffix('.failed')):
                    reserved += block
    available = min(_free(), _LIMIT - used - _MARGIN) - reserved
    return dict(limit_bytes=_LIMIT, used_bytes=used, reserve_bytes=_floor(),
                block_bytes=block, reserved_metadata_bytes=reserved,
                available_bytes=max(0, available))


def _check_root(root=None):
    if os.geteuid() != _OWNER:
        raise PermissionError('use an authenticated administrator shell')
    if root is None:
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
        guard_recording_mounts(stack)


def guard_recording_mounts(stack):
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
                    sha256=digest, playback=hint, **evidence.source(name, config.CAMERA_ANGLES))


def _seed():
    path = file_safety.incident_key()
    if not _present(path):
        raise FileNotFoundError('missing incident signing key')
    with ExitStack() as stack:
        fd = files._open(stack, None, path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
        seed = os.read(fd, 33)
        if len(seed) != 32:
            raise ValueError('invalid signing key')
        return seed


def init_key():
    _check_root()
    path = file_safety.incident_key()
    with ExitStack() as stack:
        parent = files._directory(stack, path.parent)
        info = os.fstat(parent)
        if info.st_uid != _OWNER or info.st_mode & 0o022:
            raise PermissionError('unsafe key directory')
        if _free() < 65536:
            raise OSError('recording reserve reached')
        with _publish(parent, path.name) as fd:
            seed = evidence.generate()
            if os.write(fd, seed) != len(seed):
                raise OSError('short key write')
    return public_key()


def public_key():
    _check_root()
    return dict(public_key=evidence.public(_seed()))


def _identity(prefix, data):
    material = evidence.encode(data['items'])
    if data['version'] == 2:
        material = b'v2:' + evidence.encode([data['public_key'], data['selection']]) + material
    return prefix + hashlib.sha256(prefix.encode() + material).hexdigest()


def plan(paths):
    _check_root()
    with ExitStack() as lifetime:
        data, space = _preview(paths, secrets.token_hex(8), {}, lifetime)
        return dict(id=data['id'], items=data['items'], public_key=data['public_key'], **space)


def _preview(paths, prefix, pins, lifetime):
    requested = time.time_ns()
    public = evidence.public(_seed())
    _guard_mounts(lifetime, paths)
    names = _expand(paths)
    items = [_inspect(name, pins, lifetime) for name in names]
    if names != _expand(paths):
        raise OSError('event changed')
    space = _space()
    data = dict(version=2, event='admission', public_key=public, selection=list(paths),
                items=items, requested_ns=requested, observed_ns=time.time_ns(), clock=evidence.CLOCK)
    data['id'] = _identity(prefix, data)
    block = space['block_bytes']
    envelope = dict(body=data, signature='0' * 128)
    allocation = _allocation(len(evidence.encode(envelope)), block) + 3 * block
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


def _history(data, raw):
    root = file_safety.VAULT
    key = data['id']
    head = hashlib.sha256(raw).hexdigest()
    events = []
    exports = sum(p.name.startswith(key + '.export-') for p in root.iterdir())
    if _present(root / (key + '.protected')):
        events.append('protected')
    elif exports:
        raise ValueError('export without protection')
    events.extend(f'export-{i}' for i in range(exports))
    if _present(root / (key + '.released')):
        events.append('released')
    records = []
    for suffix in events:
        path = root / (key + '.' + suffix)
        if not _present(path):
            raise ValueError('missing incident event')
        raw = path.read_bytes()
        body = evidence.authenticate(raw, data['public_key'])
        if (body['version'] != 2 or body['id'] != key or body['event'] != suffix
                or body['previous'] != head):
            raise ValueError('invalid incident history')
        head = hashlib.sha256(raw).hexdigest()
        records.append(body)
    preserved = records[0]['utc_ns'] if events and events[0] == 'protected' else None
    return dict(head=head, preserved_ns=preserved, events=records)


def _read(key):
    if not _ID.fullmatch(key):
        raise ValueError('invalid incident ID')
    path = file_safety.VAULT / (key + '.json')
    if not _present(path):
        raise FileNotFoundError('missing incident record')
    raw = path.read_bytes()
    data = json.loads(raw)
    if 'body' in data:
        data = evidence.authenticate(raw, data['body']['public_key'])
        if data['version'] != 2 or data['event'] != 'admission':
            raise ValueError('invalid admission')
    elif data['version'] != 1:
        raise ValueError('invalid selection version')
    if _identity(key[:16], data) != key or data['id'] != key:
        raise ValueError('invalid selection record')
    data['evidence'] = _history(data, raw) if data['version'] == 2 else None
    return data


def _signed_record(directory, suffix, body, public):
    seed = _seed()
    if evidence.public(seed) != public:
        raise ValueError('wrong incident signing key')
    envelope = evidence.sign(body, seed)
    name = body['id'] + '.' + suffix
    _record(directory, name, envelope)
    saved = _read(body['id'])
    if saved['evidence']['head'] != evidence.digest(envelope):
        raise ValueError('incident record readback failed')
    return saved


def _append(directory, data, event, **fields):
    body = dict(version=2, id=data['id'], event=event, previous=data['evidence']['head'],
                utc_ns=time.time_ns(), clock=evidence.CLOCK, **fields)
    return _signed_record(directory, event, body, data['public_key'])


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
    encoded = evidence.encode(data)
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
    history = data['evidence']
    sealed = history and history['preserved_ns'] is not None
    if history:
        events = history['events']
        if events and events[-1]['event'] == 'released':
            receipt = events[-1]
    elif _present(release):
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
            state = 'released' if receipt else ('failed' if failed or sealed else 'pending')
        except OSError:
            state = 'failed'
        items.append(dict(item, state=state, payload=path.name))
    states = {i['state'] for i in items}
    state = states.pop() if len(states) == 1 else 'partial'
    if receipt and state == 'protected':
        state = 'release_pending'
    elif state == 'protected' and history and not sealed:
        state = 'seal_pending'
    return dict(data, items=items, state=state, release=receipt, independently_verified=False)


def _retry(directory, data):
    with ExitStack() as lifetime:
        _guard_mounts(lifetime, [item['name'] for item in data['items']])
        return _run(directory, data, {})


def _run(directory, data, pins):
    key = data['id']
    if data['evidence']:
        finished = data['evidence']['events']
    else:
        finished = _present(file_safety.VAULT / (key + '.released'))
    if finished:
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
    report = _report(data)
    if report['state'] == 'seal_pending':
        sealed = _append(directory, data, 'protected')
        report.update(state='protected', evidence=sealed['evidence'])
    return report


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
        saved = _signed_record(directory, 'json', data, data['public_key'])
        return _run(directory, saved, pins)


def protect_clip(name, remember):
    """Persist the request binding before publishing any part of the selection."""
    with _session(create=True) as directory, ExitStack() as lifetime:
        pins = {}
        data, preview = _preview([name], secrets.token_hex(8), pins, lifetime)
        if len(data['items']) != 1 or data['items'][0]['playback'] != 'recognized':
            raise ValueError('waiting for a closed video')
        if not preview['fits']:
            raise OSError('vault full')
        remember(data['id'])
        saved = _signed_record(directory, 'json', data, data['public_key'])
        return _run(directory, saved, pins)


@contextmanager
def confirm_protections(keys):
    """Keep releases out from the signed-history recheck through the request commit."""
    with _session():
        current = set()
        for key in keys:
            try:
                history = _read(key)['evidence']
                if (history and history['preserved_ns'] is not None
                        and history['events'][-1]['event'] != 'released'):
                    current.add(key)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        yield current


def resume_clip(key, candidates, record_attempt):
    """Return None only for an interrupted intent before signed admission."""
    if not _ID.fullmatch(key):
        raise ValueError('invalid incident ID')
    with _session() as directory:
        if not _present(file_safety.VAULT / (key + '.json')):
            if any(entry.name.startswith(key) for entry in file_safety.VAULT.iterdir()):
                raise ValueError('missing admission for existing incident')
            return None
        data = _read(key)
        if not data['evidence'] or len(data['items']) != 1:
            raise ValueError('expected a signed single clip')
        path, item = next(_payloads(data))
        if data['evidence']['events'] or _present(path):
            return _run(directory, data, {})
        for name in candidates:
            if (not name.startswith('archive/') or name == item['name']
                    or Path(name).name != Path(item['name']).name):
                continue
            with ExitStack() as lifetime:
                pins = {}
                try:
                    alternate = _inspect(name, pins, lifetime)
                except (OSError, ValueError):
                    continue
                if alternate == dict(item, name=name):
                    record_attempt(key, name)
                    return _run(directory, data, {item['name']: pins[name]})
        return _retry(directory, data)


def resume(key):
    with _session() as directory:
        return _retry(directory, _read(key))


def status(key):
    with _session():
        return _report(_read(key))


def verify(key, public_key, head):
    report = status(key)
    if not report['evidence'] or public_key != report['public_key']:
        raise ValueError('unsigned or untrusted incident')
    if head != report['evidence']['head']:
        raise ValueError('incident history differs from checkpoint')
    if report['state'] not in ('protected', 'released'):
        raise ValueError('incomplete or damaged incident')
    return report


def record_export(key, artifact_sha256):
    if not re.fullmatch('[0-9a-f]{64}', artifact_sha256):
        raise ValueError('invalid export digest')
    with _session() as directory:
        data = _read(key)
        if not data['evidence'] or _report(data)['state'] != 'protected':
            raise ValueError('requires signed protected originals')
        return _record_export(directory, data, artifact_sha256)


def _record_export(directory, data, artifact_sha256):
    space = _space()
    if space['available_bytes'] < space['block_bytes']:
        raise OSError('vault full')
    index = len(data['evidence']['events']) - 1
    return _append(directory, data, f'export-{index}', artifact_sha256=artifact_sha256)['evidence']


def release(key, *, confirm):
    if confirm != key:
        raise ValueError('confirm the exact incident ID')
    with _session() as directory:
        data = _read(key)
        report = _report(data)
        sealed = data['evidence'] and data['evidence']['preserved_ns'] is not None
        for item in report['items']:
            if item['state'] == 'failed' and (sealed or _present(file_safety.VAULT / item['payload'])):
                raise OSError('cannot release an unverified copy')
        if not report['release']:
            actor = dict(uid=os.getuid(), sudo_uid=os.getenv('SUDO_UID'))
            if data['evidence']:
                data = _append(directory, data, 'released', **actor)
            else:
                receipt = dict(id=key, released_ns=time.time_ns(), **actor)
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
