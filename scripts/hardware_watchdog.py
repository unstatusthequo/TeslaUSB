"""Inspect the Pi watchdog without opening it. Setup may retire a legacy claim."""
import argparse
import fcntl
import os
import stat
import subprocess
import tempfile
from pathlib import Path


MIGRATION_TEMP = ".teslausb-watchdog-migration.tmp"
RUNTIME_DROPIN = "etc/systemd/system.conf.d/teslausb-watchdog.conf"
RUNTIME_DROPIN_TEXT = "[Manager]\nRuntimeWatchdogSec=60s\n"

LEGACY_SETTINGS = [
    "watchdog-device = /dev/watchdog",
    "watchdog-timeout = 90",
    "max-load-1 = 24",
    "max-load-5 = 16",
    "realtime = yes",
    "priority = 1",
]


def path_only(fdinfo):
    # O_PATH creates a link in /proc without opening the watchdog driver.
    for line in fdinfo.read_text().splitlines():
        if line.startswith("flags:"):
            return bool(int(line.split(":", 1)[1], 8) & getattr(os, "O_PATH", 0))
    raise OSError("watchdog descriptor flags unavailable")


def descriptor_number(fd):
    info = fd.stat()
    if stat.S_ISCHR(info.st_mode):
        return f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    return None


def watchdog_fd(fd, root):
    try:
        target = os.readlink(fd)
        if target == "/dev/watchdog0":
            device = root / "sys/class/watchdog/watchdog0/dev"
        elif target == "/dev/watchdog":
            device = root / "sys/class/misc/watchdog/dev"
        else:
            return False
        if path_only(fd.parent.parent / "fdinfo" / fd.name):
            return False
        return descriptor_number(fd) == device.read_text().strip()
    except (FileNotFoundError, ProcessLookupError):
        return False


def holders(root):
    """The legacy device and watchdog0 share one exclusive open."""
    for process in (root / "proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            for fd in (process / "fd").iterdir():
                if watchdog_fd(fd, root):
                    yield int(process.name), (process / "comm").read_text().strip(), fd
                    break
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process exited during enumeration.


def _sysfs_text(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def observe(root):
    device = root / "sys/class/watchdog/watchdog0"
    if not device.is_dir():
        print("WARNING: watchdog0 unavailable. Check OS support.")
        return None
    owners = list(holders(root))
    identity = _sysfs_text(device / "identity")
    state = _sysfs_text(device / "state")
    timeout_text = _sysfs_text(device / "timeout")
    if identity is None or state is None or timeout_text is None:
        print("WARNING: watchdog0 sysfs identity, state or timeout is unavailable.")
        return None
    if identity != "Broadcom BCM2835 Watchdog timer":
        print("WARNING: Unrecognized watchdog0. Check the device and owner manually.")
        return None
    if state != "active":
        print("WARNING: watchdog0 is not active.")
        return None

    try:
        timeout = int(timeout_text)
    except ValueError:
        print("WARNING: watchdog0 active but owner or timeout unverified.")
        return None
    if len(owners) != 1 or timeout <= 0 or not watchdog_fd(owners[0][2], root):
        print("WARNING: watchdog0 active but owner or timeout unverified.")
        return None
    pid, name, fd = owners[0]
    return pid, name, timeout, fd


def _recognized_or_unreadable(device):
    identity = _sysfs_text(device / "identity")
    return identity is None or identity == "Broadcom BCM2835 Watchdog timer"


def _daemon_holds(root):
    owners = list(holders(root))
    return len(owners) == 1 and owners[0][1] == "watchdog"


def write_runtime_dropin(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".teslausb-watchdog.conf.")
    try:
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), 0o644)
            out.write(RUNTIME_DROPIN_TEXT)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.read_bytes() != RUNTIME_DROPIN_TEXT.encode():
                print("Existing watchdog drop-in differs. Review it before continuing.")
                return False
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True
    finally:
        Path(tmp).unlink(missing_ok=True)


def _manager_property(name, *units, runner=None):
    runner = subprocess.run if runner is None else runner
    try:
        result = runner(
            ["systemctl", "show", f"--property={name}", "--value", *units],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def runtime_minute_configured(runner=None):
    return _manager_property("RuntimeWatchdogUSec", runner=runner) in ("1min", "60s")


def watchdog_service_enabled(runner=None):
    runner = subprocess.run if runner is None else runner
    try:
        result = runner(
            ["systemctl", "is-enabled", "watchdog.service"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Cannot query watchdog.service: {error}")
        return None
    state = (result.stdout or "").strip()
    if result.returncode == 0 and state in ("enabled", "enabled-runtime"):
        return True
    if result.returncode == 1 and state in ("disabled", "masked", "masked-runtime"):
        return False
    # Older systemctl can report a missing unit only on stderr. Do not
    # interpret arbitrary errors as absence, even on a fresh installation.
    if not state and result.returncode in (1, 4):
        state = _manager_property("LoadState", "watchdog.service", runner=runner)
    if result.returncode in (1, 4) and state == "not-found":
        return False
    return None


def retire_device_less_watchdog(runner=None, *, root=None, observed=None):
    """Disable watchdog.service when it does not hold the device."""
    enabled = watchdog_service_enabled(runner)
    if enabled is None:
        print("ERROR: Could not check whether watchdog.service is enabled.")
        return False
    if not enabled:
        return True
    if (root is None or observed is None or not runtime_minute_configured()
            or observe(root) != observed):
        print("ERROR: Cannot confirm PID 1 ownership before disabling watchdog.service.")
        return False
    if retire_watchdog_daemon(runner):
        print("Disabled device-less watchdog.service. Its load checks will not run after reboot.")
        return True
    print("ERROR: Could not disable watchdog.service.")
    return False


def retire_watchdog_daemon(runner=None):
    """Disable the legacy daemon without stopping a working owner."""
    runner = subprocess.run if runner is None else runner
    try:
        result = runner(
            ["systemctl", "disable", "watchdog.service"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Could not disable watchdog.service: {error}")
        return False
    return result.returncode == 0


def configure_runtime_watchdog(root):
    device = root / "sys/class/watchdog/watchdog0"
    if not device.is_dir() or not _recognized_or_unreadable(device):
        return False
    owners = list(holders(root))
    if owners and not _daemon_holds(root):
        return False
    if not write_runtime_dropin(root / RUNTIME_DROPIN):
        return False
    print("Wrote RuntimeWatchdogSec=60s. Reboot, then verify that systemd owns watchdog0.")
    return True


def check(root, *, setup=False):
    observed = observe(root)
    if observed is None:
        if setup and configure_runtime_watchdog(root):
            print("ERROR: no verified watchdog owner. Rerun setup after reboot.")
        return False
    pid, name, timeout, _ = observed
    print(f"Hardware watchdog0 active, PID {pid}, timeout {timeout} s.")
    if (pid, name) == (1, "systemd"):
        if timeout > 60:
            print("ERROR: Observed watchdog timeout is above 60 s.")
            return False
        if not runtime_minute_configured():
            print("ERROR: PID 1 did not confirm a 60 s RuntimeWatchdogUSec. Check system.conf and drop-ins.")
            return False
        print("systemd owns the device. Keeping OS settings.")
        return check_claim(root, setup, observed)
    if name == "watchdog":
        print("Existing watchdog daemon owns the device.")
        if setup and configure_runtime_watchdog(root):
            print("Keeping watchdog.service enabled until setup verifies PID 1 after reboot.")
        return False
    if name == "wd_keepalive":
        print("WARNING: wd_keepalive fallback owns the device. Check daemon failure.")
    else:
        print("WARNING: Device busy with an unknown owner. Settings unchanged.")
    return False


def check_claim(root, setup, observed):
    config = root / "etc/watchdog.conf"
    directory = None

    def preserve_custom_service():
        if not setup or watchdog_service_enabled() is False:
            return True
        print("WARNING: Custom watchdog configuration. Verify the service manually.")
        return False

    try:
        if setup:
            directory = os.open(config.parent, os.O_RDONLY | os.O_DIRECTORY)
            # Serialize cooperating installers. An editor can still race the last lstat.
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Only this installer uses the reserved path, under the directory lock.
            pending = config.with_name(MIGRATION_TEMP)
            try:
                prior = pending.lstat()
            except FileNotFoundError:
                pass
            else:
                if not (stat.S_ISREG(prior.st_mode) and prior.st_nlink == 1
                        and prior.st_uid == os.geteuid()):
                    raise OSError("unexpected watchdog migration file")
                pending.unlink()
                os.fsync(directory)
        try:
            info = config.lstat()
        except FileNotFoundError:
            return not setup or retire_device_less_watchdog(root=root, observed=observed)
        if not stat.S_ISREG(info.st_mode):
            print("WARNING: Unexpected watchdog.conf file type.")
            return False
        original = config.read_bytes().decode("utf-8")
        settings = [
            line.strip() for line in original.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        claimed = any(line.startswith("watchdog-device") for line in settings)
        if claimed:
            print("WARNING: watchdog0 is busy. Check the daemon device request in watchdog.conf.")
        if not (
            setup and original.startswith("# TeslaUSB Hardware Watchdog Configuration\n")
            and info.st_nlink == 1
            and info.st_uid == os.geteuid() and info.st_gid == os.getegid()
            and stat.S_IMODE(info.st_mode) in (0o600, 0o644)
        ):
            return not claimed and preserve_custom_service()

        if claimed and settings != LEGACY_SETTINGS:
            print("Configuration unchanged. Review watchdog.conf and the service journal.")
            return False
        if not claimed:
            disabled = {line[2:].strip() for line in original.splitlines() if line.startswith("# ")}
            if settings != LEGACY_SETTINGS[2:] or not disabled.issuperset(LEGACY_SETTINGS[:2]):
                return preserve_custom_service()

        enabled = watchdog_service_enabled()
        if enabled is None:
            print("ERROR: Cannot confirm watchdog.service state. Configuration unchanged.")
            return False
        if not runtime_minute_configured() or (enabled and observe(root) != observed):
            print("ERROR: Cannot confirm PID 1 ownership before migrating watchdog.conf.")
            return False
        if claimed:
            replace_claim(config, original, info, root, observed)
        else:
            verify_config(config, info, original)
        # Repeat this barrier if the last run stopped after the rename.
        os.fsync(directory)
        if claimed:
            print("Commented out the legacy device and timeout.")
        if enabled:
            print("watchdog.service remains enabled for load checks. Verify the checks and PID 1 ownership after reboot.")
        else:
            print("watchdog.service is not enabled. Verify PID 1 ownership after reboot.")
        return True
    finally:
        if directory is not None:
            os.close(directory)


def verify_config(config, info, original):
    current = config.lstat()
    if (
        not os.path.samestat(info, current)
        or current.st_ctime_ns != info.st_ctime_ns
        or config.read_bytes().decode("utf-8") != original
    ):
        raise OSError("watchdog.conf changed during setup")


def replace_claim(config, original, info, root, observed):
    updated = "".join(
        "# " + line if line.strip() in LEGACY_SETTINGS[:2] else line
        for line in original.splitlines(keepends=True)
    )
    pending = config.with_name(MIGRATION_TEMP)
    fd = os.open(pending, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(updated)
            out.flush()
            os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            os.fsync(out.fileno())
        if observe(root) != observed:
            raise OSError("watchdog owner, state or timeout changed during setup")
        verify_config(config, info, original)
        os.replace(pending, config)
    finally:
        pending.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="migrate TeslaUSB's old daemon config")
    try:
        ok = check(Path("/"), setup=parser.parse_args().setup)
    except (OSError, ValueError) as error:
        print(f"WARNING: Watchdog check incomplete: {error}")
        ok = False
    raise SystemExit(0 if ok else 1)
