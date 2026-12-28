"""Coordinate runtime settings updates and keep the prior validated YAML."""
from collections.abc import Callable
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import tempfile
import threading

import yaml

from config import CONFIG_YAML
from helpers.config_yaml import load_config_yaml


config_update_lock = threading.Lock()


@contextmanager
def config_transaction(path, lock_fd=None):
    # The YAML inode changes on publication. Its directory is the USB mode lock.
    path = Path(path)
    lock = path.with_name(f'.{path.name}.lock')
    with config_update_lock:
        # An upgrade passes its open file description across exec to keep the
        # same flock through code replacement, settings publication and recovery.
        fd = (os.dup(lock_fd) if lock_fd is not None else
              os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600))
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not os.path.samestat(info, lock.lstat())):
                raise OSError('Unsafe configuration lock')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def sync_directory(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validated(raw):
    data = load_config_yaml(raw)
    if not isinstance(data, dict) or yaml.safe_load(raw) != data:
        raise ValueError("Expected a settings mapping readable by both YAML readers")
    return data


def verify_published(path, expected):
    path = Path(path)
    if _validated(path.read_bytes()) != expected:
        raise ValueError("Published settings differ from the requested values")
    sync_directory(path.parent)


def _publish(path, raw, expected, owner=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.settings-', delete=False) as temp:
        try:
            temp.write(raw)
            temp.flush()
            if _validated(Path(temp.name).read_bytes()) != expected:
                raise ValueError("Incomplete settings file")
            if owner:
                staged = os.fstat(temp.fileno())
                if (staged.st_uid, staged.st_gid) != (owner.st_uid, owner.st_gid):
                    os.fchown(temp.fileno(), owner.st_uid, owner.st_gid)
                os.fchmod(temp.fileno(), stat.S_IMODE(owner.st_mode) & 0o666)
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    verify_published(path, expected)


def publish_config(path, cfg):
    """Call under config_transaction, including the read that produced cfg."""
    path = Path(path)
    old = path.read_bytes()
    original = _validated(old)
    raw = yaml.safe_dump(cfg, default_flow_style=False, sort_keys=False).encode()
    if _validated(raw) != cfg:
        raise ValueError("Settings changed during serialization")
    if old == raw:
        verify_published(path, cfg)
        return
    _publish(path.with_suffix(path.suffix + '.previous'), old, original)
    _publish(path, raw, cfg, path.stat())


def update_config_yaml(updates: dict | Callable[[dict], dict], *, lock_fd=None) -> None:
    """Apply dotted keys or compute a patch while holding the writer lock."""
    with config_transaction(CONFIG_YAML, lock_fd):
        cfg = _validated(Path(CONFIG_YAML).read_bytes())
        if callable(updates):
            updates = updates(cfg)
        for key, value in updates.items():
            keys = key.split('.')
            section = cfg
            for part in keys[:-1]:
                section = section.setdefault(part, {})
            section[keys[-1]] = value
        publish_config(CONFIG_YAML, cfg)
