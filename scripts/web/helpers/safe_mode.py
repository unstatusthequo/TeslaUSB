#!/usr/bin/env python3
"""Enter recovery on the third unresolved boot in ten minutes.

The post-USB and fallback timers mark a boot stable for the next startup.
Only a reboot clears the live recovery flag in /run.
"""

import fcntl
import json
import os
import sys
import time
from uuid import UUID

BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
STATE_DIR = "/var/lib/teslausb"
STATE_FILE = os.path.join(STATE_DIR, "boot_count")
SAFE_MODE_FLAG = "/run/teslausb-safe-mode"

MAX_BOOTS = 3
WINDOW_SECONDS = 600  # 10 minutes


def _boot_id():
    with open(BOOT_ID_FILE) as f:
        return f.read().strip()


def _read_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        if (
            isinstance(data, dict)
            and isinstance(data.get("boot_id"), str)
            and str(UUID(data["boot_id"])) == data["boot_id"]
            and type(data.get("count")) is int
            and 1 <= data["count"] <= MAX_BOOTS
            and type(data.get("first_ts")) in (int, float)
            and 0 <= data["first_ts"] < float("inf")
            and isinstance(data.get("stable"), bool)
        ):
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


def check_and_increment():
    """Return the same recovery decision for every check of one Linux boot."""
    boot_id = _boot_id()
    state = _read_state()
    if state and state["boot_id"] == boot_id:
        _sync_published_state()
        return state["count"] >= MAX_BOOTS

    now = time.time()
    count, first_ts = 1, now
    if state and not state["stable"] and now <= state["first_ts"] + WINDOW_SECONDS:
        count = min(state["count"] + 1, MAX_BOOTS)
        # A Pi without an RTC may lose wall time on each power cut.
        first_ts = min(state["first_ts"], now)

    _write_state(dict(boot_id=boot_id, count=count, first_ts=first_ts, stable=False))
    return count >= MAX_BOOTS


def mark_stable():
    state = _read_state()
    if not state or state["boot_id"] != _boot_id():
        return
    if state["stable"]:
        _sync_published_state()
        return
    state["stable"] = True
    _write_state(state)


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
        print("Usage: safe_mode.py [check|stable|clear]", file=sys.stderr)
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

    if action in ("stable", "clear"):
        if action == "clear":
            time.sleep(WINDOW_SECONDS)
        mark_stable()
        return 0

    print(f"Unknown action: {action}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
