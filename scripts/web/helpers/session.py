"""Record TeslaUSB service lifetimes independently of startup stability."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID

RECORD = Path('/var/lib/teslausb/session.json')
UDC = Path('/sys/kernel/config/usb_gadget/teslausb/UDC')
SYNCED = Path('/run/systemd/timesync/synchronized')
WRITERS = ('present_usb_on_boot.service', 'gadget_web.service',
           'teslausb-deferred-tasks.service', 'chime_scheduler.service', 'smbd.service')
REASONS = {
    'unknown': 'No valid session record',
    'orderly': 'TeslaUSB services completed shutdown',
    'interrupted': 'No completed shutdown recorded. Cause unknown. Recent footage may be incomplete.',
}


def _boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def _read():
    try:
        with RECORD.open('rb') as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            return None
        data = json.loads(raw)
        if (isinstance(data, dict) and type(data.get('version')) is int
                and data['version'] == 1
                and isinstance(data.get('boot_id'), str)
                and str(UUID(data['boot_id'])) == data['boot_id']
                and data.get('phase') in ('active', 'orderly')
                and data.get('previous') in tuple(REASONS)
                and type(data.get('observed_at')) is int
                and data['observed_at'] >= 0
                and data.get('time_confidence') in ('synchronized', 'unverified')):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return None


def status():
    """Only trust a decision made for this kernel boot."""
    try:
        data = _read()
        if data and data['boot_id'] == _boot_id():
            result = data['previous']
            return dict(result=result, reason=REASONS[result],
                        observed_at=data['observed_at'], time_confidence=data['time_confidence'])
    except OSError:
        pass
    return dict(result='unknown', reason=REASONS['unknown'],
                observed_at=None, time_confidence='unverified')


def _stopped():
    system = subprocess.run(['systemctl', 'is-system-running'], capture_output=True,
                            text=True, timeout=3)
    if system.stdout.strip() != 'stopping':
        return False
    writers = subprocess.run(
        ['systemctl', 'show', '--property=Id,ActiveState,Result,ExecMainStatus', *WRITERS],
        capture_output=True, text=True, timeout=3)
    if writers.returncode:
        return False
    remaining = set(WRITERS)
    for block in writers.stdout.strip().split('\n\n'):
        unit = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        name = unit.get('Id')
        if unit.get('ActiveState') != 'inactive' or unit.get('Result') != 'success':
            return False
        # systemd also treats an unhandled SIGTERM as success for simple services.
        if name == 'gadget_web.service' and unit.get('ExecMainStatus') != '0':
            return False
        remaining.discard(name)
    return not remaining


@contextmanager
def _locked_directory():
    directory = os.open(RECORD.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(directory)


def _write(data, directory):
    tmp = RECORD.with_suffix('.tmp')
    with tmp.open('w') as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, RECORD)
    os.fsync(directory)


def begin():
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    parent = os.open(RECORD.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)

    with _locked_directory() as directory:
        boot = _boot_id()
        data = _read()
        if data and data['boot_id'] == boot:
            if data['phase'] == 'active':
                # A prior attempt may have stopped between rename and directory sync.
                os.fsync(directory)
                return
            data['phase'] = 'active'
        else:
            previous = 'unknown'
            if data:
                previous = 'orderly' if data['phase'] == 'orderly' else 'interrupted'
            data = dict(version=1, boot_id=boot, phase='active', previous=previous,
                        observed_at=int(time.time()),
                        time_confidence='synchronized' if SYNCED.exists() else 'unverified')
        try:
            _write(data, directory)
        except OSError:
            if data['previous'] == 'orderly':
                RECORD.unlink(missing_ok=True)
                os.fsync(directory)
            raise


def finish():
    with _locked_directory() as directory:
        data = _read()
        if not data or data['boot_id'] != _boot_id() or data['phase'] != 'active':
            return
        if not _stopped():
            return
        try:
            bound = UDC.read_text().strip()
        except FileNotFoundError:
            bound = False
        helper = str(Path(__file__).with_name('safe_mode.py'))
        command = [sys.executable, helper, 'deactivate']
        if os.geteuid() != 0:
            command = ['sudo', '-n', '/usr/bin/python3', helper, 'deactivate']
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=30,
            )
            if result.returncode != 0:
                print('USB stability bookkeeping failed:', result.stderr or result.returncode, file=sys.stderr)
                return
        except (subprocess.TimeoutExpired, OSError) as error:
            print('USB stability bookkeeping failed:', error, file=sys.stderr)
            return
        if bound:
            UDC.write_text('\n')
        os.sync()
        data['phase'] = 'orderly'
        _write(data, directory)


if __name__ == '__main__':
    action = sys.argv[1]
    if action == 'begin':
        begin()
        print(json.dumps(status()))
    elif action == 'finish':
        finish()
    elif action == 'previous':
        print(status()['result'])
    else:
        sys.exit('Expected begin, finish or previous')
