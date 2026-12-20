"""Inspect the Pi watchdog without opening it. Setup may retire a legacy claim."""
import argparse
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path


MIGRATION_TEMP = ".teslausb-watchdog-migration.tmp"
RUNTIME_DROPIN = "etc/systemd/system.conf.d/teslausb-watchdog.conf"
REQUIRED_RUNTIME_S = 60
RUNTIME_DROPIN_TEXT = f"[Manager]\nRuntimeWatchdogSec={REQUIRED_RUNTIME_S}s\n"

DEVICE = "watchdog-device = /dev/watchdog"
LOAD = "max-load-1 = 24"
SUSTAINED = "max-load-5 = 16"
PRIORITY = ("realtime = yes", "priority = 1")
# Exact active settings shipped by setup_usb.sh. Older memory and repair
# policies need manual review because they can trigger a reboot loop.
LEGACY_SETTINGS = {
    (DEVICE, "watchdog-timeout = 60", LOAD, *PRIORITY),
    (DEVICE, "watchdog-timeout = 60", LOAD, SUSTAINED, *PRIORITY),
    (DEVICE, "watchdog-timeout = 90", LOAD, SUSTAINED, *PRIORITY),
}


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
    if not owners:
        print("WARNING: watchdog0 active with no visible holder. Ownership is unverified. "
              "The Pi may reset unexpectedly. Check PID 1 and watchdog.service immediately.")
        return None
    if len(owners) != 1 or timeout <= 0 or not watchdog_fd(owners[0][2], root):
        print("WARNING: watchdog0 active but owner or timeout unverified.")
        return None
    pid, name, fd = owners[0]
    return pid, name, timeout, fd


def _recognized_or_unreadable(device):
    identity = _sysfs_text(device / "identity")
    return identity is None or identity == "Broadcom BCM2835 Watchdog timer"


def matches(path, content):
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022 and path.read_bytes() == content)


def install_file(path, content, *, runtime=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".teslausb-watchdog.conf.")
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), 0o644)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            if not matches(path, content):
                print(f"Existing {path.name} differs. Review it before continuing.")
                return False
            if runtime:
                print("RuntimeWatchdogSec=60s is already staged. Inspect systemd-analyze "
                      "cat-config systemd/system.conf and journalctl -b _PID=1 --grep=watchdog.")
                return False
        for parent in (path.parent, path.parent.parent):
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return True
    finally:
        Path(tmp).unlink(missing_ok=True)


def _manager_property(name, *units, runner=None, timeout=10):
    runner = subprocess.run if runner is None else runner
    try:
        result = runner(
            ["systemctl", "show", f"--property={name}", "--value", *units],
            capture_output=True, text=True, check=False, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def runtime_seconds(runner=None):
    value = _manager_property("RuntimeWatchdogUSec", runner=runner)
    if not value:
        return None
    units = {"h": 3600, "min": 60, "s": 1}
    seconds = 0
    for part in value.split():
        match = re.fullmatch(r"([0-9]+)(h|min|s)", part)
        if not match:
            return None
        seconds += int(match[1]) * units[match[2]]
    return seconds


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


def configure_runtime_watchdog(root, *, owner=None):
    device = root / "sys/class/watchdog/watchdog0"
    if not device.is_dir() or not _recognized_or_unreadable(device):
        return False
    if owner is not None:
        if observe(root) != owner:
            return False
    elif list(holders(root)):
        return False
    if not install_file(root / RUNTIME_DROPIN, RUNTIME_DROPIN_TEXT.encode(), runtime=True):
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
        runtime = runtime_seconds()
        if timeout > REQUIRED_RUNTIME_S or runtime != REQUIRED_RUNTIME_S:
            if timeout > REQUIRED_RUNTIME_S:
                print("ERROR: Observed watchdog timeout is above 60 s.")
            if runtime != REQUIRED_RUNTIME_S:
                print("ERROR: PID 1 did not confirm a 60 s RuntimeWatchdogUSec. Check system.conf and drop-ins.")
            if setup and runtime is not None and runtime >= REQUIRED_RUNTIME_S:
                configure_runtime_watchdog(root, owner=observed)
            return False
        print("systemd owns the device. Keeping OS settings.")
        if not check_claim(root, setup, observed):
            return False
        return not setup or remove_handoff(root)
    if name == "watchdog":
        print("Existing watchdog daemon owns the device.")
        if setup and prepare_handoff(root, observed):
            configure_runtime_watchdog(root, owner=observed)
        return False
    if name == "wd_keepalive":
        print("WARNING: wd_keepalive fallback owns the device. Check daemon failure.")
    else:
        print("WARNING: Device busy with an unknown owner. Settings unchanged.")
    return False


def load_service_state():
    return _manager_property("ActiveState", "watchdog.service")


def restore_load_checks(root, observed, config, info, expected):
    state = load_service_state()
    if state in ("failed", "inactive"):
        if (watchdog_service_enabled() is not True
                or runtime_seconds() != REQUIRED_RUNTIME_S or observe(root) != observed):
            print("ERROR: Watchdog state changed. No service started.")
            return False
        verify_config(config, info, expected)
        try:
            subprocess.run(["systemctl", "start", "watchdog.service"], check=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"ERROR: Cannot start load monitoring. Check watchdog.service: {error}")
            return False
        state = load_service_state()
    for _ in range(3):
        if state != "activating":
            break
        time.sleep(0.25)
        state = _manager_property("ActiveState", "watchdog.service", timeout=1)
    verify_config(config, info, expected)
    if state != "active" or runtime_seconds() != REQUIRED_RUNTIME_S or observe(root) != observed:
        print("ERROR: Verify watchdog.service and PID 1 ownership before continuing.")
        return False
    return True


HANDOFF = Path("etc/systemd/system/watchdog.service.d/teslausb-handoff.conf")
PRE_START = f"[Service]\nExecStartPre=-/usr/bin/python3 -I -B /{HANDOFF.with_suffix('.py')} --handoff "


def trusted_legacy(info, original):
    return (
        original.startswith("# TeslaUSB Hardware Watchdog Configuration\n")
        and info.st_nlink == 1 and info.st_uid == os.geteuid()
        and info.st_gid == os.getegid() and stat.S_IMODE(info.st_mode) in (0o600, 0o644)
    )


def active_settings(original):
    return tuple(line.strip() for line in original.splitlines()
                 if line.strip() and not line.lstrip().startswith("#"))


def check_hook_directory(hook):
    parent = hook.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise OSError("unsafe watchdog service directory")


def helper_header(source):
    return f"# TeslaUSB helper SHA256 {hashlib.sha256(source).hexdigest()}\n"


def prepare_handoff(root, observed):
    """Stage before the manager drop-in. Never restart the current hardware owner."""
    enabled = watchdog_service_enabled()
    if enabled is not True:
        return enabled is False
    config = root / "etc/watchdog.conf"
    info = config.lstat()
    if not stat.S_ISREG(info.st_mode):
        return False
    text = config.read_bytes().decode()
    if not trusted_legacy(info, text) or active_settings(text) not in LEGACY_SETTINGS:
        print("Review custom watchdog settings before transferring ownership.")
        return False
    hook = root / HANDOFF
    hook.parent.mkdir(exist_ok=True, parents=True)
    check_hook_directory(hook)
    if observe(root) != observed:
        return False
    verify_config(config, info, text)
    program = hook.with_suffix(".py")
    source = Path(__file__).read_bytes()
    command = helper_header(source) + PRE_START + hashlib.sha256(text.encode()).hexdigest() + "\n"
    for path, content in ((hook, command.encode()), (root / RUNTIME_DROPIN, RUNTIME_DROPIN_TEXT.encode())):
        if os.path.lexists(path) and not matches(path, content):
            print(f"Existing {path.name} differs. Review it before continuing.")
            return False
    return (install_file(program, source)
            and install_file(hook, command.encode()))


def handoff(root, digest):
    """Run before daemon startup. Leave the legacy owner available if PID 1 failed."""
    observed = observe(root)
    if not observed or observed[:2] != (1, "systemd") or observed[2] > REQUIRED_RUNTIME_S:
        return False
    return check_claim(root, True, observed, digest=digest)


def matching_handoff(hook, program):
    if (not stat.S_ISREG(hook.lstat().st_mode) or not program.exists()
            or not stat.S_ISREG(program.lstat().st_mode)):
        return False
    text = hook.read_bytes()
    source = program.read_bytes()
    if not matches(hook, text) or not matches(program, source):
        return False
    header = helper_header(source).encode()
    if text.startswith(header):
        text = text[len(header):]
    elif source != Path(__file__).read_bytes():
        return False
    return re.fullmatch(re.escape(PRE_START.encode()) + rb"[0-9a-f]{64}\n", text) is not None


def remove_handoff(root):
    hook = root / HANDOFF
    program = hook.with_suffix(".py")
    has_hook = os.path.lexists(hook)
    if not has_hook and not os.path.lexists(program):
        return True
    check_hook_directory(hook)
    if not has_hook:
        if matches(program, Path(__file__).read_bytes()):
            program.unlink()
        return True
    if matching_handoff(hook, program):
        hook.unlink()
        program.unlink()
        return True
    print(f"WARNING: Cannot safely remove {hook}. Inspect the pre-start hook and helper before reboot.")
    return False


def check_claim(root, setup, observed, *, digest=None):
    config = root / "etc/watchdog.conf"
    directory = None
    enabled = None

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
            enabled = watchdog_service_enabled()
            if enabled is None:
                print("ERROR: Cannot confirm watchdog.service state. Configuration unchanged.")
                return False
            if runtime_seconds() != REQUIRED_RUNTIME_S or observe(root) != observed:
                print("ERROR: Cannot confirm PID 1 ownership after checking watchdog.service.")
                return False

        try:
            info = config.lstat()
        except FileNotFoundError:
            if digest is not None:
                return False
            if enabled:
                print("WARNING: No /etc/watchdog.conf. Verify the enabled service's configuration manually.")
            elif setup:
                print("Setup did not configure load checks. PID 1 can keep feeding the watchdog while applications stall.")
            return True
        if not stat.S_ISREG(info.st_mode):
            print("WARNING: Unexpected watchdog.conf file type.")
            return False
        original = config.read_bytes().decode("utf-8")
        if digest is not None and (not enabled or hashlib.sha256(original.encode()).hexdigest() != digest):
            return False
        settings = active_settings(original)
        claimed = any(line.startswith("watchdog-device") for line in settings)
        if claimed:
            print("WARNING: watchdog0 is busy. Check the daemon device request in watchdog.conf.")
        if not setup:
            return not claimed

        trusted = trusted_legacy(info, original)
        if claimed:
            if not trusted or settings not in LEGACY_SETTINGS:
                print("Configuration unchanged. Review watchdog.conf and the service journal.")
                return False
            original = replace_claim(config, original, info, root, observed, settings[:2])
            info = config.lstat()
        else:
            verify_config(config, info, original)
        # Repeat this barrier if the last run stopped after the rename.
        os.fsync(directory)
        if claimed:
            print("Commented out the legacy device and timeout.")
        if digest is not None:
            return claimed
        if enabled:
            lines = set(original.splitlines())
            migrated = trusted and any(
                settings == template[2:] and all("# " + line in lines for line in template[:2])
                for template in LEGACY_SETTINGS
            )
            if claimed or migrated:
                if not restore_load_checks(root, observed, config, info, original):
                    return False
            print("WARNING: watchdog.service remains enabled. Verify its load checks and PID 1 ownership after reboot.")
        else:
            print("watchdog.service is not enabled. Verify PID 1 ownership after reboot.")
        return True
    finally:
        if directory is not None:
            os.close(directory)


def verify_config(config, info, original):
    current = config.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or not os.path.samestat(info, current)
        or current.st_ctime_ns != info.st_ctime_ns
        or config.read_bytes().decode("utf-8") != original
    ):
        raise OSError("watchdog.conf changed during setup")


def replace_claim(config, original, info, root, observed, claim):
    updated = "".join(
        "# " + line if line.strip() in claim else line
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
        return updated
    finally:
        pending.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="migrate TeslaUSB's old daemon config")
    parser.add_argument("--handoff", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        ok = handoff(Path("/"), args.handoff) if args.handoff else check(Path("/"), setup=args.setup)
    except (OSError, ValueError) as error:
        print(f"WARNING: Watchdog check incomplete: {error}")
        ok = False
    raise SystemExit(0 if ok else 1)
