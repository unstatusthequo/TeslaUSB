import re
import shlex
import sys
import time
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from helpers import safe_mode


def unit(name):
    config = ConfigParser(interpolation=None)
    config.read(Path(__file__).resolve().parents[1] / "templates" / f"{name}.service")
    return config


@pytest.fixture
def run(tmp_path, monkeypatch):
    boot_id = tmp_path / "boot_id"
    delays = []
    monkeypatch.setattr(safe_mode, "BOOT_ID_FILE", str(boot_id), raising=False)
    monkeypatch.setattr(safe_mode, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(safe_mode, "STATE_FILE", str(tmp_path / "boot_count"))

    def invoke(boot, seconds, action="check"):
        boot_id.write_text(f"{UUID(int=boot)}\n")
        # /run is new each boot. Only /var/lib survives power loss.
        flag = tmp_path / f"flag-{boot}"
        monkeypatch.setattr(safe_mode, "SAFE_MODE_FLAG", str(flag))
        clock = SimpleNamespace(
            time=lambda: 1700000000 + seconds, strftime=time.strftime, sleep=delays.append
        )
        monkeypatch.setattr(safe_mode, "time", clock)
        monkeypatch.setattr(sys, "argv", ["safe_mode.py", action])
        return safe_mode.main(), flag.exists()

    invoke.delays = delays
    return invoke


@pytest.mark.parametrize("interval, presentation, third_boot", [
    (120, 10, (0, False)),
    (60, 10, (2, True)),
    (120, 21.451, (0, False)),
    (120, 26, (2, True)),
    (130, 26, (0, False)),
])
def test_recovery_depends_on_whether_usb_stabilized(run, interval, presentation, third_boot):
    post = unit("present_usb_on_boot")["Service"].get("ExecStartPost", "")
    results = []
    for boot, start in enumerate((0, interval, 2 * interval), 1):
        result = run(boot, start)
        results.append(result)
        if result == (0, False) and post:
            cmd = shlex.split(post)
            delay = next(arg.split("=")[1] for arg in cmd if arg.startswith("--on-active="))
            usb_ready = start + presentation
            deadline = usb_ready + int(delay.removesuffix("s"))
            if deadline < start + interval:
                assert run(boot, deadline, cmd[-1]) == (0, False)
    assert results == [(0, False), (0, False), third_boot]


def test_interrupted_startups_trip_recovery_even_with_retries(run):
    for boot, start in enumerate((0, 120, 240), 1):
        expected = (2, True) if boot == 3 else (0, False)
        assert run(boot, start) == expected
        assert run(boot, start + 5) == expected


def test_retry_after_stability_cannot_reopen_streak(run):
    assert run(1, 0) == (0, False)
    assert run(1, 105, "stable") == (0, False)
    assert run(1, 110) == (0, False)
    assert run(2, 120) == (0, False)
    assert run(3, 240) == (0, False)
    assert run(4, 360) == (2, True)


@pytest.mark.parametrize("times", [(0, 300, 600), (0, 0, 0), (120, 60, 0)])
def test_failed_boot_loop_within_window_or_without_rtc(run, times):
    assert [run(i, t) for i, t in enumerate(times, 1)] == [(0, False), (0, False), (2, True)]


def test_expiry_and_clock_rollback_reanchor_window(run):
    assert run(1, 120) == (0, False)
    assert run(2, 0) == (0, False)
    assert run(3, 601) == (0, False)
    assert run(4, 602) == (0, False)
    assert run(5, 603) == (2, True)


@pytest.mark.parametrize("action", ["stable", "clear"])
def test_stable_recovery_only_releases_next_boot(run, action):
    for boot in (1, 2, 3):
        run(boot, 0)
    assert run(3, 600, action) == (0, True)
    assert run.delays == ([600] if action == "clear" else [])
    assert run(3, 601) == (2, True)
    assert run(4, 0) == (0, False)


@pytest.mark.parametrize("bad_state", [
    "{", "null", "[]", '{"count": 2, "first_ts": 1700000000}',
    '{"count": 2, "first_ts": null, "boot_id": "invalid", "stable": false}',
])
def test_invalid_or_legacy_counter_starts_fresh(run, bad_state):
    Path(safe_mode.STATE_FILE).write_text(bad_state)
    assert run(1, 0) == (0, False)
    assert run(2, 120) == (0, False)
    assert run(3, 240) == (2, True)


def test_stale_timer_cannot_mark_another_boot_stable(run):
    run(1, 0)
    assert run(2, 120, "stable") == (0, False)
    run(2, 121)
    assert run(3, 240) == (2, True)


def test_only_successful_usb_start_arms_short_timer_and_recovery_keeps_ap():
    check = unit("teslausb-safe-mode")["Service"]
    usb = unit("present_usb_on_boot")
    helper = "__GADGET_DIR__/scripts/web/helpers/safe_mode.py"
    assert check["ExecStart"] == f"/usr/bin/python3 {helper} check"
    assert check["SuccessExitStatus"] == "2"
    assert usb["Unit"]["ConditionPathExists"] == "!/run/teslausb-safe-mode"
    assert "teslausb-safe-mode.service" in usb["Unit"]["After"].split()
    assert "ConditionPathExists" not in unit("wifi-monitor")["Unit"]
    assert usb["Service"]["Type"] == "oneshot"
    assert usb["Service"]["ExecStart"] == "/bin/bash __GADGET_DIR__/scripts/present_usb.sh --boot"
    for service, delay in [(usb["Service"], 95), (check, 600)]:
        command = shlex.split(service["ExecStartPost"])
        assert command[0] == "-/usr/bin/systemd-run"
        assert "--no-block" in command
        assert f"--on-active={delay}s" in command
        assert "--timer-property=AccuracySec=1s" in command
        assert command[-3:] == ["/usr/bin/python3", helper, "stable"]


@pytest.mark.parametrize("reset", [60, 90], ids=["trixie", "legacy-daemon"])
def test_watchdog_resets_and_recording_cuts_across_clock_jumps(run, tmp_path, monkeypatch, reset):
    from helpers import session

    usb = unit("present_usb_on_boot")["Service"]
    delay, = re.findall(r"--on-active=(\d+)s", usb["ExecStartPost"])
    stable = int(delay)
    assert int(usb["TimeoutStartSec"]) == 60
    assert reset < stable

    monkeypatch.setattr(session, "RECORD", tmp_path / "session.json")
    monkeypatch.setattr(session, "SYNCED", tmp_path / "synchronized")
    monkeypatch.setattr(session, "_boot_id", safe_mode._boot_id)

    def start(boot, seconds, expected):
        assert run(boot, seconds) == expected
        monkeypatch.setattr(session, "time", safe_mode.time)
        session.begin()
        observed = session.status()
        assert observed["result"] == ("unknown" if boot == 1 else "interrupted")
        assert observed["time_confidence"] == "unverified"
        assert run(boot, seconds + 86400) == expected
        monkeypatch.setattr(session, "time", safe_mode.time)
        session.begin()
        assert session.status() == observed

    for boot, seconds in enumerate((240, 120, 0), 1):
        start(boot, seconds, (0, False))
        assert run(boot, seconds + stable, "stable") == (0, False)

    start(4, 0, (0, False))
    start(5, reset, (0, False))
    start(6, 2 * reset, (2, True))
    assert run(6, 2 * reset + 600, "stable") == (0, True)
    start(7, 0, (0, False))
