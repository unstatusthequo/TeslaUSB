import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

import config
from blueprints.api import api_bp
from services import archive_worker, recording_status
from services.mapping_service import _init_db

URL = '/api/storage/forecast'
MIB = 1024 ** 2
SECRET = 'private-token@host/25.111,-80.222/camera.mp4'


@pytest.fixture
def forecast(tmp_path, monkeypatch):
    import shutil
    db = tmp_path / 'geodata.db'
    archive = tmp_path / 'archive'
    image = tmp_path / 'camera.img'
    mount = tmp_path / 'part1-ro'
    archive.mkdir()
    mount.mkdir()
    image.touch()
    monkeypatch.setattr(config, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', str(db))
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(archive))
    monkeypatch.setattr(config, 'IMG_CAM_PATH', str(image))
    monkeypatch.setattr(config, 'ARCHIVE_ENABLED', True)
    with closing(_init_db(str(db))) as conn:
        stamp = datetime.fromtimestamp(time.time() - 300, timezone.utc).isoformat()
        conn.executemany('INSERT INTO archive_queue(source_path,status,expected_size,enqueued_at) VALUES(?,?,?,?)',
                         [(SECRET, 'pending', 5 * MIB, stamp),
                          ('second', 'claimed', 3 * MIB, stamp),
                          ('old', 'copied', 7 * MIB, '2021-01-01')])
        conn.commit()
    worker = dict(worker_running=True, paused=False, source_unavailable=False,
                  disk_pause=dict(critical_threshold_mb=100, is_paused_now=False),
                  load_pause=dict(is_paused_now=False), last_error=SECRET, active_file=SECRET,
                  drain_rate_per_sec=0.1, drain_rate_samples=6, drain_rate_stale=False)
    sample = dict(state='active', observation_age_seconds=1, angles=[SECRET],
                  pace=dict(bytes_per_second=MIB, files_per_second=4 / 60,
                            recent_bytes=3600 * MIB))
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: sample)
    monkeypatch.setattr(archive_worker, 'get_status', lambda **kwargs: worker)
    monkeypatch.setattr('os.path.ismount', lambda path: path == mount)
    space = {image: 700, mount: 800, archive: 4000, tmp_path: 300}

    def usage(path):
        if path not in space:
            raise OSError(SECRET)
        return SimpleNamespace(total=10000 * MIB, free=space[path] * MIB)

    monkeypatch.setattr(shutil, 'disk_usage', usage)
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    return SimpleNamespace(client=app.test_client(), db=db, space=space, worker=worker,
                           archive=archive, image=image, mount=mount, sample=sample)


def test_forecast_and_redacted_export(forecast, tmp_path):
    response = forecast.client.get(URL)
    assert response.status_code == 200
    assert response.cache_control.no_store
    assert 'attachment' in response.headers['Content-Disposition']
    assert SECRET not in response.text and str(tmp_path) not in response.text
    data = response.json
    assert data['recording_seconds'] == 600
    assert data['recent_seconds'] == 3600
    assert data['pending_files'] == 2 and data['pending_bytes'] == 8 * MIB
    assert 299 <= data['oldest_seconds'] <= 305
    assert data['drain_seconds'] == 20 and data['catch_up_seconds'] == 60
    assert data['zip_free_bytes'] == 300 * MIB
    assert not (tmp_path / '.cache').exists()
    assert forecast.client.post(URL).status_code == 405
    forecast.space[forecast.mount] = 70
    assert forecast.client.get(URL).json['recording_seconds'] == 70
    forecast.space[forecast.image] = 50
    assert forecast.client.get(URL).json['recording_seconds'] == 0


def test_missing_db_and_media_recover_without_creating_anything(forecast, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        missing = tmp_path / 'absent'
        patch.setattr(config, 'MAPPING_DB_PATH', str(missing))
        patch.setattr('os.path.ismount', lambda path: False)
        response = forecast.client.get(URL)
        assert response.json['pending_files'] is None
        assert response.json['recording_seconds'] is None
        assert not missing.exists()
    assert forecast.client.get(URL).json['pending_files'] == 2
    forecast.sample.update(pace=None, state='stale')
    data = forecast.client.get(URL).json
    assert data['recording_seconds'] is data['recent_seconds'] is data['catch_up_seconds'] is None
    assert data['drain_seconds'] == 20


def test_unknown_sizes_bad_clock_and_empty_queue(forecast):
    with closing(sqlite3.connect(forecast.db)) as conn:
        conn.execute("UPDATE archive_queue SET expected_size=NULL, enqueued_at='2099-01-01' WHERE status='pending'")
        conn.commit()
        data = forecast.client.get(URL).json
        assert data['pending_bytes'] is None and data['oldest_seconds'] is None
        conn.execute("DELETE FROM archive_queue")
        conn.commit()
    data = forecast.client.get(URL).json
    assert data['pending_files'] == data['pending_bytes'] == 0
    assert data['oldest_seconds'] is data['drain_seconds'] is None


@pytest.mark.parametrize('block', ['disk', 'load', 'paused', 'source_unavailable', 'stopped',
                                   'reserve', 'unknown_space', 'review', 'recovery'])
def test_blocked_copy_has_no_eta(forecast, block):
    if block in ('disk', 'load'):
        forecast.worker[block + '_pause']['is_paused_now'] = True
    elif block == 'stopped':
        forecast.worker['worker_running'] = False
    elif block == 'reserve':
        forecast.space[forecast.archive] = 104
    elif block == 'unknown_space':
        del forecast.space[forecast.archive]
    elif block == 'recovery':
        forecast.worker['recovery'] = dict(status='blocked', cause=SECRET)
    elif block == 'review':
        with closing(sqlite3.connect(forecast.db)) as conn:
            conn.execute("INSERT INTO archive_reviews(first_id,second_id,first_path,second_path,reason) VALUES(1,2,?,'second',?)", (SECRET, SECRET))
            conn.commit()
    else:
        forecast.worker[block] = True
    response = forecast.client.get(URL)
    assert SECRET not in response.text
    assert block in response.json['holds']
    assert response.json['drain_seconds'] is response.json['catch_up_seconds'] is None


def test_insufficient_rate_and_falling_behind(forecast):
    forecast.worker.update(drain_rate_per_sec=None, drain_rate_samples=2)
    data = forecast.client.get(URL).json
    assert data['drain_seconds'] is data['catch_up_seconds'] is data['falling_behind'] is None
    forecast.worker.update(drain_rate_per_sec=0.05, drain_rate_samples=3)
    data = forecast.client.get(URL).json
    assert data['drain_seconds'] == 40 and data['falling_behind']
    assert data['catch_up_seconds'] is None


def test_worker_observation_skips_queue_io(monkeypatch):
    from services import archive_queue
    monkeypatch.setattr(archive_worker, '_db_path', SECRET)
    read = Mock(side_effect=AssertionError())
    monkeypatch.setattr(archive_queue, 'get_queue_status', read)
    assert 'drain_rate_per_sec' in archive_worker.get_status(worker_only=True)
    read.assert_not_called()


def test_inaccessible_staging_and_unconditional_worker(forecast, tmp_path, monkeypatch):
    (tmp_path / '.cache').symlink_to(forecast.archive, target_is_directory=True)
    monkeypatch.setattr(config, 'ARCHIVE_ENABLED', False)
    data = forecast.client.get(URL).json
    assert data['zip_free_bytes'] is None
    assert data['holds'] == []
    assert data['drain_seconds'] == 20


def test_no_export_of_arbitrary_strings(forecast):
    data = forecast.client.get(URL).json
    holds = data.pop('holds')
    assert holds == []
    assert all(value is None or isinstance(value, (int, float)) for value in data.values())


def test_busy_queue_recovers(forecast, tmp_path, monkeypatch):
    path = tmp_path / 'queue.db'
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', str(path))
    with closing(sqlite3.connect(path)) as conn, closing(sqlite3.connect(forecast.db)) as source:
        source.backup(conn)
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('BEGIN EXCLUSIVE')
        assert forecast.client.get(URL).json['pending_files'] is None
        conn.rollback()
    assert forecast.client.get(URL).json['pending_files'] == 2


def test_unknown_size_cannot_mask_insufficient_space(forecast):
    with closing(sqlite3.connect(forecast.db)) as conn:
        conn.execute("UPDATE archive_queue SET expected_size=NULL WHERE status='claimed'")
        conn.commit()
    forecast.space[forecast.archive] = 104
    data = forecast.client.get(URL).json
    assert data['pending_bytes'] is None
    assert data['drain_seconds'] is data['catch_up_seconds'] is None
    assert 'unknown_size' in data['holds'] and 'reserve' in data['holds']


@pytest.mark.parametrize('times', [[100, 101, 102], [97, 99, 98]])
def test_clock_changes_invalidate_copy_rate(monkeypatch, times):
    monkeypatch.setattr(archive_worker, '_recent_copy_completions', times)
    assert archive_worker._compute_drain_rate(now=100)['rate_per_sec'] is None


def test_unmount_during_space_check_discards_parent_capacity(forecast, monkeypatch):
    import shutil
    usage = shutil.disk_usage

    def during_switch(path):
        if path == forecast.mount:
            monkeypatch.setattr('os.path.ismount', lambda path: False)
            return SimpleNamespace(free=50000 * MIB)
        return usage(path)

    monkeypatch.setattr(shutil, 'disk_usage', during_switch)
    data = forecast.client.get(URL).json
    assert data['camera_free_bytes'] is data['recording_seconds'] is None
    assert data['catch_up_seconds'] is None
    assert data['drain_seconds'] == 20


def test_publish_local_status_from_both_monitors(forecast, monkeypatch, tmp_path):
    from werkzeug.test import Client

    from services import storage_forecast
    from services.status_service import StatusService

    mode = tmp_path / 'mode'
    mode.write_text('present')
    (forecast.mount / 'TeslaCam' / 'RecentClips').mkdir(parents=True)
    monkeypatch.setattr(config, 'STATE_FILE', str(mode))
    monkeypatch.setattr(recording_status, 'UDC', tmp_path / 'udc')
    monkeypatch.setattr(recording_status, 'monitor', recording_status.RecordingMonitor())
    owner = StatusService()
    _, token = owner.pair(scope='status', ttl_seconds=60)
    owner.publish(recording_status.monitor.snapshot(), storage_forecast.snapshot())
    response = Client(owner.app).get('/v1/status', headers={'Authorization': f'Bearer {token}'})
    assert response.json['recording']['state'] == 'waiting'
    assert response.json['recording']['observed_at']
    assert response.json['queue'] == {'pending_files': 2, 'pending_bytes': 8 * MIB}
    assert response.json['storage']['archive_free_bytes'] == 4000 * MIB
    assert SECRET not in response.text
