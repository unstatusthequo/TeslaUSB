"""Read-only playback hints. These are never archive integrity checks."""

from contextlib import ExitStack
import os
from pathlib import Path
import stat
import time

import config


def _protection_header(fd, start, end):
    if end - start < 24:
        return False
    flags = os.pread(fd, 4, start)
    size_offset = start + 20
    if flags == b'\x01\0\0\0':
        count = os.pread(fd, 4, size_offset)
        if len(count) != 4:
            return False
        size_offset += 4 + int.from_bytes(count, 'big') * 16
    elif flags != bytes(4):
        return False
    if size_offset + 4 > end:
        return False
    length = os.pread(fd, 4, size_offset)
    return len(length) == 4 and int.from_bytes(length, 'big') == end - size_offset - 4


def _container_state(fd, size, folder):
    offset = 0
    protected = False
    seen = set()
    for _ in range(64):
        header = os.pread(fd, 8, offset)
        kind = header[4:8]
        if offset == 0 and kind != b'ftyp':
            if header.startswith(b'\x1a\x45\xdf\xa3') or (
                header.startswith(b'RIFF') and os.pread(fd, 4, 8) == b'AVI '
            ):
                return 'unsupported'
            return 'possibly_encrypted' if folder == 'EncryptedClips' else 'unreadable'
        if len(header) < 8:
            return 'truncated'
        length = int.from_bytes(header[:4], 'big')
        start = offset + 8
        if length == 1:
            extended = os.pread(fd, 8, start)
            if len(extended) != 8:
                return 'truncated'
            length = int.from_bytes(extended, 'big')
            start += 8
        elif length == 0:
            length = size - offset
        end = offset + length
        if end > size:
            return 'truncated'
        if end < start:
            return 'unreadable'
        if kind == b'ftyp' and end - start < 8:
            return 'unreadable'
        if kind == b'moov' or (kind == b'mdat' and end > start):
            seen.add(kind)
        if kind == b'pssh' and _protection_header(fd, start, end):
            protected = True
        if end == size:
            if len(seen) != 2:
                return 'truncated'
            return 'possibly_encrypted' if protected else 'recognized'
        offset = end
    return 'unreadable'


def clip_state(directory, *parts):
    """Probe an event or flat clip without following links or blocking on FIFOs."""
    directory = Path(directory)
    folder = directory.name
    if '..' in directory.parts or any(p in ('', '.', '..') or '/' in p for p in parts):
        return 'unreadable'
    try:
        with ExitStack() as stack:
            parent = os.open(directory.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent)
            for part in (folder, *parts[:-1]):
                parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return 'unreadable'
            if not info.st_size:
                return 'empty'
            age = config.ARCHIVE_QUEUE_STABLE_WRITE_AGE_SECONDS
            if folder == 'RecentClips':
                age = max(age, config.ARCHIVE_QUEUE_RECENT_CLIPS_STABLE_WRITE_AGE_SECONDS)
            if -5 <= time.time() - info.st_mtime < age:
                return 'writing'
            return _container_state(fd, info.st_size, folder)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'unreadable'
