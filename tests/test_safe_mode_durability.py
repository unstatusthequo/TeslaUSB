"""A visible rename does not prove directory durability."""
import errno
import os
import stat
from uuid import uuid4

import pytest

from helpers import safe_mode as safe


@pytest.mark.parametrize("stable", [False, True])
def test_same_boot_retries_directory_sync(tmp_path, monkeypatch, stable):
    boot = str(uuid4())
    path = tmp_path / "state.json"
    monkeypatch.setattr(safe, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(safe, "STATE_FILE", str(path))
    monkeypatch.setattr(safe, "_boot_id", lambda: boot)
    safe._write_state(dict(boot_id=boot if stable else str(uuid4()), first_ts=safe.time.time(),
                           count=safe.MAX_BOOTS, stable=False))
    action = safe.mark_stable if stable else safe.check_and_increment
    sync = os.fsync
    attempts = []

    def unreliable(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            attempts.append(fd)
            if len(attempts) < 3:
                raise OSError(errno.EIO, "directory sync")
        sync(fd)

    monkeypatch.setattr(os, "fsync", unreliable)
    with pytest.raises(OSError, match="directory sync"):
        action()
    published = path.stat()
    assert safe._read_state()["stable"] is stable
    with pytest.raises(OSError, match="directory sync"):
        action()
    action()
    assert len(attempts) == 3
    assert safe.check_and_increment() is True
    assert os.path.samestat(path.stat(), published)
    assert path.stat().st_mtime_ns == published.st_mtime_ns
    monkeypatch.setattr(safe, "_boot_id", lambda: str(uuid4()))
    attempts.clear()
    safe.mark_stable()
    assert not attempts
    assert safe._read_state()["boot_id"] == boot
