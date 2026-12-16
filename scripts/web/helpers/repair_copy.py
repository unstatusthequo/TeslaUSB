#!/usr/bin/env python3
"""Recover an offline FAT or exFAT image to a new file on a Linux host."""

import argparse
from contextlib import ExitStack
import fcntl
import os
import signal
import stat
import subprocess
import sys
import time

if __package__:
    from .image_check import CHECKERS, inspect_fd
else:
    from image_check import CHECKERS, inspect_fd


def _repair_private(fd):
    deadline = time.monotonic() + 1800
    initial = inspect_fd(fd, deadline)
    filesystem = initial["filesystem"]
    status = initial["outcome"], initial["rc"]
    if filesystem in CHECKERS and status == ("clean", 0):
        return False
    if filesystem not in CHECKERS or status not in (("dirty", 0), ("errors", 1), ("errors", 4)):
        raise RuntimeError(f"Cannot confirm a repairable image ({initial})")

    repair = inspect_fd(fd, deadline, repair=True)
    if (
        repair["filesystem"] != filesystem
        or repair["outcome"] != "checked"
        or repair["rc"] not in (0, 1)
    ):
        raise RuntimeError(f"Repair failed ({repair})")
    os.fsync(fd)
    verified = inspect_fd(fd, deadline)
    if (verified["filesystem"], verified["outcome"], verified["rc"]) != (filesystem, "clean", 0):
        raise RuntimeError(f"Verification failed ({verified})")
    return True


def repair_copy(source, destination):
    parent, name = os.path.split(destination)
    with ExitStack() as stack:
        def opened(path, flags, *, dir_fd=None):
            fd = os.open(path, flags, 0o600, dir_fd=dir_fd)
            stack.callback(os.close, fd)
            return fd

        directory = opened(parent or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"Destination {destination} already exists")

        pin = opened(source, os.O_PATH | os.O_NOFOLLOW)
        original = os.fstat(pin)
        if not stat.S_ISREG(original.st_mode):
            raise ValueError("Source must be a regular file")

        # SIGIO announces a lease break. F_GETLEASE records it even if the opener left.
        previous = signal.signal(signal.SIGIO, signal.SIG_IGN)
        stack.callback(signal.signal, signal.SIGIO, previous)
        src = opened(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_NONBLOCK)
        loops = subprocess.run(
            ["losetup", "-j", f"/proc/self/fd/{src}"], pass_fds=(src,),
            capture_output=True, timeout=10, check=True,
        )
        if loops.stdout or loops.stderr:
            raise RuntimeError("Cannot rule out an active loop device")
        try:
            fcntl.fcntl(src, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        except OSError as exc:
            raise RuntimeError("Cannot get an exclusive lease on the offline source") from exc

        private = opened(".", os.O_TMPFILE | os.O_RDWR, dir_fd=directory)
        remaining = original.st_size
        while remaining:
            copied = os.sendfile(private, src, None, min(remaining, 8 * 1024 * 1024))
            if not copied or fcntl.fcntl(src, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                raise RuntimeError("Source changed or became busy during copy")
            remaining -= copied
        os.fsync(private)
        repaired = _repair_private(private)
        current = os.lstat(source)
        if (
            not os.path.samestat(original, current)
            or current.st_ctime_ns != original.st_ctime_ns
            or current.st_mtime_ns != original.st_mtime_ns
            or current.st_size != original.st_size
            or fcntl.fcntl(src, fcntl.F_GETLEASE) != fcntl.F_WRLCK
        ):
            raise RuntimeError("Source changed or became busy during recovery")
        if not repaired:
            return False
        if os.fstat(private).st_size != original.st_size:
            raise RuntimeError("Recovered image size differs from the source")
        os.link(f"/proc/self/fd/{private}", name, dst_dir_fd=directory)
        try:
            os.fsync(directory)
        except OSError as exc:
            raise RuntimeError(f"Copy linked at {destination} but directory sync failed") from exc
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("--confirm", action="store_true", required=True,
                        help="Confirm the source is offline and repair only a private copy")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Requires a Linux recovery host")
    try:
        repaired = repair_copy(args.source, args.destination)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Recovery failed. {exc}", file=sys.stderr)
        return 1
    if repaired:
        print(f"Verified copy saved to {args.destination}. Repair can discard files. Inspect the footage before restoring.")
    else:
        print("No filesystem errors detected. No copy created.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
