"""Composite activate/deactivate: schedule only the generation arm accepted."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

from helpers import safe_mode as safe
from test_safe_mode import run

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "scripts/web/helpers/safe_mode.py"
PRESENT = REPO / "scripts/present_usb.sh"


def test_helper_refuses_non_root(run, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert run(1, 0, "check")[0] == 1


def test_cancel_blocks_and_returns_systemctl_status(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "stop"]:
            return subprocess.CompletedProcess(cmd, 1, "", "stop failed")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe.subprocess, "run", fake_run)
    assert safe.cancel_primary_timer() is False
    assert calls[0][:2] == ["systemctl", "stop"]
    assert "--no-block" not in calls[0]

    def missing_unit(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 5, "", "Unit teslausb-primary-stable.timer not loaded.")

    monkeypatch.setattr(safe.subprocess, "run", missing_unit)
    assert safe.cancel_primary_timer() is True


def test_failed_drop_and_arm_do_not_credit_the_old_generation(run, monkeypatch):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    real_write = safe._write_state

    def fail_write(state):
        if state.get("armed_boot_s") is not None:
            raise OSError("ENOSPC")
        real_write(state)

    with monkeypatch.context() as patch:
        patch.setattr(safe, "_write_state", fail_write)
        assert run(1, 20, "drop")[0] == 1
        assert run(1, 30, "arm")[0] == 1
    assert safe._write_state is real_write
    assert run(1, 125, f"stable {generation}") == (1, False)


def test_failed_stable_shell_does_not_run_commit(tmp_path):
    stub = tmp_path / "helper"
    marker = tmp_path / "commit-ran"
    stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = stable ]; then exit 1; fi\n"
        f"echo ran > {marker}\n"
    )
    stub.chmod(0o755)
    command = f"{stub} stable 1 && exec {stub} commit 1"
    result = subprocess.run(["/bin/sh", "-c", command], check=False)
    assert result.returncode == 1
    assert not marker.exists()


def _stub_helper(directory, log, fail):
    helper = directory / "web/helpers/safe_mode.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(log)!r}).open('a').write(sys.argv[1] + '\\n')\n"
        f"sys.exit(1 if sys.argv[1] in {fail!r} else 0)\n"
    )
    return helper


def _present_functions():
    text = PRESENT.read_text()
    start = text.index("activate_usb_stability()")
    end = text.index("# Smart wait with verification")
    return text[start:end]


def test_present_usb_does_not_schedule_when_drop_and_arm_fail(tmp_path):
    log = tmp_path / "calls"
    script_dir = tmp_path / "scripts"
    _stub_helper(script_dir, log, ("arm", "drop", "activate", "deactivate"))
    functions = _present_functions()
    already_bound = PRESENT.read_text().split('echo "USB already bound. Skipping image checks and presentation."', 1)[1]
    already_bound = already_bound.split("exit 0", 1)[0]
    bind_tail = PRESENT.read_text().split('echo "$UDC_DEVICE" | sudo tee UDC > /dev/null', 1)[1]
    bind_tail = bind_tail.split("log_timing", 1)[0]
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'SCRIPT_DIR="{script_dir}"\n'
        f"{functions}\n"
        f"{already_bound}\n"
        f"{bind_tail}\n"
    )
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines() if log.exists() else []
    assert "schedule" not in calls
    assert calls.count("activate") + calls.count("arm") >= 1


def test_activate_schedules_only_the_generation_arm_returned(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation: scheduled.append(generation) or True)
    assert run(1, 0) == (0, False)
    assert run(1, 10, "activate") == (0, False)
    assert scheduled == [safe._read_state()["activation"]]


def test_activate_skips_impossible_deadline(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation: scheduled.append(generation) or True)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    code, _ = run(1, 55, "activate")
    assert code == 1
    assert safe._read_state()["activation"] >= 1
    assert scheduled == []


def test_activate_does_not_schedule_when_arm_fails(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation: scheduled.append(generation) or True)
    monkeypatch.setattr(safe, "arm", lambda: None)
    assert run(1, 0) == (0, False)
    code, _ = run(1, 10, "activate")
    assert code == 1
    assert 'action == "activate"' in HELPER.read_text()
    assert scheduled == []
