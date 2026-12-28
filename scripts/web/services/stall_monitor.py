"""Observe progress without probing handlers, querying queues or controlling workers."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

from helpers import progress_status as status

log = logging.getLogger(__name__)
LIMITS = {
    'all_handlers_busy': (60, 300), 'slow_handler': (300, 900),
    'archive': (600, 1200), 'stuck_in_operation': (180, 600),
    'indexer': (600, 1800), 'active_claim': (300, 1800),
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
    changed: float = 0

    def public(self):
        return {k: getattr(self, k) for k in
                ('component', 'state', 'reason', 'since', 'last_progress_at', 'incident')}


def _verdict(r, now):
    s = r.sample
    if s.hold:
        return ('starting' if s.hold == 'recovery' else 'paused'), s.hold
    if s.fault:
        checks = [(s.fault, now - r.fault_since)]
        normal = ('paused', s.fault)
    elif now - r.started < 300:
        return 'starting', 'startup'
    elif not s.pending:
        return 'idle', 'empty'
    else:
        flat = now - r.flat_since
        normal = ('ok', 'watching')
        if r.component == 'web':
            checks = [('all_handlers_busy', s.saturated_for),
                      ('slow_handler', s.busy_for)]
        else:
            operation = 'active_claim' if r.component == 'indexer' else 'stuck_in_operation'
            checks = [(operation, s.busy_for), (r.component, flat)]
    for level in (1, 0):
        for key, age in checks:
            if age is not None and age >= LIMITS[key][level]:
                return ALARM[level], 'no_progress' if key == r.component else key
    return normal


def classify(prev: Record, s: Sample, now_mono: float, now_wall: str) -> Record:
    old = prev.sample
    if old and s.progress < old.progress:
        return Record(prev.component, now_wall, now_mono, sample=s, flat_since=now_mono,
                      fault_since=now_mono, changed=now_mono)
    moved = old is not None and s.progress > old.progress
    reset = moved or not old or not old.pending or old.hold or old.fault
    r = replace(prev, sample=s, flat_since=now_mono if reset else prev.flat_since,
                fault_since=prev.fault_since if old and old.fault == s.fault else now_mono,
                last_progress_at=now_wall if moved else prev.last_progress_at)
    state, reason = _verdict(r, now_mono)
    incident = r.incident
    elapsed = now_mono - prev.changed
    if state in ALARM:
        if not incident or incident[1] is not None:
            incident = (now_wall, None, reason)
    elif state in ('idle', 'ok', 'starting') and reason != 'recovery':
        if incident and incident[1] is None and prev.state != 'recovering':
            state, reason = 'recovering', incident[2]
        elif prev.state == 'recovering':
            reason = prev.reason
            sustained = not s.pending or r.flat_since - prev.changed >= 120
            state = 'recovered' if elapsed >= 120 and sustained else 'recovering'
            if state == 'recovered':
                incident = (incident[0], now_wall, incident[2])
        elif prev.state == 'recovered' and elapsed < 3600:
            state, reason = prev.state, prev.reason
    changed = (state, reason) != (prev.state, prev.reason)
    return replace(r, state=state, reason=reason, incident=incident,
                   since=now_wall if changed else prev.since,
                   changed=now_mono if changed else prev.changed)


class Ledger:
    def __init__(self, app):
        self.app = app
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
                          saturated_for=now - max(starts[3], self.last_completion)
                          if len(starts) >= 4 else None)


def _samples(ledger, now):
    from config import STATE_FILE
    from blueprints import mode_control
    from services import archive_watchdog, archive_worker, indexing_worker, mode_switch, task_coordinator

    switch = 'usb_mode_change' if mode_switch.read()[0] or mode_control._pending else None
    try:
        with open(STATE_FILE, 'rb') as stream:
            edit = stream.read(16).strip().lower() == b'edit'
    except OSError:
        edit = False
    task = task_coordinator.current_task_info()
    copying = task['task'] == 'archive'
    a = archive_worker.get_status(worker_only=True)
    pending = bool(archive_watchdog.get_health()['pending_count'] or a['active_file'] or copying)
    recovery = (a['recovery'] or {}).get('status')
    hold = fault = None
    if switch:
        hold = switch
    elif pending and not a['worker_running']:
        fault = 'worker_down'
    elif recovery == 'blocked':
        fault = 'recovery_blocked'
    elif recovery in ('pending', 'running'):
        hold = 'recovery'
    elif edit or a['source_unavailable']:
        hold = 'source_unavailable'
    elif a['load_pause']['is_paused_now']:
        hold = 'load'
    elif a['disk_pause']['is_paused_now']:
        hold = 'disk'
    elif a['reserve'] and pending:
        hold = 'reserve'
    elif a['paused']:
        fault = 'pause_flag'
    archive = Sample(pending, a['bytes_written'] + a['processed'], hold, fault,
                     now - task['started_mono'] if copying else None)

    i = indexing_worker.get_worker_status(worker_only=True)
    active = i['active_mono']
    queued = i['pending'] or active is not None
    hold = switch
    if not switch and queued and task['task'] not in (None, 'indexer'):
        hold = 'coordinator_busy'
    indexer = Sample(queued, i['processed'], hold, 'pause_flag' if i['paused'] and not hold else None,
                     now - active if active is not None else None)
    return ledger.sample(now, switch), archive, indexer


def _write(payload):
    path = status.PATH
    path.parent.mkdir(exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False)
    try:
        with f:
            json.dump(payload, f)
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

    def tick(self, stopping=False):
        try:
            now = time.monotonic()
            wall = datetime.now(timezone.utc).isoformat(timespec='seconds')
            boot = status.boottime()
            records = self.records or [Record(c, wall, now) for c in status.COMPONENTS]
            if not stopping:
                samples = _samples(self.ledger, now)
                records = [classify(r, s, now, wall) for r, s in zip(records, samples)]
                gap = None
                if self.last_write is None:
                    prior = status.read()
                    if prior and prior['monitor'] == 'running':
                        gap = prior['written_at']
                elif boot - self.last_write[0] > 180:
                    gap = self.last_write[1]
                if gap and records[0].state not in ALARM:
                    records[0] = replace(records[0], state='recovered', reason='monitor_gap',
                                         since=wall, changed=now, incident=(gap, wall, 'monitor_gap'))
            payload = dict(version=1, boot_id=status.BOOT.read_text().strip(), boottime_s=boot,
                           written_at=wall, monitor='stopping' if stopping else 'running',
                           components=[r.public() for r in records])
            _write(payload)
            for n, r in enumerate(records):
                if not self.records or self.records[n].state != r.state:
                    log.info('%s %s since %s (%s)', r.component, r.state, r.since, r.reason)
            self.records, self.last_write = records, (boot, wall)
        except Exception as exc:
            if type(exc) not in self.errors:
                self.errors.add(type(exc))
                log.exception('Skipping progress sample')
