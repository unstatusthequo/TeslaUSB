"""B1 contract: late primary completion and obsolete same-boot callbacks."""
import os
import stat

import pytest

from pathlib import Path

from helpers import safe_mode as safe
from test_safe_mode import finish_primary, run, unit


def primary_timer_armed():
    post = unit("present_usb_on_boot")["Service"]["ExecStartPost"]
    helper = Path(__file__).resolve().parents[1] / "scripts/web/helpers/safe_mode.py"
    assert "schedule" in post
    assert "--on-active=95s" in helper.read_text()
    return post


@pytest.fixture
def two_unresolved(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    assert safe._read_state()["count"] == 2
    assert not safe._read_state()["stable"]
    return run


def next_boot(run, seconds):
    code, recovery = run(3, seconds)
    return code, recovery, safe._read_state()["count"]


def test_no_callback(two_unresolved):
    primary_timer_armed()
    assert next_boot(two_unresolved, 240) == (2, True, 3)


@pytest.mark.parametrize("finish_ms", [140000, 149999, 150000, 150001])
def test_final_sync(two_unresolved, monkeypatch, tmp_path, finish_ms):
    # Assume activation and arm at +40. Advance only at final directory sync.
    primary_timer_armed()
    generation = two_unresolved.arm(2, 60 + 40)
    real_sync = os.fsync
    completed = []

    def finish_directory(fd):
        real_sync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert os.path.samestat(os.fstat(fd), tmp_path.stat())
            boot_s = finish_ms / 1000
            safe.time.time = lambda: 1700000060 + boot_s
            safe._boot_seconds = lambda: boot_s
            completed.append(finish_ms)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", finish_directory)
        result = two_unresolved(2, 60 + 135, f"stable {generation}")
        if result[0] == 0:
            result = two_unresolved(2, 60 + finish_ms / 1000, f"commit {generation}")
    assert completed
    stable = safe._read_state().get("complete") and safe._read_state()["stable"]
    outcome = next_boot(two_unresolved, 240)
    if finish_ms < 150000:
        assert (result, bool(stable), outcome) == ((0, False), True, (0, False, 1))
    else:
        assert outcome == (2, True, 3), (
            f"late sync at {finish_ms}ms erased recovery: {result=} {stable=} {outcome=}"
        )


def test_stale_same_boot_callback(run):
    # Old arm +30, loss +60, rebind +70, original callback arrives at +126.
    primary_timer_armed()
    assert run(1, 0) == run(2, 160) == (0, False)
    assert safe._read_state()["count"] == 2 and not safe._read_state()["stable"]
    old = run.arm(2, 160 + 30)
    run.drop(2, 160 + 60)
    new = run.arm(2, 160 + 70)
    assert new != old
    result = run(2, 160 + 126, f"stable {old}")
    stable = bool(safe._read_state().get("complete") and safe._read_state()["stable"])
    outcome = next_boot(run, 300)  # reset at +140, before +70 + 95
    assert outcome == (2, True, 3), (
        f"stale callback after only 56s erased recovery: {result=} {stable=} {outcome=}"
    )


@pytest.mark.parametrize("elapsed, expect_stable", [(94.999, False), (95.000, True)])
def test_continuity_boundary(run, elapsed, expect_stable):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 40)
    result = run(2, 60 + 40 + elapsed, f"stable {generation}")
    if result[0] == 0:
        assert run(2, 60 + 40 + elapsed, f"commit {generation}") == (0, False)
    resolved = bool(safe._read_state().get("complete") and safe._read_state()["stable"])
    if expect_stable:
        assert resolved is True
        assert next_boot(run, 240) == (0, False, 1)
    else:
        assert resolved is False
        assert next_boot(run, 240) == (2, True, 3)


def test_late_arm_budget_already_impossible(run):
    # Arm at +55 s cannot finish a 95 s wait strictly before 150 s.
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 55)
    run(2, 60 + 150, f"stable {generation}")
    assert not (safe._read_state().get("complete") and safe._read_state()["stable"])
    assert next_boot(run, 240) == (2, True, 3)


def test_disconnect_during_wait_refuses_primary(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 30)
    run.drop(2, 60 + 60)
    run(2, 60 + 126, f"stable {generation}")
    assert not (safe._read_state().get("complete") and safe._read_state()["stable"])
    assert next_boot(run, 240) == (2, True, 3)


def test_duplicate_callback_is_idempotent(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    assert finish_primary(run, 1, 135, generation) == (0, False)
    first = dict(safe._read_state())
    assert finish_primary(run, 1, 136, generation) == (0, False)
    assert safe._read_state()["complete"] is True
    assert safe._read_state()["count"] == first["count"]
    assert run(2, 240) == (0, False)


def test_interruption_after_publication_does_not_clear_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 100)
    real_sync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert os.path.samestat(os.fstat(fd), tmp_path.stat())
            raise OSError("directory sync interrupted")
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory)
        with pytest.raises(OSError, match="directory sync interrupted"):
            run(2, 200, f"stable {generation}")
    published = safe._read_state()
    assert published["stable"] is True
    assert published.get("complete") is True
    assert next_boot(run, 240) == (2, True, 3)


def test_rebind_after_primary_keeps_next_boot_clear(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    assert finish_primary(run, 1, 135, generation) == (0, False)
    run.drop(1, 200)
    rebound = run.arm(1, 210)
    assert rebound != generation
    assert run(2, 240) == (0, False)
    assert safe._read_state()["count"] == 1


def test_rebind_then_new_callback_can_complete(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    old = run.arm(2, 90)
    run.drop(2, 100)
    new = run.arm(2, 110)
    assert new != old
    assert run(2, 186, f"stable {old}") == (1, False)
    assert finish_primary(run, 2, 205, new) == (0, False)
    assert next_boot(run, 240) == (0, False, 1)


def test_legacy_stable_record_still_clears_streak(run):
    from pathlib import Path

    Path(safe.STATE_FILE).write_text(
        '{"boot_id": "00000000-0000-0000-0000-000000000001",'
        ' "count": 2, "first_ts": 1700000000, "stable": true}'
    )
    assert run(2, 120) == (0, False)
    assert safe._read_state()["count"] == 1


def test_published_flag_without_generation_does_not_clear_recovery(run):
    from pathlib import Path

    assert run(1, 0) == run(2, 60) == (0, False)
    state = safe._read_state()
    state["stable"] = True
    Path(safe.STATE_FILE).write_text(__import__("json").dumps(state))
    assert next_boot(run, 240) == (2, True, 3)
