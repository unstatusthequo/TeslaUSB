"""Observe progress without probing handlers, querying queues or controlling workers."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

import config
from blueprints import mode_control
from services import archive_watchdog, archive_worker, indexing_worker, task_coordinator
from helpers import progress_status as status

log = logging.getLogger(__name__)
STARTUP_GRACE = 300
NO_PROGRESS_LIMITS = {'archive': (600, 1200), 'indexer': (600, 1800)}
LIMITS = {
    'all_handlers_busy': (60, 300), 'slow_handler': (300, 900),
    'recovery': (600, 1200), 'stuck_in_operation': (180, 600),
    'active_claim': (300, 1800),
    'pause_flag': (900, 3600), 'recovery_blocked': (0, 600), 'worker_down': (0, 0),
}
ALARM = ('degraded', 'action_needed')


@dataclass(frozen=True)
class Sample:
    pending: bool
    progress: int
    hold: str | None = None
    fault: str | None = None
    busy_for: float | None = None
    saturated_for: float | None = None


@dataclass(frozen=True)
class Record:
    component: str
    since: str
    started: float
    state: status.State = 'starting'
    reason: str = 'startup'
    last_progress_at: str | None = None
    incident: tuple[str, str | None, str] | None = None
    sample: Sample | None = None
    flat_since: float = 0
    fault_since: float = 0
    last_progress_mono: float | None = None
    idle_since: float | None = None
    recovery_started: float | None = None
    recovered_until: float | None = None
    resumed: float | None = None
    changed: float = 0

    def public(self, now):
        row = {k: getattr(self, k) for k in
               ('component', 'state', 'reason', 'since', 'last_progress_at', 'incident')}
        # Show a dead worker immediately, but publish its open incident for
        # private alerts only after startup grace. Keep the original start time.
        if self.state == 'action_needed' and now - self.started < STARTUP_GRACE:
            row['incident'] = None
        return row


def _verdict(r, now):
    s = r.sample
    if s.hold == 'recovery':
        checks = [('recovery', now - r.fault_since)]
        normal = ('starting', 'recovery')
    elif s.hold:
        return 'paused', s.hold
    elif s.fault:
        checks = [(s.fault, now - r.fault_since)]
        normal = ('paused', s.fault)
    elif now - r.started < STARTUP_GRACE:
        return 'starting', 'startup'
    elif not s.pending:
        return 'idle', 'empty'
    else:
        active = now - r.resumed if r.resumed is not None else float('inf')
        busy = min(active, s.busy_for) if s.busy_for is not None else None
        flat = now - r.flat_since
        normal = ('ok', 'watching')
        if r.component == 'web':
            saturated = min(active, s.saturated_for) if s.saturated_for is not None else None
            checks = [('all_handlers_busy', saturated), ('slow_handler', busy)]
        elif r.component == 'archive':
            checks = [('stuck_in_operation', min(busy, flat) if busy is not None else None),
                      ('no_progress', flat)]
        else:
            checks = [('active_claim', busy), ('no_progress', flat)]
    for level in (1, 0):
        for reason, age in checks:
            limits = NO_PROGRESS_LIMITS[r.component] if reason == 'no_progress' else LIMITS[reason]
            if age is not None and age >= limits[level]:
                return ALARM[level], reason
    return normal


def classify(prev: Record, s: Sample, now_mono: float, now_wall: str) -> Record:
    old = prev.sample
    restart = old is not None and s.progress < old.progress
    moved = old is not None and s.progress > old.progress
    resumed = restart or (old and (old.hold or old.fault))
    reset = moved or resumed or not old or not old.pending
    same_cause = old and not restart and (old.hold, old.fault) == (s.hold, s.fault)
    r = replace(prev, sample=s, started=now_mono if restart else prev.started,
                resumed=now_mono if resumed else prev.resumed,
                flat_since=now_mono if reset else prev.flat_since,
                fault_since=prev.fault_since if same_cause else now_mono,
                last_progress_mono=now_mono if moved else prev.last_progress_mono,
                last_progress_at=now_wall if moved else prev.last_progress_at)
    state, reason = _verdict(r, now_mono)
    incident = r.incident
    opened = incident and incident[1] is None
    idle = progress = None
    until = prev.recovered_until
    if state in ALARM:
        until = None
        if not opened:
            incident = (now_wall, None, reason)
    elif state in ('idle', 'ok') and opened:
        if state == 'idle':
            idle = prev.idle_since if prev.idle_since is not None else now_mono
        elif r.last_progress_mono is not None and now_mono - r.last_progress_mono < 120:
            progress = prev.recovery_started
            if moved and (progress is None or now_mono - prev.last_progress_mono >= 120):
                progress = now_mono
        reason = incident[2]
        if ((idle is not None and now_mono - idle >= 120)
                or (progress is not None and r.last_progress_mono - progress >= 120)):
            state = 'recovered'
            until = now_mono + 3600
            incident = (incident[0], now_wall, reason)
        else:
            state = 'recovering'
    elif until is not None and now_mono < until and not (s.hold or s.fault or restart):
        state, reason = 'recovered', incident[2]
    changed = (state, reason) != (prev.state, prev.reason)
    return replace(r, state=state, reason=reason, incident=incident,
                   idle_since=idle, recovery_started=progress, recovered_until=until,
                   since=now_wall if changed else prev.since,
                   changed=now_mono if changed else prev.changed)


class Ledger:
    def __init__(self, app, threads):
        self.app = app
        self.threads = threads
        self.lock = threading.Lock()
        self.active = {}
        self.completed = 0
        self.last_completion = 0

    def __call__(self, environ, start_response):
        token = object()
        with self.lock:
            self.active[token] = time.monotonic()
        try:
            return self.app(environ, start_response)
        finally:
            with self.lock:
                self.completed += 1
                self.last_completion = time.monotonic()
                del self.active[token]

    def sample(self, now, switch):
        with self.lock:
            starts = sorted(self.active.values())
            return Sample(bool(starts), self.completed, switch,
                          busy_for=now - starts[0] if starts else None,
                          saturated_for=now - max(starts[self.threads - 1], self.last_completion)
                          if len(starts) >= self.threads else None)


def _archive(now, task, hold):
    a = archive_worker.get_status(worker_only=True)
    copying = task.get('task') == 'archive'
    pending = bool(archive_watchdog.get_health().get('pending_count') or a.get('active_file') or copying)
    recovery = (a.get('recovery') or {}).get('status')
    fault = None
    if not hold:
        if pending and a.get('worker_running') is False:
            fault = 'worker_down'
        elif recovery == 'blocked':
            fault = 'recovery_blocked'
        elif recovery in ('pending', 'running'):
            hold = 'recovery'
        elif a.get('source_unavailable'):
            hold = 'source_unavailable'
        elif a.get('load_pause', {}).get('is_paused_now'):
            hold = 'load'
        elif a.get('disk_pause', {}).get('is_paused_now'):
            hold = 'disk'
        elif a.get('paused'):
            fault = 'pause_flag'
        elif a.get('reserve') and pending:
            hold = 'reserve'
    return Sample(pending, a['bytes_written'] + a['processed'], hold, fault,
                  now - task.get('started_mono', now) if copying else None)


def _indexer(now, task, hold):
    i = indexing_worker.get_worker_status(worker_only=True)
    active = i.get('active_mono')
    queued = bool(i.get('pending') or active is not None)
    fault = None
    if not hold:
        if queued and i.get('worker_running') is False:
            fault = 'worker_down'
        elif queued and task.get('task') not in (None, 'indexer'):
            hold = 'coordinator_busy'
        elif i.get('paused'):
            fault = 'pause_flag'
    return Sample(queued, i['processed'], hold, fault, now - active if active is not None else None)


def _observe(on_error, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        if on_error is None:
            raise
        on_error(exc)
        return None


def _samples(ledger, now, on_error=None):
    read = partial(_observe, on_error)
    switch = 'usb_mode_change' if read(mode_control.switch_pending) else None
    hold = switch
    try:
        with open(config.STATE_FILE, 'rb') as stream:
            if stream.read(16).strip().lower() == b'edit':
                hold = switch or 'source_unavailable'
    except OSError:
        pass
    task = read(task_coordinator.current_task_info) or {}
    return (read(ledger.sample, now, switch), read(_archive, now, task, hold),
            read(_indexer, now, task, hold))


def _write(payload):
    path = status.PATH
    if not path.parent.is_dir():
        try:
            path.parent.mkdir(mode=0o755, parents=True)
        except FileExistsError:
            pass
        else:
            path.parent.chmod(0o755)
    f = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False)
    try:
        with f:
            json.dump(payload, f)
            os.fchmod(f.fileno(), 0o644)
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


class Monitor:
    def __init__(self, ledger):
        self.ledger = ledger
        self.records = []
        self.last_write = None
        self.errors = set()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name='progress')

    def run(self):
        while not self.stop.is_set():
            self.tick()
            self.stop.wait(30)
        self.tick(stopping=True)

    def _error(self, exc):
        if not self.stop.is_set() and type(exc) not in self.errors:
            self.errors.add(type(exc))
            log.error('Skipping progress sample', exc_info=exc)

    def tick(self, stopping=False):
        try:
            now = time.monotonic()
            wall = datetime.now(timezone.utc).isoformat(timespec='seconds')
            boot = status.boottime()
            records = self.records or [Record(c, wall, now, flat_since=now, fault_since=now,
                                              changed=now) for c in status.COMPONENTS]
            if not stopping:
                failures = []
                samples = _samples(self.ledger, now, failures.append)
                if self.stop.is_set():
                    return
                records = [(_observe(failures.append, classify, r, s, now, wall) or r)
                           if s is not None else r for r, s in zip(records, samples)]
                for exc in failures:
                    self._error(exc)
                gap = None
                if self.last_write is None:
                    prior = status.read()
                    if prior and prior['monitor'] == 'running':
                        gap = prior['written_at']
                elif boot - self.last_write[0] > 180:
                    gap = self.last_write[1]
                web = records[0]
                if (gap and web.state in ('starting', 'idle', 'ok')
                        and not (web.incident and web.incident[1] is None)):
                    records[0] = replace(records[0], state='recovered', reason='monitor_gap',
                                         since=wall, changed=now, recovered_until=now + 3600,
                                         incident=(gap, wall, 'monitor_gap'))
            payload = dict(version=1, boot_id=status.BOOT.read_text().strip(), boottime_s=boot,
                           written_at=wall, monitor='stopping' if stopping else 'running',
                           components=[r.public(now) for r in records])
            _write(payload)
            if stopping or self.stop.is_set():
                return
            if not failures:
                self.errors.clear()
            for n, r in enumerate(records):
                if not self.records or self.records[n].state != r.state:
                    log.info('%s %s since %s (%s)', r.component, r.state, r.since, r.reason)
            self.records, self.last_write = records, (boot, wall)
        except Exception as exc:
            if not stopping:
                self._error(exc)
