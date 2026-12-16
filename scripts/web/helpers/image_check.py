from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

REPORT = Path('/run/teslausb-image-checks.json')
SESSION = Path(__file__).with_name('session.py')
CHECKERS = {'vfat': 'fsck.vfat', 'exfat': 'fsck.exfat'}
BUDGET = 2.0
CHECKER_MEMORY = 64 * 1024 * 1024


def _run(command, deadline, *, fd=None, capture=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.run(command, timeout=remaining, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, pass_fds=() if fd is None else (fd,))


def _dirty(header, filesystem):
    # exfatprogs 1.2 can report clean with VolumeDirty still set.
    if filesystem == 'exfat':
        return bool(header[106] & 0x06)
    fat32 = header[17:19] == b'\0\0' and header[22:24] == b'\0\0'
    return bool(header[65 if fat32 else 37] & 0x03)


def inspect_fd(fd, deadline, *, repair=False, memory_limit=None):
    """Check a pinned regular file. Only an unpublished O_TMPFILE can enter repair."""
    result = dict(outcome='failed', filesystem='unknown', rc=None)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return result
        if repair:
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            if info.st_nlink or (flags & os.O_TMPFILE) != os.O_TMPFILE:
                return result
        path = f'/proc/self/fd/{fd}'
        probe = _run(['blkid', '-p', '-s', 'TYPE', '-o', 'value', path],
                     deadline, fd=fd, capture=True)
        filesystem = probe.stdout.decode('ascii', errors='replace').strip()
        if probe.returncode or filesystem not in CHECKERS:
            if probe.returncode in (0, 2):
                result['outcome'] = 'unsupported'
            return result
        result['filesystem'] = filesystem
        header = os.pread(fd, 512, 0)
        if len(header) != 512:
            return result
        options = ['-n']
        if repair:
            options = ['-p', '-s' if filesystem == 'exfat' else '-f']
        command = [CHECKERS[filesystem], *options, path]
        if memory_limit:
            command = ['prlimit', f'--as={memory_limit}', '--', *command]
        rc = _run(command, deadline, fd=fd).returncode
        result['rc'] = rc
        if repair and rc in (0, 1):
            result['outcome'] = 'checked'
        elif rc == 0:
            result['outcome'] = 'dirty' if _dirty(header, filesystem) else 'clean'
        elif rc in (1, 4):
            result['outcome'] = 'errors'
    except subprocess.TimeoutExpired:
        result['outcome'] = 'timeout'
    except OSError:
        pass
    return result


def _open_image(path, stack):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError("Expected a regular image")
    return fd


def _try_reserve_idle_image(fd, deadline):
    loops = _run(['losetup', '-j', f'/proc/self/fd/{fd}'], deadline,
                 fd=fd, capture=True)
    if loops.returncode:
        raise OSError('Loop probe failed')
    if loops.stdout:
        return False
    try:
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
    except BlockingIOError:
        return False
    return True


def quick(path):
    deadline = time.monotonic() + 290
    with ExitStack() as stack:
        try:
            fd = _open_image(path, stack)
            before = os.fstat(fd).st_ctime_ns
            report = inspect_fd(fd, deadline)
            if report['outcome'] == 'clean' and (
                not _try_reserve_idle_image(fd, deadline) or before != os.fstat(fd).st_ctime_ns
            ):
                report['outcome'] = 'inconclusive'
            return report
        except subprocess.TimeoutExpired:
            return dict(outcome='timeout', filesystem='unknown', rc=None)
        except (OSError, ValueError):
            return dict(outcome='failed', filesystem='unknown', rc=None)


def previous_session(deadline):
    if SESSION.is_file():
        try:
            response = _run([sys.executable, str(SESSION), 'previous'],
                            min(deadline, time.monotonic() + 0.3), capture=True)
            if response.returncode == 0 and response.stdout.strip() in (b'orderly', b'interrupted'):
                return response.stdout.strip().decode()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return 'unknown'


def _reserve_for_presentation(fd, deadline):
    if _try_reserve_idle_image(fd, deadline):
        return True
    # Loop autoclear and gadget teardown can release their file references asynchronously.
    if deadline - time.monotonic() <= 0.1:
        return False
    time.sleep(0.1)
    return _try_reserve_idle_image(fd, deadline)


def presentation(context, enabled, images):
    start = time.monotonic()
    if 'TESLAUSB_CHECK_START' in os.environ:
        # /proc/uptime uses CLOCK_BOOTTIME and includes the interpreter's cold start.
        start -= time.clock_gettime(time.CLOCK_BOOTTIME) - float(os.environ['TESLAUSB_CHECK_START'])
    deadline = start + BUDGET
    previous = previous_session(deadline) if enabled and context == 'boot' else 'unknown'
    reason = previous if context == 'boot' else 'transition'
    if not enabled:
        reason = 'disabled'
    ownership_deadline = max(deadline, time.monotonic() + 0.5)
    checks = []
    pending = []
    with ExitStack() as stack:
        for index, image in enumerate(images, 1):
            then = time.monotonic()
            check = dict(partition=f'part{index}', reason=reason, filesystem='unknown',
                         outcome='skipped', rc=None)
            checks.append(check)
            try:
                fd = _open_image(image, stack)
                if not _reserve_for_presentation(fd, ownership_deadline):
                    check['outcome'] = 'busy'
                else:
                    pending.append((fd, check))
            except subprocess.TimeoutExpired:
                check['outcome'] = 'timeout'
            except (OSError, ValueError):
                check['outcome'] = 'failed'
            check['elapsed_ms'] = round((time.monotonic() - then) * 1000)

        safe_to_bind = len(pending) == len(images)
        if not safe_to_bind:
            for fd, check in pending:
                check['reason'] = 'presentation blocked'
        elif enabled and previous != 'orderly':
            for fd, check in pending:
                then = time.monotonic()
                if then >= deadline:
                    check.update(outcome='timeout', reason='budget exhausted')
                    continue
                check.update(inspect_fd(fd, deadline, memory_limit=CHECKER_MEMORY))
                check['elapsed_ms'] += round((time.monotonic() - then) * 1000)
        for fd, check in pending:
            if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                check['outcome'] = 'busy'
                safe_to_bind = False
    return dict(context=context, previous=previous, timestamp=time.time(), checks=checks,
                safe_to_bind=safe_to_bind,
                elapsed_ms=round((time.monotonic() - start) * 1000))


if __name__ == '__main__':
    signal.signal(signal.SIGIO, signal.SIG_IGN)
    action, *args = sys.argv[1:]
    if action == 'quick':
        print(json.dumps(quick(args[0])))
    elif action in ('boot', 'transition'):
        report = presentation(action, args[0] == 'true', args[1:])
        print('Image validation:', json.dumps(report), flush=True)
        try:
            tmp = REPORT.with_suffix('.tmp')
            tmp.write_text(json.dumps(report))
            os.replace(tmp, REPORT)
        except OSError as error:
            print(f'Could not save image validation report: {error}', file=sys.stderr)
        if not report['safe_to_bind']:
            sys.exit(75)
    else:
        sys.exit('Expected boot, transition or quick')
