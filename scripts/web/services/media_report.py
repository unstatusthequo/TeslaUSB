"""Isolated Linux reader. Return only SD remaining % or NVMe used % and warning byte."""

import hashlib
import json
import os
import re
import stat
import struct
import sys
from array import array
from fcntl import ioctl
from pathlib import Path

SYS_DEVICES = Path('/sys/devices')
BLKGETDISKSEQ = 0x80081280
MMC_IOC_CMD = 0xc048b300
NVME_IOCTL_ADMIN_CMD = 0xc0484e41


def _value(path):
    return path.read_text(encoding='ascii').strip()


def _pinned_card(path, pin):
    if not re.search(r'/mmc_host/(mmc[0-9]+)/\1:[a-f0-9]{4}/block/mmcblk[0-9]+\Z', str(path)):
        return None
    card = path.parent.parent
    if card.name.endswith(':0000') or _value(card / 'type') != 'SD':
        return None
    raw = _value(card / 'cid')
    if not re.fullmatch(r'5d5342[0-9a-f]{26}', raw):
        return None
    cid = bytes.fromhex(raw)[:15]  # Some hosts strip the final CRC byte.
    return cid if hashlib.sha256(cid).hexdigest() == pin else None


def _swissbit(fd, cid):
    page = array('B', bytes(512))
    cmd = bytearray(72)
    # mmc_ioc_cmd, read CMD56 with R1 and one ADTC block.
    struct.pack_into('<II', cmd, 8, 56, 0x53420001)
    struct.pack_into('<III', cmd, 32, 0x35, 512, 1)
    struct.pack_into('<Q', cmd, 64, page.buffer_info()[0])
    if ioctl(fd, MMC_IOC_CMD, cmd) != 0:
        return b''
    if struct.unpack_from('<I', cmd, 16)[0] != 0x900:  # R1 TRAN, ready, no errors.
        return b''
    if page[:16].tobytes() != b'Swissbit' + bytes(8) or page[16:31].tobytes() != cid:
        return b''
    return bytes([page[80]]) if page[80] <= 100 else b''


def _nvme(fd):
    page = array('B', bytes(512))
    cmd = bytearray(72)
    # nvme_admin_cmd, Get Log Page, all namespaces, 128 dwords, retain events, SMART.
    struct.pack_into('<II', cmd, 0, 2, 0xffffffff)
    struct.pack_into('<Q', cmd, 24, page.buffer_info()[0])
    struct.pack_into('<II', cmd, 36, 512, (127 << 16) | (1 << 15) | 2)
    if ioctl(fd, NVME_IOCTL_ADMIN_CMD, cmd) != 0:
        return b''
    if not any(page) or page[0] & 0xc0 or page[3] > 100 or page[4] > 100:
        return b''
    return bytes([page[5], page[0]])


def read_report(path, generation, pin):
    try:
        if (sys.platform != 'linux' or sys.byteorder != 'little' or sys.maxsize <= 2**32
                or os.uname().machine not in ('aarch64', 'x86_64')):
            return b''
        if (not path.is_relative_to(SYS_DEVICES) or path.resolve(strict=True) != path
                or any(part.startswith(('usb', 'spi')) for part in path.parts)):
            return b''
        if pin is None:
            if (not re.search(r'/nvme/(nvme[0-9]+)/\1n[0-9]+\Z', str(path))
                    or _value(path.parent / 'transport') != 'pcie'):
                return b''
        else:
            cid = _pinned_card(path, pin)
            if cid is None:
                return b''

        number = _value(path / 'dev')
        if not re.fullmatch('[1-9][0-9]*', generation) or _value(path / 'diskseq') != generation:
            return b''
        fd = os.open('/dev/' + path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            actual = f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}'
            if not stat.S_ISBLK(info.st_mode) or number != actual:
                return b''
            sequence = bytearray(8)
            if (ioctl(fd, BLKGETDISKSEQ, sequence) != 0
                    or str(int.from_bytes(sequence, 'little')) != generation):
                return b''
            result = _nvme(fd) if pin is None else _swissbit(fd, cid)
            return result if _value(path / 'diskseq') == generation else b''
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError):
        return b''


def main():
    try:
        path, generation, pin = json.load(sys.stdin)
        sys.stdout.buffer.write(read_report(Path(path), generation, pin))
    except (OSError, ValueError, TypeError, RecursionError):
        pass


if __name__ == '__main__':
    main()
