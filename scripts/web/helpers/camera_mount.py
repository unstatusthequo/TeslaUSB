"""Read-only Linux evidence required before automatic TeslaCam cleanup."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess

from helpers.config_yaml import load_config_yaml

_PROC = Path('/proc')
_SYS = Path('/sys')


@dataclass(frozen=True)
class CameraMount:
    path: Path
    mount_id: int
    device: str
    image: Path
    backing_device: int
    inode: int


def _device(number):
    return f'{os.major(number)}:{os.minor(number)}'


def _check_loop(source, device, backing):
    result = subprocess.run(
        ['losetup', '--list', '--raw', '--noheadings', '--output',
         'NAME,MAJ:MIN,BACK-MAJ:MIN,BACK-INO,OFFSET,SIZELIMIT,RO'],
        check=True, capture_output=True, text=True, timeout=5,
    )
    matches = []
    for line in result.stdout.splitlines():
        name, dev, fs, ino, offset, limit, ro = line.split()
        if (fs, int(ino)) == (_device(backing.st_dev), backing.st_ino):
            matches.append((name, dev, offset, limit, ro))
    if result.stderr or matches != [(source, device, '0', '0', '0')]:
        raise ValueError('Cannot confirm one writable loop for the whole camera image')


def _check_usb_idle():
    # In Edit mode TeslaUSB removes the gadget, including all LUNs, before mounting.
    if any((_SYS / 'kernel/config/usb_gadget').iterdir()):
        raise ValueError('USB gadget still configured')
    if any(module.name in ('g_mass_storage', 'g_multi', 'g_acm_ms', 'g_file_storage')
           for module in (_SYS / 'module').iterdir()):
        raise ValueError('Legacy USB storage gadget loaded')


def _writable(options):
    modes = set(options.split(',')) & {'rw', 'ro'}
    return modes == {'rw'}


def verify_camera_mount(config_path: Path) -> CameraMount:
    cfg = load_config_yaml(config_path.read_bytes())
    path = Path(cfg['installation']['mount_dir']) / 'part1'
    name = cfg['disk_images']['cam_name']
    image = config_path.parent / name
    if image.name != name or image.is_symlink() or path.resolve(strict=True) != path:
        raise ValueError('Unexpected camera image or mount path')
    backing = image.stat()
    if not stat.S_ISREG(backing.st_mode) or not path.is_dir():
        raise ValueError('Expected a regular camera image and a mounted directory')
    if not (_PROC / 'self/ns/mnt').samefile(_PROC / '1/ns/mnt'):
        raise ValueError('Cannot verify the system mount namespace')

    device = _device(path.stat().st_dev)
    mounts = []
    configfs = []
    for line in (_PROC / 'self/mountinfo').read_text().splitlines():
        before, after = line.split(' - ', 1)
        mid, _, dev, root, target, options, *_ = before.split()
        fs, source, flags = after.split()
        if target == '/sys/kernel/config':
            configfs.append((fs, root))
        if target.startswith('/sys/kernel/config/'):
            raise ValueError('Unexpected mount over USB gadget configuration')
        if target.startswith(f'{path}/'):
            raise ValueError('Nested mount inside the camera partition')
        if dev == device or target == str(path):
            if (dev != device or target != str(path) or root != '/' or fs not in ('vfat', 'exfat')
                    or not re.fullmatch(r'/dev/loop[0-9]+', source)
                    or not _writable(options) or not _writable(flags)):
                raise ValueError('Expected an exclusive writable camera mount at part1')
            mounts.append((int(mid), source))
    if len(mounts) != 1 or configfs != [('configfs', '/')]:
        raise ValueError('Cannot verify the camera mount or USB gadget state')
    mount_id, source = mounts[0]
    _check_loop(source, device, backing)
    _check_usb_idle()
    return CameraMount(path, mount_id, device, image, backing.st_dev, backing.st_ino)
