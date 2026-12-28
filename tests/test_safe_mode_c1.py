"""C1 follow-up: completion is the commit marker, not a visible flag."""
import os
import stat
import threading
from pathlib import Path

import pytest

from helpers import safe_mode as safe
from test_safe_mode import finish_primary, run


def next_boot(run, seconds=240):
    return (*run(3, seconds), safe._read_state()["count"])


def test_failed_revert_after_late_check_keeps_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    original = os.fsync
    seen = []

    def late_then_full(fd):
        original(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return
        state = safe._read_state()
        seen.append(state.get("primary_activation"))
        if state.get("primary_activation") == activation and not seen[1:]:
            safe._boot_seconds = lambda: 150.0

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", late_then_full)
        assert run(2, 200, f"stable {activation}") == (1, False)
    assert not (tmp_path / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


def test_retry_at_exactly_150_after_failed_final_sync(run, monkeypatch):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync

    def interrupt_record(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt_record)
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
        if state and state.get("primary_activation") == activation:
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
    assert finish_primary(run, 1, 135, activation) == (0, False)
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
        if state.get("primary_activation") == activation and worker is None:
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
    new = run.arm(2, 110)
    assert new != old
    assert run(2, 205, f"stable {old}") == (1, False)
    assert next_boot(run) == (2, True, 3)


def test_arm_write_delay_is_absorbed_into_the_wait(run, monkeypatch, tmp_path):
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
    assert safe._read_state()["armed_boot_s"] == 40.0
    assert run(1, 134, f"stable {activation}") == (1, False)
    assert finish_primary(run, 1, 135, activation) == (0, False)


def test_negative_primary_time_does_not_clear_recovery(run):
    from pathlib import Path
    import json

    assert run(1, 0) == run(2, 60) == (0, False)
    state = safe._read_state()
    state.update(
        primary_activation=1, activation=1, bound=True, armed_boot_s=40.0,
    )
    Path(safe.STATE_FILE).write_text(json.dumps(state))
    Path(safe.STATE_DIR, "boot_commit").write_text(json.dumps({
        "boot_id": state["boot_id"], "kind": "primary",
        "activation": 1, "observed_boot_s": -1,
    }))
    assert next_boot(run) == (2, True, 3)


def rebind_with(monkeypatch, tmp_path, helper, sleep=None, *, fail_rebind=False, euid=0):
    import subprocess
    from services import partition_mount_service as mounts

    monkeypatch.setattr(mounts.os, "geteuid", lambda: euid)
    gadget = tmp_path / "gadget"
    gadget.mkdir(exist_ok=True)
    monkeypatch.setattr(mounts, "GADGET_DIR", str(gadget))
    monkeypatch.setattr(mounts, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(mounts.time, "sleep", sleep or (lambda *_: None))
    monkeypatch.setattr(mounts, "_restore_lun_backing", lambda *args, **kwargs: True)
    udc = gadget / "UDC"
    udc.write_text("controller")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd) if isinstance(cmd, list) else [cmd])
        if isinstance(cmd, list) and any(str(part).endswith("safe_mode.py") for part in cmd):
            return helper(cmd)
        if cmd[:3] == ["sudo", "-n", "sh"]:
            return subprocess.CompletedProcess(cmd, 1, "", "shell command not permitted")
        if isinstance(cmd, list) and cmd and cmd[0] == "sh":
            text = " ".join(str(part) for part in cmd)
            if fail_rebind and 'echo "controller"' in text:
                return subprocess.CompletedProcess(cmd, 1, "", "device unavailable")
            if "class/udc" in text:
                return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
            if "usb_gadget" in text and "UDC" in text and "echo" not in text:
                return subprocess.CompletedProcess(cmd, 0, f"{udc}\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if isinstance(cmd, list) and cmd[:1] == ["cat"]:
            return subprocess.CompletedProcess(cmd, 0, "controller\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mounts.subprocess, "run", fake_run)
    return mounts.rebind_usb_gadget(delay_seconds=0), calls


def _dispatch_helper(monkeypatch, clock):
    import subprocess
    import sys

    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: clock.get("timer", True), raising=False)
    monkeypatch.setattr(safe.os, "geteuid", lambda: 0)

    def helper(cmd):
        args = cmd[cmd.index(next(part for part in cmd if str(part).endswith("safe_mode.py"))) + 1:]
        monkeypatch.setattr(sys, "argv", ["safe_mode.py", *[str(part) for part in args]])
        return subprocess.CompletedProcess(cmd, safe.main(), "", "")

    return helper


def test_rebind_at_54s_keeps_the_pending_generation(run, monkeypatch, tmp_path):
    from services import partition_mount_service as mounts

    clock = {"now": 10.0, "timer": True}
    helper = _dispatch_helper(monkeypatch, clock)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    clock["now"] = 54.0
    (ok, message), calls = rebind_with(
        monkeypatch, tmp_path, helper,
        sleep=lambda *_: clock.__setitem__("now", clock["now"] + 3),
    )
    assert ok, message
    assert safe._read_state()["activation"] == generation
    assert safe._read_state()["bound"] is True
    assert not any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )
    clock["now"] = 105.0
    assert finish_primary(run, 1, 105, generation) == (0, False)
    assert next_boot(run) == (0, False, 1)


def test_post_commit_rebind_at_120s_unbinds(run, monkeypatch, tmp_path):
    clock = {"now": 10.0, "timer": False}
    helper = _dispatch_helper(monkeypatch, clock)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    assert finish_primary(run, 1, 105, generation) == (0, False)
    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    clock["now"] = 120.0
    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert ok, message
    assert message == "USB gadget rebound successfully"
    assert any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )


def test_late_rebind_skips_unbind_during_the_primary_window(monkeypatch, tmp_path):
    from services import partition_mount_service as mounts

    import subprocess

    def helper(cmd):
        return subprocess.CompletedProcess(cmd, 3, "", "")

    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert ok, message
    assert message == mounts.RebindNotice.DEFERRED
    assert any("--unless-pending" in cmd for cmd in calls)
    assert not any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )


@pytest.mark.parametrize("start, deferred", [(24.9, False), (25.0, True)])
def test_rebind_deferral_starts_at_25s(run, monkeypatch, tmp_path, start, deferred):
    clock = {"now": 10.0, "timer": True}
    helper = _dispatch_helper(monkeypatch, clock)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    clock["now"] = start
    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert ok, message
    unbound = any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )
    if deferred:
        from services import partition_mount_service as mounts
        assert message == mounts.RebindNotice.DEFERRED
        assert not unbound
        assert safe._read_state()["activation"] == generation
        assert safe._read_state()["bound"] is True
    else:
        assert unbound
        assert safe._read_state()["activation"] != generation


def test_slow_rebind_at_24_9_can_miss_the_cutoff(run, monkeypatch, tmp_path):
    clock = {"now": 10.0, "timer": True}
    helper = _dispatch_helper(monkeypatch, clock)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    monkeypatch.setattr(safe, "_boot_seconds", lambda: clock["now"])
    clock["now"] = 24.9

    def slow(_seconds):
        clock["now"] = 46.0

    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper, sleep=slow)
    assert ok, message
    assert any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )
    assert safe._read_state()["bound"] is False
    assert finish_primary(run, 1, 141, generation)[0] == 1


def test_early_rebind_still_deactivates(monkeypatch, tmp_path):
    import subprocess

    def helper(cmd):
        return subprocess.CompletedProcess(cmd, 0, "1\n", "")

    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert ok, message
    teardown = next(i for i, cmd in enumerate(calls) if "deactivate" in cmd)
    writes = [i for i, cmd in enumerate(calls)
              if any("echo " in str(arg) and "/UDC" in str(arg) for arg in cmd)]
    activate = next(i for i, cmd in enumerate(calls) if "activate" in cmd)
    assert len(writes) == 2
    assert teardown < writes[0] < writes[1] < activate


@pytest.mark.parametrize("timeout", [True, False])
def test_arm_failure_after_bind_reports_reconnect_and_warning(monkeypatch, tmp_path, timeout):
    import subprocess

    def helper(cmd):
        if "activate" in cmd:
            if timeout:
                raise subprocess.TimeoutExpired(cmd, 5)
            return subprocess.CompletedProcess(cmd, 1, "", "arm refused")
        return subprocess.CompletedProcess(cmd, 0, "1\n", "")

    from services import lock_chime_service, mode_service, partition_mount_service as mounts, wrap_service

    result, _ = rebind_with(monkeypatch, tmp_path, helper)
    assert result[0] and "stability" in result[1]
    monkeypatch.setattr(mounts, "rebind_usb_gadget", lambda **kwargs: result)
    assert wrap_service.safe_rebind_usb_gadget() == result[1]
    monkeypatch.setattr(mode_service, "current_mode", lambda: "present")
    monkeypatch.setattr(mounts, "quick_edit_part2", lambda *a, **kw: (True, "Saved"))
    ok, msg = lock_chime_service.set_active_chime("test.wav", None)
    assert ok and result[1] in msg


def test_commit_refuses_when_sync_crosses_150(run, monkeypatch):
    assert run(1, 0) == (0, False)
    activation = run.arm(1, 40)
    assert run(1, 140, f"stable {activation}") == (0, False)

    def sync_then_late():
        safe._boot_seconds = lambda: 150.0

    monkeypatch.setattr(safe, "_sync_published_state", sync_then_late)
    assert run(1, 140, f"commit {activation}") == (1, False)


@pytest.mark.parametrize("state_failure", [False, True])
def test_commit_sync_at_deadline_cannot_resolve_boot(run, monkeypatch, tmp_path, state_failure):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    assert run(2, 200, f"stable {activation}") == (0, False)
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
        if state_failure:
            def fail_revoke(state):
                raise OSError("state storage unavailable")
            patch.setattr(safe, "_write_state", fail_revoke)
        patch.setattr(os, "fsync", late_commit_sync)
        assert run(2, 200, f"commit {activation}")[0] != 0
    assert crossed
    assert not (tmp_path / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


@pytest.mark.parametrize("fault", ["deadline", "read-only", "directory-sync"])
def test_failed_marker_removal_cannot_resolve_boot(run, monkeypatch, tmp_path, fault):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 100)
    assert run(2, 200, f"stable {generation}") == (0, False)
    marker = tmp_path / "boot_commit"
    sync, unlink = os.fsync, os.unlink
    injected = []

    def fail_after_rename(fd):
        sync(fd)
        if not injected and marker.exists() and stat.S_ISDIR(os.fstat(fd).st_mode):
            injected.append(fault)
            if fault == "deadline":
                safe._boot_seconds = lambda: 150.0
            elif fault == "read-only":
                run.usb["camera_ro"].write_text("1")
            else:
                raise OSError("marker directory sync failed")

    def refuse_marker(path):
        if Path(path) == marker:
            raise OSError("marker unlink failed")
        unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_after_rename)
        patch.setattr(os, "unlink", refuse_marker)
        with pytest.raises(OSError, match="marker unlink failed"):
            run(2, 200, f"commit {generation}")
    assert injected == [fault] and marker.exists()
    assert next_boot(run) == (2, True, 3)


def test_rebind_with_failed_drop_preserves_pending_timer(monkeypatch, tmp_path):
    import subprocess

    def helper(cmd):
        if "deactivate" in cmd or "activate" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "bookkeeping failed")
        return subprocess.CompletedProcess(cmd, 0, "1\n", "")

    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert not ok
    assert any("deactivate" in cmd for cmd in calls)
    assert not any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )


def test_old_callback_after_drop_returns_failure(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    run.drop(1, 50)
    run.usb["bound"] = True
    assert run(1, 140, f"stable {generation}") == (1, False)


def test_computed_lun_paths_stay_off_the_camera_lun():
    root = Path(__file__).resolve().parents[1]
    hits = []
    for path in root.rglob("*"):
        if path.suffix not in {".py", ".sh"} or "tests" in path.parts:
            continue
        text = path.read_text(errors="ignore")
        if (
            "lun.{" in text or "lun.%" in text or '"lun." +' in text or "'lun.' +" in text
            or "lun.$" in text or "lun.${" in text or "lun.*" in text
        ):
            hits.append(str(path.relative_to(root)))
    assert sorted(hits) == [
        "scripts/edit_usb.sh",
        "scripts/present_usb.sh",
        "scripts/web/services/partition_mount_service.py",
    ]
    source = (root / "scripts/web/services/partition_mount_service.py").read_text()
    assert "lun.{lun_number}/file" in source
    assert "lun_number=0" not in source
    assert "_restore_lun_backing(" in source
    for script in ("scripts/edit_usb.sh", "scripts/present_usb.sh"):
        text = (root / script).read_text()
        assert "lun.*" in text
        assert "lun.$" not in text
        assert "lun.${" not in text


def test_gadget_udc_path_matches_present_usb(tmp_path, monkeypatch):
    import re
    from pathlib import Path

    present = Path(__file__).resolve().parents[1] / "scripts/present_usb.sh"
    gadget = re.search(r'^CONFIGFS_GADGET="([^"]+)"', present.read_text(), re.M).group(1)
    assert safe.UDC_FILE == f"{gadget}/UDC"
    assert Path(safe.UDC_FILE).parent == Path(gadget)
    root = tmp_path / "usb_gadget"
    other = root / "other"
    other.mkdir(parents=True)
    (other / "UDC").write_text("controller\n")
    monkeypatch.setattr(safe, "UDC_FILE", str(tmp_path / "teslausb" / "UDC"))
    assert safe._udc_path() == safe.UDC_FILE
    assert safe._usb_bound() is False


def test_poison_blocks_mark_and_commit(run, tmp_path, monkeypatch):
    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    assert run(1, 0) == (0, False)
    activation = run.arm(1, 10)
    poison.write_text('{"boot_id": "%s", "reason": "boot retry"}\n' % safe._boot_id())
    assert run(1, 120, f"stable {activation}") == (1, False)
    assert run(1, 120, f"commit {activation}") == (1, False)
    assert run(1, 660, "fallback") == (1, False)
    assert not (tmp_path / "boot_commit").exists()


def test_poison_for_another_boot_is_ignored(run, tmp_path, monkeypatch):
    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    assert run(1, 0) == (0, False)
    activation = run.arm(1, 10)
    poison.write_text('{"boot_id": "00000000-0000-0000-0000-000000000000", "reason": "old"}\n')
    assert finish_primary(run, 1, 120, activation) == (0, False)


def test_bare_stable_does_not_release_recovery(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    assert run(2, 200, "stable") == (1, False)
    assert next_boot(run) == (2, True, 3)


def test_bare_stable_after_600s_is_fallback(run, tmp_path):
    import json

    assert run(1, 0) == run(2, 60) == (0, False)
    assert run(2, 660, "stable") == (0, False)
    marker = json.loads((tmp_path / "boot_commit").read_text())
    assert marker["kind"] == "fallback"
    assert safe._read_state().get("primary_activation") is None
    assert next_boot(run) == (0, False, 1)


def test_lost_marker_leads_to_recovery(run, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    assert finish_primary(run, 2, 200, activation) == (0, False)
    (tmp_path / "boot_commit").unlink()
    assert next_boot(run) == (2, True, 3)


def test_commit_refused_when_now_ge_150(run, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    assert run(2, 200, f"stable {activation}") == (0, False)
    assert run(2, 210, f"commit {activation}") == (1, False)
    assert not (tmp_path / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


def test_helper_failure_means_no_commit(run, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    assert run(2, 150, f"commit {activation}") == (1, False)
    assert not (tmp_path / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


def test_nonfinite_armed_boot_s_is_rejected(run):
    from pathlib import Path
    import json

    assert run(1, 0) == (0, False)
    state = safe._read_state()
    state["armed_boot_s"] = float("inf")
    Path(safe.STATE_FILE).write_text(json.dumps(state))
    kept = safe._read_state()
    assert kept is not None
    assert kept["count"] == 1
    assert kept.get("unresolved") is True


def test_corrupt_armed_boot_s_keeps_the_unresolved_streak(run):
    from pathlib import Path
    import json

    assert run(1, 0) == run(2, 60) == (0, False)
    state = safe._read_state()
    assert state["count"] == 2
    state["armed_boot_s"] = "nope"
    Path(safe.STATE_FILE).write_text(json.dumps(state))
    assert next_boot(run) == (2, True, 3)


def test_fallback_before_600s_does_not_release_recovery(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    assert run(2, 200, "fallback")[0] == 1
    assert not (Path(safe.STATE_DIR) / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


@pytest.mark.parametrize("finish_ms", [140000, 149999, 150000, 150001])
def test_completion_sync(run, monkeypatch, tmp_path, finish_ms):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    original = os.fsync
    delayed = []

    def finish(fd):
        original(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
        state = safe._read_state()
        if state.get("primary_activation") == activation and not delayed:
            safe._boot_seconds = lambda: finish_ms / 1000
            delayed.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", finish)
        result = run(2, 195, f"stable {activation}")
        if result[0] == 0:
            result = run(2, 195, f"commit {activation}")
    outcome = (*run(3, 240), safe._read_state()["count"])
    assert delayed, "no directory sync of completed record observed"
    if finish_ms < 150000:
        assert result == (0, False) and outcome == (0, False, 1)
    else:
        assert outcome == (2, True, 3), "late final sync suppressed recovery"


@pytest.mark.parametrize("which", [1, 2])
def test_directory_sync_interruption(run, monkeypatch, tmp_path, which):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync
    if which == 1:
        def interrupt(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("directory sync interrupted")
            sync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", interrupt)
            with pytest.raises(OSError, match="directory sync interrupted"):
                run(2, 200, f"stable {activation}")
    else:
        assert run(2, 200, f"stable {activation}") == (0, False)

        def interrupt_commit(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and (tmp_path / "boot_commit").exists():
                raise OSError("directory sync interrupted")
            sync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", interrupt_commit)
            with pytest.raises(OSError, match="directory sync interrupted"):
                run(2, 200, f"commit {activation}")
        (tmp_path / "boot_commit").unlink(missing_ok=True)
    outcome = (*run(3, 240), safe._read_state()["count"])
    assert outcome == (2, True, 3), "interrupted publication suppressed recovery"


def _resolve_second_boot(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    assert finish_primary(run, 2, 200, activation) == (0, False)
    assert safe._read_state()["count"] == 2


def test_clear_sync_failure_retry_keeps_count(run, monkeypatch, tmp_path):
    import json

    _resolve_second_boot(run)
    previous = json.loads((tmp_path / "boot_count").read_text())["boot_id"]
    sync = os.fsync

    def fail_clear(fd):
        state = json.loads((tmp_path / "boot_count").read_text())
        if (
            stat.S_ISDIR(os.fstat(fd).st_mode)
            and not (tmp_path / "boot_commit").exists()
            and state["boot_id"] != previous
        ):
            raise OSError("clear directory sync interrupted")
        sync(fd)

    failed = []
    original_fail = fail_clear

    def record_fail(fd):
        try:
            original_fail(fd)
        except OSError:
            failed.append(True)
            raise

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", record_fail)
        assert run(3, 240) == (0, False)
    assert failed
    assert safe._read_state()["count"] == 1
    assert run(3, 241) == (0, False)
    assert safe._read_state()["count"] == 1


def test_exit_between_state_write_and_marker_unlink_does_not_overcount(run, monkeypatch):
    _resolve_second_boot(run)
    real_write = safe._write_state

    def exit_after_write(state):
        real_write(state)
        if state.get("count") == 1 and state.get("activation") == 0:
            raise SystemExit("exited after state write")

    with monkeypatch.context() as patch:
        patch.setattr(safe, "_write_state", exit_after_write)
        with pytest.raises(SystemExit, match="exited after state write"):
            run(3, 240)
    assert safe._read_state()["count"] == 1
    assert run(4, 300) == (0, False)
    assert safe._read_state()["count"] == 2


def test_poison_during_marker_sync_refuses_credit(run, monkeypatch, tmp_path):
    monkeypatch.setattr(safe, "POISON_FILE", str(tmp_path / "poison"))
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 80)
    assert run(2, 180, f"stable {generation}") == (0, False)
    replace = os.replace

    def poison_before_rename(src, dst):
        if Path(dst) == tmp_path / "boot_commit":
            assert safe.poison_primary("retry")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", poison_before_rename)
    assert run(2, 180, f"commit {generation}")[0] == 1
    assert not (tmp_path / "boot_commit").exists()
    assert next_boot(run) == (2, True, 3)


def test_poison_revokes_existing_marker_and_blocks_activation(run, monkeypatch, tmp_path):
    monkeypatch.setattr(safe, "POISON_FILE", str(tmp_path / "poison"))
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 80)
    assert finish_primary(run, 2, 180, generation) == (0, False)
    assert safe.poison_primary("retry")
    assert not (tmp_path / "boot_commit").exists()
    assert not safe.activate()
    assert next_boot(run) == (2, True, 3)


def test_failed_commit_sync_does_not_release_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 80)
    assert run(2, 180, f"stable {generation}") == (0, False)
    sync = os.fsync

    def interrupt(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and (tmp_path / "boot_commit").exists():
            raise OSError("commit sync")
        sync(fd)

    monkeypatch.setattr(os, "fsync", interrupt)
    with pytest.raises(OSError, match="commit sync"):
        safe.commit_primary(generation)
    assert next_boot(run) == (2, True, 3)


@pytest.mark.parametrize("kind", ["fallback", "primary"])
def test_interrupted_publisher_cannot_overrule_poison(run, monkeypatch, tmp_path, kind):
    poison = tmp_path / "poison"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 80)
    assert run(2, 180, f"stable {generation}") == (0, False)
    assert safe.poison_primary("retry")
    # Simulate a writer already past its check, killed immediately after rename.
    safe._write_token(safe._commit_path(), dict(
        kind=kind, boot_id=safe._boot_id(), activation=generation, observed_boot_s=120,
    ))
    poison.unlink()
    assert next_boot(run) == (2, True, 3)


@pytest.mark.parametrize("field", ["armed_boot_s", "observed_boot_s"])
def test_oversized_timestamp_keeps_recovery(run, tmp_path, field):
    import json
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 80)
    assert finish_primary(run, 2, 180, generation) == (0, False)
    path = tmp_path / ("boot_commit" if field == "observed_boot_s" else "boot_count")
    data = json.loads(path.read_text())
    data[field] = 10**400
    path.write_text(json.dumps(data))
    assert next_boot(run) == (2, True, 3)


def test_web_rebind_refuses_during_shutdown(monkeypatch, tmp_path):
    import fcntl
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        import subprocess
        (ok, message), calls = rebind_with(
            monkeypatch, tmp_path, lambda cmd: subprocess.CompletedProcess(cmd, 0, "", "")
        )
        assert not ok and "session" in message.lower()
        assert not calls
    finally:
        os.close(fd)


def test_failed_fallback_sync_does_not_release_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == (0, False)
    sync = os.fsync

    def fail_directory_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and (tmp_path / "boot_commit").exists():
            raise OSError("fallback sync")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory_sync)
        with pytest.raises(OSError, match="fallback sync"):
            run(1, 600, "fallback")
    assert not safe._resolved(safe._read_state())
    assert run(1, 601, "fallback") == (0, False)
    assert safe._resolved(safe._read_state())


def test_activation_cutoff_includes_camera_reads(run, monkeypatch):
    assert run(1, 0) == (0, False)
    scheduled = []

    def delayed_read():
        monkeypatch.setattr(safe, "_boot_seconds", lambda: 45.0)
        return True

    monkeypatch.setattr(safe, "_camera_backed", delayed_read)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda n, deadline=None: scheduled.append(n) or True)
    assert run(1, 44.9, "activate")[0] == 1
    assert not scheduled and not safe._read_state()["bound"]


@pytest.mark.parametrize("attribute,value", [("camera_ro", "1"), ("camera_file", "")])
def test_boot_retry_observing_lost_writability_revokes_timer(run, monkeypatch, attribute, value):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: True)
    path = run.usb[attribute]
    original = path.read_text()
    path.write_text(value)
    assert run(1, 80, "activate --keep-live")[0] == 1
    path.write_text(original)
    assert run(1, 110, f"stable {generation}")[0] == 1
    assert run(1, 111, f"commit {generation}")[0] == 1


@pytest.mark.parametrize("interruption", ["deadline", "readonly", "poison"])
def test_marker_must_still_be_eligible_before_rename(run, tmp_path, monkeypatch, interruption):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 110, f"stable {generation}")[0] == 0
    sync, replace = os.fsync, os.replace
    published = []

    def interrupt(fd):
        sync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and list(tmp_path.glob("boot_commit.*")):
            if interruption == "deadline":
                monkeypatch.setattr(safe, "_boot_seconds", lambda: 150.0)
            elif interruption == "readonly":
                run.usb["camera_ro"].write_text("1")
            else:
                monkeypatch.setattr(safe, "_poisoned", lambda: True)

    def record(src, dst):
        if Path(dst) == tmp_path / "boot_commit":
            published.append(dst)
        replace(src, dst)

    monkeypatch.setattr(os, "fsync", interrupt)
    monkeypatch.setattr(os, "replace", record)
    assert run(1, 149, f"commit {generation}")[0] == 1
    assert not published
    assert not list(tmp_path.glob("boot_commit.*"))


def test_revocation_out_of_space_still_removes_marker(run, tmp_path, monkeypatch):
    import errno

    poison = tmp_path / "poison"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    _resolve_second_boot(run)
    write = safe._write_token

    def no_space(path, token):
        if Path(path).name == "boot_revoked":
            raise OSError(errno.ENOSPC, "full")
        write(path, token)

    monkeypatch.setattr(safe, "_write_token", no_space)
    assert safe.poison_primary("retry")
    poison.unlink()
    assert next_boot(run) == (2, True, 3)


@pytest.mark.parametrize("bad", ["{", "[]", "{}", '{"boot_id":"invalid"}'])
def test_corrupt_revocation_only_blocks_the_affected_boot(run, tmp_path, bad):
    assert run(1, 0) == (0, False)
    assert finish_primary(run, 1, 110, run.arm(1, 10)) == (0, False)
    (tmp_path / "boot_revoked").write_text(bad)
    assert run(2, 120) == (0, False)
    assert safe._read_state()["count"] == 2
    assert finish_primary(run, 2, 230, run.arm(2, 130)) == (0, False)
    assert next_boot(run) == (0, False, 1)


def test_boot_check_preserves_current_revocation(run, tmp_path):
    import json

    assert run(1, 0) == (0, False)
    token = {"boot_id": "00000000-0000-0000-0000-000000000002"}
    (tmp_path / "boot_revoked").write_text(json.dumps(token))
    assert run(2, 120) == (0, False)
    assert safe._poisoned()


def test_unreadable_revocation_is_preserved(run, tmp_path):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.mkdir()
    assert run(2, 120) == (0, False)
    assert record.is_dir() and safe._poisoned()


@pytest.mark.parametrize("directory", [True, False])
def test_persistent_unreadable_revocation_recovers_after_an_unresolved_boot(
        run, tmp_path, monkeypatch, directory):
    record = tmp_path / "boot_revoked"
    assert run(1, 0) == (0, False)
    if directory:
        record.mkdir()
        (record / "evidence").write_text("keep")
    else:
        record.write_text("keep")
        original = open

        def unreadable(path, *args, **kwargs):
            if path == str(record) and record.exists():
                raise OSError("I/O error")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(safe, "open", unreadable, raising=False)

    assert run(2, 120) == run(2, 121) == (0, False)
    assert safe._read_state()["count"] == 2 and safe._poisoned()
    assert run(3, 650) == (0, False)
    assert safe._read_state()["count"] == 2
    assert finish_primary(run, 3, 760, run.arm(3, 660)) == (0, False)
    assert run(4, 770) == (0, False)
    assert safe._read_state()["count"] == 1
    saved, = tmp_path.glob("boot_revoked.damaged.*")
    assert (saved / "evidence" if directory else saved).read_text() == "keep"


def test_quarantine_defers_to_revocation_writer(run, tmp_path):
    import fcntl

    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.write_text("{")
    with (tmp_path / "boot_revoked.lock").open("w") as writer:
        fcntl.flock(writer, fcntl.LOCK_SH)
        assert run(2, 120) == (0, False)
        assert record.read_text() == "{" and safe._poisoned()
    assert run(3, 650) == (0, False)
    assert not safe._poisoned()


def test_replaced_unreadable_record_needs_its_own_boot(run, tmp_path):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.mkdir()
    assert run(2, 120) == (0, False)
    record.rename(tmp_path / "first")
    record.mkdir()
    assert run(3, 650) == (0, False)
    assert record.is_dir() and safe._poisoned()


def test_nonregular_revocation_is_never_opened(run, tmp_path, monkeypatch):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    os.mkfifo(record)

    def regular_only(path, *args, **kwargs):
        if path == str(record):
            pytest.fail("reading the FIFO would hang boot")
        return open(path, *args, **kwargs)

    monkeypatch.setattr(safe, "open", regular_only, raising=False)
    assert run(2, 120) == (0, False)
    assert safe._poisoned()


def test_failed_quarantine_retries_only_next_boot(run, tmp_path, monkeypatch, capsys):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.write_text("{")
    rename = os.rename

    def full(src, dst):
        if Path(src) == record:
            raise OSError("disk full")
        return rename(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", full)
        assert run(2, 120) == (0, False)
    assert "disk full" in capsys.readouterr().err
    assert run(2, 121) == (0, False)
    assert record.read_text() == "{" and safe._poisoned()
    assert run(3, 650) == (0, False)
    assert not safe._poisoned()


def test_boot_check_cannot_retire_concurrent_revocation(run, tmp_path, monkeypatch):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.write_text("{")
    flag = tmp_path / "poison"
    monkeypatch.setattr(safe, "POISON_FILE", str(flag))
    read = safe._revocation_id
    published = []

    def concurrent():
        result = read()
        if not published and safe._read_state()["boot_id"] == safe._boot_id():
            published.append(safe.poison_primary("retry"))
        return result

    monkeypatch.setattr(safe, "_revocation_id", concurrent)
    assert run(2, 120) == (0, False)
    assert published == [True]
    flag.unlink()
    assert read() == safe._boot_id()


@pytest.mark.parametrize("name", ["boot_commit", "boot_revoked"])
def test_interrupted_token_is_reclaimed_only_on_a_later_boot(run, tmp_path, monkeypatch, name):
    assert run(1, 0) == (0, False)
    path = tmp_path / name
    backup = tmp_path / (name + ".backup")
    backup.write_text("keep")
    # Leave the same on-disk state as a kill immediately before replace.
    with monkeypatch.context() as patch:
        def interrupt(src, dst):
            raise InterruptedError

        patch.setattr(os, "replace", interrupt)
        patch.setattr(os, "unlink", lambda tmp: None)
        with pytest.raises(InterruptedError):
            safe._write_token(str(path), {"boot_id": safe._boot_id()})
    pending, = set(tmp_path.glob(name + ".*")) - {backup}
    assert run(1, 10) == (0, False)
    assert pending.exists()
    assert run(2, 120) == (0, False)
    assert not pending.exists()
    assert backup.read_text() == "keep"
    assert safe._read_state()["count"] == 2


def test_overlapping_revocations_publish_independently(run, tmp_path, monkeypatch):
    assert run(1, 0) == (0, False)
    path = str(tmp_path / "boot_revoked")
    token = {"boot_id": safe._boot_id()}
    replace = os.replace

    def overlap(src, dst):
        monkeypatch.setattr(os, "replace", replace)
        assert safe._write_token(path, token)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", overlap)
    assert safe._write_token(path, token)
    assert safe._revoked(token["boot_id"])


def test_quick_edit_cannot_restore_camera_backing(monkeypatch):
    from services import partition_mount_service as mounts

    def unexpected_command(*args, **kwargs):
        pytest.fail("Quick edit reached a device command for the camera LUN")

    monkeypatch.setattr(mounts.subprocess, "run", unexpected_command)
    assert not mounts._restore_lun_backing("synthetic.img", lun_number=0)


def test_managed_disconnect_inventory():
    """Flag new direct writes for the same continuity checks as existing paths."""
    import ast
    import re

    root = Path(__file__).resolve().parents[1]
    writes = {}
    target = re.compile(r'\bUDC\b|udc_(file|fd)|lun\.0/(ro|file)|\$lun/file')
    write = re.compile(r'\btee\b|>\s*\{udc_file\}|\.write_(text|bytes)\(|>\s*"?\S*/UDC')
    for paths in (root.glob("*"), (root / "scripts").rglob("*"), (root / "templates").rglob("*")):
        for path in paths:
            if path.suffix not in {".py", ".sh", ".service"}:
                continue
            source = path.read_text()
            if not target.search(source):
                continue
            lines = source.splitlines()
            if path.suffix == ".py":
                tree = ast.parse(source)
                for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
                    if not target.search(ast.unparse(call)):
                        continue
                    name = ast.unparse(call.func)
                    if name.endswith(".write"):
                        pytest.fail(f"Check direct gadget write at {path}:{call.lineno}")
                    if name == "open" or name.endswith(".open"):
                        assert not re.search(r"""['"]([wax][bt+]*|r[bt]*\+[bt]*)['"]|O_(WRONLY|RDWR)""",
                                             ast.unparse(call)), (path, call.lineno)
            for i, line in enumerate(lines):
                if not target.search(line) or not write.search(line):
                    continue
                name = str(path.relative_to(root))
                writes[name] = writes.get(name, 0) + 1
                if name == "cleanup.sh":
                    assert "/usb_gadget/pi_usb/UDC" in line
                elif name == "setup_usb.sh":
                    assert '"$other_gadget/UDC"' in line
                    assert '  [ "$gadget_name" = "teslausb" ] && continue' in lines[:i]
                elif path.suffix == ".sh" and 'echo ""' in line:
                    assert "deactivate_usb_stability" in "\n".join(lines[max(0, i - 7):i])
                if path.name == "partition_mount_service.py":
                    rebind = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                                  and n.name == "_rebind_in_session")
                    assert rebind.lineno <= i + 1 <= rebind.end_lineno
                    assert 'note_stability(["deactivate", "--unless-pending"])' in "\n".join(lines[rebind.lineno:i])
    # Shutdown detaches and flushes first. The session tests check that order.
    assert writes == {
        "cleanup.sh": 1,
        "setup_usb.sh": 1,
        "scripts/edit_usb.sh": 3,
        "scripts/present_usb.sh": 5,
        "scripts/web/helpers/session.py": 1,
        "scripts/web/services/partition_mount_service.py": 2,
    }


def test_rebind_notices_format_as_operator_text():
    from services.partition_mount_service import RebindNotice

    for notice in RebindNotice:
        assert str(notice) == f"{notice}" == notice.value


def test_only_shared_refresh_helper_calls_rebind_directly():
    import ast

    web = Path(__file__).resolve().parents[1] / "scripts/web"
    callers = []
    for path in web.rglob("*.py"):
        source = path.read_text()
        if "rebind_usb_gadget" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "rebind_usb_gadget":
                callers.append(str(path.relative_to(web)))
    assert callers == ["services/wrap_service.py"]


@pytest.mark.parametrize("unreadable", [False, True])
def test_damaged_revocation_does_not_block_fallback_forever(
        run, tmp_path, monkeypatch, unreadable):
    import json

    record = tmp_path / "boot_revoked"
    record.write_text("{")
    rename = os.rename

    def refuse_quarantine(src, dst):
        if Path(src) == record:
            raise OSError("cannot quarantine")
        return rename(src, dst)

    def read(path, *args, **kwargs):
        if unreadable and Path(path) == record:
            raise OSError("cannot read revocation")
        return open(path, *args, **kwargs)

    monkeypatch.setattr(safe, "open", read, raising=False)
    monkeypatch.setattr(os, "rename", refuse_quarantine)
    assert run(1, 0) == run(2, 60) == (0, False)
    assert safe._read_state()["count"] == 2
    generation = run.arm(2, 70)
    assert run(2, 170, f"stable {generation}") == (1, False)
    assert run(2, 659, "fallback") == (1, False)
    assert run(2, 660, "fallback") == (0, False)
    assert json.loads((tmp_path / "boot_commit").read_text())["kind"] == "fallback"
    # The next boot's wall clock can roll back on a Pi without an RTC.
    assert run(3, 120) == (0, False)
    assert safe._read_state()["count"] == 1
    assert record.read_text() == "{"


@pytest.mark.parametrize("replace_after_commit", [False, True])
def test_new_unreadable_revocation_still_blocks_fallback(
        run, tmp_path, replace_after_commit):
    assert run(1, 0) == (0, False)
    record = tmp_path / "boot_revoked"
    record.mkdir()
    assert run(2, 60) == (0, False)
    if replace_after_commit:
        assert run(2, 660, "fallback") == (0, False)
    record.rename(tmp_path / "old")
    record.mkdir()
    if not replace_after_commit:
        assert run(2, 660, "fallback") == (1, False)
    assert run(3, 120) == (2, True)


@pytest.mark.parametrize("when", ["before", "after"])
def test_revocation_change_during_fallback_refuses_credit(run, tmp_path, monkeypatch, when):
    record = tmp_path / "boot_revoked"
    record.mkdir()
    assert run(1, 0) == (0, False)
    replace = os.replace

    def race(src, dst):
        assert Path(dst) == tmp_path / "boot_commit"
        if when == "after":
            replace(src, dst)
        record.rename(tmp_path / "old")
        record.mkdir()
        if when == "before":
            replace(src, dst)

    monkeypatch.setattr(os, "replace", race)
    assert run(1, 600, "fallback") == (1, False)
    assert not (tmp_path / "boot_commit").exists()
