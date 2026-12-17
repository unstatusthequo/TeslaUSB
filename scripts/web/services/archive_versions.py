"""Read-only conflict evidence and private, no-replace copies of originals."""
from __future__ import annotations

import errno
import hashlib
import os
import re
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import config
from services import archive_queue, archive_worker

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW
_CHUNK = 256 * 1024


def _open(stack, parent, name, flags):
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _directory(stack, path, parent=None, *, create=False):
    for part in Path(path).parts:
        if part == '..':
            raise OSError('invalid directory')
        if create and parent is not None:
            try:
                os.mkdir(part, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            os.fsync(parent)
        parent = _open(stack, parent, part, _DIRECTORY)
    return parent


def _mount_id(fd):
    with open(f'/proc/self/fdinfo/{fd}') as info:
        for line in info:
            if line.startswith('mnt_id:'):
                return int(line.split()[1])
    raise OSError('cannot identify mount')


def _inspect_clip(stack, root, relative, name, files):
    info = os.fstat(root)
    mount = _mount_id(root)
    evidence = {'mount': [info.st_dev, info.st_ino, mount]}
    try:
        parent = _directory(stack, os.path.dirname(relative), root)
        fd = _open(stack, parent, os.path.basename(relative), os.O_PATH | os.O_NOFOLLOW)
    except FileNotFoundError:
        return dict(evidence, status='missing', size=None)
    stamp = archive_worker._stamp(os.fstat(fd))
    if _mount_id(fd) != mount:
        raise OSError('unexpected nested mount')
    files[name] = fd, stamp
    return dict(evidence, status='available', size=stamp.size, stamp=list(stamp))


def _file_stamp(root, relative):
    with ExitStack() as stack:
        try:
            parent = _directory(stack, os.path.dirname(relative), root)
            info = os.stat(os.path.basename(relative), dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return list(archive_worker._stamp(info))


def _partials(root, dest, relative, view):
    staged = archive_worker._staging_partial_path(archive_worker._STAGING_DIRNAME, dest)
    legacy = relative + '.partial'
    for name in (staged, legacy):
        if stamp := _file_stamp(root, name):
            view['active_partial'] = True
            view['partials'].append(f'{name} (may be active)')
            view['partial_stamps'].append(stamp)

    with ExitStack() as stack:
        try:
            recovered = _directory(stack, '.staging/recovered', root)
        except FileNotFoundError:
            return
        for bucket in sorted(os.listdir(recovered)):
            for name in (os.path.basename(staged), os.path.basename(legacy)):
                if stamp := _file_stamp(recovered, f'{bucket}/{name}'):
                    view['partials'].append(f'recovered/{bucket}/{name} (name match only)')
                    view['partial_stamps'].append(stamp)


def _inspect(stack, paths, archive_root):
    mounts = archive_queue.recording_mounts()
    files = {}
    sources = [dict(alias=os.path.basename(m), status='unsafe', size=None) for m in mounts]
    view = dict(sources=sources, archive=dict(status='unsafe', size=None),
                partials=[], partial_stamps=[], active_partial=False, eligible=False)
    location = archive_queue.recording_location(paths[0], mounts)
    if not location:
        return view, None, files
    relative = location[1]
    if (relative.startswith('.') or '\x00' in relative or not os.path.isabs(archive_root)
            or paths != tuple(os.path.join(m, 'TeslaCam', relative) for m in mounts)):
        return view, None, files

    for mount, source in zip(mounts, sources):
        try:
            mounted = os.path.ismount(mount)
            root = _directory(stack, mount)
        except FileNotFoundError:
            source.update(status='unmounted')
            continue
        except OSError:
            continue
        if not mounted:
            source.update(status='unmounted')
            continue
        try:
            source.update(_inspect_clip(stack, root, 'TeslaCam/' + relative,
                                        source['alias'], files))
        except OSError:
            continue

    try:
        dest = archive_worker.compute_dest_path(paths[0], archive_root, None)
        root = _directory(stack, archive_root)
        view['archive'] = _inspect_clip(stack, root, relative, 'archive', files)
        _partials(root, dest, relative, view)
    except OSError:
        view['archive']['status'] = 'unsafe'
        return view, None, files
    view['eligible'] = (any(s['status'] == 'available' for s in sources)
                        and not view['active_partial']
                        and all(s['status'] != 'unsafe' for s in sources))
    return view, root, files


def snapshot(paths: tuple[str, str], archive_root: str) -> dict:
    with ExitStack() as stack:
        return _inspect(stack, paths, archive_root)[0]


def _check_running():
    if archive_worker._pause_event.is_set() or archive_worker._stop_event.is_set():
        raise InterruptedError('preservation interrupted')


class CopySlice:
    """A suspended transfer owns only an anonymous SD file, never a USB descriptor."""

    def __init__(self, root, *, chunk_size=None, pause=None, load=None, budget=0, prior=None):
        fullness = archive_worker._disk_fullness_pct(root)
        self.interval = chunk_size or max(_CHUNK, config.ARCHIVE_QUEUE_COPY_CHUNK_BYTES)
        self.delay, self.always = archive_worker._adaptive_chunk_pause(
            config.ARCHIVE_QUEUE_CHUNK_PAUSE_SECONDS if pause is None else pause, fullness)
        self.limit = archive_worker._adaptive_load_threshold(
            config.ARCHIVE_QUEUE_LOAD_PAUSE_THRESHOLD if load is None else load, fullness)
        self.deadline = time.monotonic() + budget if budget > 0 else None
        self.pause_due = 0
        self.partial = prior.partial if prior else None
        self.stamp = prior.stamp if prior else None
        self.verified = prior.verified if prior else 0
        self.digest = prior.digest if prior else hashlib.sha256()
        self.hashed = prior.hashed if prior else 0

    def check_budget(self, dst, *, before, offset, delay=0):
        if self.deadline is not None and time.monotonic() + delay >= self.deadline:
            self.pause_due = delay
            if dst is None:
                raise archive_worker._CopyTimeBudgetExceeded('yielding snapshot fingerprint')
            self.stamp = archive_worker._stamp(os.fstat(dst))
            if before is not None and self.stamp != before:
                raise OSError('snapshot changed during readback')
            self.verified = offset if before is not None else 0
            if not os.fstat(dst).st_nlink and self.partial is None:
                self.partial = os.fdopen(os.dup(dst), 'r+b')
            raise archive_worker._CopyTimeBudgetExceeded('yielding opaque snapshot')


class DifferentBytes(OSError):
    """A comparison found unequal bytes or lengths."""


def _stream_original(src, dst, size, policy, *, before=None):
    interval = policy.interval
    hashing = dst is None
    copy = not hashing and before is None
    offset = policy.hashed if hashing else 0
    if not hashing and policy.stamp and policy.stamp == (before or archive_worker._stamp(os.fstat(dst))):
        offset = policy.stamp.size if copy else policy.verified
    if offset > size:
        raise OSError('preserved copy is longer than its source')
    until_pause = interval
    os.lseek(src, offset, os.SEEK_SET)
    if not hashing:
        os.lseek(dst, offset, os.SEEK_SET)
    remaining = size - offset
    while remaining:
        _check_running()
        data = os.read(src, min(_CHUNK, remaining, until_pause))
        if not data:
            raise OSError('source shortened')
        if hashing:
            policy.digest.update(data)
            policy.hashed += len(data)
        elif copy:
            if os.write(dst, data) != len(data):
                raise OSError('short preservation write')
        elif os.read(dst, len(data)) != data:
            raise DifferentBytes('preserved copy differs')
        remaining -= len(data)
        until_pause -= len(data)
        delay = 0
        if remaining and until_pause <= 0:
            if policy.always or (policy.limit > 0 and os.getloadavg()[0] > policy.limit):
                delay = policy.delay
            until_pause = interval
        if remaining or copy or hashing:
            policy.check_budget(dst, before=before, offset=size - remaining, delay=delay)
        if delay > 0:
            archive_worker._stop_event.wait(delay)
    if os.read(src, 1) or (not hashing and os.read(dst, 1)):
        raise OSError('version length changed')


def verify_playable(source, dest, stamp, expected, policy):
    with open(source, 'rb', opener=archive_worker._open_nofollow) as src, \
            open(dest, 'rb', opener=archive_worker._open_nofollow) as dst:
        def unchanged():
            return (archive_worker._stamp(os.fstat(src.fileno())) == expected
                    and archive_worker._stamp(os.fstat(dst.fileno())) == stamp)

        if not unchanged():
            raise archive_worker._CopyDeferred('recording changed before readback')
        try:
            if stamp.size != expected.size:
                raise DifferentBytes('archive length differs')
            _stream_original(src.fileno(), dst.fileno(), expected.size, policy, before=stamp)
        finally:
            if not unchanged():
                raise archive_worker._CopyDeferred('recording changed during readback')


def _check_space(archive_root, size):
    if size and archive_worker._check_disk_space_guard(archive_root, size) in (
        'critical', 'insufficient',
    ):
        raise OSError(errno.ENOSPC, 'insufficient space for preservation')


def _preserve_one(stack, target, name, fd, source, archive_root, *, before_publish=None, policy=None):
    policy = policy or CopySlice(archive_root)
    src = _open(stack, None, f'/proc/self/fd/{fd}', os.O_RDONLY)
    if archive_worker._stamp(os.fstat(src)) != source:
        raise OSError('version changed before copying')
    try:
        dst = _open(stack, target, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if policy.partial is None:
            _check_space(archive_root, source.size)
            dst = _open(stack, target, '.', os.O_TMPFILE | os.O_RDWR)
        else:
            dst = policy.partial.fileno()
            if (archive_worker._stamp(os.fstat(dst)) != policy.stamp
                    or _mount_id(dst) != _mount_id(target)):
                raise OSError('suspended snapshot changed')
            _check_space(archive_root, source.size - policy.stamp.size)
        _stream_original(src, dst, source.size, policy)
        os.fsync(dst)
        publish = True
    else:
        publish = False
    before = archive_worker._stamp(os.fstat(dst))
    _stream_original(src, dst, source.size, policy, before=before)
    if publish and before_publish:
        before_publish()
    _check_running()
    if (archive_worker._stamp(os.fstat(src)) != source
            or archive_worker._stamp(os.fstat(dst)) != before):
        raise OSError('version changed during verification')
    if publish:
        os.link(f'/proc/self/fd/{dst}', name, dst_dir_fd=target)
    info = os.fstat(dst)
    after = archive_worker._stamp(info)
    if publish:
        # Publishing changes ctime on the linked inode.
        before = before._replace(ctime_ns=after.ctime_ns)
    if after != before or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError('changed or unprotected preserved copy')
    os.fsync(dst)
    return [os.fstat(target).st_ino, _mount_id(target), *after]


def _output_directory(stack, root, revision, *, create=False, namespace='.conflicts'):
    target = root
    for component in (namespace, revision):
        if create:
            target = stack.enter_context(archive_worker._recovery_dir(target, component))
        else:
            target = _open(stack, target, component, _DIRECTORY)
        info = os.fstat(target)
        if (info.st_uid != os.geteuid() or info.st_mode & 0o077
                or _mount_id(target) != _mount_id(root)):
            raise OSError('unsafe preservation directory')
    return target


def published(archive_root, directory):
    with ExitStack() as stack:
        try:
            root = _directory(stack, archive_root)
            target = _output_directory(stack, root, directory)
            return [os.path.join('.conflicts', directory, name)
                    for name in ('part1-ro.clip', 'part1.clip', 'archive.clip')
                    if _file_stamp(target, name) is not None]
        except OSError:
            return []


def verify_outputs(archive_root: str, outputs: dict[str, list[int]]) -> None:
    if not outputs:
        raise OSError('missing conflict copies')
    directory = os.path.dirname(next(iter(outputs)))
    if not re.fullmatch(r'\.conflicts/[0-9a-f]{64}', directory):
        raise OSError('invalid conflict directory')
    with ExitStack() as stack:
        root = _directory(stack, archive_root)
        target = _output_directory(stack, root, os.path.basename(directory))
        identity = [os.fstat(target).st_ino, _mount_id(target)]
        for path, expected in outputs.items():
            parent, name = os.path.split(path)
            if parent != directory or name not in ('archive.clip', 'part1-ro.clip', 'part1.clip'):
                raise OSError('invalid conflict output')
            stamp = _file_stamp(target, name)
            if stamp is None or identity + stamp != expected:
                raise OSError('conflict copy replaced')


class Preservation:
    """One owner decision. Only a private SD partial can stay open between turns."""

    def __init__(self, **limits):
        self.limits = limits
        self.revision = None
        self.outputs = {}
        self.policy = None
        self.worked = False
        self.pause_due = 0

    def close(self):
        if self.policy and self.policy.partial:
            self.policy.partial.close()
        self.policy = None
        self.outputs = {}
        self.revision = None


def preserve(paths: tuple[str, str], archive_root: str, snapshot_dict: dict,
             revision: str, progress=None) -> dict[str, list[int]]:
    if not re.fullmatch('[0-9a-f]{64}', revision):
        raise OSError('invalid conflict revision')
    _check_running()
    with ExitStack() as stack:
        view, root, files = _inspect(stack, paths, archive_root)
        if not view['eligible'] or view != snapshot_dict:
            raise OSError('conflict evidence changed or unavailable')
        target = _output_directory(stack, root, revision, create=True)
        required = sum(stamp.size for alias, (_, stamp) in files.items()
                       if _file_stamp(target, alias + '.clip') is None)
        progress = progress or Preservation()
        if progress.policy and progress.policy.partial:
            required -= progress.policy.stamp.size
        _check_space(archive_root, max(0, required))
        outputs = progress.outputs
        if outputs:
            verify_outputs(archive_root, outputs)
        for alias, (fd, stamp) in files.items():
            _check_running()
            name = alias + '.clip'
            path = os.path.join('.conflicts', revision, name)
            if path in outputs:
                continue
            policy = CopySlice(archive_root, prior=progress.policy, **progress.limits)
            progress.policy = policy
            try:
                outputs[path] = _preserve_one(stack, target, name, fd, stamp, archive_root, policy=policy)
            except archive_worker._CopyTimeBudgetExceeded:
                progress.pause_due = policy.pause_due
                raise
            if policy.partial:
                policy.partial.close()
            progress.policy = None
            if policy.deadline is not None and len(outputs) < len(files):
                raise archive_worker._CopyTimeBudgetExceeded('yielding between versions')
        os.fsync(target)
        if snapshot(paths, archive_root) != view:
            raise OSError('conflict evidence changed during preservation')
        verify_outputs(archive_root, outputs)
        _check_running()
        return outputs


def preserve_opaque(source_path: str, dest_path: str, archive_root: str,
                    source: archive_worker._FileStamp, *, policy=None) -> tuple[str, Callable[[], bool]]:
    """Preserve an opaque original and return a lightweight commit-time check."""
    _check_running()
    if (not all(os.path.isabs(p) and os.path.normpath(p) == p and '\0' not in p
                for p in (source_path, dest_path, archive_root))
            or not dest_path.lower().endswith('.mp4')
            or os.path.basename(source_path) != os.path.basename(dest_path)):
        raise OSError('invalid opaque clip path')
    relative = os.path.relpath(dest_path, archive_root)
    if relative.startswith('.'):
        raise OSError('invalid opaque destination')
    key = f'{relative}\0{source.size}\0{source.mtime_ns}\0{source.ctime_ns}'
    name = os.path.basename(dest_path) + '.clip'

    def open_source(stack):
        parent = _directory(stack, os.path.dirname(source_path))
        fd = _open(stack, parent, os.path.basename(source_path), os.O_PATH | os.O_NOFOLLOW)
        if archive_worker._stamp(os.fstat(fd)) != source or _mount_id(fd) != _mount_id(parent):
            raise OSError('opaque source changed')
        return fd

    def check_paths(expected=None):
        _check_running()
        with ExitStack() as check:
            if _mount_id(open_source(check)) != source_mount:
                raise OSError('opaque source mount changed')
            root = _directory(check, archive_root)
            current = _output_directory(check, root, revision, namespace='.opaque')
            directory = [os.fstat(current).st_ino, _mount_id(current)]
            if directory != identity:
                raise OSError('opaque directory changed')
            if expected is not None:
                fd = _open(check, current, name, os.O_PATH | os.O_NOFOLLOW)
                if (_mount_id(fd) != _mount_id(current)
                        or directory + list(archive_worker._stamp(os.fstat(fd))) != expected):
                    raise OSError('opaque copy changed')
        return True

    with ExitStack() as stack:
        fd = open_source(stack)
        source_mount = _mount_id(fd)
        policy = policy or CopySlice(archive_root)
        if policy.hashed < source.size:
            src = _open(stack, None, f'/proc/self/fd/{fd}', os.O_RDONLY)
            _stream_original(src, None, source.size, policy)
        revision = hashlib.sha256(os.fsencode(key) + policy.digest.digest()).hexdigest()
        output = os.path.join(archive_root, '.opaque', revision, name)
        root = _directory(stack, archive_root, create=True)
        target = _output_directory(stack, root, revision, namespace='.opaque', create=True)
        identity = [os.fstat(target).st_ino, _mount_id(target)]
        evidence = _preserve_one(stack, target, name, fd, source, archive_root,
                                 before_publish=check_paths, policy=policy)
        os.fsync(target)

    def still_verified():
        return check_paths(evidence)

    still_verified()
    return output, still_verified
