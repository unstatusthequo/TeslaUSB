"""Arm and stable credit only a writable camera LUN with backing."""
import errno

import pytest

from helpers import safe_mode as safe
from test_safe_mode import run


def test_arm_refuses_read_only_camera_lun(run):
    run.usb["camera_ro"].write_text("1\n")
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    run.prepare(1, 10)
    assert safe.arm() is None
    assert safe._read_state()["activation"] == 0


def test_arm_accepts_writable_camera_lun(run):
    run.usb["camera_ro"].write_text("0\n")
    assert run(1, 0) == (0, False)
    assert run.arm(1, 10) == 1


def test_read_only_flip_mid_window_fails_stable(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    run.usb["camera_ro"].write_text("1\n")
    assert run(1, 105, f"stable {generation}") == (1, False)


def test_eject_mid_window_fails_stable(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    run.usb["camera_file"].write_text("\n")
    assert run(1, 105, f"stable {generation}") == (1, False)


@pytest.mark.parametrize("action", ["stable", "commit"])
def test_retry_after_observed_loss(run, action):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    if action == "commit":
        assert run(1, 105, f"stable {generation}") == (0, False)
    run.usb["camera_ro"].write_text("1")
    assert run(1, 106, f"{action} {generation}") == (1, False)
    run.usb["camera_ro"].write_text("0")
    assert run(1, 107, f"{action} {generation}") == (1, False)
    assert run(1, 108, f"commit {generation}") == (1, False)
    assert run(2, 200) == (0, False)
    assert safe._read_state()["count"] == 2


def test_duplicate_commit_preserves_earned_credit(run, monkeypatch):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 105, f"stable {generation}") == (0, False)
    assert run(1, 106, f"commit {generation}") == (0, False)

    def full(**kwargs):
        raise OSError(errno.ENOSPC, "no space")

    with monkeypatch.context() as patch:
        patch.setattr(safe.tempfile, "mkstemp", full)
        try:
            run(1, 107, f"commit {generation}")
        except OSError as error:
            assert error.errno == errno.ENOSPC
    assert run(2, 200) == (0, False)
    assert safe._read_state()["count"] == 1


def test_current_writer_poisoned_if_sample_cannot_invalidate(run, monkeypatch, tmp_path):
    monkeypatch.setattr(safe, "POISON_FILE", str(tmp_path / "poison"))
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    run.usb["camera_ro"].write_text("1")
    monkeypatch.setattr(safe, "_invalidate_locked", lambda state: False)
    assert run(1, 106, f"stable {generation - 1}") == (1, False)
    assert not safe._poisoned()
    assert run(1, 107, f"stable {generation}") == (1, False)
    assert safe._poisoned()
