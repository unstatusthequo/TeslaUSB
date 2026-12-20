"""Composite activate/deactivate: schedule only the generation arm accepted."""
import os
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
    assert [cmd[1] for cmd in calls] == ["stop", "reset-failed"]
    assert calls[0][:2] == ["systemctl", "stop"]
    assert "--no-block" not in calls[0]

    def missing_unit(cmd, **kwargs):
        if cmd[:2] == ["systemctl", "stop"]:
            return subprocess.CompletedProcess(cmd, 5, "", "Unit not loaded.")
        return subprocess.CompletedProcess(cmd, 1, "", "Unit not loaded.")

    monkeypatch.setattr(safe.subprocess, "run", missing_unit)
    assert safe.cancel_primary_timer() is True

    def reset_failed(cmd, **kwargs):
        if cmd[:2] == ["systemctl", "reset-failed"]:
            return subprocess.CompletedProcess(cmd, 1, "", "reset failed")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe.subprocess, "run", reset_failed)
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


@pytest.mark.parametrize("status", [0, 1])
def test_scheduled_command_commits_only_after_success(tmp_path, monkeypatch, status):
    helper = tmp_path / "stability helper.py"
    helper.write_text(
        "import sys\n"
        "with open('actions', 'a') as log: print(*sys.argv[1:], file=log)\n"
        f"sys.exit({status} if sys.argv[1] == 'stable' else 0)\n"
    )
    commands = []

    def capture(cmd, deadline):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(safe, "__file__", str(helper))
    monkeypatch.setattr(safe, "_run_timer_command", capture)
    assert safe.schedule_primary_timer(7)
    command, = commands
    result = subprocess.run(command[command.index("/bin/sh"):], cwd=tmp_path, timeout=5)
    assert result.returncode == status
    expected = ["stable 7"] if status else ["stable 7", "commit 7"]
    assert (tmp_path / "actions").read_text().splitlines() == expected


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux process clock")
def test_process_start_includes_interpreter_startup():
    import sys
    import time

    before = time.monotonic()
    output = subprocess.check_output([
        sys.executable, "-B", "-c",
        "import safe_mode, time; print(time.monotonic()); "
        "time.sleep(0.1); print(safe_mode._process_start())",
    ], cwd=HELPER.parent, text=True, timeout=5)
    tick = 1 / os.sysconf("SC_CLK_TCK")
    imported, started = map(float, output.splitlines())
    assert before - 2 * tick <= started <= imported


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
    start = text.index("run_safe_mode()")
    end = text.index("# Smart wait with verification")
    return text[start:end]


def _boot_retry_harness(tmp_path, poison_fails):
    script_dir = tmp_path / "scripts"
    helper = script_dir / "web/helpers/safe_mode.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "import sys\n"
        "if sys.argv[1:] == ['deactivate', '--poison']:\n"
        "    sys.exit(2)\n"
        "if sys.argv[1] == 'poison':\n"
        f"    sys.exit({1 if poison_fails else 0})\n"
        "sys.exit(1)\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text("#!/bin/sh\n[ \"$1\" = \"-n\" ] && shift\nexec \"$@\"\n")
    sudo.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'PATH="{bindir}:$PATH"\n'
        f'SCRIPT_DIR="{script_dir}"\n'
        "BOOT_MODE=1\n"
        "HAD_GADGET=1\n"
        f"{_present_functions()}\n"
        "deactivate_usb_stability\n"
    )
    return subprocess.run(["bash", str(harness)], capture_output=True, text=True)


def test_boot_retry_presents_when_poison_write_succeeds(tmp_path):
    result = _boot_retry_harness(tmp_path, poison_fails=False)
    assert result.returncode == 0, result.stderr
    assert "Poisoned" in result.stderr or "poison" in result.stderr.lower()


def test_failed_poison_write_still_refuses_boot_retry(tmp_path):
    result = _boot_retry_harness(tmp_path, poison_fails=True)
    assert result.returncode != 0
    assert "unchanged" in result.stderr.lower()


def test_boot_retry_poisons_when_deactivate_exits_outside_0_or_2(tmp_path):
    script_dir = tmp_path / "scripts"
    helper = script_dir / "web/helpers/safe_mode.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "import sys\n"
        "if sys.argv[1:] == ['deactivate', '--poison']:\n"
        "    sys.exit(124)\n"
        "if sys.argv[1] == 'poison':\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text("#!/bin/sh\n[ \"$1\" = \"-n\" ] && shift\nexec \"$@\"\n")
    sudo.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'PATH="{bindir}:$PATH"\n'
        f'SCRIPT_DIR="{script_dir}"\n'
        "BOOT_MODE=1\n"
        "HAD_GADGET=1\n"
        f"{_present_functions()}\n"
        "deactivate_usb_stability\n"
    )
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "poison" in result.stderr.lower()


def test_non_boot_deactivate_failure_still_refuses(tmp_path):
    script_dir = tmp_path / "scripts"
    helper = script_dir / "web/helpers/safe_mode.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("import sys\nsys.exit(1)\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text("#!/bin/sh\n[ \"$1\" = \"-n\" ] && shift\nexec \"$@\"\n")
    sudo.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'PATH="{bindir}:$PATH"\n'
        f'SCRIPT_DIR="{script_dir}"\n'
        "BOOT_MODE=0\n"
        "HAD_GADGET=1\n"
        f"{_present_functions()}\n"
        "deactivate_usb_stability\n"
    )
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    assert result.returncode != 0


def _edit_functions():
    text = (REPO / "scripts/edit_usb.sh").read_text()
    start = text.index("run_safe_mode()")
    end = text.index("# Smart wait:")
    return text[start:end]


def _edit_harness(tmp_path, fail):
    script_dir = tmp_path / "scripts"
    helper = script_dir / "web/helpers/safe_mode.py"
    helper.parent.mkdir(parents=True)
    log = tmp_path / "calls"
    helper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(log)!r}).open('a').write('deactivate\\n')\n"
        f"sys.exit({1 if fail else 0})\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text("#!/bin/sh\n[ \"$1\" = \"-n\" ] && shift\nexec \"$@\"\n")
    sudo.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'PATH="{bindir}:$PATH"\n'
        f'SCRIPT_DIR="{script_dir}"\n'
        f"{_edit_functions()}\n"
        "deactivate_usb_stability || exit 1\n"
        "deactivate_usb_stability\n"
    )
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_edit_usb_refuses_when_deactivate_fails(tmp_path):
    result, calls = _edit_harness(tmp_path, fail=True)
    assert result.returncode != 0
    assert calls == ["deactivate"]
    assert "unchanged" in result.stderr


def test_edit_usb_deactivates_once_after_success(tmp_path):
    result, calls = _edit_harness(tmp_path, fail=False)
    assert result.returncode == 0, result.stderr
    assert calls == ["deactivate"]


def test_present_usb_warns_when_activate_fails(tmp_path):
    log = tmp_path / "calls"
    script_dir = tmp_path / "scripts"
    _stub_helper(script_dir, log, ("activate", "deactivate"))
    functions = _present_functions()
    already_bound = PRESENT.read_text().split('echo "USB already bound. Skipping image checks and presentation."', 1)[1]
    already_bound = already_bound.split("exit 0", 1)[0]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text("#!/bin/sh\n[ \"$1\" = \"-n\" ] && shift\nexec \"$@\"\n")
    sudo.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'PATH="{bindir}:$PATH"\n'
        f'SCRIPT_DIR="{script_dir}"\n'
        f"{functions}\n"
        f"{already_bound}\n"
    )
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "activate" in (log.read_text().splitlines() if log.exists() else [])
    assert "WARNING" in result.stderr


def test_rebind_uses_sudo_when_not_root(monkeypatch, tmp_path):
    import subprocess
    from test_safe_mode_c1 import rebind_with
    from services import partition_mount_service as mounts

    monkeypatch.setattr(mounts.os, "geteuid", lambda: 1000)

    def helper(cmd):
        return subprocess.CompletedProcess(cmd, 0, "1\n", "")

    (ok, message), calls = rebind_with(monkeypatch, tmp_path, helper)
    assert ok, message
    helper_calls = [cmd for cmd in calls if any(str(part).endswith("safe_mode.py") for part in cmd)]
    assert helper_calls
    assert all(cmd[:4] == ["sudo", "-n", "/usr/bin/python3", "-I"] for cmd in helper_calls)


def test_non_root_helper_is_refused_and_rebind_logs_it(monkeypatch, tmp_path, caplog):
    import logging
    import sys
    from test_safe_mode_c1 import rebind_with

    cmd = [sys.executable, str(HELPER), "deactivate"]
    if os.geteuid() == 0:
        cmd = [sys.executable, "-c", "import os,sys; os.setuid(65534); os.execv(sys.argv[1], sys.argv[1:])", *cmd]
    refused = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert refused.returncode == 1 and "root" in refused.stderr
    with caplog.at_level(logging.ERROR):
        (ok, message), calls = rebind_with(monkeypatch, tmp_path, lambda cmd: refused)
    assert not ok
    assert "bookkeeping" in caplog.text.lower()
    assert not any(
        any(isinstance(part, str) and 'echo ""' in part for part in cmd)
        for cmd in calls
    )


def test_activate_schedules_only_the_generation_arm_returned(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: scheduled.append(generation) or True)
    assert run(1, 0) == (0, False)
    assert run(1, 10, "activate") == (0, False)
    assert scheduled == [safe._read_state()["activation"]]


def test_late_activate_keeps_the_armed_generation(run, monkeypatch):
    from test_safe_mode import finish_primary
    from test_safe_mode_c1 import next_boot

    cancelled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: cancelled.append("cancel") or True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 80, "activate --keep-live") == (1, False)
    assert cancelled == []
    assert safe._read_state()["activation"] == generation
    assert safe._read_state()["bound"] is True
    assert finish_primary(run, 1, 105, generation) == (0, False)
    assert next_boot(run) == (0, False, 1)


def test_activate_skips_impossible_deadline(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: scheduled.append(generation) or True)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    code, _ = run(1, 55, "activate")
    assert code == 1
    assert safe._read_state().get("armed_boot_s") is None
    assert scheduled == []


def test_activate_does_not_schedule_when_arm_fails(run, monkeypatch):
    scheduled = []
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: scheduled.append(generation) or True)
    run.usb["camera_file"].write_text("")
    assert run(1, 0) == (0, False)
    code, _ = run(1, 10, "activate")
    assert code == 1
    assert scheduled == []


def test_failed_cancel_then_bind_refuses_the_old_generation(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    assert run(1, 0) == (0, False)
    old = run.arm(1, 10)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 15, "deactivate")[0] == 0
    run.usb["bound"] = False
    assert run(1, 130, f"stable {old}") == (1, False)
    run.usb["bound"] = True
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    assert run(1, 20, "activate") == (0, False)
    assert run(1, 130, f"stable {old}") == (1, False)
    assert safe._read_state()["activation"] != old


def test_activate_cancel_failure_invalidates_the_live_generation(run, monkeypatch):
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    assert run(1, 0) == (0, False)
    old = run.arm(1, 10)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 20, "activate") == (1, False)
    assert safe._read_state()["bound"] is False
    assert run(1, 130, f"stable {old}") == (1, False)


def test_deactivate_holds_the_lock_across_cancel(run, monkeypatch):
    import threading

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    calls = {"n": 0}

    def slow_cancel(deadline=None, *, reset=True):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(2)
        return True

    monkeypatch.setattr(safe, "cancel_primary_timer", slow_cancel)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)

    def do_deactivate():
        safe.deactivate()
        finished.set()

    worker = threading.Thread(target=do_deactivate)
    worker.start()
    assert entered.wait(2)
    activated = []

    def do_activate():
        activated.append(safe.activate())

    contender = threading.Thread(target=do_activate)
    contender.start()
    contender.join(0.2)
    assert contender.is_alive()
    assert activated == []
    release.set()
    worker.join(2)
    contender.join(2)
    assert finished.is_set()
    assert activated == [True]


def test_poison_deactivate_writes_the_flag_before_returning(run, monkeypatch, tmp_path):
    import json

    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 20, "deactivate --poison") == (2, False)
    recorded = json.loads(poison.read_text())
    assert recorded["boot_id"] == safe._boot_id()
    assert recorded["reason"]
    assert run(1, 120, f"stable {generation}") == (1, False)
    assert run(1, 120, f"commit {generation}") == (1, False)


def test_failed_poison_write_keeps_deactivate_failed(run, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(safe, "POISON_FILE", str(blocker / "primary-poisoned"))
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    assert run(1, 20, "deactivate --poison") == (1, False)
    assert run(1, 20, "deactivate") == (0, False)


def _armed_poison(run, monkeypatch, tmp_path):
    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    return poison


def test_poison_deactivate_on_erofs_lock_open(run, monkeypatch, tmp_path):
    import errno
    import json

    poison = _armed_poison(run, monkeypatch, tmp_path)
    real_open = os.open

    def erofs(path, flags, mode=0o777):
        if str(path).endswith("boot_count.lock"):
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(path, flags, mode)

    monkeypatch.setattr(safe.os, "open", erofs)
    code, _ = run(1, 20, "deactivate --poison")
    assert code == 2
    assert json.loads(poison.read_text())["boot_id"] == safe._boot_id()


def test_poison_deactivate_on_state_read_error(run, monkeypatch, tmp_path):
    import json

    poison = _armed_poison(run, monkeypatch, tmp_path)
    real_open = open

    def denied(path, *args, **kwargs):
        if str(path) == safe.STATE_FILE:
            raise PermissionError("EIO")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", denied)
    code, _ = run(1, 20, "deactivate --poison")
    assert code == 2
    assert json.loads(poison.read_text())["boot_id"] == safe._boot_id()


def test_poison_deactivate_on_held_lock(run, monkeypatch, tmp_path):
    import fcntl
    import threading

    monkeypatch.setattr(safe, "LOCK_WAIT_S", 0.2)
    code_box = []

    def attempt():
        code_box.append(run(1, 20, "deactivate --poison")[0])

    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    fd = os.open(safe._lock_path(), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        worker = threading.Thread(target=attempt)
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        assert code_box == [2]
        import json
        recorded = json.loads(poison.read_text())
        assert recorded["boot_id"] == safe._boot_id()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_failed_cancel_still_clears_bound(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 20, "deactivate")[0] == 0
    assert safe._read_state()["bound"] is False
    run.usb["bound"] = True
    assert run(1, 130, f"stable {generation}") == (1, False)


def test_schedule_primary_timer_passes_both_generations(monkeypatch):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe.subprocess, "run", fake_run)
    assert safe.schedule_primary_timer(7) is True
    command = seen[0][-1]
    assert command.count("/usr/bin/python3 -I ") == 2
    assert "stable 7 &&" in command
    assert "commit 7" in command


def test_activate_logs_why_it_did_not_schedule(run, monkeypatch, capsys):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    code, _ = run(1, 55, "activate")
    assert code == 1
    err = capsys.readouterr().err
    assert "55.000s" in err
    assert "150" in err


def test_already_bound_activate_at_54_9_keeps_the_pending_timer(run, monkeypatch):
    cancelled = []

    def slow_cancel(deadline=None):
        cancelled.append("cancel")
        return True

    monkeypatch.setattr(safe, "cancel_primary_timer", slow_cancel)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: True, raising=False)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    cancelled.clear()
    assert run(1, 54.9, "activate --keep-live") == (0, False)
    assert cancelled == []
    assert safe._read_state()["activation"] == generation
    assert safe._read_state()["bound"] is True


def test_activate_refuses_when_cancel_crosses_the_cutoff(run, monkeypatch):
    clock = {"now": 44.0}

    def slow_cancel(deadline=None):
        clock["now"] = 46.0
        safe._boot_seconds = lambda: clock["now"]
        return True

    monkeypatch.setattr(safe, "cancel_primary_timer", slow_cancel)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: False, raising=False)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    assert run(1, 44, "activate") == (1, False)
    state = safe._read_state()
    assert state.get("bound") is not True
    assert state.get("armed_boot_s") is None


def test_schedule_timeout_stops_the_unit_after_revoking_credit(run, monkeypatch):
    bound_at_stop = []

    def systemd(cmd, **kwargs):
        if cmd[0] == "systemd-run":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if cmd[1] == "stop":
            bound_at_stop.append(safe._read_state().get("bound", False))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe.subprocess, "run", systemd)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    assert run(1, 10, "activate") == (1, False)
    assert bound_at_stop == [False, False]
    assert safe._read_state()["armed_boot_s"] is None


def test_activation_reserves_time_to_revoke_a_stalled_schedule(run, monkeypatch):
    from types import SimpleNamespace

    now = 2.0
    stops = []

    def command(cmd, *, timeout, **kwargs):
        nonlocal now
        if cmd[0] == "systemd-run":
            now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        if cmd[1] == "stop":
            stops.append((now, safe._read_state().get("bound", False)))
        now += min(9, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe, "_process_start", lambda: 0)
    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(safe.subprocess, "run", command)
    assert run(1, 0) == (0, False)
    assert run(1, 10, "activate")[0] == 1
    assert stops == [(2, False), (25, False)]
    assert now < 30


def test_exhausted_reset_cannot_leave_a_cancelled_generation_live(run, monkeypatch):
    from types import SimpleNamespace

    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    now = 16

    def systemctl(cmd, *, timeout, **kwargs):
        nonlocal now
        if cmd[1] == "reset-failed":
            now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe, "_process_start", lambda: 0)
    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(safe.subprocess, "run", systemctl)
    assert run(1, 12, "activate")[0] == 1
    assert not safe._read_state()["bound"]


def test_failed_drop_leaves_the_pending_timer_alone(run, monkeypatch):
    calls = []
    monkeypatch.setattr(safe, "_drop", lambda: False)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: calls.append("stop"))
    assert run(1, 0) == (0, False)
    assert run(1, 10, "deactivate")[0] == 1
    assert not calls


def test_schedule_failure_invalidates_the_bound_generation(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: False)
    assert run(1, 0) == (0, False)
    run.usb["bound"] = True
    assert run(1, 10, "activate") == (1, False)
    state = safe._read_state()
    assert state.get("bound") is False
    assert state.get("armed_boot_s") is None
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: False, raising=False)
    assert run(1, 30, "deactivate --unless-pending")[0] == 0


def test_interleaved_activate_earns_no_credit_after_unbind(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: False, raising=False)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    assert run(1, 20, "deactivate")[0] == 0
    run.usb["bound"] = True
    assert run(1, 20, "activate") == (0, False)
    interleaved = safe._read_state()["activation"]
    run.usb["bound"] = False
    assert run(1, 115, f"stable {interleaved}") == (1, False)
    assert run(1, 115, f"commit {interleaved}") == (1, False)
    assert run(2, 240) == (0, False)
    assert safe._read_state()["count"] == 2


def test_pending_window_ignores_poison_and_a_missing_timer(run, monkeypatch, tmp_path):
    poison = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: True, raising=False)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    assert run(1, 30, "deactivate --unless-pending")[0] == 3
    poison.write_text('{"boot_id": "%s", "reason": "boot retry"}\n' % safe._boot_id())
    assert run(1, 30, "deactivate --unless-pending")[0] == 0
    poison.unlink()
    run.arm(1, 10)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: False, raising=False)
    assert run(1, 30, "deactivate --unless-pending")[0] == 0


def test_unbound_drop_survives_a_directory_sync_error(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    assert run(1, 15, "deactivate")[0] == 0

    def fail_sync():
        raise OSError("EROFS")

    monkeypatch.setattr(safe, "_sync_published_state", fail_sync)
    assert run(1, 16, "deactivate")[0] == 0


def test_resolved_requires_an_integer_primary_activation(run, tmp_path):
    import json

    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 105, f"stable {generation}") == (0, False)
    assert run(1, 105, f"commit {generation}") == (0, False)
    state = safe._read_state()
    state["primary_activation"] = True
    tmp_path.joinpath("boot_count").write_text(json.dumps(state))
    marker = json.loads(tmp_path.joinpath("boot_commit").read_text())
    marker["activation"] = 1
    tmp_path.joinpath("boot_commit").write_text(json.dumps(marker))
    assert safe._resolved(safe._read_state()) is False


def test_sudoers_lists_exact_deactivate_forms():
    setup = (REPO / "setup_usb.sh").read_text()
    assert "safe_mode.py deactivate *\n" not in setup
    assert "safe_mode.py deactivate --unless-pending\n" in setup
    assert "safe_mode.py deactivate\n" in setup
    assert "safe_mode.py activate\n" in setup


def test_non_boot_present_deactivates_before_configfs_writes():
    text = PRESENT.read_text()
    boot_guard = text.index('if [ "$BOOT_MODE" -eq 0 ]; then\n  deactivate_usb_stability')
    mkdir_at = text.index('sudo mkdir -p "$CONFIGFS_GADGET"')
    assert boot_guard < mkdir_at


def test_session_guards_allow_real_stability_helpers(run, monkeypatch, tmp_path):
    import sys
    from helpers import session

    assert run(1, 0) == (0, False)
    monkeypatch.setattr(session, "RECORD", tmp_path / "session.json")
    monkeypatch.setattr(session, "UDC", tmp_path / "UDC")
    monkeypatch.setattr(session, "_boot_id", safe._boot_id)
    monkeypatch.setattr(session, "_stopped", lambda: True)
    monkeypatch.setattr(session.os, "sync", lambda: None)
    session.begin()
    session.UDC.write_text("controller")
    child = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import safe_mode as sm
root = Path(sys.argv[2])
sm.STATE_DIR = str(root)
sm.STATE_FILE = str(root / "boot_count")
sm.BOOT_ID_FILE = str(root / "boot_id")
sm.POISON_FILE = str(root / "poison")
sm.UDC_FILE = str(root / "UDC")
sm._camera_path = lambda name: str(root / ("lun0_" + name))
sm._boot_seconds = lambda: 5.0
sm.cancel_primary_timer = lambda deadline=None, *, reset=True: True
sm.schedule_primary_timer = lambda generation, deadline=None: True
if sys.argv[3] == "activate":
    sys.exit(0 if sm.activate() else 1)
sys.exit(sm.deactivate())
"""
    command = [sys.executable, "-B", "-c", child, str(HELPER), str(tmp_path)]
    guard = PRESENT.read_text().split("SCRIPT_START=", 1)[0]
    guard = guard.replace("/var/lib/teslausb", '"$1"')
    script = 'systemctl() { return 0; }\n' + guard + '\nshift\nexec "$@"'
    subprocess.run(["bash", "-c", script, "guard", str(tmp_path), *command, "activate"],
                   check=True, timeout=3)
    assert safe._read_state()["bound"]

    real_run = subprocess.run

    def deactivate(cmd, **kwargs):
        assert cmd[-1] == "deactivate"
        return real_run([*command, "deactivate"], timeout=3, check=True)

    monkeypatch.setattr(session.subprocess, "run", deactivate)
    session.finish()
    assert not safe._read_state()["bound"]
    assert not session.UDC.read_text().strip()


@pytest.mark.parametrize("startup,wait,stop,expected", [
    (1.5, 2.5, 0.5, 0), (2, 1.5, 0.4, 0), (2, 1.5, 1.65, 2),
])
def test_boot_retry_shares_cancel_budget_after_lock_wait(
    run, monkeypatch, tmp_path, startup, wait, stop, expected,
):
    from types import SimpleNamespace

    poison = tmp_path / "poison"
    monkeypatch.setattr(safe, "POISON_FILE", str(poison))
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    now = startup
    monkeypatch.setattr(safe, "_process_start", lambda: 0)
    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: now))
    drop = safe._drop

    def delayed_drop():
        nonlocal now
        now += wait  # Time already spent getting the lock and writing state.
        return drop()

    def systemctl(cmd, *, timeout, **kwargs):
        nonlocal now
        duration = stop if cmd[1] == "stop" else 6
        now += min(duration, timeout)
        if duration > timeout:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(safe, "_drop", delayed_drop)
    monkeypatch.setattr(safe.subprocess, "run", systemctl)
    assert run(1, 20, "deactivate --poison")[0] == expected
    assert now < 5
    assert safe._runtime_poison() is (expected == 2)
    assert not safe._read_state()["bound"]


def test_boot_retry_slow_stop_poisons_before_shell_timeout(run, monkeypatch, tmp_path):
    monkeypatch.setattr(safe, "POISON_FILE", str(tmp_path / "poison"))
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    waits = []

    def systemctl(cmd, *, timeout, **kwargs):
        waits.append(timeout)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(safe.subprocess, "run", systemctl)
    assert run(1, 20, "deactivate --poison")[0] == 2
    assert safe._runtime_poison() is True
    assert waits and sum(waits) < 5


def test_boot_retry_confirms_existing_flag_without_rewriting():
    script = _present_functions() + """
BOOT_MODE=1 HAD_GADGET=1
run_safe_mode() {
  echo "$1" >&2
  case "$1" in
    deactivate) return 2 ;;
    confirm-poison) return 0 ;;
    poison) return 124 ;;
  esac
}
deactivate_usb_stability
"""
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, timeout=3)
    assert result.returncode == 0
    assert result.stderr.splitlines()[:2] == ["deactivate", "confirm-poison"]
    assert "poison" not in result.stderr.splitlines()


def test_poisoned_retry_skips_activation_after_bind():
    script = _present_functions() + """
BOOT_MODE=1 HAD_GADGET=1
run_safe_mode() { echo "$1" >&2; [[ "$1" == poison ]]; }
deactivate_usb_stability || exit 1
activate_usb_stability
"""
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, timeout=3)
    assert result.returncode == 0
    assert result.stderr.splitlines()[:3] == ["deactivate", "confirm-poison", "poison"]
    assert "activate" not in result.stderr.splitlines()


def test_boot_retry_limits_each_prebind_command():
    script = _present_functions() + """
BOOT_MODE=1 HAD_GADGET=1 SCRIPT_DIR=/synthetic
timeout() { echo "$1" >&3; [[ "$*" == *" poison "* ]] && return 0; return 124; }
deactivate_usb_stability
"""
    result = subprocess.run(["bash", "-c", "exec 3>&1\n" + script],
                            text=True, capture_output=True, timeout=3)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["5", "5", "5"]


def test_web_startup_checks_exact_sudo_commands(monkeypatch):
    from web_control import _check_stability_access

    checked = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def query(cmd, **kwargs):
        checked.append(cmd)
        return subprocess.CompletedProcess(cmd, int("--unless-pending" in cmd))

    assert not _check_stability_access(str(REPO), query)
    setup = (REPO / "setup_usb.sh").read_text().replace("$GADGET_DIR", str(REPO))
    assert len(checked) == 3
    for cmd in checked:
        assert cmd[:5] == ["sudo", "-n", "-l", "/usr/bin/python3", "-I"]
        assert "NOPASSWD: " + " ".join(cmd[3:]) + "\n" in setup


_actual_timer_query = safe.primary_timer_active


def test_uncertain_timer_defers_rebind(run, monkeypatch):
    monkeypatch.setattr(safe, "primary_timer_active", _actual_timer_query)
    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    for result in (None, subprocess.CompletedProcess([], 1, "", "bus failure")):
        monkeypatch.setattr(safe, "_run_timer_command", lambda cmd, deadline=None: result)
        assert run(1, 30, "deactivate --unless-pending")[0] == 3
        assert safe._read_state()["bound"]


def test_missing_helper_never_authorizes_teardown(tmp_path):
    script = _present_functions() + """
BOOT_MODE=1 HAD_GADGET=1 SCRIPT_DIR=$1
id() { echo 0; }
deactivate_usb_stability
"""
    result = subprocess.run(["bash", "-c", script, "retry", str(tmp_path)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert "Leaving the gadget unchanged" in result.stderr


def test_readonly_state_still_allows_poisoned_presentation(run, monkeypatch, tmp_path):
    poison = _armed_poison(run, monkeypatch, tmp_path)

    def readonly(*args):
        raise OSError("read only")

    write_token = safe._write_token
    monkeypatch.setattr(safe, "_write_token", lambda path, token:
                        write_token(path, token) if path == str(poison) else readonly())
    monkeypatch.setattr(safe, "_clear_commit", readonly)
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: False)
    assert run(1, 20, "deactivate --poison")[0] == 2
    assert poison.exists()
    assert run(1, 120, "stable 1")[0] == 1


@pytest.mark.parametrize("service,expected", [
    ("active", 3), ("activating", 3), ("inactive", 0), ("failed", 0),
    ("", 3), ("deactivating", 3),
])
def test_elapsed_timer_protects_running_callback(run, monkeypatch, service, expected):
    def query(cmd, deadline=None):
        if cmd[1] != "show":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[-1].endswith(".timer"):
            return subprocess.CompletedProcess(cmd, 0, "elapsed", "")
        assert cmd[-1] == "teslausb-primary-stable.service"
        assert "--property=ActiveState" in cmd
        return subprocess.CompletedProcess(cmd, 0, service, "")

    monkeypatch.setattr(safe, "primary_timer_active", _actual_timer_query)
    monkeypatch.setattr(safe, "_run_timer_command", query)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert run(1, 110, "deactivate --unless-pending")[0] == expected
    assert safe._read_state()["bound"] is (expected == 3)
    if expected == 3:
        assert run(1, 111, f"stable {generation}")[0] == 0
        assert run(1, 112, f"commit {generation}")[0] == 0


@pytest.mark.parametrize("query_delay", [0.01, 4])
def test_rebind_with_slow_systemctl(run, monkeypatch, query_delay):
    from types import SimpleNamespace

    assert run(1, 0) == (0, False)
    old = run.arm(1, 10)
    now = 24.9
    calls = []

    def command(cmd, *, timeout, **kwargs):
        nonlocal now
        calls.append(cmd[1] if cmd[0] == "systemctl" else cmd[0])
        duration = query_delay if cmd[1] == "show" else 4
        now += min(duration, timeout)
        if timeout < duration:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "waiting", "")

    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(safe, "_boot_seconds", lambda: now)
    monkeypatch.setattr(safe, "primary_timer_active", _actual_timer_query)
    monkeypatch.setattr(safe.subprocess, "run", command)
    if query_delay == 4:
        assert safe.deactivate(unless_pending=True) == 3
        assert calls == ["show"]
        assert safe._read_state()["bound"]
        return
    assert safe.deactivate(unless_pending=True) == 0
    now += 2
    assert safe.activate()
    assert now < 45
    assert calls.count("reset-failed") == 1
    assert safe._read_state()["activation"] != old


def test_ordinary_stop_uses_remaining_time_after_startup(run, monkeypatch):
    from types import SimpleNamespace

    assert run(1, 0) == (0, False)
    run.arm(1, 10)
    waits = []

    def blocked(cmd, *, timeout, **kwargs):
        waits.append(timeout)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(safe, "_process_start", lambda: 0)
    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: 2))
    monkeypatch.setattr(safe.subprocess, "run", blocked)
    assert run(1, 20, "deactivate")[0] == 0
    assert not safe._read_state()["bound"]
    assert waits == [8.0]  # Ten seconds total minus two seconds of startup.


def test_elapsed_timer_is_not_waiting(monkeypatch):
    for status, expected in [("waiting", True), ("dead", False), ("", None)]:
        monkeypatch.setattr(safe, "_run_timer_command",
                            lambda cmd, deadline=None: subprocess.CompletedProcess(cmd, 0, status, ""))
        assert _actual_timer_query() is expected


def test_scheduling_at_cutoff_invalidates_before_timer_cleanup(run, monkeypatch):
    calls = []

    def schedule(generation, deadline=None):
        monkeypatch.setattr(safe, "_boot_seconds", lambda: safe.ARM_CUTOFF_S)
        return True

    def cancel(deadline=None, **kw):
        calls.append(safe._read_state().get("bound"))
        return len(calls) == 1

    monkeypatch.setattr(safe, "schedule_primary_timer", schedule)
    monkeypatch.setattr(safe, "cancel_primary_timer", cancel)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: True)
    assert run(1, 0) == (0, False)
    assert run(1, 44, "activate") == (1, False)
    assert len(calls) == 2 and calls[-1] is False
    assert safe._read_state()["armed_boot_s"] is None
    assert run(1, 46, "deactivate --unless-pending") == (0, False)
    assert run(1, 141, "stable 1") == (1, False)


def test_failed_usb_reconnect_is_not_a_deferral(monkeypatch, tmp_path):
    from services import partition_mount_service as mounts, wrap_service
    from test_safe_mode_c1 import rebind_with

    result, calls = rebind_with(
        monkeypatch, tmp_path, lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
        fail_rebind=True,
    )
    assert result[0] is False and "Failed to rebind UDC" in result[1]
    assert any('echo ""' in str(cmd) for cmd in calls)
    monkeypatch.setattr(mounts, "rebind_usb_gadget", lambda: result)
    assert "recording" in wrap_service.safe_rebind_usb_gadget()
    monkeypatch.setattr(mounts, "rebind_usb_gadget", lambda: (True, mounts.RebindNotice.DEFERRED))
    assert wrap_service.safe_rebind_usb_gadget() == "applies on next reconnect"


def test_fresh_bind_does_not_reuse_interleaved_activation(run, monkeypatch):
    monkeypatch.setattr(safe, "cancel_primary_timer", lambda deadline=None, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda generation, deadline=None: True)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline=None: True)
    assert run(1, 0) == (0, False)
    run.arm(1, 5)
    assert run(1, 20, "deactivate") == (0, False)
    assert run(1, 20, "activate") == (0, False)
    stale = safe._read_state()["activation"]
    run.usb["bound"] = False
    assert run(1, 21, "check") == (0, False)
    run.usb["bound"] = True
    assert run(1, 25, "activate") == (0, False)
    fresh = safe._read_state()["activation"]
    assert fresh > stale
    assert run(1, 115, f"stable {stale}")[0] == 1
    assert run(1, 115, f"stable {fresh}")[0] == 1
    assert run(1, 120, f"stable {fresh}")[0] == 0


def test_retry_after_helper_timeout_requires_current_boot_flag(tmp_path, monkeypatch, run):
    import json

    flag = tmp_path / "primary-poisoned"
    monkeypatch.setattr(safe, "POISON_FILE", str(flag))
    assert run(1, 0) == (0, False)
    current = safe._boot_id()
    for contents, expected in (("{", 1), ("[]", 1), ('{"boot_id":"stale"}', 1),
                               (json.dumps({"boot_id": current}), 0)):
        flag.write_text(contents)
        assert run(1, 20, "confirm-poison")[0] == expected


def test_retry_can_confirm_flag_after_both_writers_time_out():
    script = _present_functions() + """
BOOT_MODE=1 HAD_GADGET=1 SCRIPT_DIR=/synthetic
attempted=0
timeout() {
    if [[ "$*" == *" poison "* ]]; then attempted=1; fi
    if [[ "$*" == *" confirm-poison" && "$attempted" == 1 ]]; then return 0; fi
    return 124
}
deactivate_usb_stability
"""
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, timeout=3)
    assert result.returncode == 0, result.stderr
    assert "Poisoned" in result.stderr


def test_missing_stability_permissions_are_visible_until_restart(monkeypatch):
    from flask import render_template
    from web_control import app

    with app.test_request_context("/"):
        for missing in (True, False):
            monkeypatch.setitem(app.config, "STABILITY_ACCESS_FAILED", missing)
            for _ in range(2):
                html = render_template("base.html")
                assert ("Rerun setup_usb.sh before changing USB mode" in html) is missing


def test_running_timer_defers_disconnect_until_callback_commits(run, monkeypatch):
    def query(cmd, deadline=None):
        assert cmd[-1] == "teslausb-primary-stable.timer"
        return subprocess.CompletedProcess(cmd, 0, "running\n", "")

    monkeypatch.setattr(safe, "primary_timer_active", _actual_timer_query)
    monkeypatch.setattr(safe, "_run_timer_command", query)
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 10)
    assert safe.primary_timer_active() is True
    assert run(1, 110, "deactivate --unless-pending")[0] == 3
    assert safe._read_state()["bound"]
    assert run(1, 111, f"stable {generation}")[0] == 0
    assert run(1, 112, f"commit {generation}")[0] == 0


def test_timer_request_waits_for_start(monkeypatch):
    commands = []

    def systemd(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(safe.subprocess, "run", systemd)
    assert safe.schedule_primary_timer(1)
    command, = commands
    assert "--no-block" not in command


@pytest.mark.parametrize("retry", [False, True])
def test_interrupted_schedule_cannot_credit_a_late_timer(run, monkeypatch, retry):
    from test_safe_mode import finish_primary

    calls = []

    def schedule(generation, deadline):
        calls.append(generation)
        if len(calls) == 1:
            # Simulate termination after systemd accepted the request but
            # before the caller could check when it finished.
            raise SystemExit(1)
        return True

    monkeypatch.setattr(safe, "cancel_primary_timer", lambda *a, **kw: True)
    monkeypatch.setattr(safe, "schedule_primary_timer", schedule)
    monkeypatch.setattr(safe, "primary_timer_active", lambda deadline: True)
    assert run(1, 0) == (0, False)
    with pytest.raises(SystemExit):
        run(1, 10, "activate")
    if retry:
        assert run(1, 20, "activate --keep-live") == (0, False)
        assert len(calls) == 2 and calls[0] != calls[1]
    assert run(1, 141, f"stable {calls[0]}") == (1, False)
    if retry:
        assert finish_primary(run, 1, 141, calls[1]) == (0, False)
    assert run(2, 145) == (0, False)
    assert safe._read_state()["count"] == (1 if retry else 2)


def test_failed_timer_confirmation_revokes_before_cleanup(run, monkeypatch):
    write = safe._write_state
    timers = []
    stops = []

    def fail_sync(state):
        write(state)
        if state["bound"]:
            raise OSError("directory sync failed after replace")

    def cancel(deadline, **kw):
        stops.append(safe._read_state()["bound"])
        return True

    monkeypatch.setattr(safe, "_write_state", fail_sync)
    monkeypatch.setattr(safe, "cancel_primary_timer", cancel)
    monkeypatch.setattr(safe, "schedule_primary_timer", lambda gen, deadline: timers.append(gen) or True)
    assert run(1, 0) == (0, False)
    assert run(1, 10, "activate") == (1, False)
    assert stops == [False, False]
    assert run(1, 110, f"stable {timers[0]}") == (1, False)


@pytest.mark.parametrize("action, expected, elapsed", [
    ("deactivate", 0, 6.0),
    ("deactivate --unless-pending", 0, 6.0),
    ("deactivate --poison", 2, 4.5),
])
def test_slow_start_and_lock_wait_use_the_callers_budget(
        run, monkeypatch, tmp_path, action, expected, elapsed):
    from types import SimpleNamespace

    assert run(1, 0) == (0, False)
    run.arm(1, 5)
    now = 3.0
    flock = safe.fcntl.flock
    stops = []

    def sleep(seconds):
        nonlocal now
        now = round(now + seconds, 3)

    def busy(fd, mode):
        if mode & safe.fcntl.LOCK_NB and now < 5.0:
            raise BlockingIOError
        flock(fd, mode)

    def stop(cmd, *, timeout, **kwargs):
        stops.append(cmd[1])
        sleep(min(1.0, timeout))
        if timeout < 1.0:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(safe, "POISON_FILE", str(tmp_path / "poison"))
    monkeypatch.setattr(safe, "_process_start", lambda: 0)
    monkeypatch.setattr(safe, "_clock", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(safe.fcntl, "flock", busy)
    monkeypatch.setattr(safe.subprocess, "run", stop)
    assert run(1, 20, action)[0] == expected
    assert now == elapsed
    assert safe._runtime_poison() is (expected == 2)
    assert stops == ([] if expected == 2 else ["stop"])
