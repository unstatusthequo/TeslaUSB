#!/usr/bin/env python3
"""Manual Pi benchmark on disposable media. Writes real payloads up to the requested fill.

Example: sudo python3 scripts/measure_image_checks.py --work /var/tmp/new-run \
    --fs vfat exfat --size-gib 4 32 --files 1000 8000 --fill 90
Use a new directory on a filesystem with room for the largest image.
"""

import argparse
from contextlib import ExitStack
from itertools import product
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import time

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    from web.helpers import image_check
else:
    from scripts.web.helpers import image_check

GIB = 1024 ** 3


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', required=True, type=Path)
    parser.add_argument('--fs', nargs='+', choices=('vfat', 'exfat'), default=['vfat', 'exfat'])
    parser.add_argument('--size-gib', nargs='+', type=int, default=[4, 32, 128, 256, 512])
    parser.add_argument('--files', nargs='+', type=int, default=[1000, 8000])
    parser.add_argument('--fill', nargs='+', type=int, default=[90], help='percent full')
    args = parser.parse_args(argv)
    if min(args.size_gib + args.files + args.fill) <= 0 or max(args.fill) >= 100:
        parser.error('sizes and counts must be positive and fill must be 1 through 99')
    return args


def first_crossing(rows, startup):
    return next((row for row in rows if row['outcome'] not in ('clean', 'dirty', 'errors')
                 or row['seconds'] > image_check.BUDGET - startup), None)


def cluster_aligned_clip_size(space, files, fill):
    return space.f_blocks * fill // (100 * files) * space.f_frsize


def populate(mount, fs, files, fill):
    folders = [mount / 'TeslaCam' / 'SavedClips' / f'event-{i:02d}' for i in range(min(40, files))]
    for folder in folders:
        folder.mkdir(parents=True)
    clip_size = cluster_aligned_clip_size(os.statvfs(mount), files, fill)
    if not clip_size or (fs == 'vfat' and clip_size >= 2**32):
        raise ValueError('Invalid clip size')
    chunk = bytes(256 * 1024)
    for start in range(0, files, 8):
        with ExitStack() as stack:
            clips = []
            for index in range(start, min(start + 8, files)):
                path = folders[index % len(folders)] / f'clip-{index:06d}.mp4'
                clips.append(stack.enter_context(path.open('xb')))
            for offset in range(0, clip_size, len(chunk)):
                payload = chunk[:clip_size - offset]
                for clip in clips:
                    clip.write(payload)


def prepare(image, mount, fs, size, files, fill):
    if shutil.disk_usage(image.parent).free < size * GIB * fill // 100 + GIB:
        raise SystemExit('Insufficient space for the fill and 1 GiB reserve')
    with image.open('xb') as stream:
        stream.truncate(size * GIB)
    mkfs = ['mkfs.vfat', '-F', '32'] if fs == 'vfat' else ['mkfs.exfat']
    subprocess.run([*mkfs, '-n', 'TeslaCam', image], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['mount', '-n', '-t', fs, '-o', 'loop,nodev,nosuid,noexec,umask=077',
                    image, mount], check=True)
    try:
        populate(mount, fs, files, fill)
    finally:
        subprocess.run(['umount', '-n', mount], check=True)
    offset, mask = (106, 2) if fs == 'exfat' else (65, 1)
    with image.open('r+b', buffering=0) as stream:
        fd = stream.fileno()
        os.pwrite(fd, bytes([os.pread(fd, 1, offset)[0] | mask]), offset)
        os.fsync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def measure(image):
    # A fresh process per sample keeps mkfs and prior high-water marks out of RSS.
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(read_fd)
        try:
            with image.open('rb') as stream:
                start = time.monotonic()
                result = image_check.inspect_fd(stream.fileno(), start + 300,
                                                memory_limit=image_check.CHECKER_MEMORY)
                result['seconds'] = time.monotonic() - start
                result['rss_kib'] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            os.write(write_fd, json.dumps(result).encode())
        except subprocess.TimeoutExpired as error:
            os.write(write_fd, json.dumps(dict(outcome='timeout', seconds=error.timeout,
                                               rc=None, rss_kib=None)).encode())
        except Exception as error:
            print(f'Measurement failed: {error}', file=sys.stderr, flush=True)
            os._exit(1)
        os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd) as pipe:
        data = pipe.read()
    _, status = os.waitpid(pid, 0)
    if status or not data:
        raise RuntimeError('Measurement process failed')
    return json.loads(data)


def main(argv):
    args = parse_args(argv)
    if os.geteuid() != 0 or sys.platform != 'linux':
        raise SystemExit('Run manually as root on a disposable Linux Pi')
    args.work.mkdir(mode=0o700)
    os.chdir(args.work)
    image = Path('synthetic.img')
    mount = Path('mount')
    mount.mkdir(mode=0o700)
    start = time.monotonic()
    startup = float(subprocess.check_output(
        [sys.executable, '-B', '-c', 'import image_check, time; print(time.monotonic())'],
        cwd=Path(image_check.__file__).parent)) - start
    run_grid(args, image, mount, startup)


def run_grid(args, image, mount, startup):
    rows = []
    for fs, size, files, fill in product(args.fs, args.size_gib, args.files, args.fill):
        try:
            prepare(image, mount, fs, size, files, fill)
            for cache in ('cold', 'warm'):
                start = time.monotonic()
                try:
                    sample = measure(image)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                    outcome = 'timeout' if isinstance(error, subprocess.TimeoutExpired) else 'failed'
                    sample = dict(outcome=outcome, seconds=time.monotonic() - start,
                                  rc=None, rss_kib=None, error=str(error))
                row = dict(fs=fs, size_gib=size, files=files, fill=fill, cache=cache,
                           startup_seconds=startup, **sample)
                print(json.dumps(row), flush=True)
                rows.append(row)
        finally:
            image.unlink(missing_ok=True)
    crossings = {fs: first_crossing((row for row in rows if row['fs'] == fs), startup)
                 for fs in args.fs}
    print(json.dumps(dict(budget_seconds=image_check.BUDGET - startup, first_crossing=crossings)))


if __name__ == '__main__':
    main(sys.argv[1:])
