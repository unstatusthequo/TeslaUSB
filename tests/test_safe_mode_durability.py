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
    monkeypatch.setattr(safe, "_boot_seconds", lambda: 140.0)
    monkeypatch.setattr(safe, "_usb_bound", lambda: True)
    camera_ro = tmp_path / "lun0_ro"
    camera_ro.write_text("0\n")
    camera_file = tmp_path / "lun0_file"
    camera_file.write_text("/backing.img\n")
    monkeypatch.setattr(
        safe, "_camera_path",
        lambda name: str(camera_ro if name == "ro" else camera_file),
    )
    safe._write_state(safe._fresh_boot_state(
        boot if stable else str(uuid4()), safe.MAX_BOOTS, safe.time.time()
    ))
    if stable:
        safe._write_state(dict(
            safe._read_state(), activation=1, armed_boot_s=40.0, bound=True
        ))
        action = lambda: safe.mark_primary(1)
    else:
        action = safe.check_and_increment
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
    if stable:
        assert safe._read_state()["primary_activation"] == 1
        assert safe._read_state()["stable"] is False
    else:
        assert safe._read_state()["stable"] is False
    with pytest.raises(OSError, match="directory sync"):
        action()
    action()
    assert len(attempts) == 3
    assert safe.check_and_increment() is True
    assert os.path.samestat(path.stat(), published)
    assert path.stat().st_mtime_ns == published.st_mtime_ns
    monkeypatch.setattr(safe, "_boot_id", lambda: str(uuid4()))
    attempts.clear()
    safe.mark_primary(1)
    assert not attempts
    assert safe._read_state()["boot_id"] == boot
