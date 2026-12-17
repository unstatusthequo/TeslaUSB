#!/usr/bin/env python3
"""Read a write-locked spare SD card on a separate offline Linux workstation."""

import mmap
import os
import re
import stat
import sys
from fcntl import ioctl
from pathlib import Path
from time import monotonic

ROOT = Path("/")
BLKGETDISKSEQ = 0x80081280  # Linux x86_64 _IOR(0x12, 128, __u64)
SAMPLE_MIB = 16


def check_host():
    host = os.uname()
    if host.sysname != "Linux" or host.machine != "x86_64":
        raise ValueError
    for directory, prefixes in (
        ("sys/class", ("udc",)),
        ("sys/kernel/config", ("usb_gadget",)),
        ("sys/module", ("g_mass_storage", "libcomposite")),
        ("etc/systemd/system", ("teslausb", "present_usb", "gadget_web")),
    ):
        if any(entry.name.startswith(prefixes) for entry in (ROOT / directory).iterdir()):
            raise ValueError
    # A loop can hold a raw device open without an exclusive mount claim.
    for entry in (ROOT / "sys/block").iterdir():
        if entry.name.startswith("loop") and any(child.name == "loop" for child in entry.iterdir()):
            raise ValueError


def check_card(device, info):
    if not stat.S_ISBLK(info.st_mode) or os.major(info.st_rdev) != 179:
        raise ValueError
    number = f"179:{os.minor(info.st_rdev)}"
    disk = (ROOT / "sys/dev/block" / number).resolve(strict=True)
    path = disk.relative_to(ROOT / "sys/devices")
    native_sd = r"pci[^/]+/.*/mmc_host/mmc([0-9]+)/mmc\1:[0-9a-f]+/block/mmcblk[0-9]+"
    if (disk.name != device.name
            or not re.fullmatch(native_sd, str(path))
            or any(part.startswith("usb") for part in path.parts)
            or (disk / "dev").read_text().strip() != number
            or (disk / "device/type").read_text().strip() != "SD"
            or (disk / "ro").read_text().strip() != "1"
            or (disk / "inflight").read_text().split() != ["0", "0"]):
        raise ValueError

    numbers = {number}
    if any((disk / "holders").iterdir()):
        raise ValueError
    for part in disk.iterdir():
        if not part.name.startswith(device.name):
            continue
        part_number = (part / "dev").read_text().strip()
        if (not re.fullmatch(r"179:[0-9]+", part_number)
                or part_number in numbers
                or part.name != f"{device.name}p{int((part / 'partition').read_text())}"
                or any((part / "holders").iterdir())):
            raise ValueError
        numbers.add(part_number)
    mounts = (ROOT / "proc/self/mountinfo").read_text().splitlines()
    if not mounts or any(len(line.split()) < 3 or line.split()[2] in numbers for line in mounts):
        raise ValueError
    sequence = int((disk / "diskseq").read_text())
    if sequence <= 0:
        raise ValueError
    return sequence


def measure(device):
    check_host()
    node = os.lstat(device)
    sequence = check_card(device, node)
    fd = os.open(device, os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW | os.O_DIRECT)
    try:
        opened = os.fstat(fd)
        if (opened.st_rdev != node.st_rdev
                or int.from_bytes(ioctl(fd, BLKGETDISKSEQ, bytes(8)), "little") != sequence
                or check_card(device, opened) != sequence):
            raise ValueError

        # Anonymous mmap supplies page alignment for direct I/O.
        with mmap.mmap(-1, 1024 * 1024) as buffer:
            start = monotonic()
            for _ in range(SAMPLE_MIB):
                if os.readv(fd, [buffer]) != len(buffer):
                    raise OSError
            elapsed = monotonic() - start
        if elapsed <= 0 or check_card(device, opened) != sequence:
            raise ValueError
        return SAMPLE_MIB / elapsed
    finally:
        os.close(fd)


def main(args):
    if (len(args) != 2 or args[0] != "--confirm-spare"
            or not re.fullmatch(r"/dev/mmcblk[0-9]+", args[1])):
        print("Usage: check_spare_media.py --confirm-spare /dev/mmcblkN", file=sys.stderr)
        print("Only use an idle, write-locked spare in a native SD slot on a separate "
              "offline x86_64 Linux workstation. Never swap cards during the check.", file=sys.stderr)
        return 2
    try:
        speed = measure(ROOT / args[1][1:])
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt):
        print("No result. Check the host, SD lock, mounts and exclusive access.", file=sys.stderr)
        return 1
    print(f"Sequential read ({SAMPLE_MIB} MiB): {speed:.1f} MiB/s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
