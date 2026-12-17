"""Exercise setup with saved watchdog observations, never live devices."""
import errno
import subprocess
from pathlib import Path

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


LEGACY = """# TeslaUSB Hardware Watchdog Configuration
# Watchdog device
watchdog-device = /dev/watchdog
watchdog-timeout = 90

max-load-1 = 24
max-load-5 = 16
realtime = yes
priority = 1
"""


def process(root, pid, name, target=None):
    directory = root / "proc" / str(pid)
    (directory / "fd").mkdir(parents=True)
    (directory / "comm").write_text(name + "\n")
    if target:
        (directory / "fd/9").symlink_to(target)


@pytest.fixture
def pi(tmp_path):
    device = tmp_path / "sys/class/watchdog/watchdog0"
    device.mkdir(parents=True)
    (device / "identity").write_text("Broadcom BCM2835 Watchdog timer\n")
    (device / "state").write_text("active\n")
    (device / "timeout").write_text("60\n")
    (tmp_path / "etc").mkdir()
    (tmp_path / "proc").mkdir()
    return tmp_path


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
    expected = LEGACY.replace("watchdog-device", "# watchdog-device").replace(
        "watchdog-timeout", "# watchdog-timeout")
    assert conf.read_text() == expected
    assert conf.stat().st_mode & 0o777 == 0o644
    after = conf.stat()
    assert watchdog.check(pi, setup=True)
    assert watchdog.check(pi)
    assert conf.stat().st_ino == after.st_ino



@pytest.mark.parametrize("name,ok,message", [
    ("watchdog", True, "daemon owns"),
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
    assert conf.read_text() == LEGACY


@pytest.mark.parametrize("case", ["missing", "inactive", "unknown", "duplicate",
                                  "no-fd", "zero", "custom", "linked", "no-marker"])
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


def test_long_timeout_reports_stability_risk(pi, capsys):
    process(pi, 1, "systemd", "/dev/watchdog")
    (pi / "sys/class/watchdog/watchdog0/timeout").write_text("120")
    assert watchdog.check(pi)
    assert "95 s USB stability delay" in capsys.readouterr().out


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


def test_directory_flush_failure_reports_uncertain_durability(pi, monkeypatch):
    import stat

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
        with pytest.raises(OSError, match="directory flush failed"):
            watchdog.check(pi, setup=True)
    assert "# watchdog-device = /dev/watchdog" in conf.read_text()
    assert watchdog.check(pi, setup=True)
    assert watchdog.check(pi)
