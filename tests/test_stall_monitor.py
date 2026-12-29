"""Synthetic service progress tests. No real queues, mounts or HTTP listener."""
import ast
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask
from waitress import create_server

from helpers import progress_status as status
from services import stall_monitor as sm
from services.stall_monitor import Record, Sample, classify

WALL = '2026-12-28T10:00:00+00:00'


def step(r, t, progress=0, pending=True, **kw):
    return classify(r, Sample(pending, progress, **kw), t, WALL)


@pytest.mark.parametrize('count,warn,error', [(1, 300, 900), (4, 60, 300)])
def test_waitress_hangs(monkeypatch, count, warn, error):
    app = Flask(__name__)
    blocked = threading.Barrier(count + 1, timeout=5)
    release = threading.Event()
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(sm, 'time', clock)

    @app.route('/block')
    def block():
        blocked.wait()
        release.wait(5)
        return 'released'

    @app.route('/')
    def dashboard():
        return 'available'

    ledger = sm.Ledger(app.wsgi_app, threads=4)
    app.wsgi_app = ledger
    server = create_server(app, threads=4, sockets=[socket.socket()], _start=False)
    connections = []

    def request(path):
        client, worker = socket.socketpair()
        client.settimeout(4)
        channel = server.channel_class(server, worker, ('127.0.0.1', 1), server.adj, map={})
        connections.append((client, channel))
        channel.received(f'GET /{path} HTTP/1.1\r\nHost: localhost\r\n\r\n'.encode())

    def response(index):
        client, channel = connections[index]
        data = b''
        for _ in range(400):
            channel.handle_write()
            try:
                client.settimeout(.01)
                data += client.recv(4096)
            except socket.timeout:
                continue
            if b'available' in data or b'released' in data:
                return data
        pytest.fail('no Waitress response')

    try:
        for _ in range(count):
            request('block')
        blocked.wait()
        r = Record('web', WALL, -300)
        r = classify(r, ledger.sample(0, None), 0, WALL)
        if count == 1:
            request('')
            assert b'available' in response(1)
        for t, expected in [(warn - 1, 'ok'), (warn, 'degraded'), (error, 'action_needed')]:
            r = classify(r, ledger.sample(t, None), t, WALL)
            assert r.state == expected
        release.set()
        for n in range(count):
            assert b'released' in response(n)
        for t, expected in [(0, 'recovering'), (119, 'recovering'), (120, 'recovered'),
                            (3719, 'recovered'), (3720, 'idle')]:
            r = classify(r, ledger.sample(error+t, None), error+t, WALL)
            assert r.state == expected
        assert r.incident[1] == WALL
    finally:
        release.set()
        server.task_dispatcher.shutdown()
        for client, channel in connections:
            client.close()
            channel.close()
        server.close()


def test_stream_iteration_is_excluded():
    ledger = sm.Ledger(lambda *_: iter([b'video']), threads=4)
    stream = ledger({}, None)
    assert ledger.sample(1, None) == Sample(False, 1)
    assert next(stream) == b'video'


@pytest.mark.parametrize('component,reason,warn,error', [
    ('archive', 'no_progress', 600, 1200), ('archive', 'stuck_in_operation', 180, 600),
    ('indexer', 'no_progress', 600, 1800), ('indexer', 'active_claim', 300, 1800),
    ('archive', 'pause_flag', 900, 3600), ('indexer', 'pause_flag', 900, 3600),
    ('archive', 'recovery_blocked', 0, 600), ('archive', 'worker_down', 0, 0),
])
def test_limits(component, reason, warn, error):
    r = Record(component, WALL, -300)
    for t in sorted({0, max(0, warn-1), warn, warn+1, max(0, error-1), error}):
        fault = reason if reason in ('pause_flag', 'recovery_blocked', 'worker_down') else None
        age = t if reason in ('active_claim', 'stuck_in_operation') else None
        r = step(r, t, fault=fault, busy_for=age)
        if t < warn:
            assert r.state in ('ok', 'paused')
        else:
            assert r.state == ('action_needed' if t >= error else 'degraded')
            assert r.reason == reason


@pytest.mark.parametrize('component', status.COMPONENTS)
def test_idle(component):
    r = Record(component, WALL, -300)
    for t in range(0, 86401, 30):
        r = step(r, t, pending=False)
        assert r.state == 'idle'


@pytest.mark.parametrize('component,interval', [('archive', 30), ('indexer', 300)])
def test_slow_progress(component, interval):
    r = Record(component, WALL, -300)
    for t in range(0, 1801, 30):
        r = step(r, t, progress=t // interval, busy_for=t if component == 'archive' else None)
        assert r.state == 'ok'
    assert r.last_progress_at == WALL


def test_grace_reset_and_clock_jumps():
    r = step(Record('archive', WALL, 0), 0, progress=7)
    for t, expected in [(299, 'starting'), (300, 'ok'), (599, 'ok'),
                        (600, 'degraded'), (601, 'degraded')]:
        wall = WALL.replace('T10', 'T09' if t % 2 else 'T11')
        r = classify(r, Sample(True, 7), t, wall)
        assert r.state == expected
    assert r.since == WALL.replace('T10', 'T11')
    assert step(r, 602).state == 'starting'


@pytest.fixture
def snapshots(monkeypatch, tmp_path):
    import config
    from blueprints import mode_control
    from services import archive_worker, archive_watchdog, indexing_worker, mode_switch, task_coordinator
    a = dict(worker_running=True, recovery={}, active_file=None, paused=False, reserve=False,
             bytes_written=0, processed=0, source_unavailable=False,
             load_pause=dict(is_paused_now=False), disk_pause=dict(is_paused_now=False))
    i = dict(worker_running=True, active_mono=None, pending=True, processed=0, paused=False)
    state = tmp_path / 'state'
    monkeypatch.setattr(config, 'STATE_FILE', state)
    context = SimpleNamespace(a=a, i=i, mode=state, switching=False, task=dict(task=None))
    monkeypatch.setattr(mode_switch, 'read', lambda: (context.switching, None, None))
    monkeypatch.setattr(mode_control, '_pending', None)
    monkeypatch.setattr(task_coordinator, 'current_task_info', lambda: context.task)
    monkeypatch.setattr(archive_watchdog, 'get_health', lambda: dict(pending_count=1))
    monkeypatch.setattr(archive_worker, 'get_status', lambda *, worker_only: a if worker_only else None)
    monkeypatch.setattr(indexing_worker, 'get_worker_status', lambda *, worker_only: i if worker_only else None)
    forbidden = Mock(side_effect=AssertionError)
    for worker in (archive_worker, indexing_worker):
        for name in ('pause_worker', 'resume_worker', 'stop_worker'):
            monkeypatch.setattr(worker, name, forbidden)
    yield context
    forbidden.assert_not_called()


@pytest.mark.parametrize('kind', ['usb_mode_change', 'edit', 'source_unavailable', 'load', 'disk', 'reserve'])
def test_planned_holds(snapshots, kind):
    if kind == 'usb_mode_change':
        snapshots.switching = True
        snapshots.i['paused'] = True
    elif kind == 'edit':
        snapshots.mode.write_text('edit\n')
    elif kind in ('load', 'disk'):
        snapshots.a[kind + '_pause']['is_paused_now'] = True
    else:
        snapshots.a[kind] = True
    ledger = sm.Ledger(None, threads=4)
    r = Record('archive', WALL, -300)
    for t in range(0, 7201, 30):
        web, archive, index = sm._samples(ledger, t)
        r = classify(r, archive, t, WALL)
        assert r.state == 'paused'
        if snapshots.switching:
            assert web.hold == index.hold == r.reason == kind
    assert step(r, 7230).state == 'ok'


def test_cached_signals(snapshots):
    snapshots.task.update(task='archive', started_mono=10)
    snapshots.a['bytes_written'] = 42
    _, a, i = sm._samples(sm.Ledger(None, threads=4), 191)
    assert a.progress == 42 and i.hold == 'coordinator_busy'
    prior = step(Record('archive', WALL, -300), 10, 42)
    assert classify(prior, a, 191, WALL).reason == 'stuck_in_operation'
    snapshots.task.update(task='indexer')
    snapshots.a.update(worker_running=False)
    snapshots.i.update(processed=4, active_mono=10)
    _, a, i = sm._samples(sm.Ledger(None, threads=4), 311)
    assert a.fault == 'worker_down'
    assert i.busy_for == 301 and i.progress == 4


@pytest.fixture
def monitor(monkeypatch, tmp_path, snapshots):
    monkeypatch.setattr(status, 'PATH', tmp_path / 'progress.json')
    monkeypatch.setattr(status, 'BOOT', tmp_path / 'boot')
    status.BOOT.write_text('synthetic')
    monkeypatch.setattr(status, 'boottime', lambda: 100)
    return sm.Monitor(sm.Ledger(None, threads=4))


def test_atomic_write_and_failures(monitor, monkeypatch, caplog):
    monitor.tick()
    original = status.PATH.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(sm.os, 'replace', Mock(side_effect=OSError('full')))
        monitor.tick()
        monitor.tick()
        assert status.PATH.read_bytes() == original
        patch.setattr(sm, '_samples', Mock(side_effect=ValueError('bad snapshot')))
        monitor.tick()
        monitor.tick()
    assert caplog.text.count('Skipping progress sample') == 2
    assert sorted(p.name for p in status.PATH.parent.iterdir()) == ['boot', 'progress.json']
    monitor.tick(stopping=True)
    assert status.read()['monitor'] == 'stopping'
    assert status.health()['severity'] == 'unknown'
    restarted = sm.Monitor(monitor.ledger)
    restarted.tick()
    assert restarted.records[0].state == 'starting'


def test_restart_and_silence(monitor, monkeypatch):
    monitor.tick()
    restarted = sm.Monitor(monitor.ledger)
    restarted.tick()
    assert restarted.records[0].state == 'recovered'
    monkeypatch.setattr(status, 'boottime', lambda: 280)
    assert not status.read()['silent']
    monkeypatch.setattr(status, 'boottime', lambda: 281)
    assert status.health()['severity'] == 'error'
    monitor.tick()
    assert monitor.records[0].incident[2] == 'monitor_gap'
    status.BOOT.write_text('another boot')
    assert status.read() is None
    status.PATH.write_text('{')
    assert status.health()['severity'] == 'unknown'


def test_readers(monitor, snapshots, monkeypatch):
    from blueprints import system_health
    from services import troubleshooting
    snapshots.a['recovery'] = {'status': 'blocked'}
    monitor.tick()
    assert status.health()['severity'] == 'warn'
    snapshots.a['worker_running'] = False
    monitor.tick()
    data = json.loads(status.PATH.read_text())
    data['components'][1]['path'] = 'PRIVATE'
    status.PATH.write_text(json.dumps(data))
    monkeypatch.setattr(system_health, '_BLOCKS', (('progress', status.health),))
    app = Flask(__name__)
    app.register_blueprint(system_health.system_health_bp)
    response = app.test_client().get('/api/system/health').json
    assert response['overall']['severity'] == 'error'
    assert 'worker down' in response['progress']['message']
    monkeypatch.setattr(troubleshooting, '_command', lambda *_: None)
    monkeypatch.setattr(troubleshooting, '_services', dict)
    report = troubleshooting._collect()['progress']
    assert report['components'][1]['state'] == 'action_needed'
    assert 'PRIVATE' not in str(report) and 'boot_id' not in report
    data['components'][1]['reason'] = 'PRIVATE'
    status.PATH.write_text(json.dumps(data))
    assert status.read() is None


@pytest.mark.parametrize('isolated', [False, True])
@pytest.mark.parametrize('exit_code', range(4))
def test_cli_in_second_process(monitor, isolated, exit_code, snapshots):
    if exit_code == 1:
        snapshots.a['recovery'] = {'status': 'blocked'}
    monitor.tick(stopping=exit_code == 3)
    prefix = []
    if isolated:
        if not shutil.which('unshare') or subprocess.run(['unshare', '-n', 'true']).returncode:
            pytest.skip('network namespace unavailable')
        prefix = ['unshare', '-n']
    code = """
import runpy, sys, time
from pathlib import Path
original = Path.open
paths = {'/run/teslausb/progress.json': sys.argv[2], '/proc/sys/kernel/random/boot_id': sys.argv[3]}
def fixture_open(self, *args, **kwargs):
    return original(Path(paths.get(str(self), self)), *args, **kwargs)
Path.open = fixture_open
time.CLOCK_BOOTTIME = 7
time.clock_gettime = lambda clock: int(sys.argv[4])
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    result = subprocess.run(prefix + [sys.executable, '-c', code, status.__file__, status.PATH, status.BOOT,
                                      '281' if exit_code == 2 else '100'],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == exit_code, result.stderr
    assert ('Web', 'degraded', 'monitor silent', 'monitor stopping')[exit_code] in result.stdout
    assert '+00:00' not in result.stdout and 'Z' in result.stdout


def test_sigterm_marks_stopping(tmp_path):
    code = """
import os, signal, sys
from pathlib import Path
import web_control
from helpers import progress_status as status
from services import stall_monitor as sm
status.PATH = Path(sys.argv[1])
status.BOOT = status.PATH.with_name('boot')
status.BOOT.write_text('fake')
sm._samples = lambda *args: [sm.Sample(False, 0)] * 3
m = web_control._progress = sm.Monitor(sm.Ledger(None, threads=4))
m.thread.start()
signal.signal(signal.SIGTERM, web_control._stop_web)
os.kill(os.getpid(), signal.SIGTERM)
"""
    path = tmp_path / 'progress.json'
    subprocess.run([sys.executable, '-c', code, path], cwd=Path(sm.__file__).parents[1],
                   check=True, timeout=10)
    assert json.loads(path.read_text())['monitor'] == 'stopping'


def _check_actions(tree):
    banned = {'subprocess', 'kill', 'system', 'signal', 'partition_mount_service',
              'pause_worker', 'resume_worker', 'stop_worker', 'acquire_task',
              'start_worker', 'release_task', 'popen', 'execv', 'execve', 'importlib',
              'systemctl', 'reboot', 'umount', 'losetup', 'sd_notify', 'WatchdogSec'}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names] + [getattr(node, 'module', '') or '']
            for name in names:
                assert not banned.intersection(name.split('.'))
                assert name != 'mode_switch.start'
            if isinstance(node, ast.ImportFrom) and (node.module or '').endswith('mode_switch'):
                assert 'start' not in names
        if isinstance(node, ast.Attribute):
            assert node.attr not in banned | {'start'}
        if isinstance(node, ast.Name):
            assert node.id not in banned
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not any(cmd in node.value for cmd in banned | {'/dev/watchdog'})


def test_no_actions():
    from services import alert_sources
    for module in (sm, status, alert_sources):
        _check_actions(ast.parse(Path(module.__file__).read_text()))


@pytest.mark.parametrize('code', ['start_worker()', 'release_task()', 'os.popen(cmd)',
                                  'os.execv(cmd, args)', 'os.execve(cmd, args, env)',
                                  'import importlib', 'cmd = "sudo systemctl restart service"'])
def test_ban_catches_actions(code):
    with pytest.raises(AssertionError):
        _check_actions(ast.parse(code))


def test_recovery_requires_more_than_one_increment():
    r = Record('archive', WALL, -300)
    for t, count, expected in [(0, 0, 'ok'), (600, 0, 'degraded'), (630, 1, 'recovering'),
                               (750, 1, 'recovering'), (1200, 2, 'recovering'),
                               (1260, 3, 'recovering'), (1320, 4, 'recovered')]:
        r = step(r, t, count)
        assert r.state == expected
    assert r.incident == (WALL, WALL, 'no_progress')


def test_system_health_row():
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    html = (Path(sm.__file__).parents[1] / 'templates/index.html').read_text()
    start = html.index('var SUBSYSTEMS =', html.index('// System Health card'))
    code = """
const rowsBox = {}, document = {getElementById: () => ({})};
""" + html[start:html.index('function jumpToJobs', start)] + """
renderRows({progress: {severity: "error", details: "Web <blocked> · Archive idle · Indexer idle"}});
const assert = require('assert');
assert.equal(rowsBox.innerHTML.split('Service Progress').length, 2);
assert(rowsBox.innerHTML.includes('white-space:normal;">Web &lt;blocked&gt; · Archive idle · Indexer idle'));
assert(rowsBox.innerHTML.includes('aria-label="error"'));
"""
    subprocess.run(['node', '-e', code], check=True, timeout=10)


@pytest.mark.parametrize('kwargs,state', [({}, 'starting'), ({'hold': 'usb_mode_change'}, 'paused'),
                                          ({'fault': 'worker_down'}, 'action_needed')])
def test_reset_keeps_incident(kwargs, state):
    r = step(Record('archive', WALL, -300), 0, 1)
    r = step(r, 30, 2)
    r = step(r, 630, 2)
    reset = step(r, 660, **kwargs)
    assert reset.state == state
    assert reset.incident == (WALL, None, 'no_progress')
    assert reset.last_progress_at == WALL
    assert step(reset, 960, 1).state == 'recovering'


def test_continuous_idle_and_recovery_window():
    r = step(Record('archive', WALL, -300), 0)
    r = step(r, 600)
    for t, pending in [(630, True), (720, False), (750, True), (780, False), (899, False)]:
        r = step(r, t, 1, pending)
        assert r.state == 'recovering'
    r = step(r, 900, 1, False)
    assert r.state == 'recovered'
    r = step(r, 930, 1, hold='load')
    assert r.state == 'paused'
    r = step(r, 960, 1, False)
    assert r.state == 'recovered'
    assert step(r, 4500, 1, False).state == 'idle'


@pytest.mark.parametrize('component,threshold', [('archive', 180), ('web', 60), ('indexer', 300)])
def test_busy_timer_excludes_switch(component, threshold):
    r = Record(component, WALL, -300)
    for t in (0, 7200):
        r = step(r, t, hold='usb_mode_change', busy_for=t, saturated_for=t)
        assert r.state == 'paused'
    for delta, expected in [(0, 'ok'), (threshold-1, 'ok'), (threshold, 'degraded')]:
        t = 7230 + delta
        r = step(r, t, busy_for=t, saturated_for=t)
        assert r.state == expected


def test_completion_restarts_saturation_timer(monkeypatch):
    ledger = sm.Ledger(lambda *_: [], threads=2)
    ledger.active = {1: 0, 2: 10}
    monkeypatch.setattr(sm, 'time', SimpleNamespace(monotonic=lambda: 50))
    ledger({}, None)
    assert ledger.sample(100, None).saturated_for == 50
    assert ledger.sample(100, None).busy_for == 100


def test_worker_priority(snapshots):
    snapshots.a.update(reserve=True, paused=True)
    snapshots.i.update(worker_running=False)
    snapshots.task.update(task='archive', started_mono=0)
    _, a, i = sm._samples(sm.Ledger(None, threads=4), 10)
    assert a.fault == 'pause_flag' and not a.hold
    assert classify(Record('indexer', WALL, 0), i, 10, WALL).state == 'action_needed'
    assert i.fault == 'worker_down' and not i.hold
    snapshots.a.update(worker_running=False)
    snapshots.mode.write_text('edit')
    _, a, i = sm._samples(sm.Ledger(None, threads=4), 20)
    assert a.hold == i.hold == 'source_unavailable'
    assert not a.fault and not i.fault


def test_recovery_timeout():
    r = step(Record('archive', WALL, 0), 100, hold='recovery')
    assert step(r, 699, hold='recovery').state == 'starting'
    assert step(r, 700, hold='recovery').state == 'degraded'
    assert step(r, 1300, hold='recovery').state == 'action_needed'


def test_real_worker_snapshots(monkeypatch, tmp_path):
    import config
    from services import mode_switch, archive_worker, indexing_worker
    monkeypatch.setattr(config, 'STATE_FILE', tmp_path / 'state')
    monkeypatch.setattr(mode_switch, 'read', lambda: (False, None, None))
    _, a, i = sm._samples(sm.Ledger(None, threads=4), 300)
    worker = archive_worker.get_status(worker_only=True)
    assert a.progress == worker['bytes_written'] + worker['processed']
    assert i.progress == indexing_worker.get_worker_status(worker_only=True)['processed']
    assert set(sm.LIMITS) <= set(status.REASONS)
    assert set(sm.NO_PROGRESS_LIMITS) == {'archive', 'indexer'}
    assert status.PRIORITY[:2] == ('action_needed', 'degraded')
    assert set(sm.ALARM) == set(status.PRIORITY[:2])


def test_snapshot_permissions_and_initial_clocks(monitor, monkeypatch, tmp_path):
    monkeypatch.setattr(status, 'PATH', tmp_path / 'run' / 'teslausb' / 'progress.json')
    monitor.tick()
    assert status.PATH.stat().st_mode & 0o777 == 0o644
    assert status.PATH.parent.stat().st_mode & 0o777 == 0o755
    for r in monitor.records:
        assert r.changed == r.flat_since == r.fault_since == r.started


def test_stopping_bypasses_readers_and_logging(monitor, monkeypatch):
    logger = Mock()
    monkeypatch.setattr(sm, 'log', logger)
    reader = Mock(side_effect=AssertionError)
    monkeypatch.setattr(sm, '_samples', reader)
    monitor.stop.set()
    monitor.run()
    assert status.read()['monitor'] == 'stopping'
    reader.assert_not_called()
    assert not logger.mock_calls
    status.BOOT.unlink()
    monitor.tick(stopping=True)
    assert not logger.mock_calls


def test_partial_reader_failure_and_log_reset(monitor, snapshots, monkeypatch, caplog):
    from services import archive_watchdog
    reader = Mock(side_effect=OSError)
    monkeypatch.setattr(archive_watchdog, 'get_health', reader)
    snapshots.i['processed'] = 1
    monitor.tick()
    snapshots.i['processed'] = 2
    monitor.tick()
    assert status.read()['components'][2]['last_progress_at']
    assert len(caplog.records) == 1
    reader.side_effect = None
    reader.return_value = {}
    monitor.tick()
    assert not monitor.errors
    reader.side_effect = OSError
    monitor.tick()
    assert len(caplog.records) == 2


@pytest.mark.parametrize('switch', [True, False])
def test_gap_preserves_web_state(monitor, snapshots, switch):
    monitor.tick()
    snapshots.switching = switch
    monitor.records[0] = step(Record('web', WALL, -300), 900, busy_for=900)
    monitor.last_write = (-100, WALL)
    monitor.tick()
    web = monitor.records[0]
    assert web.state == ('paused' if switch else 'recovering')
    assert web.incident == (WALL, None, 'slow_handler')


def test_stop_during_read_writes_only_stopping(monitor, monkeypatch):
    writes = []

    def sample(*args):
        monitor.stop.set()
        return [Sample(False, 0)] * 3

    monkeypatch.setattr(sm, '_samples', sample)
    monkeypatch.setattr(sm, '_write', lambda data: writes.append(data['monitor']))
    monitor.run()
    assert writes == ['stopping']


def test_progress_directory_with_private_umask(monitor, monkeypatch, tmp_path):
    monkeypatch.setattr(status, 'PATH', tmp_path / 'teslausb' / 'progress.json')
    old = sm.os.umask(0o077)
    try:
        monitor.tick()
    finally:
        sm.os.umask(old)
    assert status.PATH.parent.stat().st_mode & 0o777 == 0o755
    assert status.PATH.stat().st_mode & 0o777 == 0o644


def test_failed_reader_does_not_hide_other_alarms(monitor, snapshots):
    monitor.tick()
    snapshots.i.update(processed=None)
    snapshots.a.update(worker_running=False)
    monitor.tick()
    assert status.read()['components'][1]['reason'] == 'worker_down'


def test_dead_worker_visible_before_alert_grace_ends(monitor, snapshots, monkeypatch):
    from services import alert_sources
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(sm, 'time', clock)
    snapshots.a['worker_running'] = False
    from datetime import datetime, timedelta
    wall = datetime.fromisoformat(WALL)
    monkeypatch.setattr(sm, 'datetime', SimpleNamespace(now=lambda tz: wall + timedelta(seconds=t)))
    for t in range(0, 301, 30):
        clock.monotonic = lambda: t
        monitor.tick()
        row = status.read()['components'][1]
        assert (row['state'], row['reason']) == ('action_needed', 'worker_down')
        assert row['incident'] == [WALL, None, 'worker_down']
        assert row['startup_grace'] is (t < 300)
        assert len(alert_sources._service()[0]) == (1 if t == 300 else 0)


def test_idle_dead_archive_does_not_alert(monitor, snapshots, monkeypatch):
    snapshots.a['worker_running'] = False
    monkeypatch.setattr(sm.archive_watchdog, 'get_health', lambda: dict(pending_count=0))
    clock = SimpleNamespace(monotonic=lambda: 0)
    monkeypatch.setattr(sm, 'time', clock)
    for t in range(0, 301, 30):
        clock.monotonic = lambda: t
        monitor.tick()
    row = status.read()['components'][1]
    assert row['state'] == 'idle' and row['incident'] is None


def test_health_reads_once(monitor, monkeypatch):
    from blueprints import system_health
    monitor.tick()
    read = Mock(wraps=status.read)
    monkeypatch.setattr(status, 'read', read)
    monkeypatch.setattr(system_health, '_BLOCKS', tuple(
        pair for pair in system_health._BLOCKS if pair[0] in ('archive', 'progress')))
    monkeypatch.setattr(sm.archive_watchdog, '_last_health', dict(
        checked_at=WALL, worker_running=True, pending_count=0, disk_free_mb=1000,
        disk_warning_mb=500, disk_critical_mb=100, disk_known=True))
    monkeypatch.setattr(sm.archive_watchdog.archive_queue, 'get_queue_status', lambda: {})
    monkeypatch.setattr(sm.archive_worker, 'get_status', lambda: dict(worker_running=True))
    result = system_health._build_health()['archive']
    assert result['severity'] == 'ok'
    read.assert_called_once()
