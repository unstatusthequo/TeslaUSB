import json
import os
import shutil
import sqlite3
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

import config
from blueprints.api import api_bp
from services import first_check as check, recording_status as recording

NOW = 1800000000
CAMERAS = ('front', 'back')


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def filename(epoch):
    return utc(epoch).strftime('%Y-%m-%d_%H-%M-%S-front.mp4')


def health(now):
    return dict(checked_at=utc(now).isoformat(), last_successful_copy_at=utc(now - 60).isoformat(),
                dead_letter_count=0, pending_count=0, worker_running=True, paused=False, severity='ok')


@pytest.mark.parametrize('case, stage, state', [
    ('old', 'recent_clip', 'stale'), ('lead', 'recent_clip', 'ok'),
    ('future_mtime', 'recent_clip', 'unknown'), ('conflict', 'recent_clip', 'unknown'),
    ('disconnected', 'drive_connected', 'missing'), ('corrupt', 'recent_clip', 'failed'),
    ('future_playback', 'playback_confirmed', 'unknown'),
    ('dead', 'local_copy', 'failed'), ('paused', 'local_copy', 'failed'),
    ('unhealthy', 'local_copy', 'failed'), ('partial', 'local_copy', 'unknown'),
    ('zone', 'recent_clip', 'ok'), ('empty', 'recent_clip', 'missing'), ('stale', 'recent_clip', 'stale'),
    ('angle', 'recent_clip', 'missing'), ('layout', 'recent_clip', 'unknown'),
    ('clock', 'recent_clip', 'unknown'), ('future', 'recent_clip', 'unknown'),
    ('file', 'recent_clip', 'unknown'), ('encrypted', 'recent_clip', 'unknown'),
    ('stalled', 'local_copy', 'failed'), ('stopped', 'local_copy', 'failed'),
    ('idle', 'local_copy', 'missing'), ('expired', 'local_copy', 'stale'),
    ('off', 'backup_verified', 'unconfigured'), ('new write', 'recent_clip', 'unknown'),
    ('unknown', 'backup_verified', 'unknown'), ('success', 'backup_verified', 'ok'),
])
def test_stages(case, stage, state):
    modified = NOW - {'stale': 220, 'old': 3600, 'lead': -2, 'future_mtime': 0}.get(case, 100)
    stamp = {'zone': modified - 18000, 'clock': NOW - 500, 'future': NOW + 60, 'file': NOW - 20}.get(case, modified)
    name = filename(stamp)
    clip = recording.Clip(NOW - 400 if case == 'file' else modified, name, 200)
    rows = [dict(camera=c, state='current', last_closed_clip=name[:19]) for c in CAMERAS]
    sample = dict(state='active', observed_at=utc(NOW - 5).isoformat(), angles=rows, clip=clip)
    archive = health(NOW)
    if case == 'old':
        sample.update(state='stale')
    if case == 'future_mtime':
        sample.update(clip=clip._replace(modified=NOW + 200))
    if case == 'conflict':
        sample.update(layout_conflict=True)
    if case == 'partial':
        del archive['pending_count']
    if case == 'paused':
        archive.update(paused=True)
    if case == 'dead':
        archive.update(dead_letter_count=1)
    if case == 'unhealthy':
        archive.update(severity='warning')
    if case == 'empty':
        sample.update(state='waiting', clip=None)
    if case == 'new write':
        sample.update(newest=recording.Clip(NOW - 5, filename(NOW + 3600), 100))
    if case == 'angle':
        rows[1].update(state='gap', last_closed_clip=None)
    if case == 'stalled':
        archive.update(pending_count=1, severity='warning')
    if case == 'stopped':
        archive.update(worker_running=False)
    if case == 'idle':
        archive.update(last_successful_copy_at=None)
    if case == 'expired':
        archive = health(NOW - 600)

    candidate = sample.pop('clip')
    sample['clips'] = {camera: candidate._replace(path=candidate.path.replace('front', camera))
                       for camera in CAMERAS if candidate and not (case == 'angle' and camera == 'back')}
    stages = check.build(now=NOW, connected=case != "disconnected", sample=sample,
                         expected=None if case == 'layout' else CAMERAS,
                         zone='America/New_York' if case == 'zone' else 'UTC',
                         container={'encrypted': 'possibly_encrypted', 'corrupt': 'corrupt'}.get(case, 'recognized'),
                         playback=dict(clip=name, confirmed_at=NOW + 1 if case == 'future_playback' else NOW - 45), archive=archive,
                         cloud=case != 'off', proof=None if case == 'unknown' else ('hash', NOW - 30))
    assert [s['name'] for s in stages] == ['drive_connected', 'recent_clip', 'playback_confirmed',
                                           'local_copy', 'backup_verified']
    for s in stages:
        keys = {'name', 'state', 'observed_at', 'age_seconds', 'detail', 'next_step'}
        if s['name'] == 'recent_clip' and s['state'] == 'ok':
            keys.add('clip')
            assert s['clip'] == name
        assert set(s) == keys
        assert s['state'] == (state if s['name'] == stage else 'ok')
        if s['state'] != 'ok':
            assert s['next_step']
    if case == 'lead':
        assert stages[1]['age_seconds'] == 0 and stages[1]['observed_at'] == utc(NOW + 2).isoformat()
    if case == 'success':
        assert [s['age_seconds'] for s in stages] == [0, 100, 45, 60, 30]
    if case in ('clock', 'future', 'file'):
        assert 'filename time zone' in stages[1]['next_step']
    if case == 'angle':
        assert 'back' in stages[1]['detail']


@pytest.fixture
def setup_api(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    client = app.test_client()
    mode = tmp_path / 'mode'
    mode.write_text('present')
    mount = tmp_path / 'part1-ro'
    recent = mount / 'TeslaCam' / 'RecentClips'
    recent.mkdir(parents=True)
    bound = tmp_path / 'bound'
    bound.write_text('controller')
    controller = tmp_path / 'udc' / 'controller'
    controller.mkdir(parents=True)
    (controller / 'state').write_text('configured')
    now = int(time.time())
    name = filename(now - 120)
    for camera in CAMERAS:
        path = recent / name.replace('front', camera)
        path.write_bytes(b'\0\0\0\x10ftypisom0000\0\0\0\x0cmdatdata\0\0\0\x0cmoovdata')
        os.utime(path, (now - 120, now - 120))

    record = tmp_path / 'playback.json'
    monkeypatch.setattr(check, 'RECORD', record)
    monkeypatch.setattr(check.session, 'UDC', bound)
    monkeypatch.setattr(recording, 'UDC', controller.parent)
    monkeypatch.setattr(config, 'config', {'camera_layout': CAMERAS})
    monkeypatch.setattr(config, 'STATE_FILE', str(mode))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(os.path, 'ismount', lambda path: path == mount)
    monkeypatch.setattr(recording, 'monitor', recording.RecordingMonitor())
    monkeypatch.setattr(check.archive_watchdog, 'get_health', lambda: health(now))
    monkeypatch.setattr(check.cloud_verification, 'cloud_settings',
                        lambda: check.cloud_verification.CloudSettings('', '', False))

    return client, name, recent, now


url = '/api/first-check'
headers = {'Origin': 'http://localhost'}


def test_api_and_playback(tmp_path, monkeypatch, setup_api):
    client, name, recent, now = setup_api
    record = check.RECORD
    mode = tmp_path / 'mode'
    bound = tmp_path / 'bound'
    response = client.get(url)
    assert response.cache_control.no_store
    assert [s['state'] for s in response.json] == ['ok', 'ok', 'missing', 'ok', 'unconfigured']
    assert response.json[1]['clip'] == name
    assert not record.exists()
    assert client.post(url, json={'clip': name}, headers={'Origin': 'https://other.test'}).status_code == 403
    assert client.post(url, json={'clip': '../fake'}, headers=headers).status_code == 409
    assert not record.exists()
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 204
    data = json.loads(record.read_bytes())
    assert data == dict(clip=name, confirmed_at=data['confirmed_at'])
    assert data['confirmed_at'] >= now
    assert record.stat().st_mode & 0o777 == 0o600
    assert mode.read_text() == 'present' and bound.read_text() == 'controller'
    monkeypatch.setattr(check.cloud_verification, 'cloud_settings',
                        lambda: check.cloud_verification.CloudSettings('s3', 'synthetic', False))
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_ENABLED', False)
    assert client.get(url).json[-1]['state'] == 'unconfigured'
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_ENABLED', True)
    monkeypatch.setattr(check.backup_health, 'latest_verified', lambda: ('size', now - 30))
    assert 'size' in client.get(url).json[-1]['detail']
    bound.unlink()
    mode.unlink()
    resumed = client.get(url).json
    assert [s['state'] for s in resumed[:3]] == ['unknown', 'unknown', 'ok']
    assert name in resumed[2]['detail']
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 409
    record.write_text('{')
    assert client.get(url).json[2]['state'] == 'unknown'


def test_failed_write_keeps_previous_record(tmp_path, monkeypatch):
    record = tmp_path / 'playback.json'
    monkeypatch.setattr(check, 'RECORD', record)
    check.confirm(filename(NOW))

    def fail(*args):
        raise OSError('full')

    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError):
        check.confirm(filename(NOW + 60))
    assert check._playback()['clip'] == filename(NOW)
    assert list(tmp_path.iterdir()) == [record]


def test_rollover(setup_api):
    client, name, recent, now = setup_api
    newer = recent / filename(now - 100)
    newer.write_bytes((recent / name).read_bytes())
    os.utime(newer, (now - 100, now - 100))
    stage = client.get(url).json[1]
    assert stage['state'] == 'ok'
    assert stage['clip'] == name
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 204


def test_every_camera(setup_api, monkeypatch):
    client, name, *_ = setup_api
    calls = []

    def probe(directory, file):
        calls.append(file)
        return 'truncated' if 'back' in file else 'recognized'

    monkeypatch.setattr(check.clip_status, 'clip_state', probe)
    assert client.get(url).json[1]['state'] == 'failed'
    assert sorted(calls) == sorted([name, name.replace('front', 'back')])
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 409


def test_clock_after_reads(setup_api, monkeypatch):
    client, name, _, now = setup_api
    clock = iter([now, now + 1, now + 2])
    monkeypatch.setattr(check, 'time', SimpleNamespace(time=lambda: next(clock)))
    monkeypatch.setattr(check, '_playback', lambda: dict(clip=name, confirmed_at=check.time.time()))
    monkeypatch.setattr(check.archive_watchdog, 'get_health', lambda: health(check.time.time()))
    assert [s['state'] for s in client.get(url).json[2:4]] == ['ok', 'ok']


@pytest.mark.parametrize('source, method, index', [
    (check.clip_status, 'clip_state', 1), (check.camera_layout, 'current', 1),
    (check.cloud_verification, 'cloud_settings', 4), (check.archive_watchdog, 'get_health', 3),
    (check.backup_health, 'latest_verified', 4), (check, '_playback', 2),
])
def test_source_error(setup_api, monkeypatch, source, method, index):
    client, *_ = setup_api
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_ENABLED', True)
    monkeypatch.setattr(check.cloud_verification, 'cloud_settings',
                        lambda: check.cloud_verification.CloudSettings('s3', 'synthetic', False))
    monkeypatch.setattr(check.backup_health, 'latest_verified', lambda: ('hash', setup_api[3] - 60))

    def fail(*args):
        raise sqlite3.Error() if index == 4 else OSError()

    monkeypatch.setattr(source, method, fail)
    states = ['ok', 'ok', 'missing', 'ok', 'ok']
    states[index] = 'unknown'
    assert [s['state'] for s in client.get(url).json] == states


def test_confirmation_sources(setup_api, monkeypatch):
    client, name, *_ = setup_api
    monkeypatch.setattr(check, 'snapshot', lambda: pytest.fail('read unrelated stages'))
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 204


def test_busy(setup_api, monkeypatch):
    client, name, *_ = setup_api
    waits = []
    monkeypatch.setattr(recording.monitor, 'lock', SimpleNamespace(
        acquire=lambda **kw: waits.append(kw.get('timeout', 0))))
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 503
    assert 0 < waits[0] <= 2


def test_post_errors(setup_api, monkeypatch):
    client, name, *_ = setup_api
    for data in ['{', '{}', '{"clip":""}']:
        assert client.post(url, data=data, content_type='application/json', headers=headers).status_code == 400

    def fail(name):
        raise OSError()

    monkeypatch.setattr(check, 'confirm', fail)
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 503


@pytest.mark.parametrize('origin, code', [('http://LOCALHOST:80', 204), ('https://localhost', 403),
                                          ('http://localhost:81', 403), ('http://user@localhost', 403),
                                          ('http://localhost:bad', 403), ('null', 403)])
def test_origin(setup_api, origin, code):
    client, name, *_ = setup_api
    assert client.post(url, json={'clip': name}, headers={'Origin': origin}).status_code == code


def test_null_zone(setup_api):
    config.config['incident'] = {'timezone': None}
    assert setup_api[0].get(url).json[1]['state'] == 'ok'


def test_durable_save(tmp_path, monkeypatch):
    monkeypatch.setattr(check, 'RECORD', tmp_path / 'new' / 'playback.json')
    events = []
    replace = os.replace
    temporary = check.tempfile.NamedTemporaryFile

    def create(*args, **kwargs):
        nonlocal stream
        stream = temporary(*args, **kwargs)
        return stream

    def rename(src, dst):
        assert stream.closed
        events.append('rename')
        replace(src, dst)

    stream = None
    monkeypatch.setattr(check.tempfile, 'NamedTemporaryFile', create)
    monkeypatch.setattr(os, 'replace', rename)
    monkeypatch.setattr(os, 'fsync', lambda fd: events.append('dir' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file'))
    check.confirm(filename(NOW))
    assert events == ['file', 'rename', 'dir']


def test_unexpected_camera(setup_api):
    client, name, recent, now = setup_api
    extra = recent / name.replace('front', 'left_repeater')
    extra.write_bytes((recent / name).read_bytes())
    os.utime(extra, (now - 120, now - 120))
    stage = client.get(url).json[1]
    assert stage['state'] == 'unknown'
    assert 'Confirm your cameras' in stage['next_step']


def test_newest_complete_group(setup_api):
    client, name, recent, now = setup_api
    for camera in CAMERAS:
        path = recent / filename(now - 100).replace('front', camera)
        path.write_bytes((recent / name).read_bytes())
        os.utime(path, (now - 100, now - 100))
    assert client.get(url).json[1]['clip'] == filename(now - 100)
    assert client.post(url, json={'clip': name}, headers=headers).status_code == 409


def test_no_common_closed_group(setup_api):
    client, name, recent, _ = setup_api
    (recent / name.replace('front', 'back')).unlink()
    stage = client.get(url).json[1]
    assert stage['state'] == 'missing' and 'back' in stage['detail']
    assert 'clip' not in stage


@pytest.mark.skipif(not shutil.which('node'), reason='Page script test requires Node.js')
def test_page_script():
    subprocess.run(['node', '--test', str(Path(__file__).with_name('first_check_ui.js'))], check=True, timeout=60)
