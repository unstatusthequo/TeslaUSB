"""Arm and stable credit only a writable camera LUN with backing."""
from helpers import safe_mode as safe
from test_safe_mode import run


def test_arm_refuses_read_only_camera_lun(run):
    run.usb["camera_ro"].write_text("1\n")
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    assert run(1, 10, "arm") == (1, False)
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
