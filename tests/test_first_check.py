import json
import os
import time
from datetime import datetime, timezone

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
    modified = NOW - (220 if case == 'stale' else 100)
    stamp = {'zone': modified - 18000, 'clock': NOW - 500, 'future': NOW + 60, 'file': NOW - 20}.get(case, modified)
    name = filename(stamp)
    clip = recording.Clip(NOW - 400 if case == 'file' else modified, name, 200)
    rows = [dict(camera=c, state='current', last_closed_clip=name[:19]) for c in CAMERAS]
    sample = dict(state='active', observed_at=utc(NOW - 5).isoformat(), angles=rows, clip=clip)
    archive = health(NOW)
    if case == 'empty':
        sample.update(state='waiting', clip=None)
    if case == 'new write':
        sample.update(newest=recording.Clip(NOW - 5, filename(NOW + 3600), 100))
    if case == 'angle':
        rows[1].update(state='gap', last_closed_clip=None)
    if case == 'stalled':
        archive.update(pending_count=1, severity='warning')
    if case == 'stopped':
        archive.update(pending_count=1, worker_running=False)
    if case == 'idle':
        archive.update(last_successful_copy_at=None)
    if case == 'expired':
        archive = health(NOW - 600)

    stages = check.build(now=NOW, connected=True, sample=sample,
                         expected=None if case == 'layout' else CAMERAS,
                         zone='America/New_York' if case == 'zone' else 'UTC',
                         container='possibly_encrypted' if case == 'encrypted' else 'recognized',
                         playback=dict(clip=name, confirmed_at=NOW - 45), archive=archive,
                         cloud=case != 'off', proof=None if case == 'unknown' else ('hash', NOW - 30))
    assert [s['name'] for s in stages] == ['drive_connected', 'recent_clip', 'playback_confirmed',
                                           'local_copy', 'backup_verified']
    for s in stages:
        assert set(s) == {'name', 'state', 'observed_at', 'age_seconds', 'detail', 'next_step'}
        assert s['state'] == (state if s['name'] == stage else 'ok')
        if s['state'] != 'ok':
            assert s['next_step']
    if case == 'success':
        assert [s['age_seconds'] for s in stages] == [0, 100, 45, 60, 30]
    if case in ('clock', 'future', 'file'):
        assert 'filename time zone' in stages[1]['next_step']
    if case == 'angle':
        assert 'back' in stages[1]['detail']


def test_api_and_playback(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    client = app.test_client()
    url = '/api/first-check'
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

    response = client.get(url)
    assert response.cache_control.no_store
    assert [s['state'] for s in response.json] == ['ok', 'ok', 'missing', 'ok', 'unconfigured']
    assert response.json[1]['detail'] == name
    assert not record.exists()
    assert client.post(url, json={'clip': name}, headers={'Origin': 'https://other.test'}).status_code == 403
    headers = {'Origin': 'http://localhost'}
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
