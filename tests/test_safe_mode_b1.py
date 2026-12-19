"""B1 contract: late primary completion and obsolete same-boot callbacks."""
import os
import shlex
import stat

import pytest

from helpers import safe_mode as safe
from test_safe_mode import run, unit


def primary():
    command = shlex.split(unit("present_usb_on_boot")["Service"]["ExecStartPost"])
    assert "--on-active=95s" in command
    return command[-1]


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
    assert next_boot(two_unresolved, 240) == (2, True, 3)


@pytest.mark.parametrize("finish_ms", [140000, 149999, 150000, 150001])
def test_final_sync(two_unresolved, monkeypatch, tmp_path, finish_ms):
    # Assume activation and arm at +40. Advance only at final directory sync.
    real_sync = os.fsync
    completed = []

    def finish_directory(fd):
        real_sync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert os.path.samestat(os.fstat(fd), tmp_path.stat())
            safe.time.time = lambda: 1700000060 + finish_ms / 1000
            completed.append(finish_ms)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", finish_directory)
        result = two_unresolved(2, 60 + 135, primary())
    assert completed == [finish_ms]
    stable = safe._read_state()["stable"]
    outcome = next_boot(two_unresolved, 240)
    if finish_ms < 150000:
        assert (result, stable, outcome) == ((0, False), True, (0, False, 1))
    else:
        assert outcome == (2, True, 3), (
            f"late sync at {finish_ms}ms erased recovery: {result=} {stable=} {outcome=}"
        )


def test_stale_same_boot_callback(run):
    # Replay the captured delivery contract only. No USB or systemd event is generated.
    assert run(1, 0) == run(2, 160) == (0, False)
    assert safe._read_state()["count"] == 2 and not safe._read_state()["stable"]
    # Old arm +30, loss +60, rebind +70, original callback arrives at +126.
    # The draft callback only receives the action and boot identity.
    result = run(2, 160 + 126, primary())
    stable = safe._read_state()["stable"]
    outcome = next_boot(run, 300)  # reset at +140, before +70 + 95
    assert outcome == (2, True, 3), (
        f"stale callback after only 56s erased recovery: {result=} {stable=} {outcome=}"
    )


@pytest.mark.parametrize("elapsed, expect_stable", [(94.999, False), (95.000, True)])
def test_continuity_boundary(run, elapsed, expect_stable):
    assert run(1, 0) == run(2, 60) == (0, False)
    run(2, 60 + elapsed, primary())
    if expect_stable:
        assert safe._read_state()["stable"] is True
        assert next_boot(run, 240) == (0, False, 1)
    else:
        assert safe._read_state()["stable"] is False
        assert next_boot(run, 240) == (2, True, 3)


def test_late_arm_budget_already_impossible(run):
    # Arm at +55 s cannot finish a 95 s wait strictly before 150 s.
    assert run(1, 0) == run(2, 60) == (0, False)
    run(2, 60 + 150, primary())
    assert safe._read_state()["stable"] is False
    assert next_boot(run, 240) == (2, True, 3)


def test_disconnect_during_wait_refuses_primary(run):
    # Same delivery contract as the stale callback: loss and rebind during the wait.
    assert run(1, 0) == run(2, 160) == (0, False)
    run(2, 160 + 126, primary())
    assert next_boot(run, 300) == (2, True, 3)


def test_duplicate_callback_is_idempotent(run):
    assert run(1, 0) == (0, False)
    assert run(1, 135, primary()) == (0, False)
    first = dict(safe._read_state())
    assert run(1, 136, primary()) == (0, False)
    assert safe._read_state()["stable"] is True
    assert safe._read_state()["count"] == first["count"]
    assert run(2, 240) == (0, False)


def test_interruption_after_publication_does_not_clear_recovery(run, monkeypatch, tmp_path):
    assert run(1, 0) == run(2, 60) == (0, False)
    real_sync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert os.path.samestat(os.fstat(fd), tmp_path.stat())
            raise OSError("directory sync interrupted")
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory)
        with pytest.raises(OSError, match="directory sync interrupted"):
            safe.mark_stable()
    assert safe._read_state()["stable"] is True
    assert next_boot(run, 240) == (2, True, 3)


def test_legacy_stable_record_still_clears_streak(run):
    from pathlib import Path

    Path(safe.STATE_FILE).write_text(
        '{"boot_id": "00000000-0000-0000-0000-000000000001",'
        ' "count": 2, "first_ts": 1700000000, "stable": true}'
    )
    assert run(2, 120) == (0, False)
    assert safe._read_state()["count"] == 1
