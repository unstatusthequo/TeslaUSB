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
    monkeypatch.setattr(safe_mode, "_process_start", lambda: safe_mode._clock.monotonic())
    boot_id = tmp_path / "boot_id"
    delays = []
    origins = {}
    usb = {"bound": True}
    monkeypatch.setattr(safe_mode, "BOOT_ID_FILE", str(boot_id), raising=False)
    monkeypatch.setattr(safe_mode, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(safe_mode, "STATE_FILE", str(tmp_path / "boot_count"))
    monkeypatch.setattr(safe_mode, "_usb_bound", lambda: usb["bound"])
    camera_ro = tmp_path / "lun0_ro"
    camera_ro.write_text("0\n")
    camera_file = tmp_path / "lun0_file"
    camera_file.write_text("/backing.img\n")
    monkeypatch.setattr(
        safe_mode, "_camera_path",
        lambda name: str(camera_ro if name == "ro" else camera_file),
    )
    monkeypatch.setattr(safe_mode.os, "geteuid", lambda: 0)
    monkeypatch.setattr(safe_mode, "primary_timer_active", lambda deadline=None: False)
    usb["camera_ro"] = camera_ro
    usb["camera_file"] = camera_file

    def prepare(boot, seconds):
        boot_id.write_text(f"{UUID(int=boot)}\n")
        origins.setdefault(boot, seconds)
        # /run is new each boot. Only /var/lib survives power loss.
        flag = tmp_path / f"flag-{boot}"
        monkeypatch.setattr(safe_mode, "SAFE_MODE_FLAG", str(flag))
        clock = SimpleNamespace(
            time=lambda: 1700000000 + seconds, strftime=time.strftime, sleep=delays.append
        )
        monkeypatch.setattr(safe_mode, "time", clock)
        monkeypatch.setattr(safe_mode, "_boot_seconds", lambda: seconds - origins[boot])
        return flag

    def invoke(boot, seconds, action="check"):
        flag = prepare(boot, seconds)
        monkeypatch.setattr(sys, "argv", ["safe_mode.py", *str(action).split()])
        return safe_mode.main(), flag.exists()

    def arm(boot, seconds):
        usb["bound"] = True
        prepare(boot, seconds)
        generation = safe_mode.arm()
        assert generation is not None
        return generation

    def drop(boot, seconds):
        usb["bound"] = False
        prepare(boot, seconds)
        assert safe_mode.drop()

    invoke.prepare = prepare
    invoke.delays = delays
    invoke.arm = arm
    invoke.drop = drop
    invoke.usb = usb
    invoke.origins = origins
    return invoke


@pytest.mark.parametrize("verb", ["arm", "drop", "cancel"])
def test_reject_unscheduled_changes(run, verb, monkeypatch, capsys):
    monkeypatch.setattr(safe_mode, "cancel_primary_timer", lambda: True)
    assert run(1, 0) == (0, False)
    assert run(1, 10, verb) == (1, False)
    assert "Unknown action" in capsys.readouterr().err


def finish_primary(run, boot, seconds, generation):
    result = run(boot, seconds, f"stable {generation}")
    if result[0] == 0:
        return run(boot, seconds, f"commit {generation}")
    return result


def stabilize(run, boot, arm_at, done_at):
    generation = run.arm(boot, arm_at)
    return finish_primary(run, boot, done_at, generation)


@pytest.mark.parametrize("interval, presentation, third_boot", [
    (120, 10, (0, False)),
    (60, 10, (2, True)),
    (120, 21.451, (0, False)),
    (120, 26, (2, True)),
    (130, 26, (0, False)),
])
def test_recovery_depends_on_whether_usb_stabilized(run, interval, presentation, third_boot):
    results = []
    for boot, start in enumerate((0, interval, 2 * interval), 1):
        result = run(boot, start)
        results.append(result)
        if result == (0, False):
            helper = Path(__file__).resolve().parents[1] / "scripts/web/helpers/safe_mode.py"
            delay, = re.findall(r"--on-active=(\d+)s", helper.read_text())
            usb_ready = start + presentation
            deadline = usb_ready + int(delay.removesuffix("s"))
            if deadline < start + interval:
                assert stabilize(run, boot, usb_ready, deadline) == (0, False)
    assert results == [(0, False), (0, False), third_boot]


def test_interrupted_startups_trip_recovery_even_with_retries(run):
    for boot, start in enumerate((0, 120, 240), 1):
        expected = (2, True) if boot == 3 else (0, False)
        assert run(boot, start) == expected
        assert run(boot, start + 5) == expected


def test_resolved_boot_between_unresolved_boots_resets_streak(run):
    assert run(1, 0) == run(2, 100) == (0, False)
    assert stabilize(run, 2, 101, 196) == (0, False)
    assert run(3, 200) == run(4, 300) == (0, False)
    assert run(5, 400) == (2, True)


def test_retry_after_stability_cannot_reopen_streak(run):
    assert run(1, 0) == (0, False)
    assert stabilize(run, 1, 10, 105) == (0, False)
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


@pytest.mark.parametrize("action", ["fallback", "clear"])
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
    assert run(2, 120, "stable 1") == (1, False)
    run(2, 121)
    assert run(3, 240) == (2, True)


def test_only_successful_usb_start_arms_short_timer_and_recovery_keeps_ap():
    check = unit("teslausb-safe-mode")["Service"]
    usb = unit("present_usb_on_boot")
    helper = "__GADGET_DIR__/scripts/web/helpers/safe_mode.py"
    assert check["ExecStart"] == f"/usr/bin/python3 -I {helper} check"
    assert check["SuccessExitStatus"] == "2"
    assert usb["Unit"]["ConditionPathExists"] == "!/run/teslausb-safe-mode"
    assert "teslausb-safe-mode.service" in usb["Unit"]["After"].split()
    assert "ConditionPathExists" not in unit("wifi-monitor")["Unit"]
    assert usb["Service"]["Type"] == "oneshot"
    assert usb["Service"]["ExecStart"] == "/bin/bash __GADGET_DIR__/scripts/present_usb.sh --boot"
    assert "ExecStartPost" not in usb["Service"]
    present = (Path(__file__).resolve().parents[1] / "scripts/present_usb.sh").read_text()
    lock_at = present.index("\nlock_usb_mode\n")
    assert lock_at < present.index("\n    activate_usb_stability --keep-live\n")
    assert lock_at < present.index("\nactivate_usb_stability\n")
    assert present.count("activate_usb_stability") >= 3
    fallback = check["ExecStartPost"]
    fallback_cmd = shlex.split(fallback)
    assert fallback_cmd[0] == "-/usr/bin/systemd-run"
    assert "--collect" in fallback_cmd
    assert "--no-block" in fallback_cmd
    assert "--on-active=600s" in fallback_cmd
    assert "--timer-property=AccuracySec=1s" in fallback_cmd
    assert fallback_cmd[-4:] == ["/usr/bin/python3", "-I", helper, "fallback"]


@pytest.mark.parametrize("clamped", [True, False], ids=["bcm2835-clamp", "trixie"])
def test_watchdog_resets_and_recording_cuts_across_clock_jumps(run, tmp_path, monkeypatch, clamped):
    from helpers import session
    from scripts.hardware_watchdog import RUNTIME_DROPIN_TEXT

    runtime = ConfigParser()
    runtime.read_string(RUNTIME_DROPIN_TEXT)
    assert runtime["Manager"]["RuntimeWatchdogSec"] == "60s"
    reset = 15 if clamped else int(runtime["Manager"]["RuntimeWatchdogSec"][:-1])

    usb = unit("present_usb_on_boot")["Service"]
    helper = Path(__file__).resolve().parents[1] / "scripts/web/helpers/safe_mode.py"
    delay, = re.findall(r"--on-active=(\d+)s", helper.read_text())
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
        assert stabilize(run, boot, seconds, seconds + stable) == (0, False)

    start(4, 0, (0, False))
    start(5, reset, (0, False))
    start(6, 2 * reset, (2, True))
    assert run(6, 2 * reset + 600, "fallback") == (0, True)
    start(7, 0, (0, False))


def test_rolling_unresolved_window(run):
    assert [run(i, t)[0] for i, t in enumerate((0, 500, 650, 700), 1)] == [0, 0, 0, 2]


def test_rolling_window_expires_oldest_and_resets_after_success(run):
    for boot, seconds in enumerate((0, 500, 1101, 1102), 1):
        assert run(boot, seconds) == (0, False)
    assert run(4, 1702, "fallback") == (0, False)
    assert run(5, 1702) == (0, False)
    assert run(6, 1702) == (0, False)
