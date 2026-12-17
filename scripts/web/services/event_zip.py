import math
import os
import shutil
import stat
from pathlib import Path

import config

STAGING = Path('.cache', 'zip_temp')


def free_bytes():
    directory = Path(config.GADGET_DIR)
    try:
        for part in STAGING.parts:
            child = directory / part
            try:
                info = child.lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode):
                return None
            directory = child
        return shutil.disk_usage(directory).free
    except OSError:
        return None


def estimate(video_files):
    try:
        total = 0
        for path, _ in video_files:
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return dict(estimated_bytes=None, free_bytes=None)
            total += info.st_size
    except OSError:
        return dict(estimated_bytes=None, free_bytes=None)
    # Allow 1% for expansion and 4 KiB per entry for ZIP metadata.
    estimate = total + math.ceil(total * .01) + 4096 * (len(video_files) + 1)
    return dict(estimated_bytes=estimate, free_bytes=free_bytes())
