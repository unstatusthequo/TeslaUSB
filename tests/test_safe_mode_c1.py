"""C1 follow-up: completion is the commit marker, not a visible flag."""
import errno
import os
import stat
import threading

import pytest

from helpers import safe_mode as safe
from test_safe_mode import run


def next_boot(run, seconds=240):
    return (*run(3, seconds), safe._read_state()["count"])


def test_failed_revert_after_late_check_keeps_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    original = os.fsync
    real_write = safe._write_state
    seen = []

    def late_then_full(fd):
        original(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return
        state = safe._read_state()
        seen.append((state.get("stable"), state.get("complete")))
        if (state.get("stable"), state.get("complete")) == (True, True) and len(seen) == 2:
            safe._boot_seconds = lambda: 150.0

            def no_space(state_to_write):
                if not state_to_write.get("complete"):
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_write(state_to_write)

            safe._write_state = no_space

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", late_then_full)
        try:
            run(2, 200, f"stable {activation}")
        except OSError:
            pass
        finally:
            safe._write_state = real_write
    assert next_boot(run) == (2, True, 3)


def test_retry_at_exactly_150_after_failed_final_sync(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync
    directory_syncs = []

    def interrupt_second(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_syncs.append(fd)
            if len(directory_syncs) == 2:
                raise OSError("directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_second)
        with pytest.raises(OSError, match="directory sync interrupted"):
            run(2, 200, f"stable {activation}")
    # Boot 2 started at wall 60, so wall 210 is boot second 150.
    assert run(2, 210, f"stable {activation}") == (1, False)
    assert next_boot(run) == (2, True, 3)


def test_exit_immediately_after_complete_replace_keeps_recovery(run, monkeypatch):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    real_replace = os.replace

    def exit_after_complete(src, dst):
        real_replace(src, dst)
        state = safe._read_state()
        if state and state.get("complete") and state.get("stable"):
            raise SystemExit("exited after replace")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", exit_after_complete)
        with pytest.raises(SystemExit, match="exited after replace"):
            run(2, 200, f"stable {activation}")
    assert next_boot(run) == (2, True, 3)


def test_timely_callback_and_legacy_record_still_resolve(run):
    from pathlib import Path

    assert run(1, 0) == (0, False)
    activation = run.arm(1, 40)
    assert run(1, 135, f"stable {activation}") == (0, False)
    assert run(2, 240) == (0, False)
    Path(safe.STATE_FILE).write_text(
        '{"boot_id": "00000000-0000-0000-0000-000000000002",'
        ' "count": 2, "first_ts": 1700000000, "stable": true}'
    )
    assert run(3, 300) == (0, False)
    assert safe._read_state()["count"] == 1


def test_drop_during_primary_write_cannot_restore_the_old_generation(run, monkeypatch):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    started = threading.Event()
    finished = threading.Event()
    real_write = safe._write_state
    worker = None

    def racing_write(state):
        nonlocal worker
        if state.get("stable") and not state.get("complete") and worker is None:
            started.set()
            worker = threading.Thread(target=rebind)
            worker.start()
            finished.wait(0.2)
        real_write(state)

    def rebind():
        run.usb["bound"] = False
        safe.drop()
        run.usb["bound"] = True
        finished.set()

    monkeypatch.setattr(safe, "_write_state", racing_write)
    run(2, 200, f"stable {activation}")
    assert worker is not None
    worker.join(2)
    assert finished.is_set()
    assert safe._read_state()["bound"] is False
    assert run(2, 201, f"stable {activation}") == (1, False)


def test_failed_drop_then_rebind_starts_a_new_generation(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    old = run.arm(2, 100)
    # The unbind bookkeeping failed, so the record still says bound.
    assert safe._read_state()["bound"] is True
    run.usb["bound"] = False
    run.usb["bound"] = True
    new = run.arm(2, 110)
    assert new != old
    assert run(2, 205, f"stable {old}") == (1, False)
    assert next_boot(run) == (2, True, 3)


def test_arm_write_delay_does_not_shorten_the_wait(run, monkeypatch, tmp_path):
    assert run(1, 0) == (0, False)
    original = os.fsync
    delayed = []

    def slow_directory(fd):
        original(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not delayed:
            delayed.append(True)
            safe._boot_seconds = lambda: 43.0

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", slow_directory)
        activation = run.arm(1, 40)
    assert safe._read_state()["armed_boot_s"] == 43.0
    assert run(1, 135, f"stable {activation}") == (1, False)
    assert run(1, 138, f"stable {activation}") == (0, False)


def test_negative_primary_time_does_not_clear_recovery(run):
    from pathlib import Path
    import json

    assert run(1, 0) == run(2, 60) == (0, False)
    state = safe._read_state()
    state.update(
        stable=True, complete=True, stable_kind="primary",
        stable_activation=1, stable_boot_s=-1, activation=1, bound=True,
    )
    Path(safe.STATE_FILE).write_text(json.dumps(state))
    Path(safe.STATE_DIR, "boot_commit").write_text(json.dumps({
        "boot_id": state["boot_id"], "kind": "primary",
        "activation": 1, "stable_boot_s": -1,
    }))
    assert next_boot(run) == (2, True, 3)


def test_arm_timeout_after_bind_still_reports_rebind_success(monkeypatch, tmp_path):
    import subprocess
    from services import partition_mount_service as mounts

    monkeypatch.setattr(mounts, "GADGET_DIR", str(tmp_path))
    monkeypatch.setattr(mounts.time, "sleep", lambda *_: None)
    monkeypatch.setattr(mounts, "_restore_lun_backing", lambda *args, **kwargs: True)
    udc = tmp_path / "UDC"
    udc.write_text("controller")

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "sh":
            if "class/udc" in cmd[-1]:
                return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
            return subprocess.CompletedProcess(cmd, 0, f"{udc}\n", "")
        if isinstance(cmd, list) and any(str(part).endswith("safe_mode.py") for part in cmd):
            if "arm" in cmd:
                raise subprocess.TimeoutExpired(cmd, 5)
            return subprocess.CompletedProcess(cmd, 0, "1\n", "")
        if isinstance(cmd, list) and cmd[:1] == ["cat"]:
            return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mounts.subprocess, "run", fake_run)
    ok, message = mounts.rebind_usb_gadget(delay_seconds=0)
    assert ok, message


def test_commit_sync_failure_on_retry_keeps_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync
    directory_syncs = []

    def fail_second_state_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_syncs.append("state")
            if len(directory_syncs) == 2:
                raise OSError("directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_second_state_sync)
        with pytest.raises(OSError, match="directory sync interrupted"):
            run(2, 200, f"stable {activation}")

    def fail_commit_sync(fd):
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and (tmp_path / "boot_commit").exists()
        ):
            raise OSError("commit directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_commit_sync)
        try:
            run(2, 180, f"stable {activation}")
        except OSError:
            pass
    assert next_boot(run) == (2, True, 3)


def test_fresh_commit_directory_sync_failure_keeps_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync

    def fail_commit_sync(fd):
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and (tmp_path / "boot_commit").exists()
        ):
            raise OSError("commit directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_commit_sync)
        with pytest.raises(OSError, match="commit directory sync interrupted"):
            run(2, 200, f"stable {activation}")
    assert next_boot(run) == (2, True, 3)


def test_crossing_150_at_commit_sync_keeps_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    original = os.fsync
    crossed = []

    def late_commit_sync(fd):
        original(fd)
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and (tmp_path / "boot_commit").exists()
            and not crossed
        ):
            crossed.append(True)
            safe._boot_seconds = lambda: 150.0

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", late_commit_sync)
        run(2, 200, f"stable {activation}")
    assert crossed
    assert next_boot(run) == (2, True, 3)


def test_rebind_with_failed_drop_and_arm_cancels_pending_timer(monkeypatch, tmp_path):
    import subprocess
    from services import partition_mount_service as mounts

    monkeypatch.setattr(mounts, "GADGET_DIR", str(tmp_path))
    monkeypatch.setattr(mounts.time, "sleep", lambda *_: None)
    monkeypatch.setattr(mounts, "_restore_lun_backing", lambda *args, **kwargs: True)
    udc = tmp_path / "UDC"
    udc.write_text("controller")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd) if isinstance(cmd, list) else [cmd])
        if isinstance(cmd, list) and cmd and cmd[0] == "sh":
            if "class/udc" in cmd[-1]:
                return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
            return subprocess.CompletedProcess(cmd, 0, f"{udc}\n", "")
        if isinstance(cmd, list) and any(str(part).endswith("safe_mode.py") for part in cmd):
            if "drop" in cmd or "arm" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "bookkeeping failed")
            return subprocess.CompletedProcess(cmd, 0, "1\n", "")
        if isinstance(cmd, list) and cmd[:1] == ["cat"]:
            return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
        if isinstance(cmd, list) and cmd and cmd[0] == "sudo":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mounts.subprocess, "run", fake_run)
    ok, message = mounts.rebind_usb_gadget(delay_seconds=0)
    assert ok, message

    def index(predicate):
        for position, cmd in enumerate(calls):
            if predicate(cmd):
                return position
        return None

    stop_at = index(lambda cmd: cmd[:2] == ["systemctl", "stop"] or (
        len(cmd) > 2 and cmd[0] == "systemctl" and "stop" in cmd
    ))
    reset_at = index(lambda cmd: cmd[:2] == ["systemctl", "reset-failed"] or (
        cmd and cmd[0] == "systemctl" and "reset-failed" in cmd
    ))
    unbind_at = index(lambda cmd: cmd and cmd[0] == "sudo" and any(
        isinstance(part, str) and 'echo ""' in part for part in cmd
    ))
    assert stop_at is not None and reset_at is not None and unbind_at is not None
    assert stop_at < unbind_at and reset_at < unbind_at
    assert not any(cmd and cmd[0] == "systemd-run" for cmd in calls)


def test_old_callback_after_drop_returns_failure(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    run.drop(1, 50)
    run.usb["bound"] = True
    assert run(1, 140, f"stable {generation}") == (1, False)


def test_bare_stable_does_not_release_recovery(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    assert run(2, 200, "stable") == (1, False)
    assert next_boot(run) == (2, True, 3)
