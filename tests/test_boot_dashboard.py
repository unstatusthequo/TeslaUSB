from configparser import ConfigParser
import fcntl
import json
import os
from pathlib import Path
import threading
import time

import pytest


def test_dashboard_waits_for_attempt_without_requiring_success():
    unit = ConfigParser()
    unit.read(Path(__file__).parents[1] / 'templates/gadget_web.service')
    assert 'present_usb_on_boot.service' in unit['Unit']['After'].split()
    assert unit['Unit']['Requires'] == 'teslausb-session.service'
    assert unit['Unit']['Wants'] == 'network.target'
    assert unit['Unit']['ConditionPathExists'] == '!/run/teslausb-safe-mode'


@pytest.mark.parametrize('arrival', [
    'boot', 'boot-refused', 'boot-partial', 'retry', 'automatic',
    'unreadable', 'transient', 'watch-failed', 'switching',
])
def test_web_startup_keeps_monitoring_and_releases_media_once(arrival, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from blueprints import mode_control
    from services import mode_switch
    import runpy
    import signal
    import waitress
    import config
    from services import (archive_producer, archive_watchdog, archive_worker, cleanup_service,
                          cloud_archive_service, file_watcher_service, incident_window, indexing_worker,
                          mapping_service, media_health,
                          pipeline_queue_service, video_service, wal_checkpoint_service)

    from services import stall_monitor
    monkeypatch.setattr(stall_monitor.Monitor, 'run', lambda self: None)
    events = []
    cloud = threading.Event()
    mounted = threading.Event()
    if arrival.startswith('boot'):
        mounted.set()

    def observe(name):
        def record(*args, **kwargs):
            events.append(name)
            if name == 'cloud':
                cloud.set()
            if name == 'scan':
                return dict(scanned=0, already_indexed=0, enqueued=0)
            return {}
        return record

    monkeypatch.setattr(config, 'MAPPING_ENABLED', True)
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_ENABLED', True)
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_PROVIDER', 'test')
    monkeypatch.setattr(config, 'CLOUD_PROVIDER_CREDS_PATH', str(__file__))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(tmp_path / 'missing'))

    reads = []

    def active_path():
        if mounted.is_set():
            reads.append(True)
            if arrival == 'transient' and len(reads) == 2:
                return None
            return str(tmp_path)
        if arrival == 'unreadable':
            raise OSError('mode temporarily unavailable')
        return None

    monkeypatch.setattr(video_service, 'get_teslacam_path', active_path)
    monkeypatch.setattr(cleanup_service, 'migrate_legacy_cleanup_config', lambda _: {})
    watched = []
    callbacks = []
    attempts_watch = []
    archive = tmp_path / 'archive'
    if arrival in ('watch-failed', 'boot-partial'):
        archive.mkdir()
        monkeypatch.setattr(config, 'ARCHIVE_ENABLED', True)
        monkeypatch.setattr(config, 'ARCHIVE_DIR', str(archive))

    def attach(paths, *, mount_wait_seconds=0):
        assert mount_wait_seconds == 0
        attempts_watch.append(list(paths))
        if len(attempts_watch) == 1:
            if arrival == 'boot-refused':
                return False
            if arrival == 'boot-partial':
                watched[:] = [str(archive)]
                return True
        if arrival == 'watch-failed' and len(attempts_watch) == 2:
            watched.clear()
            return False
        if arrival == 'watch-failed' and len(attempts_watch) == 4:
            watched[:] = [str(archive)]
            return True
        if arrival == 'watch-failed' and len(attempts_watch) == 5:
            watched[:] = [str(tmp_path)]
            return True
        watched[:] = paths
        return True

    monkeypatch.setattr(file_watcher_service, 'restart_watcher', attach)
    monkeypatch.setattr(file_watcher_service, 'start_watcher', attach)
    monkeypatch.setattr(file_watcher_service, 'get_watcher_status',
                        lambda: dict(running=bool(watched), watch_paths=watched))
    for name in ('register_callback', 'register_delete_callback', 'register_event_json_callback',
                 'register_archive_callback'):
        monkeypatch.setattr(file_watcher_service, name, callbacks.append)
    for module, func, name in [
        (pipeline_queue_service, 'recover_stale_claims_pipeline', 'recovery'),
        (media_health, 'start', 'health'),
        (incident_window, 'run', 'incident'),
        (wal_checkpoint_service, 'start', 'wal'),
        (mapping_service, 'boot_catchup_scan', 'scan'),
        (mapping_service, 'start_daily_stale_scan', 'daily'),
        (indexing_worker, 'start_worker', 'index'),
        (archive_producer, 'start_producer', 'producer'),
        (archive_worker, 'start_worker', 'archive'),
        (archive_watchdog, 'start_watchdog', 'retention'),
        (cloud_archive_service, 'start', 'cloud'),
        (pipeline_queue_service, 'backfill_legacy_queues', 'backfill'),
    ]:
        monkeypatch.setattr(module, func, observe(name))

    monkeypatch.setattr(mode_switch, 'GADGET_DIR', str(tmp_path))
    script = None
    if arrival == 'switching':
        # A switch that outlived the previous dashboard still holds its lock.
        record = dict(attempt=1, target='present', step='unmount', outcome='running',
                      exit_code=None, holders=[])
        (tmp_path / 'mode-switch.json').write_text(json.dumps(record))
        script = os.open(tmp_path / '.mode-switch.lock', os.O_CREAT | os.O_RDWR)
        fcntl.flock(script, fcntl.LOCK_EX)
        monkeypatch.setattr(mode_control, '_pause_worker_for_mode_switch',
                            lambda **_: events.append('hold') or True)
    attempts = iter([False, True])
    in_switch = []

    def start(target):
        succeeded = next(attempts)
        if succeeded:
            mounted.set()
            in_switch.append((cloud.wait(1.2), list(watched)))
        return succeeded

    monkeypatch.setattr(mode_switch, 'start', start)

    def post(client):
        assert client.post('/settings/present_usb').status_code == 202
        deadline = time.monotonic() + 6
        while mode_control._pending:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    for worker in (indexing_worker, archive_worker):
        monkeypatch.setattr(worker, 'ensure_worker_started', lambda: True)
        monkeypatch.setattr(worker, 'resume_worker', lambda: None)
        monkeypatch.setattr(worker, 'is_running', lambda: False)

    def serve(app, **kwargs):
        assert isinstance(app.wsgi_app, stall_monitor.Ledger)
        app.secret_key = 'test'
        assert 'health' in events and 'recovery' in events and 'archive' in events
        if arrival != 'boot':
            assert watched == ([str(archive)] if archive.exists() else [])
            assert 'index' not in events and 'cloud' not in events
            if arrival == 'retry':
                client = app.test_client()
                post(client)
                assert not watched and 'index' not in events
                post(client)
                assert in_switch == [(False, [])]
            elif arrival == 'switching':
                assert events.index('hold') < events.index('archive'), events
                (tmp_path / 'mode-switch.json').write_text(
                    json.dumps(dict(record, step='done', outcome='succeeded', exit_code=0)))
                mounted.set()
                os.close(script)
            else:
                mounted.set()
        assert cloud.wait(6), events
        expected = [str(tmp_path)] + ([str(archive)] if archive.exists() else [])
        assert watched == expected
        if arrival in ('boot-refused', 'boot-partial'):
            assert attempts_watch == [expected, expected]
        if arrival == 'watch-failed':
            assert attempts_watch == [[str(archive)], expected, [str(archive)], expected, expected, expected]
        assert len(callbacks) == 4
        for name in ('scan', 'index', 'daily', 'archive', 'cloud'):
            assert events.count(name) == 1, events

    monkeypatch.setattr(waitress, 'serve', serve)
    original = signal.getsignal(signal.SIGTERM)
    try:
        runpy.run_path(str(Path(config.__file__).with_name('web_control.py')), run_name='__main__')
    finally:
        signal.signal(signal.SIGTERM, original)


def test_shutdown_cancels_pending_mount(monkeypatch):
    from blueprints import mode_control
    from services import video_service

    checking = threading.Event()
    release = threading.Event()
    started = []
    monkeypatch.setattr(mode_control, '_stopping', threading.Event())
    monkeypatch.setattr(mode_control, '_waiting_for_mount', threading.Event())

    def late_path():
        checking.set()
        release.wait(5)
        return '/late'

    monkeypatch.setattr(video_service, 'get_teslacam_path', late_path)
    mode_control.watch_for_mount(started.append)
    assert checking.wait(4)
    mode_control.stop_mount_watch()
    release.set()
    with mode_control._mode_lock:
        assert not started
