#!/usr/bin/env python3
"""Enter recovery on the third unresolved boot in ten minutes.

`stable` must finish before 150 seconds. `commit` then writes the marker.
The next boot resolves only a matching marker. A missing marker leaves
recovery in place. After 600 seconds a fallback marker may resolve the
streak. It never counts as primary success.
"""

import fcntl
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from uuid import UUID

_clock = time

BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
STATE_DIR = "/var/lib/teslausb"
STATE_FILE = os.path.join(STATE_DIR, "boot_count")
SAFE_MODE_FLAG = "/run/teslausb-safe-mode"
UDC_FILE = "/sys/kernel/config/usb_gadget/teslausb/UDC"
POISON_FILE = "/run/teslausb/primary-poisoned"

MAX_BOOTS = 3
WINDOW_SECONDS = 600  # 10 minutes
STABILITY_SECONDS = 95
PRIMARY_DEADLINE = 150
ARM_MARGIN_S = 10
ARM_CUTOFF_S = PRIMARY_DEADLINE - STABILITY_SECONDS - ARM_MARGIN_S
REBIND_BUDGET_S = 20
DISCONNECT_BUDGET_S = REBIND_BUDGET_S / 2  # Leave half for reconnecting.
LOCK_WAIT_S = 3
BOOT_CANCEL_BUDGET_S = 4
BOOT_CANCEL_CUTOFF_S = 4.5  # Reserve half a second for the flag before timeout 5.
ACTIVATE_BUDGET_S = 25
CLEANUP_CUTOFF_S = 28


def _process_start():
    """Linux reports field 22 in boot ticks, including interpreter startup."""
    with open("/proc/self/stat") as stat_file:
        ticks = int(stat_file.read().rsplit(")", 1)[1].split()[19])
    start = ticks / os.sysconf("SC_CLK_TCK")
    now = _clock.monotonic()
    return now - (_clock.clock_gettime(_clock.CLOCK_BOOTTIME) - start)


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


def _udc_path():
    return UDC_FILE


def _usb_bound():
    try:
        with open(_udc_path()) as f:
            return bool(f.read().strip())
    except OSError:
        return False


def _camera_path(name):
    gadget = os.path.dirname(_udc_path())
    return os.path.join(gadget, "functions/mass_storage.usb0/lun.0", name)


def _camera_writable():
    try:
        with open(_camera_path("ro")) as f:
            return f.read().strip() == "0"
    except OSError:
        return False


def _camera_backed():
    try:
        with open(_camera_path("file")) as f:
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
def _locked(timeout=None):
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(_lock_path(), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = _clock.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if _clock.monotonic() >= deadline:
                        raise TimeoutError("state lock timed out")
                    _clock.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _read_commit():
    try:
        with open(_commit_path()) as f:
            token = json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return token if isinstance(token, dict) else None


def _write_token(path, token, can_publish=None):
    parent = os.path.dirname(path)
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        prefix = f"{os.path.basename(path)}.{UUID(token['boot_id']).hex}."
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=prefix, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(token, f)
                f.flush()
                os.fsync(f.fileno())
            if can_publish is not None and not can_publish():
                return False
            os.replace(tmp, path)
            os.fsync(directory)
            return True
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)


def _discard_abandoned_tokens(boot_id):
    # Revocation writers need not hold boot_count.lock. Only a different
    # Linux boot ID proves the writer can no longer publish its file.
    current = UUID(boot_id).hex
    try:
        with os.scandir(STATE_DIR) as entries:
            for entry in entries:
                match = re.fullmatch(r"boot_(?:commit|revoked)\.([0-9a-f]{32})\.[a-z0-9_]+\.tmp", entry.name)
                if match and match[1] != current and entry.is_file(follow_symlinks=False):
                    os.unlink(entry.path)
    except OSError as error:
        print(f"Cannot clean up interrupted boot writes: {error}", file=sys.stderr)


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


@contextmanager
def _revocation_lock(mode):
    # Poison writers must work even when boot_count.lock is wedged. They
    # can publish concurrently, but cannot race a quarantine rename.
    fd = os.open(os.path.join(STATE_DIR, "boot_revoked.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def _revocation_identity():
    try:
        info = os.lstat(os.path.join(STATE_DIR, "boot_revoked"))
    except FileNotFoundError:
        return None
    except OSError as error:
        print(f"Cannot identify USB revocation: {error}", file=sys.stderr)
        return None
    return [info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size]


def _quarantine_revocation(previous, current):
    identity = current.get("revocation_identity")
    if not identity:
        return
    status = _revocation_id()
    # A read error can hide a valid revocation for this boot. Require
    # evidence that the same file survived a prior Linux boot.
    if status == "unreadable":
        if not previous or previous.get("revocation_identity") != identity:
            return
    elif status != "malformed":
        return
    path = os.path.join(STATE_DIR, "boot_revoked")
    try:
        with _revocation_lock(fcntl.LOCK_EX | fcntl.LOCK_NB):
            if _revocation_identity() != identity or _runtime_poison() is not False:
                return
            destination = f"{path}.damaged.{UUID(current['boot_id']).hex}"
            if os.path.lexists(destination):
                raise FileExistsError(destination)
            os.rename(path, destination)
            _sync_published_state()
    except OSError as error:
        print(f"Cannot quarantine damaged USB revocation: {error}", file=sys.stderr)


def _revocation_id():
    # A poison writer can race a timer that is already publishing.
    # Its independent revocation survives both the rename and loss of /run.
    try:
        path = os.path.join(STATE_DIR, "boot_revoked")
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return "unreadable"
        with open(path) as stream:
            record = json.load(stream)
        return str(UUID(record["boot_id"]))
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"
    except (ValueError, KeyError, TypeError, AttributeError):
        return "malformed"


def _revoked(boot_id, *, fallback_identity=None):
    status = _revocation_id()
    if status in ("unreadable", "malformed"):
        # Only fallback can tolerate damage already present at boot check.
        # A replacement may be a racing poison writer, even after a reboot.
        return not fallback_identity or _revocation_identity() != fallback_identity
    return status == boot_id


def _resolved(state):
    if not state or state.get("unresolved"):
        return False
    if _legacy(state):
        return bool(state.get("stable")) and not _revoked(state["boot_id"])
    marker = _read_commit()
    if not marker or marker.get("boot_id") != state.get("boot_id"):
        return False
    if marker.get("kind") == "fallback":
        return not _revoked(state["boot_id"], fallback_identity=state.get("revocation_identity"))
    if _revoked(state["boot_id"]):
        return False
    observed = marker.get("observed_boot_s")
    return (
        marker.get("kind") == "primary"
        and type(marker.get("activation")) is int
        and marker["activation"] >= 1
        and type(state.get("primary_activation")) is int
        and marker.get("activation") == state.get("primary_activation")
        and type(observed) in (int, float)
        and 0 <= observed < PRIMARY_DEADLINE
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
            and 0 <= data["first_ts"] <= sys.maxsize
            and isinstance(data.get("stable"), bool)
        ):
            return None
        if "activation" in data and not (
            type(data.get("activation")) is int
            and data["activation"] >= 0
            and isinstance(data.get("bound"), bool)
            and (
                data.get("armed_boot_s") is None
                or (
                    type(data.get("armed_boot_s")) in (int, float)
                    and 0 <= data["armed_boot_s"] <= sys.maxsize
                )
            )
        ):
            data["unresolved"] = True
        return data
    except (FileNotFoundError, ValueError):
        pass
    return None


def _write_state(state):
    # boot_count.lock serializes writers. The session guard may already hold
    # a flock on the directory while waiting for this helper to return.
    os.makedirs(STATE_DIR, exist_ok=True)
    directory = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    tmp = STATE_FILE + ".tmp"
    try:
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
        primary_activation=None,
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
        recent = []
        if state and not _resolved(state):
            history = state.get("boot_times")
            if not (isinstance(history, list) and len(history) == state["count"]
                    and all(type(t) in (int, float) and 0 <= t <= sys.maxsize for t in history)):
                # Older records only have the start of their window.
                history = [state["first_ts"]] * state["count"]
            # A Pi without an RTC may lose wall time on each power cut.
            recent = [min(t, now) for t in history if now <= t + WINDOW_SECONDS]

        recent = (recent + [now])[-MAX_BOOTS:]
        count = len(recent)
        current = _fresh_boot_state(boot_id, count, recent[0])
        current["boot_times"] = recent
        _discard_abandoned_tokens(boot_id)
        identity = _revocation_identity()
        if identity:
            current["revocation_identity"] = identity
        _write_state(current)
        _quarantine_revocation(state, current)
        try:
            _clear_commit()
        except OSError:
            pass
        return count >= MAX_BOOTS


def _same_boot_state():
    state = _read_state()
    if not state or state["boot_id"] != _boot_id() or state.get("unresolved"):
        return None
    return state


def _invalidate_locked(state):
    state["activation"] = int(state.get("activation") or 0) + 1
    state["armed_boot_s"] = None
    state["bound"] = False
    try:
        _write_state(state)
        return True
    except OSError:
        return False


def _arm(*, pending_timer=False):
    state = _same_boot_state()
    if (
        not state
        or _legacy(state)
        or not _usb_bound()
        or not _camera_writable()
        or not _camera_backed()
    ):
        return None
    armed = _boot_seconds()
    if pending_timer and armed >= ARM_CUTOFF_S:
        if state.get("bound"):
            _invalidate_locked(state)
        return None
    previous = dict(state)
    # Every accepted bind starts a new activation. Reusing a generation
    # after a failed drop would credit the previous presentation.
    state["activation"] = int(state.get("activation") or 0) + 1
    state["armed_boot_s"] = armed
    # Reserve the generation before systemd can see it. Until scheduling
    # finishes on time, neither a callback nor a retry may use this bind.
    state["bound"] = not pending_timer
    try:
        _write_state(state)
    except OSError:
        _invalidate_locked(previous)
        return None
    return state


def arm():
    with _locked():
        state = _arm()
        return state["activation"] if state else None


def _drop():
    state = _same_boot_state()
    if not state or _legacy(state):
        return True
    if not state.get("bound"):
        try:
            _sync_published_state()
        except OSError:
            # Already unbound in this boot. No live generation can get credit.
            pass
        return True
    previous = dict(state)
    state["bound"] = False
    try:
        _write_state(state)
    except OSError:
        _invalidate_locked(previous)
        return False
    return True


def drop():
    with _locked():
        return _drop()


def _check_continuity_locked(state, generation, *, publishing=False):
    if not state.get("bound") or state.get("activation") != generation:
        return False
    if (type(state.get("armed_boot_s")) in (int, float)
            and _usb_bound() and _camera_writable() and _camera_backed()):
        return True
    # A marker visible during publication has not passed its final sample.
    if publishing or not _resolved(state):
        if not _invalidate_locked(state):
            poison_primary("lost USB continuity")
    return False


def _runtime_poison():
    """An unreadable flag blocks credit but cannot authorize a boot retry."""
    try:
        with open(POISON_FILE) as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("boot_id"), str):
            return None
        return data["boot_id"] == _boot_id()
    except FileNotFoundError:
        return False
    except (ValueError, OSError):
        return None


def _poisoned():
    return _revoked(_boot_id()) or _runtime_poison() is not False


def poison_primary(reason):
    """Record that this boot must not earn primary credit."""
    directory = os.path.dirname(POISON_FILE)
    try:
        os.makedirs(directory, exist_ok=True)
        boot_id = _boot_id()
        _write_token(POISON_FILE, {"boot_id": boot_id, "reason": reason})
    except OSError as error:
        print(f"Could not write the primary poison flag: {error}", file=sys.stderr)
        return False
    # A protected /run flag is enough to keep recording on a read-only card.
    # Persist revocation independently when the card still accepts writes.
    try:
        with _revocation_lock(fcntl.LOCK_SH):
            _write_token(os.path.join(STATE_DIR, "boot_revoked"), {"boot_id": boot_id})
    except OSError as error:
        print(f"Could not persist USB revocation: {error}", file=sys.stderr)
    try:
        _clear_commit()
    except OSError as error:
        print(f"Could not remove USB credit: {error}", file=sys.stderr)
    print(f"Primary credit poisoned for this boot: {reason}", file=sys.stderr)
    return True


def mark_primary(generation):
    """Write the primary record. Exit 0 only if the write finishes before 150 s."""
    with _locked():
        if _poisoned():
            print("Primary credit refused: this boot is poisoned.", file=sys.stderr)
            return False
        state = _same_boot_state()
        if not state or _legacy(state) or generation is None:
            return False
        if not _check_continuity_locked(state, generation):
            return False
        armed = state.get("armed_boot_s")
        now = _boot_seconds()
        if (
            type(armed) not in (int, float)
            or not 0 <= armed <= now
            or now - armed < STABILITY_SECONDS
            or now >= PRIMARY_DEADLINE
        ):
            return False
        if state.get("primary_activation") == generation:
            _sync_published_state()
            return _check_continuity_locked(state, generation) and _boot_seconds() < PRIMARY_DEADLINE
        state["primary_activation"] = generation
        _write_state(state)
        return _check_continuity_locked(state, generation) and _boot_seconds() < PRIMARY_DEADLINE


def commit_primary(generation):
    """Write the marker only after stable exited 0 and boot time is still before 150 s."""
    with _locked():
        if _poisoned():
            print("Primary commit refused: this boot is poisoned.", file=sys.stderr)
            return False
        state = _same_boot_state()
        if (
            not state
            or _legacy(state)
            or generation is None
            or state.get("primary_activation") != generation
            or not _check_continuity_locked(state, generation)
        ):
            return False
        _sync_published_state()
        now = _boot_seconds()
        if now >= PRIMARY_DEADLINE:
            return False
        if _resolved(state):
            return not _poisoned() and _boot_seconds() < PRIMARY_DEADLINE
        return _publish_commit(state, {
            "boot_id": state["boot_id"],
            "kind": "primary",
            "activation": generation,
            "observed_boot_s": now,
        })


def _fallback_blocked(state):
    identity = None if _legacy(state) else state.get("revocation_identity")
    return _runtime_poison() is not False or _revoked(state["boot_id"], fallback_identity=identity)


def mark_fallback():
    if _boot_seconds() < WINDOW_SECONDS:
        return False
    with _locked():
        state = _same_boot_state()
        if not state:
            return False
        if _fallback_blocked(state):
            print("Fallback refused: this boot is poisoned.", file=sys.stderr)
            return False
        if _resolved(state):
            _sync_published_state()
            return True
        if _legacy(state):
            state["stable"] = True
            _write_state(state)
            return True
        return _publish_commit(state, {"boot_id": state["boot_id"], "kind": "fallback"})


def _publish_commit(state, token):
    def eligible():
        if token["kind"] == "fallback":
            return not _fallback_blocked(state)
        if _poisoned():
            return False
        return (_check_continuity_locked(state, token["activation"], publishing=True)
                and _boot_seconds() < PRIMARY_DEADLINE)

    def discard():
        # A failed unlink must not leave a matching primary record on disk.
        if token["kind"] == "primary":
            state["primary_activation"] = None
            try:
                _write_state(state)
            except OSError as error:
                print(f"Cannot revoke primary record: {error}", file=sys.stderr)
        _clear_commit()

    try:
        if not _write_token(_commit_path(), token, eligible):
            return False
        if eligible():
            return True
    except OSError:
        # A failed directory sync can leave the rename visible.
        discard()
        raise
    discard()
    return False


PRIMARY_TIMER = "teslausb-primary-stable"


def _systemctl_done(result):
    return result.returncode in (0, 5)


def _run_timer_command(command, deadline=None):
    timeout = 10 if deadline is None else min(10, deadline - _clock.monotonic())
    if timeout <= 0:
        print(f"Timer command {command[0]} missed its deadline.", file=sys.stderr)
        return None
    try:
        return subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Timer command {command[0]} failed: {error}", file=sys.stderr)
        return None


def cancel_primary_timer(deadline=None, *, reset=True):
    """Stop a pending primary timer. reset-failed is best effort."""
    # systemctl returns one status for the whole stop. A collected timer can
    # mask a service failure with status 5. Accept absence because a dropped
    # generation cannot commit and a name conflict blocks the next schedule.
    stopped = _run_timer_command(
        ["systemctl", "stop", f"{PRIMARY_TIMER}.timer", f"{PRIMARY_TIMER}.service"],
        deadline,
    )
    cancelled = stopped is not None and _systemctl_done(stopped)
    if not reset:
        # The next activation resets failed units before scheduling a new timer.
        return cancelled
    result = _run_timer_command(
        ["systemctl", "reset-failed", f"{PRIMARY_TIMER}.timer", f"{PRIMARY_TIMER}.service"],
        deadline,
    )
    if result is None or result.returncode != 0:
        detail = "timed out" if result is None else (result.stderr or result.returncode)
        print(f"reset-failed did not clear the primary timer: {detail}", file=sys.stderr)
    return cancelled


def schedule_primary_timer(generation, deadline=None):
    """Schedule the primary timer for one accepted activation."""
    if generation is None:
        return False
    helper = shlex.quote(os.path.abspath(__file__))
    command = (
        f"/usr/bin/python3 -I {helper} stable {int(generation)} && "
        f"exec /usr/bin/python3 -I {helper} commit {int(generation)}"
    )
    result = _run_timer_command(
        [
            "systemd-run", f"--unit={PRIMARY_TIMER}", "--collect",
            "--on-active=95s", "--timer-property=AccuracySec=1s",
            "/bin/sh", "-c", command,
        ],
        deadline,
    )
    return result is not None and result.returncode == 0


def primary_timer_active(deadline=None):
    result = _run_timer_command([
        "systemctl", "show", "--property=SubState", "--value", f"{PRIMARY_TIMER}.timer",
    ], deadline)
    if result is None or result.returncode:
        return None
    state = result.stdout.strip()
    if state in ("waiting", "running"):
        return True
    if state in ("elapsed", "dead", "failed"):
        # A transient timer can disappear before its callback exits.
        service = _run_timer_command([
            "systemctl", "show", "--property=ActiveState", "--value", f"{PRIMARY_TIMER}.service",
        ], deadline)
        if service is None or service.returncode:
            return None
        active = service.stdout.strip()
        if active in ("active", "activating", "deactivating"):
            return True
        if active in ("inactive", "failed"):
            return False
        return None
    return None


def _pending_generation():
    if not ARM_CUTOFF_S - REBIND_BUDGET_S <= _boot_seconds() < PRIMARY_DEADLINE:
        return None
    state = _same_boot_state()
    if (state and not _legacy(state) and state.get("bound")
            and type(state.get("activation")) is int and state["activation"] >= 1
            and not _poisoned() and not _resolved(state)):
        return state["activation"]
    return None


def activate(keep_live=False):
    """Only the already-bound boot path may retain the existing clock."""
    start = _process_start()
    deadline = start + ACTIVATE_BUDGET_S
    with _locked(deadline - _clock.monotonic()):
        if _poisoned():
            return False
        state = _same_boot_state()
        if keep_live and state and not _legacy(state) and state.get("bound"):
            if not _check_continuity_locked(state, state.get("activation")):
                return False
            if primary_timer_active(deadline):
                return True
        now = _boot_seconds()
        if now >= ARM_CUTOFF_S:
            # Reconnecting after a committed boot needs no new timer.
            if (not keep_live and state and not state.get("bound")
                    and not _legacy(state) and _resolved(state)):
                return True
            if not keep_live and state and state.get("bound"):
                _invalidate_locked(state)
            print(
                f"USB activation was not scheduled: boot time {now:.3f}s is at or after "
                f"the {ARM_CUTOFF_S}s arm cutoff before {PRIMARY_DEADLINE}s.",
                file=sys.stderr,
            )
            return False
        if not cancel_primary_timer(deadline) or _clock.monotonic() >= deadline:
            state = _same_boot_state()
            if state and not _legacy(state) and not _invalidate_locked(state):
                poison_primary("could not invalidate the USB timer")
            print("USB activation was not scheduled: pending timer cancel failed or timed out.", file=sys.stderr)
            return False
        state = _arm(pending_timer=True)
        if state is None:
            print("USB activation was not scheduled: arm refused this bind.", file=sys.stderr)
            return False
        if not schedule_primary_timer(state["activation"], deadline):
            print("USB activation was not scheduled: systemd-run failed.", file=sys.stderr)
        elif _boot_seconds() >= ARM_CUTOFF_S:
            print("USB timer scheduling reached the arm cutoff.", file=sys.stderr)
        else:
            state["bound"] = True
            try:
                _write_state(state)
                return True
            except OSError as error:
                print(f"Could not confirm USB timer scheduling: {error}", file=sys.stderr)

        if not _invalidate_locked(state):
            poison_primary("could not invalidate the USB timer")
        cancel_primary_timer(start + CLEANUP_CUTOFF_S, reset=False)
        return False


def deactivate(poison_on_failure=False, unless_pending=False):
    """Clear the activation and cancel the timer while holding the state lock.

    Return 0 on success, 2 when a failed boot retry recorded the poison flag,
    3 when a pending window must stay in place, and 1 when the caller must
    leave the gadget unchanged.
    """
    try:
        start = _process_start()
        if poison_on_failure:
            deadline = min(start + BOOT_CANCEL_CUTOFF_S,
                           _clock.monotonic() + BOOT_CANCEL_BUDGET_S)
        else:
            deadline = start + DISCONNECT_BUDGET_S
        # A slow systemctl query must not hold up stable or commit. An
        # inactive result applies only to the generation we observed.
        inactive = None
        if unless_pending:
            generation = _pending_generation()
            if generation and primary_timer_active(deadline) is False:
                inactive = generation
        with _locked(min(LOCK_WAIT_S, deadline - _clock.monotonic())):
            if unless_pending:
                pending = _pending_generation()
                if pending and pending != inactive:
                    return 3
            if _drop():
                # An ordinary disconnect is safe once the generation is invalid.
                cancelled = cancel_primary_timer(deadline, reset=False)
                if cancelled or not poison_on_failure:
                    return 0
            if not poison_on_failure:
                return 1
            if poison_primary("boot retry deactivate failed"):
                return 2
            return 1
    except Exception as error:
        print(f"USB deactivate failed: {error}", file=sys.stderr)
        if poison_on_failure and poison_primary(f"boot retry deactivate failed: {error}"):
            return 2
        return 1


def enter_safe_mode():
    """Create the safe-mode flag file so other services know to skip."""
    with open(SAFE_MODE_FLAG, "w") as f:
        f.write(f"Safe mode activated at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Reason: {MAX_BOOTS} unresolved boots within {WINDOW_SECONDS}s\n")
        f.write("SSH and AP are available. TeslaUSB services skipped.\n")
        f.flush()
        os.fsync(f.fileno())


def main():
    if os.geteuid() != 0:
        print("safe_mode.py must run as root.", file=sys.stderr)
        return 1
    if len(sys.argv) < 2:
        print(
            "Usage: safe_mode.py [check|activate|deactivate|stable|commit|fallback|clear|poison|confirm-poison]",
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

    if action == "activate":
        if sys.argv[2:] not in ([], ["--keep-live"]):
            return 1
        try:
            return 0 if activate(keep_live=bool(sys.argv[2:])) else 1
        except (OSError, ValueError, IndexError) as error:
            print(f"USB activation failed: {error}", file=sys.stderr)
            return 1

    if action == "deactivate":
        extra = sys.argv[2:]
        if extra not in ([], ["--poison"], ["--unless-pending"]):
            return 1
        return deactivate(
            poison_on_failure=extra == ["--poison"],
            unless_pending=extra == ["--unless-pending"],
        )

    if action == "confirm-poison":
        return 0 if _runtime_poison() is True else 1

    if action == "poison":
        reason = sys.argv[2] if len(sys.argv) > 2 else "boot retry deactivate failed"
        return 0 if poison_primary(reason) else 1

    if action == "stable":
        if len(sys.argv) < 3:
            # The old 600 s unit calls bare stable. The old 95 s unit does too,
            # so bare stable is a fallback only after the 600 s window.
            if _boot_seconds() >= WINDOW_SECONDS:
                return 0 if mark_fallback() else 1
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

    if action == "commit":
        if len(sys.argv) < 3:
            return 1
        try:
            generation = int(sys.argv[2])
        except ValueError:
            return 1
        return 0 if commit_primary(generation) else 1

    if action in ("fallback", "clear"):
        if action == "clear":
            time.sleep(WINDOW_SECONDS)
        return 0 if mark_fallback() else 1

    print(f"Unknown action: {action}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
