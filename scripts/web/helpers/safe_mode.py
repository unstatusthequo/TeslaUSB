#!/usr/bin/env python3
"""Enter recovery on the third unresolved boot in ten minutes.

Primary stability requires a matching USB activation, 95 continuous seconds,
and a commit marker written only after the completed record's directory sync
returns. The marker is the next boot's evidence of completion. A visible
stable or complete flag is not enough. The 600-second fallback is a separate
recovery release. Only a reboot clears /run.

A process cannot record its own future successful exit. Power loss after the
commit marker becomes durable, and before the helper exits, can still leave a
committed record. If the commit finishes at or after 150 seconds and unlinking
the marker then fails, the next boot can still see that marker. Unlinking the
marker before the directory sync can also let the marker reappear after power
loss. Physical media durability stays unproven. A same-boot retry does not
finish a completion whose marker was not committed.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from uuid import UUID

BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
STATE_DIR = "/var/lib/teslausb"
STATE_FILE = os.path.join(STATE_DIR, "boot_count")
SAFE_MODE_FLAG = "/run/teslausb-safe-mode"
UDC_FILE = "/sys/kernel/config/usb_gadget/teslausb/UDC"

MAX_BOOTS = 3
WINDOW_SECONDS = 600  # 10 minutes
STABILITY_SECONDS = 95
PRIMARY_DEADLINE = 150


def _boot_id():
    with open(BOOT_ID_FILE) as f:
        return f.read().strip()


def _boot_seconds():
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is not None:
        try:
            return time.clock_gettime(clock)
        except OSError:
            pass
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def _usb_bound():
    try:
        with open(UDC_FILE) as f:
            return bool(f.read().strip())
    except OSError:
        return False


def _legacy(state):
    return "activation" not in state


def _commit_path():
    return os.path.join(STATE_DIR, "boot_commit")


def _lock_path():
    return os.path.join(STATE_DIR, "boot_count.lock")


@contextmanager
def _locked():
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(_lock_path(), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _commit_token(state):
    return {
        "boot_id": state.get("boot_id"),
        "kind": state.get("stable_kind"),
        "activation": state.get("stable_activation"),
        "stable_boot_s": state.get("stable_boot_s"),
    }


def _committed(state):
    try:
        with open(_commit_path()) as f:
            token = json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return False
    return token == _commit_token(state)


def _write_commit(state):
    path = _commit_path()
    tmp = path + ".tmp"
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with open(tmp, "w") as f:
            json.dump(_commit_token(state), f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.fsync(directory)
    finally:
        os.close(directory)


def _clear_commit():
    try:
        os.unlink(_commit_path())
    except FileNotFoundError:
        return
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _resolved(state):
    if not state or not state.get("stable"):
        return False
    if _legacy(state):
        return True
    if not state.get("complete") or not _committed(state):
        return False
    if state.get("stable_kind") == "fallback":
        return True
    return (
        state.get("stable_kind") == "primary"
        and type(state.get("stable_activation")) is int
        and state["stable_activation"] >= 1
        and type(state.get("stable_boot_s")) in (int, float)
        and 0 <= state["stable_boot_s"] < PRIMARY_DEADLINE
    )


def _read_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        if not (
            isinstance(data, dict)
            and isinstance(data.get("boot_id"), str)
            and str(UUID(data["boot_id"])) == data["boot_id"]
            and type(data.get("count")) is int
            and 1 <= data["count"] <= MAX_BOOTS
            and type(data.get("first_ts")) in (int, float)
            and 0 <= data["first_ts"] < float("inf")
            and isinstance(data.get("stable"), bool)
        ):
            return None
        if "activation" in data and not (
            type(data.get("activation")) is int
            and data["activation"] >= 0
            and isinstance(data.get("bound"), bool)
            and isinstance(data.get("complete"), bool)
            and (
                data.get("armed_boot_s") is None
                or type(data.get("armed_boot_s")) in (int, float)
            )
        ):
            return None
        return data
    except (FileNotFoundError, ValueError):
        pass
    return None


def _write_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    tmp = STATE_FILE + ".tmp"
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with open(tmp, "w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
        os.fsync(directory)
    finally:
        os.close(directory)


def _sync_published_state():
    """A prior replace may be visible even when its directory sync failed."""
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        os.fsync(directory)
    finally:
        os.close(directory)


def _fresh_boot_state(boot_id, count, first_ts):
    return dict(
        boot_id=boot_id,
        count=count,
        first_ts=first_ts,
        stable=False,
        activation=0,
        armed_boot_s=None,
        bound=False,
        complete=False,
    )


def check_and_increment():
    """Return the same recovery decision for every check of one Linux boot."""
    with _locked():
        boot_id = _boot_id()
        state = _read_state()
        if state and state["boot_id"] == boot_id:
            _sync_published_state()
            return state["count"] >= MAX_BOOTS

        now = time.time()
        count, first_ts = 1, now
        if state and not _resolved(state) and now <= state["first_ts"] + WINDOW_SECONDS:
            count = min(state["count"] + 1, MAX_BOOTS)
            # A Pi without an RTC may lose wall time on each power cut.
            first_ts = min(state["first_ts"], now)

        _clear_commit()
        _write_state(_fresh_boot_state(boot_id, count, first_ts))
        return count >= MAX_BOOTS


def _same_boot_state():
    state = _read_state()
    if not state or state["boot_id"] != _boot_id():
        return None
    return state


def current_activation():
    state = _same_boot_state()
    if not state or _legacy(state) or not state.get("bound") or state["activation"] < 1:
        return None
    return state["activation"]


def arm():
    with _locked():
        state = _same_boot_state()
        if not state or _legacy(state) or not _usb_bound():
            return None
        # Every accepted bind starts a new activation. Reusing a generation
        # after a failed drop would credit the previous presentation.
        state["activation"] = int(state.get("activation") or 0) + 1
        state["armed_boot_s"] = _boot_seconds()
        state["bound"] = True
        if not state.get("complete"):
            state["stable"] = False
        _write_state(state)
        # Accept the arm only after the record is durable.
        state["armed_boot_s"] = _boot_seconds()
        _write_state(state)
        return state["activation"]


def drop():
    with _locked():
        state = _same_boot_state()
        if not state or _legacy(state):
            return
        if not state.get("bound"):
            _sync_published_state()
            return
        state["bound"] = False
        if not state.get("complete"):
            state["stable"] = False
        _write_state(state)


def _continuous(state, generation):
    return (
        state.get("bound")
        and state.get("activation") == generation
        and _usb_bound()
        and type(state.get("armed_boot_s")) in (int, float)
    )


def _revert_primary(state):
    _clear_commit()
    state["stable"] = False
    state["complete"] = False
    state.pop("stable_kind", None)
    state.pop("stable_activation", None)
    state.pop("stable_boot_s", None)
    _write_state(state)


def _finish_primary(state, generation):
    if not _continuous(state, generation) or _boot_seconds() >= PRIMARY_DEADLINE:
        _revert_primary(state)
        return False
    _write_commit(state)
    if not _continuous(state, generation) or _boot_seconds() >= PRIMARY_DEADLINE:
        _revert_primary(state)
        return False
    return True


def mark_primary(generation):
    with _locked():
        state = _same_boot_state()
        if not state or _legacy(state) or generation is None:
            return False
        if _resolved(state) and state.get("stable_kind") == "primary":
            if state.get("stable_activation") != generation:
                return False
            _sync_published_state()
            return state["stable_boot_s"] < PRIMARY_DEADLINE
        if state.get("complete") and state.get("stable_kind") == "primary":
            # A visible completion without a matching marker is not success.
            # Do not finish that marker on a later call.
            return False
        if not _continuous(state, generation):
            return False
        now = _boot_seconds()
        if now - state["armed_boot_s"] < STABILITY_SECONDS or now >= PRIMARY_DEADLINE:
            return False
        state["stable"] = True
        state["complete"] = False
        state["stable_kind"] = "primary"
        state["stable_activation"] = generation
        _write_state(state)
        if not _continuous(state, generation) or _boot_seconds() >= PRIMARY_DEADLINE:
            _revert_primary(state)
            return False
        state["complete"] = True
        state["stable_boot_s"] = _boot_seconds()
        if state["stable_boot_s"] >= PRIMARY_DEADLINE:
            _revert_primary(state)
            return False
        _write_state(state)
        try:
            return _finish_primary(state, generation)
        except Exception:
            try:
                _revert_primary(state)
            except OSError:
                pass
            raise


def mark_fallback():
    with _locked():
        state = _same_boot_state()
        if not state:
            return
        if _resolved(state):
            _sync_published_state()
            return
        state["stable"] = True
        state["complete"] = True
        state["stable_kind"] = "fallback"
        _write_state(state)
        if _legacy(state):
            return
        _write_commit(state)


PRIMARY_TIMER = "teslausb-primary-stable"


def cancel_primary_timer():
    """Stop a pending primary timer before USB is unbound."""
    subprocess.run(
        ["systemctl", "stop", "--no-block", f"{PRIMARY_TIMER}.timer", f"{PRIMARY_TIMER}.service"],
        capture_output=True, text=True, check=False,
    )
    subprocess.run(
        ["systemctl", "reset-failed", f"{PRIMARY_TIMER}.timer", f"{PRIMARY_TIMER}.service"],
        capture_output=True, text=True, check=False,
    )


def schedule_primary_timer():
    """Replace any pending primary timer with one for the current activation."""
    cancel_primary_timer()
    generation = current_activation()
    if generation is None:
        return False
    result = subprocess.run(
        [
            "systemd-run", f"--unit={PRIMARY_TIMER}", "--collect",
            "--property=CollectMode=inactive-or-failed", "--no-block",
            "--on-active=95s", "--timer-property=AccuracySec=1s",
            "/usr/bin/python3", os.path.abspath(__file__), "stable", str(generation),
        ],
        capture_output=True, text=True, check=False,
    )
    return result.returncode == 0


def enter_safe_mode():
    """Create the safe-mode flag file so other services know to skip."""
    with open(SAFE_MODE_FLAG, "w") as f:
        f.write(f"Safe mode activated at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Reason: {MAX_BOOTS} unresolved boots within {WINDOW_SECONDS}s\n")
        f.write("SSH and AP are available. TeslaUSB services skipped.\n")
        f.flush()
        os.fsync(f.fileno())


def main():
    if len(sys.argv) < 2:
        print(
            "Usage: safe_mode.py [check|arm|drop|current|cancel|schedule|stable|fallback|clear]",
            file=sys.stderr,
        )
        return 1

    action = sys.argv[1]

    if action == "check":
        if check_and_increment():
            enter_safe_mode()
            print(f"SAFE MODE: {MAX_BOOTS} unresolved boots in {WINDOW_SECONDS}s, "
                  "skipping TeslaUSB services. SSH and AP remain available.",
                  file=sys.stderr)
            return 2  # Exit code 2 = safe mode activated
        return 0  # Normal boot

    if action == "arm":
        generation = arm()
        if generation is None:
            return 1
        print(generation)
        return 0

    if action == "drop":
        drop()
        return 0

    if action == "cancel":
        cancel_primary_timer()
        return 0

    if action == "schedule":
        return 0 if schedule_primary_timer() else 1

    if action == "current":
        generation = current_activation()
        if generation is None:
            return 1
        print(generation)
        return 0

    if action == "stable":
        if len(sys.argv) < 3:
            print(
                "stable requires the activation generation. "
                "Upgrade present_usb_on_boot.service and teslausb-safe-mode.service together.",
                file=sys.stderr,
            )
            return 1
        try:
            generation = int(sys.argv[2])
        except ValueError:
            return 1
        return 0 if mark_primary(generation) else 1

    if action in ("fallback", "clear"):
        if action == "clear":
            time.sleep(WINDOW_SECONDS)
        mark_fallback()
        return 0

    print(f"Unknown action: {action}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
