import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import config
from services import recording_status
from services.media_trends import Trends

SYS_DEV = Path('/sys/dev/block')
_REPORT_HELPER = Path(__file__).with_name('media_report.py')
WINDOW = 300
KERNEL_ERRORS = {
    'timeout': re.compile(r'timeout|timed out|error -110\b', re.I),
    'crc': re.compile(r'\bcrc(?:7|16)?\b|error -84\b', re.I),
    'remounts': re.compile(r'remount(?:ing|ed).*read[- ]only', re.I),
    'io': re.compile(r'\bi/o error\b|\bblk_update_request:.*error', re.I),
}
POWER = re.compile(r'under[- ]?voltage detected', re.I)
MODIFIED = re.compile(r'file system was modified|filesystem was changed', re.I)


class Disk(NamedTuple):
    path: Path
    generation: str


def _filesystem(path):
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        dev = os.fstat(fd).st_dev
        return f'{os.major(dev)}:{os.minor(dev)}', os.fstatvfs(fd)
    finally:
        os.close(fd)


def _value(path):
    try:
        with path.open('rb') as source:
            return source.read(512).decode('ascii').strip()
    except (OSError, UnicodeError):
        return ''


def _disk(number):
    try:
        node = (SYS_DEV / number).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    physical = re.compile(r'mmcblk\d+|sd[a-z]+|nvme\d+n\d+')
    path = node if physical.fullmatch(node.name) else node.parent
    if not physical.fullmatch(path.name):
        return None
    generation = _value(path / 'diskseq')
    return Disk(path, generation) if generation.isdigit() and int(generation) > 0 else None


def _counters(disk):
    fields = _value(disk.path / 'stat').split()
    if len(fields) >= 8 and fields[4].isdigit() and fields[7].isdigit():
        return int(fields[4]), int(fields[7])
    return None


class Journal(NamedTuple):
    rows: list
    complete: bool


def _journal(limit, cutoff, *filters):
    try:
        result = subprocess.run(
            ['journalctl', '--quiet', '--no-pager', '-b', '-n', str(limit + 1), '-o', 'json',
             '--output-fields=MESSAGE,_SYSTEMD_INVOCATION_ID', *filters],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True)
        records = result.stdout.splitlines()
        complete = bool(records)
        if len(records) > limit:
            oldest = json.loads(records[-limit])
            complete = int(oldest['__MONOTONIC_TIMESTAMP']) <= cutoff * 1_000_000
        rows = {}
        for line in records[-limit:]:
            item = json.loads(line)
            stamp = int(item['__MONOTONIC_TIMESTAMP']) / 1_000_000
            if stamp <= cutoff:
                continue
            message = item['MESSAGE']
            if not isinstance(message, str):
                complete = False
                continue
            rows[item['__CURSOR']] = (stamp, message, item.get('_SYSTEMD_INVOCATION_ID'))
        return Journal(list(rows.values()), complete)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return Journal([], False)


def _counts(disk, kernel, checks, now, since):
    name = disk.path.name
    partition = 'p' if name[-1].isdigit() else ''
    device = rf'\b{name}(?:{partition}\d+)?\b'
    host = disk.path.parent.parent.name.partition(':')[0]
    target = device
    if name.startswith('mmcblk') and re.fullmatch(r'mmc\d+', host):
        target += rf'|\b{host}\b'
    messages = [msg for stamp, msg, _ in kernel.rows
                if since < stamp <= now and re.search(target, msg)]
    counts = {}
    for code, pattern in KERNEL_ERRORS.items():
        count = sum(bool(pattern.search(msg)) for msg in messages)
        counts[code] = count if count or kernel.complete else None
    repairs = {invocation for stamp, msg, invocation in checks.rows
               if since < stamp <= now and isinstance(invocation, str) and invocation
               and re.search(device, msg) and MODIFIED.search(msg)}
    counts['repairs'] = len(repairs) or None
    return counts


def _mounts():
    paths = dict(os='/', camera=config.IMG_CAM_PATH, lightshow=config.IMG_LIGHTSHOW_PATH)
    if config.MUSIC_ENABLED:
        paths['music'] = config.IMG_MUSIC_PATH
    reserve = max(0, config.CLOUD_ARCHIVE_DISK_SPACE_CRITICAL_MB) * 1024 ** 2
    mounts = {}
    disks = {}
    for role, path in paths.items():
        try:
            number, fs = _filesystem(path)
        except OSError:
            mounts[role] = None
            continue
        mounts[role] = dict(read_only=bool(fs.f_flag & os.ST_RDONLY),
                            space=fs.f_bavail * fs.f_frsize <= reserve)
        disks[role] = _disk(number)
    return mounts, disks


def _threshold(count, minimum, complete):
    if count is not None and count >= minimum:
        return True
    return False if complete and count is not None else None


def _mount_signal(mounts, roles, code, extra=False):
    values = [mounts[r] and mounts[r][code] for r in roles]
    values.append(extra)
    if any(values):
        return True
    return None if None in values else False


def _read_report(disk, pin):
    request = json.dumps([str(disk.path), disk.generation, pin]).encode()
    try:
        child = subprocess.Popen(
            [sys.executable, '-I', '-B', '-S', str(_REPORT_HELPER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            output, _ = child.communicate(request, timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=0.1)
            return None
        finally:
            child.stdin.close()
            child.stdout.close()
    except (OSError, subprocess.SubprocessError):
        return None
    if child.returncode or _value(disk.path / 'diskseq') != disk.generation:
        return None
    if pin is not None:
        if len(output) == 1 and output[0] <= 100:
            return dict(source='swissbit_s56u', remaining_percent=output[0])
    elif len(output) == 2:
        return dict(source='nvme_smart', percentage_used=output[0], critical_warning=output[1])
    return None


class ManufacturerHealth:
    def __init__(self):
        web = config.config['web']
        self.nvme = web.get('nvme_health') is True
        pin = web.get('swissbit_s56u_cid_sha256')
        self.pin = pin if isinstance(pin, str) and re.fullmatch('[0-9a-f]{64}', pin) else None
        self.enabled = self.nvme or self.pin is not None
        self.checked = None
        self.report = None

    def observe(self, disk, now):
        if not disk:
            self.report = None
            return None
        if disk.path.name.startswith('mmcblk') and self.pin:
            pin = self.pin
        elif disk.path.name.startswith('nvme') and self.nvme:
            pin = None
        else:
            return None
        if self.checked is None or now - self.checked >= 3600:
            self.checked = now
            self.report = _read_report(disk, pin)
        if self.report is not None:
            return dict(self.report, age_seconds=int(now - self.checked))
        return None


class DeviceHistory:
    def __init__(self, since):
        self.since = since
        self.manufacturer = ManufacturerHealth()
        self.trends = Trends()

    def observe(self, now, disk, roles, mounts, kernel, checks):
        if disk:
            counts = _counts(disk, kernel, checks, now, self.since)
        else:
            counts = dict.fromkeys((*KERNEL_ERRORS, 'repairs'))
        signals = {
            'io': _threshold(counts['io'], 1, kernel.complete),
            'timeout': _threshold(counts['timeout'], 2, kernel.complete),
            'crc': _threshold(counts['crc'], 2, kernel.complete),
            'repairs': _threshold(counts['repairs'], 2, checks.complete),
            'space': _mount_signal(mounts, roles, 'space'),
            'read_only': _mount_signal(mounts, roles, 'read_only', counts['remounts']),
        }
        result = self.trends.observe(now, _counters(disk) if disk else None, signals)
        device = dict(roles=roles, identified=bool(disk), **counts,
                      write_latency_ms=result['write_latency_ms'])
        if self.manufacturer.enabled:
            device['manufacturer_health'] = self.manufacturer.observe(disk, now)
        return device, [dict(alert, roles=roles) for alert in result['alerts']]


class Monitor:
    def __init__(self):
        self.power = Trends()
        self.bindings = {}
        self.history = {}

    def sample(self, now):
        kernel = _journal(128, now - WINDOW, '-k')
        checks = _journal(32, 0, '-u', 'systemd-fsck*')
        power_hits = sum(bool(POWER.search(msg)) for stamp, msg, _ in kernel.rows if stamp <= now)
        power = _threshold(power_hits, 1, kernel.complete)
        alerts = self.power.observe(now, None, {'power': power})['alerts']
        mounts, disks = _mounts()
        active = {disk.path.name: disk for disk in disks.values() if disk}
        groups = {}
        for role in mounts:
            previous = self.bindings.get(role)
            if isinstance(previous, Disk) and active.get(previous.path.name, previous) != previous:
                previous = None
            key = disks.get(role) or previous or role
            groups.setdefault(key, []).append(role)

        devices = []
        history = {}
        for key, roles in groups.items():
            tracker = self.history.get(key) or DeviceHistory(now if self.bindings else 0)
            history[key] = tracker
            disk = key if key in disks.values() else None
            device, warnings = tracker.observe(now, disk, roles, mounts, kernel, checks)
            alerts.extend(warnings)
            devices.append(device)
        self.bindings = {role: key for key, roles in groups.items() for role in roles}
        self.history = history
        return dict(version=1, mounts=mounts, devices=devices, power=power,
                    alerts=alerts, kernel_window_complete=kernel.complete,
                    recording=recording_status.monitor.cached_health())


_latest = None


def snapshot():
    """Return a detached v1 sample, or None before collection and after expiry."""
    latest = _latest
    if latest is None:
        return None
    stamp, sample = latest
    age = int(time.monotonic() - stamp)
    return dict(copy.deepcopy(sample), age_seconds=age) if age <= 150 else None


def _run():
    global _latest
    monitor = Monitor()
    while True:
        try:
            now = time.monotonic()
            _latest = now, monitor.sample(now)
        except Exception:
            _latest = None
        time.sleep(60)


_worker = threading.Thread(target=_run, name='media-health', daemon=True)
_start_lock = threading.Lock()


def start():
    with _start_lock:
        if _worker.ident is None:
            _worker.start()
