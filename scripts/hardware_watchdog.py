"""Inspect the Pi watchdog without opening it. Setup may retire a legacy claim."""
import argparse
import os
import stat
import tempfile
from pathlib import Path


LEGACY_SETTINGS = [
    "watchdog-device = /dev/watchdog",
    "watchdog-timeout = 90",
    "max-load-1 = 24",
    "max-load-5 = 16",
    "realtime = yes",
    "priority = 1",
]


def holders(proc):
    """The legacy device and watchdog0 share one exclusive open."""
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                if target in ("/dev/watchdog0", "/dev/watchdog"):
                    yield int(process.name), (process / "comm").read_text().strip()
                    break
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process exited during enumeration.


def retire_claim(config, original, info):
    # Keep the load checks. Restarting the daemon can launch wd_keepalive.
    updated = "".join(
        "# " + line if line.strip() in LEGACY_SETTINGS[:2] else line
        for line in original.splitlines(keepends=True)
    )
    out = tempfile.NamedTemporaryFile(dir=config.parent, mode="w", delete=False)
    try:
        with out:
            out.write(updated)
            out.flush()
            os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            os.fsync(out.fileno())
        current = config.lstat()
        if not os.path.samestat(info, current) or current.st_ctime_ns != info.st_ctime_ns:
            raise OSError("watchdog.conf changed during setup")
        os.replace(out.name, config)
    finally:
        Path(out.name).unlink(missing_ok=True)


def check(root, *, setup=False):
    device = root / "sys/class/watchdog/watchdog0"
    if not device.is_dir():
        print("WARNING: watchdog0 unavailable. Check OS support.")
        return False
    if (device / "identity").read_text().strip() != "Broadcom BCM2835 Watchdog timer":
        print("WARNING: Unrecognized watchdog0. Check the device and owner manually.")
        return False
    if (device / "state").read_text().strip() != "active":
        print("WARNING: watchdog0 is not active.")
        return False

    timeout = int((device / "timeout").read_text())
    owners = list(holders(root / "proc"))
    if len(owners) != 1 or timeout <= 0:
        print("WARNING: watchdog0 active but owner or timeout unverified.")
        return False
    pid, name = owners[0]
    print(f"Hardware watchdog0 active, PID {pid}, timeout {timeout} s.")
    if timeout >= 95:
        print("WARNING: Timeout meets or exceeds the 95 s USB stability delay.")
    if (pid, name) == (1, "systemd"):
        print("systemd owns the device. Keeping OS settings.")
        return check_claim(root / "etc/watchdog.conf", setup)
    if name == "watchdog":
        print("Existing watchdog daemon owns the device. Settings unchanged.")
        return True
    if name == "wd_keepalive":
        print("WARNING: wd_keepalive fallback owns the device. Check daemon failure.")
    else:
        print("WARNING: Device busy with an unknown owner. Settings unchanged.")
    return False


def check_claim(config, setup):
    try:
        info = config.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(info.st_mode):
        print("WARNING: Unexpected watchdog.conf file type.")
        return False
    original = config.read_text()
    settings = [
        line.strip() for line in original.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not any(line.startswith("watchdog-device") for line in settings):
        return True
    print("WARNING: watchdog0 is busy. Check the daemon device request in watchdog.conf.")
    if not (
        setup and settings == LEGACY_SETTINGS
        and original.startswith("# TeslaUSB Hardware Watchdog Configuration\n")
        and info.st_nlink == 1
        and info.st_uid == os.geteuid() and info.st_gid == os.getegid()
        and stat.S_IMODE(info.st_mode) in (0o600, 0o644)
    ):
        print("Configuration unchanged. Review watchdog.conf and the service journal.")
        return False
    retire_claim(config, original, info)
    print("Commented out the legacy device and timeout. Load checks remain configured.")
    print("Verify ownership after the next normal reboot.")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="migrate TeslaUSB's old daemon config")
    try:
        ok = check(Path("/"), setup=parser.parse_args().setup)
    except (OSError, ValueError) as error:
        print(f"WARNING: Watchdog check incomplete: {error}")
        ok = False
    raise SystemExit(0 if ok else 1)
