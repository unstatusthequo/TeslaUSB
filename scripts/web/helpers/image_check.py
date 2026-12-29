from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time

REPORT = Path('/run/teslausb-image-checks.json')
LEDGER = Path(__file__).absolute().parents[3] / 'image-checks-pending.json'
SETTLE_BUDGET = 90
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
    """Bound the wait even if loading the helper or reading the record stalls."""
    end = min(deadline, time.monotonic() + 0.3)
    if time.monotonic() >= end:
        return 'unknown', 'budget exhausted'

    # Only the short-lived presentation helper starts this reader. A late
    # result stays private and cannot change the decision or reset a timer.
    result = 'unknown', 'reader unavailable'

    def lookup():
        nonlocal result
        try:
            if not SESSION.is_file():
                return
            if __package__:
                from . import session
            else:
                import session
            previous = session.status()['result']
            if previous in ('orderly', 'interrupted'):
                result = previous, 'validated'
            else:
                result = 'unknown', 'no trusted session'
        except Exception:
            # A broken helper must still permit the conservative image checks.
            return

    reader = threading.Thread(target=lookup, daemon=True)
    try:
        reader.start()
        reader.join(max(0, end - time.monotonic()))
    except RuntimeError:
        return 'unknown', 'reader unavailable'
    if reader.is_alive() or time.monotonic() >= end:
        return 'unknown', 'lookup timeout'
    return result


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
    previous = 'unknown'
    lookup = None
    if enabled and context == 'boot':
        then = time.monotonic()
        previous, lookup_reason = previous_session(deadline)
        lookup = dict(reason=lookup_reason, elapsed_ms=round((time.monotonic() - then) * 1000))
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
    return dict(context=context, previous=previous, lookup=lookup, timestamp=time.time(), checks=checks,
                safe_to_bind=safe_to_bind,
                elapsed_ms=round((time.monotonic() - start) * 1000))


def _valid_entry(entry):
    if not isinstance(entry, dict) or set(entry) != {
        'since', 'updated', 'reason', 'outcome', 'filesystem', 'elapsed_ms'
    }:
        return False
    for key in ('since', 'updated'):
        value = entry[key]
        if value is None and entry['reason'] == 'unreadable':
            continue
        if type(value) not in (int, float) or not 0 <= value < 253402300800:
            return False
    return (entry['reason'] in ('interrupted', 'unknown', 'unreadable')
            and entry['outcome'] in ('timeout', 'busy', 'failed', 'unsupported', 'errors', 'dirty')
            and entry['filesystem'] in (*CHECKERS, 'unknown')
            and type(entry['elapsed_ms']) is int and entry['elapsed_ms'] >= 0)


def load_ledger(partitions):
    try:
        with ExitStack() as stack:
            fd = _open_image(LEDGER, stack)
            data = os.read(fd, 4097)
        if len(data) <= 4096:
            doc = json.loads(data.decode('utf-8'))
            if (isinstance(doc, dict) and set(doc) == {'version', 'pending'}
                    and type(doc['version']) is int and doc['version'] == 1
                    and isinstance(doc['pending'], dict)
                    and all(key in ('part1', 'part2', 'part3') and _valid_entry(entry)
                            for key, entry in doc['pending'].items())):
                return doc['pending']
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        pass
    return {key: dict(since=None, updated=None, reason='unreadable', outcome='failed',
                      filesystem='unknown', elapsed_ms=0) for key in partitions}


def reconcile(ledger, report, now):
    pending = ledger.copy()
    for check in report['checks']:
        part, outcome = check['partition'], check['outcome']
        if outcome == 'clean':
            pending.pop(part, None)
        elif outcome != 'skipped':
            if part not in pending:
                if (report['context'] != 'boot' or report['previous'] == 'orderly'
                        or check['reason'] == 'disabled'):
                    continue
                pending[part] = dict(since=now, reason=report['previous'])
            pending[part] = dict(pending[part], updated=now,
                                 outcome='failed' if outcome == 'inconclusive' else outcome,
                                 filesystem=check['filesystem'], elapsed_ms=check['elapsed_ms'])
    return pending


def _replace_without_truncating(path, tmp, pending):
    tmp.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(tmp, flags, 0o644), 'w') as stream:
        os.fchmod(stream.fileno(), 0o644)
        json.dump(dict(version=1, pending=pending), stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def _save_ledger(pending, images):
    tmp = LEDGER.with_suffix('.tmp')
    try:
        for path in (LEDGER, tmp):
            for image in images:
                try:
                    if path.samefile(image):
                        raise OSError('Ledger aliases an image')
                except FileNotFoundError:
                    continue
        if pending:
            _replace_without_truncating(LEDGER, tmp, pending)
        else:
            tmp.unlink(missing_ok=True)
            LEDGER.unlink(missing_ok=True)
        directory = os.open(LEDGER.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        print(f'WARNING: pending image checks were not saved: {error}', file=sys.stderr)


def _valid_report_row(row):
    if (not isinstance(row, dict) or row.get('partition') not in ('part1', 'part2', 'part3')
            or not isinstance(row.get('reason'), str) or not isinstance(row.get('filesystem'), str)
            or type(row.get('elapsed_ms')) is not int or row['elapsed_ms'] < 0):
        return False
    if row.get('outcome') == 'clean':
        return row['filesystem'] in CHECKERS and type(row.get('rc')) is int and row['rc'] == 0
    return row.get('outcome') in ('skipped', 'timeout', 'busy', 'failed', 'unsupported',
                                  'errors', 'dirty', 'inconclusive')


def _read_report():
    try:
        report = json.loads(REPORT.read_text())
        if (isinstance(report, dict) and report.get('previous') in ('orderly', 'interrupted', 'unknown')
                and type(report.get('timestamp')) in (int, float)
                and 0 <= report['timestamp'] < 253402300800
                and isinstance(report.get('checks'), list)
                and all(_valid_report_row(row) for row in report['checks'])):
            return report
    except (OSError, ValueError, RecursionError):
        pass
    return None


def record(context, enabled, images):
    parts = [f'part{i}' for i in range(1, len(images) + 1)]
    pending = load_ledger(parts)
    report = _read_report()
    if (not report or report.get('context') != context
            or [row['partition'] for row in report['checks']] != parts):
        if context != 'boot' or not enabled:
            return
        report = dict(context='boot', previous='unknown', timestamp=time.time(), checks=[
            dict(partition=part, reason='unknown', outcome='failed', filesystem='unknown', elapsed_ms=0)
            for part in parts])
    updated = reconcile(pending, report, report['timestamp'])
    if pending or updated:
        _save_ledger(updated, images)


def _publish(report):
    print('Image validation:', json.dumps(report), flush=True)
    try:
        tmp = REPORT.with_suffix('.tmp')
        tmp.write_text(json.dumps(report))
        os.replace(tmp, REPORT)
    except OSError as error:
        print(f'Could not save image validation report: {error}', file=sys.stderr)


def settle(enabled, images):
    if not enabled:
        return
    parts = [f'part{i}' for i in range(1, len(images) + 1)]
    pending = load_ledger(parts)
    if pending.keys().isdisjoint(parts):
        return
    start = time.monotonic()
    deadline = start + SETTLE_BUDGET
    checks = []
    for part, image in zip(parts, images):
        check = dict(partition=part, reason='not pending', outcome='skipped',
                     filesystem='unknown', rc=None, elapsed_ms=0)
        checks.append(check)
        if part not in pending:
            continue
        then = time.monotonic()
        if then >= deadline:
            check.update(outcome='timeout', reason='budget exhausted')
            continue
        check['reason'] = pending[part]['reason']
        try:
            with ExitStack() as stack:
                fd = _open_image(image, stack)
                if not _try_reserve_idle_image(fd, deadline):
                    check['outcome'] = 'busy'
                else:
                    check.update(inspect_fd(fd, deadline, memory_limit=CHECKER_MEMORY))
                    if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                        check['outcome'] = 'busy'
        except subprocess.TimeoutExpired:
            check['outcome'] = 'timeout'
        except (OSError, ValueError):
            check['outcome'] = 'failed'
        check['elapsed_ms'] = round((time.monotonic() - then) * 1000)
    report = dict(context='edit', previous='unknown', timestamp=time.time(), checks=checks,
                  elapsed_ms=round((time.monotonic() - start) * 1000))
    updated = reconcile(pending, report, report['timestamp'])
    previous = _read_report()
    rows = {}
    if previous:
        for row in previous['checks']:
            row.setdefault('timestamp', previous['timestamp'])
            rows[row['partition']] = row
    for check in checks:
        part = check['partition']
        if part in pending or part not in rows:
            rows[part] = dict(check, timestamp=report['timestamp'])
    report['checks'] = [rows[key] for key in sorted(rows)]
    _publish(report)
    _save_ledger(updated, images)
    return report


if __name__ == '__main__':
    signal.signal(signal.SIGIO, signal.SIG_IGN)
    action, *args = sys.argv[1:]
    if action == 'quick':
        print(json.dumps(quick(args[0])))
    elif action == 'record':
        record(args[0], args[1] == 'true', args[2:])
    elif action == 'edit':
        settle(args[0] == 'true', args[1:])
    elif action in ('boot', 'transition'):
        report = presentation(action, args[0] == 'true', args[1:])
        _publish(report)
        if not report['safe_to_bind']:
            sys.exit(75)
    else:
        sys.exit('Expected boot, transition, record, edit or quick')
