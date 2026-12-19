"""Arm credits stability only when the camera LUN is writable."""
from pathlib import Path

from helpers import safe_mode as safe
from test_safe_mode import run


def test_present_usb_sets_camera_lun_writable():
    text = Path(__file__).resolve().parents[1].joinpath("scripts/present_usb.sh").read_text()
    assert "lun.0/ro" in text
    assert 'echo 0 | sudo tee functions/mass_storage.usb0/lun.0/ro' in text
    assert "echo 1 | sudo tee functions/mass_storage.usb0/lun.0/ro" not in text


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
