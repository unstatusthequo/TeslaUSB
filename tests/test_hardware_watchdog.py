"""Exercise setup with saved watchdog observations, never live devices."""
import errno
import fcntl
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import hardware_watchdog as watchdog

REPO = Path(__file__).resolve().parents[1]


def test_setup_does_not_install_a_second_watchdog():
    setup = (REPO / "setup_usb.sh").read_text()
    packages = setup[setup.index("REQUIRED_PACKAGES=("):].split("\n)", 1)[0] + "\n)"
    result = subprocess.run(
        ["bash", "-ec", packages + '\nprintf "%s\\n" "${REQUIRED_PACKAGES[@]}"'],
        capture_output=True, text=True, check=True,
    )
    assert "watchdog" not in result.stdout.splitlines()
    assert "watchdog.service" not in setup
    assert "dtparam=watchdog" not in setup
    assert 'hardware_watchdog.py" --setup' in setup
    assert "apt-get autoremove" not in setup
    cleanup = (REPO / "cleanup.sh").read_text()
    assert "/etc/watchdog.conf" not in cleanup
    assert "dtparam=watchdog" not in cleanup
    assert "--autoremove" not in cleanup


LEGACY = """# TeslaUSB Hardware Watchdog Configuration
# Watchdog device
watchdog-device = /dev/watchdog
watchdog-timeout = 90

max-load-1 = 24
max-load-5 = 16
realtime = yes
priority = 1
"""


MIGRATED = LEGACY.replace("watchdog-device", "# watchdog-device").replace(
    "watchdog-timeout", "# watchdog-timeout"
)


def process(root, pid, name, target=None):
    directory = root / "proc" / str(pid)
    (directory / "fd").mkdir(parents=True)
    (directory / "comm").write_text(name + "\n")
    if target:
        (directory / "fd/9").symlink_to(target)
        (directory / "fdinfo").mkdir()
        (directory / "fdinfo/9").write_text("pos:\t0\nflags:\t02000001\n")


@pytest.fixture
def pi(tmp_path, monkeypatch):
    device = tmp_path / "sys/class/watchdog/watchdog0"
    device.mkdir(parents=True)
    (device / "dev").write_text("240:0\n")
    legacy = tmp_path / "sys/class/misc/watchdog"
    legacy.mkdir(parents=True)
    (legacy / "dev").write_text("10:130\n")
    real_stat = Path.stat

    def descriptor_stat(path, **kwargs):
        if path.parent.name != "fd" or tmp_path not in path.parents or kwargs:
            return real_stat(path, **kwargs)
        info = path.lstat()
        if not stat.S_ISLNK(info.st_mode):
            return info
        number = (240, 0) if os.readlink(path) == "/dev/watchdog0" else (10, 130)
        return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(*number))

    monkeypatch.setattr(Path, "stat", descriptor_stat)
    (device / "identity").write_text("Broadcom BCM2835 Watchdog timer\n")
    (device / "state").write_text("active\n")
    (device / "timeout").write_text("60\n")
    (tmp_path / "etc").mkdir()
    (tmp_path / "proc").mkdir()
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: True)
    monkeypatch.setattr(watchdog, "runtime_minute_configured", lambda: True)
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: False)
    return tmp_path


@pytest.mark.parametrize("kind", ["regular", "different-device"])
def test_named_descriptor_must_match_watchdog_device(pi, monkeypatch, kind):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    fd = pi / "proc/1/fd/9"
    if kind == "regular":
        fd.unlink()
        fd.touch()
        readlink = os.readlink
        monkeypatch.setattr(os, "readlink", lambda path: "/dev/watchdog0" if path == fd else readlink(path))
    else:
        (pi / "sys/class/watchdog/watchdog0/dev").write_text("240:1\n")
    assert not watchdog.check(pi, setup=True)
    assert conf.read_text() == LEGACY


def test_setup_with_no_owner_configures_or_fails(pi):
    dropin = pi / "etc/systemd/system.conf.d/teslausb-watchdog.conf"
    ok = watchdog.check(pi, setup=True)
    assert dropin.exists() and "RuntimeWatchdogSec=60s" in dropin.read_text()
    assert ok is False
    setup = (REPO / "setup_usb.sh").read_text()
    assert "ERROR: Check hardware watchdog ownership" in setup
    assert "WARNING: Check hardware watchdog ownership" not in setup


def test_daemon_owned_upgrade_converges_to_pid1(pi, monkeypatch, capsys):
    process(pi, 1, "systemd")
    process(pi, 10, "watchdog", "/dev/watchdog")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("90")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    retired = []
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda: retired.append(True) or True)
    dropin = pi / "etc/systemd/system.conf.d/teslausb-watchdog.conf"
    assert watchdog.check(pi, setup=True) is False
    output = capsys.readouterr().out
    assert "Settings unchanged" not in output
    assert dropin.exists() and "RuntimeWatchdogSec=60s" in dropin.read_text()
    assert not retired
    assert not watchdog.check(pi, setup=True)
    assert not retired
    # After handoff only the hardware claim should be retired.
    (pi / "proc/10/fd/9").unlink()
    (pi / "proc/1/fd/9").symlink_to("/dev/watchdog0")
    (pi / "proc/1/fdinfo").mkdir()
    (pi / "proc/1/fdinfo/9").write_text("flags:\t02000001\n")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("15")
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: True)
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: retired.append(True) or True)
    assert watchdog.check(pi, setup=True)
    assert conf.read_text() == MIGRATED
    assert not retired
    assert watchdog.check(pi, setup=True)
    assert not retired
    assert "load checks" in capsys.readouterr().out


@pytest.mark.parametrize("enabled", [True, False, None])
def test_load_monitoring_preserves_service_state(pi, monkeypatch, enabled, capsys):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: enabled)
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda *args: pytest.fail("disabled"))
    assert watchdog.check(pi, setup=True) is (enabled is not None)
    assert conf.read_text() == (LEGACY if enabled is None else MIGRATED)
    if enabled is not None:
        expected = "remains enabled" if enabled else "not enabled"
        assert expected in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["identity", "state", "timeout"])
def test_missing_sysfs_does_not_abort_before_configuration(pi, missing):
    (pi / "sys/class/watchdog/watchdog0" / missing).unlink()
    dropin = pi / "etc/systemd/system.conf.d/teslausb-watchdog.conf"
    assert watchdog.check(pi, setup=True) is False
    assert dropin.exists() and "RuntimeWatchdogSec=60s" in dropin.read_text()


def test_dropin_write_is_atomic_and_synced(pi, monkeypatch):
    synced = []
    real_fsync = os.fsync

    def track(fd):
        synced.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(watchdog.os, "fsync", track)
    assert watchdog.check(pi, setup=True) is False
    dropin = pi / "etc/systemd/system.conf.d/teslausb-watchdog.conf"
    assert dropin.read_text() == watchdog.RUNTIME_DROPIN_TEXT
    assert dropin.stat().st_mode & 0o777 == 0o644
    assert synced
    assert not list(dropin.parent.glob(".teslausb-watchdog.conf.*"))


def test_systemd_owner_disables_a_device_less_watchdog_service(pi, monkeypatch, capsys):
    process(pi, 1, "systemd", "/dev/watchdog0")
    retired = []
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: True)
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: retired.append(True) or True)
    assert watchdog.check(pi, setup=True)
    assert retired == [True]
    assert "device-less" in capsys.readouterr().out


def test_failed_watchdog_disable_is_reported(pi, monkeypatch, capsys):
    process(pi, 1, "systemd", "/dev/watchdog0")
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: True)
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: False)
    assert watchdog.check(pi, setup=True) is False
    assert "Could not disable watchdog.service" in capsys.readouterr().out


def test_fresh_install_and_reboot_preserve_systemd(pi, capsys):
    process(pi, 1, "systemd", "/dev/watchdog0")
    for setup in (True, True, False):
        assert watchdog.check(pi, setup=setup)
        status = capsys.readouterr().out
        assert "systemd owns" in status and "timeout 60 s" in status
        assert not list((pi / "etc").iterdir())


def test_upgrade_with_running_but_busy_daemon(pi, capsys):
    process(pi, 1, "systemd", "/dev/watchdog0")
    process(pi, 1003, "watchdog", "/dev/null")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    assert not watchdog.check(pi)
    assert "busy" in capsys.readouterr().out
    assert conf.read_text() == LEGACY
    assert watchdog.check(pi, setup=True)
    assert conf.read_text() == MIGRATED
    assert conf.stat().st_mode & 0o777 == 0o644
    after = conf.stat()
    assert watchdog.check(pi, setup=True)
    assert watchdog.check(pi)
    assert conf.stat().st_ino == after.st_ino


@pytest.mark.parametrize("name,ok,message", [
    ("watchdog", False, "daemon owns"),
    ("wd_keepalive", False, "fallback"),
    ("other", False, "busy"),
])
def test_existing_owner_is_never_reconfigured(pi, capsys, name, ok, message):
    process(pi, 1, "systemd")
    process(pi, 10, name, "/dev/watchdog")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("75")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    assert watchdog.check(pi, setup=True) is ok
    output = capsys.readouterr().out
    assert message in output and "timeout 75 s" in output
    if name != "watchdog":
        assert conf.read_text() == LEGACY


@pytest.mark.parametrize("case", ["missing", "inactive", "unknown", "duplicate",
                                  "no-fd", "zero", "custom", "linked", "hardlink", "writable", "no-marker"])
def test_unverified_or_custom_config_is_untouched(pi, case, capsys):
    device = pi / "sys/class/watchdog/watchdog0"
    process(pi, 1, "systemd", None if case == "no-fd" else "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    if case == "missing":
        device.rename(pi / "absent")
    elif case == "inactive":
        (device / "state").write_text("inactive")
    elif case == "unknown":
        (device / "identity").write_text("Software Watchdog")
    elif case == "duplicate":
        process(pi, 21, "watchdog", "/dev/watchdog")
    elif case == "zero":
        (device / "timeout").write_text("0")
    elif case == "custom":
        conf.write_text(LEGACY + "max-load-15 = 8\n")
    elif case == "linked":
        target = conf.rename(pi / "original")
        conf.symlink_to(target)
    elif case == "hardlink":
        os.link(conf, pi / "other")
    elif case == "writable":
        conf.chmod(0o666)
    elif case == "no-marker":
        conf.write_text(LEGACY.split("\n", 1)[1])
    before = conf.read_bytes()
    assert not watchdog.check(pi, setup=True)
    assert "WARNING" in capsys.readouterr().out
    assert conf.read_bytes() == before
    assert conf.is_symlink() == (case == "linked")


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_migration_preserves_original_and_allows_retry(pi, monkeypatch, operation):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)

    def fail(*args):
        raise OSError(errno.ENOSPC, "No space left")

    with monkeypatch.context() as patch:
        patch.setattr(watchdog.os, operation, fail)
        with pytest.raises(OSError, match="No space"):
            watchdog.check(pi, setup=True)
    assert list(conf.parent.iterdir()) == [conf]
    assert conf.read_text() == LEGACY
    assert watchdog.check(pi, setup=True)
    assert watchdog.check(pi)


@pytest.mark.parametrize("timeout,ok", [(15, True), (60, True), (61, False), (120, False)])
def test_pid1_timeout_must_be_at_most_60(pi, capsys, timeout, ok):
    process(pi, 1, "systemd", "/dev/watchdog0")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text(str(timeout))
    assert watchdog.check(pi, setup=True) is ok
    output = capsys.readouterr().out
    assert f"timeout {timeout} s" in output
    assert "95 s USB stability delay" not in output


def test_daemon_owner_fails_setup(pi, capsys):
    process(pi, 1, "systemd")
    process(pi, 10, "watchdog", "/dev/watchdog")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("15")
    assert watchdog.check(pi, setup=True) is False
    assert "daemon owns" in capsys.readouterr().out


def test_setup_disables_watchdog_service_without_stopping_it(monkeypatch):
    calls = []

    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(watchdog.subprocess, "run", runner)
    assert watchdog.retire_watchdog_daemon()
    assert calls == [["systemctl", "disable", "watchdog.service"]]


@pytest.mark.parametrize("change", ["owner", "inactive", "timeout", "config"])
def test_changes_during_migration_cancel_the_write(pi, monkeypatch, change):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    device = pi / "sys/class/watchdog/watchdog0"
    sync = watchdog.os.fsync

    def change_during_flush(fd):
        sync(fd)
        if change == "owner":
            (pi / "proc/1/fd/9").unlink()
            process(pi, 1003, "watchdog", "/dev/watchdog")
        elif change == "inactive":
            (device / "state").write_text("inactive")
        elif change == "timeout":
            (device / "timeout").write_text("120")
        else:
            conf.write_text("# updated by operator\n")

    monkeypatch.setattr(watchdog.os, "fsync", change_during_flush)
    with pytest.raises(OSError, match="changed"):
        watchdog.check(pi, setup=True)
    expected = "# updated by operator\n" if change == "config" else LEGACY
    assert conf.read_text() == expected
    assert list(conf.parent.iterdir()) == [conf]


def test_config_edit_is_detected_when_ctime_is_unchanged(pi, monkeypatch):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    real_lstat = Path.lstat
    frozen = {}
    edited = []

    def frozen_lstat(path):
        info = real_lstat(path)
        if path != conf or not edited:
            if path == conf and "ctime" not in frozen:
                frozen["ctime"] = info.st_ctime_ns
            return info
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_ino=info.st_ino,
            st_dev=info.st_dev,
            st_nlink=info.st_nlink,
            st_uid=info.st_uid,
            st_gid=info.st_gid,
            st_ctime_ns=frozen["ctime"],
        )

    sync = watchdog.os.fsync

    def edit_during_flush(fd):
        sync(fd)
        if not edited:
            conf.write_text("# updated by operator\n")
            edited.append(True)

    monkeypatch.setattr(Path, "lstat", frozen_lstat)
    monkeypatch.setattr(watchdog.os, "fsync", edit_during_flush)
    with pytest.raises(OSError, match="changed"):
        watchdog.check(pi, setup=True)
    assert conf.read_text() == "# updated by operator\n"


def test_directory_flush_failure_reports_uncertain_durability(pi, monkeypatch):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    sync = watchdog.os.fsync

    def fail_directory_flush(fd):
        if stat.S_ISDIR(watchdog.os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "directory flush failed")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(watchdog.os, "fsync", fail_directory_flush)
        for _ in range(2):
            with pytest.raises(OSError, match="directory flush failed"):
                watchdog.check(pi, setup=True)
            assert watchdog.check(pi)
    assert conf.read_text() == MIGRATED
    assert watchdog.check(pi, setup=True)
    assert watchdog.check(pi)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux O_PATH")
def test_path_reference_does_not_own_watchdog(pi):
    process(pi, 1, "systemd", "/dev/watchdog0")
    (pi / "proc/1/fdinfo/9").write_text(f"flags:\t{os.O_PATH:o}\n")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    assert not watchdog.check(pi, setup=True)
    assert conf.read_text() == LEGACY


@pytest.mark.parametrize("after_replace", [False, True])
def test_abrupt_exit_preserves_whole_config_and_retry(pi, after_replace):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o644)
    trap = pi / "systemctl"
    trap.write_text("#!/bin/sh\necho invoked > \"$0.invoked\"\nexit 99\n")
    trap.chmod(0o755)
    child = """
import os, sys
from pathlib import Path
from scripts import hardware_watchdog
hardware_watchdog.descriptor_number = lambda fd: "240:0"
hardware_watchdog.runtime_minute_configured = lambda: True
hardware_watchdog.watchdog_service_enabled = lambda runner=None: False
hardware_watchdog.retire_watchdog_daemon = lambda runner=None: False
replace = os.replace
def interrupt(source, target):
    if sys.argv[2] == "True":
        replace(source, target)
    os._exit(72)
os.replace = interrupt
hardware_watchdog.check(Path(sys.argv[1]), setup=True)
"""
    result = subprocess.run([sys.executable, "-B", "-c", child, str(pi), str(after_replace)],
                            cwd=REPO, timeout=10, env={**os.environ, "PATH": str(pi)})
    assert not (pi / "systemctl.invoked").exists()
    assert result.returncode == 72
    assert conf.read_text() == (MIGRATED if after_replace else LEGACY)
    assert bool(list(conf.parent.glob(".teslausb-watchdog-*.tmp"))) != after_replace
    assert watchdog.check(pi, setup=True)
    assert conf.read_text() == MIGRATED
    assert not list(conf.parent.glob(".teslausb-watchdog-*.tmp"))


def test_daemon_failure_then_recovery(pi, capsys):
    process(pi, 1, "systemd")
    process(pi, 10, "watchdog", "/dev/watchdog")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    assert not watchdog.check(pi, setup=True)
    (pi / "proc/10/fd/9").unlink()
    assert not watchdog.check(pi, setup=True)
    assert "unverified" in capsys.readouterr().out
    process(pi, 11, "wd_keepalive", "/dev/watchdog0")
    assert not watchdog.check(pi, setup=True)
    assert "fallback" in capsys.readouterr().out
    (pi / "proc/11/fd/9").unlink()
    process(pi, 12, "watchdog", "/dev/watchdog")
    assert not watchdog.check(pi, setup=True)
    assert conf.read_text() == LEGACY


def test_operator_replacement_at_directory_open_wins(pi, monkeypatch):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o600)
    original = os.open

    def replace_on_open(path, flags, *args, **kwargs):
        if path == conf.parent and flags & os.O_DIRECTORY:
            replacement = conf.with_suffix(".new")
            replacement.write_text("# operator change\n")
            replacement.replace(conf)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_on_open)
    watchdog.check(pi, setup=True)
    assert conf.read_text() == "# operator change\n"


def test_is_enabled_timeout_fails_closed():
    def runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 10)

    assert watchdog.watchdog_service_enabled(runner) is not True
    assert watchdog.retire_device_less_watchdog(runner) is False


def test_enabled_runtime_counts_as_enabled():
    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, "enabled-runtime\n", "")

    assert watchdog.watchdog_service_enabled(runner) is True


def test_retire_device_less_passes_runner_through(monkeypatch):
    seen = []

    def runner(cmd, **kwargs):
        seen.append(list(cmd))
        if cmd[:2] == ["systemctl", "is-enabled"]:
            return subprocess.CompletedProcess(cmd, 0, "enabled\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", watchdog.retire_watchdog_daemon)
    observed = (1, "systemd", 60, None)
    monkeypatch.setattr(watchdog, "runtime_minute_configured", lambda: True)
    monkeypatch.setattr(watchdog, "observe", lambda root: observed)
    assert watchdog.retire_device_less_watchdog(runner, root=REPO, observed=observed) is True
    assert ["systemctl", "disable", "watchdog.service"] in seen


def test_busy_migration_lock_preserves_original(pi):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o600)
    directory = os.open(conf.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            watchdog.check(pi, setup=True)
        assert conf.read_text() == LEGACY
        leftover = conf.parent / ".watchdog.conf.tmp"
        leftover.write_text("partial\n")
        with pytest.raises(BlockingIOError):
            watchdog.check_claim(pi, True, (1, "systemd", 60, None))
        assert leftover.exists()
    finally:
        os.close(directory)
    assert watchdog.check(pi, setup=True)
    assert conf.read_text() == MIGRATED


@pytest.mark.parametrize("change", ["fd", "state", "timeout", "identity"])
def test_owner_change_during_last_scan_cancels_write(pi, monkeypatch, change):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(LEGACY)
    conf.chmod(0o600)
    read = Path.read_text
    calls = 0

    def change_after_read(path, *args, **kwargs):
        nonlocal calls
        text = read(path, *args, **kwargs)
        if path == pi / "proc/1/comm":
            calls += 1
            if calls == 2:
                if change == "fd":
                    (pi / "proc/1/fd/9").unlink()
                else:
                    value = {"state": "inactive", "timeout": "120", "identity": "other"}[change]
                    (pi / "sys/class/watchdog/watchdog0" / change).write_text(value)
        return text

    monkeypatch.setattr(Path, "read_text", change_after_read)
    with pytest.raises(OSError, match="changed"):
        watchdog.check(pi, setup=True)
    assert calls == 2
    assert conf.read_text() == LEGACY


def test_setup_preserves_unrelated_recovery_files(pi):
    process(pi, 1, "systemd", "/dev/watchdog0")
    swap = pi / "etc/.watchdog.conf.swp"
    swap.write_text("operator edits")
    assert watchdog.check(pi, setup=True)
    assert swap.read_text() == "operator edits"


@pytest.mark.parametrize("rc,output,ok", [
    (1, "", False), (0, "alias", False), (1, "indirect", False),
    (1, "disabled", True), (1, "masked", True), (4, "not-found", True),
    (1, "enabled", False), (0, "disabled", False),
])
def test_retirement_requires_confirmed_state(rc, output, ok):
    def query(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, rc, output, "")

    assert watchdog.retire_device_less_watchdog(query) is ok


def test_setup_rejects_wrong_runtime_even_when_hardware_is_clamped(pi, monkeypatch):
    process(pi, 1, "systemd", "/dev/watchdog0")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("15")
    monkeypatch.setattr(watchdog, "runtime_minute_configured", lambda: False)
    assert not watchdog.check(pi, setup=True)


@pytest.mark.parametrize("rc,value,ok", [
    (0, "1min", True), (0, "60s", True), (0, "30s", False), (1, "1min", False),
])
def test_runtime_manager_property(rc, value, ok):
    def query(cmd, **kwargs):
        assert cmd == ["systemctl", "show", "--property=RuntimeWatchdogUSec", "--value"]
        return subprocess.CompletedProcess(cmd, rc, value, "")

    assert watchdog.runtime_minute_configured(query) is ok


def test_absent_daemon_requires_independent_load_state():
    def query(cmd, **kwargs):
        if cmd[1] == "is-enabled":
            return subprocess.CompletedProcess(cmd, 1, "", "not installed")
        assert cmd == ["systemctl", "show", "--property=LoadState", "--value", "watchdog.service"]
        return subprocess.CompletedProcess(cmd, 0, "not-found", "")

    assert watchdog.watchdog_service_enabled(query) is False


def test_setup_preserves_operator_dropin_and_priority(pi):
    dropin = pi / watchdog.RUNTIME_DROPIN
    dropin.parent.mkdir(parents=True)
    custom = "[Manager]\nRuntimeWatchdogSec=30s\n"
    dropin.write_text(custom)
    assert not watchdog.check(pi, setup=True)
    assert dropin.read_text() == custom
    assert "rm -f /etc/systemd/system/watchdog.service.d/teslausb-priority.conf" not in (REPO / "cleanup.sh").read_text()


@pytest.mark.parametrize("status", [0, 1])
def test_setup_only_announces_success_with_a_verified_owner(tmp_path, status):
    setup = (REPO / "setup_usb.sh").read_text()
    script = tmp_path / "scripts/present_usb.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\necho presented\n")
    script.chmod(0o755)
    result = subprocess.run(
        ["bash", "-ec", setup[setup.index('echo "USB gadget hardware detected.'):]],
        env=dict(os.environ, GADGET_DIR=str(tmp_path), watchdog_status=str(status)),
        capture_output=True, text=True,
    )
    assert "presented" in result.stdout
    assert result.returncode == status
    assert ("Setup complete!" in result.stdout) == (status == 0)


@pytest.mark.parametrize("reason", ["custom", "locked", "owner", "runtime"])
def test_retirement_requires_valid_config_and_fresh_ownership(pi, monkeypatch, reason):
    process(pi, 1, "systemd", "/dev/watchdog0")
    config = pi / "etc/watchdog.conf"
    original = "watchdog-device = /dev/watchdog\n" if reason == "custom" else LEGACY
    config.write_text(original)
    config.chmod(0o600)
    retired = []

    def enabled(runner=None):
        if reason == "owner":
            (pi / "proc/1/fd/9").unlink()
        if reason == "runtime":
            monkeypatch.setattr(watchdog, "runtime_minute_configured", lambda: False)
        return True

    monkeypatch.setattr(watchdog, "watchdog_service_enabled", enabled)
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: retired.append(True) or True)
    if reason == "locked":
        directory = os.open(config.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            with pytest.raises(BlockingIOError):
                watchdog.check(pi, setup=True)
        finally:
            os.close(directory)
    else:
        assert not watchdog.check(pi, setup=True)
    assert not retired
    assert config.read_text() == original


@pytest.mark.parametrize("config", ["max-load-15 = 8\n", MIGRATED + "ping = example.invalid\n"])
def test_enabled_custom_monitoring_is_never_disabled(pi, monkeypatch, config):
    process(pi, 1, "systemd", "/dev/watchdog0")
    conf = pi / "etc/watchdog.conf"
    conf.write_text(config)
    monkeypatch.setattr(watchdog, "watchdog_service_enabled", lambda runner=None: True)
    retired = []
    monkeypatch.setattr(watchdog, "retire_watchdog_daemon", lambda runner=None: retired.append(True) or True)
    assert not watchdog.check(pi, setup=True)
    assert not retired
    assert conf.read_text() == config
