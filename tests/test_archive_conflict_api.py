"""Owner access and command validation for local archive conflicts."""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

import config
import services
from blueprints import jobs
from services import archive_worker

URL = '/api/jobs/conflicts'
KEY = 'ab' * 32
OWNER = {'X-Archive-Key': KEY}
RECHECK = {'action': 'recheck', 'revision': 'fe' * 32}
PRESERVE = {**RECHECK, 'action': 'preserve', 'confirmed': True}


@pytest.fixture
def conflicts(monkeypatch, tmp_path):
    class Stale(Exception):
        pass

    domain = SimpleNamespace(
        count=Mock(return_value=1),
        report=Mock(return_value={'count': 1, 'cases': [{'path': 'event/front.mp4'}],
                                  'history': []}),
        submit=Mock(return_value='Preservation requested.'),
        Stale=Stale,
    )
    monkeypatch.setattr(services, 'archive_conflicts', domain, raising=False)
    monkeypatch.setattr(archive_worker, 'wake', Mock())
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', str(tmp_path / 'jobs.db'))
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(tmp_path / 'archive'))
    return domain


@pytest.fixture
def key_file(monkeypatch, tmp_path):
    key = tmp_path / 'archive-review.key'
    key.write_text(KEY + '\n')
    key.chmod(0o600)
    monkeypatch.setattr(jobs, '_ARCHIVE_REVIEW_KEY', key)
    monkeypatch.setattr(jobs, '_ROOT_UID', os.getuid())
    return key


@pytest.fixture
def client(conflicts, key_file):
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(jobs.jobs_bp)
    return app.test_client()


def test_public_count_only(client, conflicts):
    response = client.get(URL, base_url='http://teslausb.local')
    assert response.status_code == 200
    assert response.json == {'count': 1}
    assert response.cache_control.no_store
    conflicts.count.assert_called_once_with(config.MAPPING_DB_PATH)
    conflicts.report.assert_not_called()
    conflicts.submit.assert_not_called()
    archive_worker.wake.assert_not_called()


@pytest.mark.parametrize('base_url,peer', [
    ('http://localhost:8080', '127.0.0.1'),
    ('http://127.0.0.1', '127.0.0.1'),
    ('http://[::1]:8080', '::1'),
    ('https://teslausb.local', '192.0.2.1'),
])
def test_owner_read_is_private_and_read_only(client, conflicts, base_url, peer):
    response = client.get(URL, base_url=base_url, headers=OWNER,
                          environ_overrides={'REMOTE_ADDR': peer})
    assert response.status_code == 200
    assert response.json == conflicts.report.return_value
    assert response.cache_control.no_store
    conflicts.report.assert_called_once_with(config.MAPPING_DB_PATH, config.ARCHIVE_DIR)
    conflicts.submit.assert_not_called()
    archive_worker.wake.assert_not_called()


@pytest.mark.parametrize('headers,peer', [
    ({'X-Archive-Key': 'cd' * 32}, '127.0.0.1'),
    ({'X-Archive-Key': 'é'}, '127.0.0.1'),
    ({'Host': 'localhost.example.org'}, '127.0.0.1'),
    ({'Host': 'localhost', 'X-Forwarded-Proto': 'https',
      'X-Forwarded-For': '127.0.0.1'}, '192.0.2.1'),
    ({'Origin': 'http://localhost:9000'}, '127.0.0.1'),
    ({'Origin': 'null'}, '127.0.0.1'),
    ({'Sec-Fetch-Site': 'cross-site'}, '127.0.0.1'),
])
def test_reject_untrusted_request(client, conflicts, headers, peer):
    for method in ('GET', 'POST'):
        response = client.open(URL, method=method, json=PRESERVE, headers={**OWNER, **headers},
                               environ_overrides={'REMOTE_ADDR': peer})
        assert response.status_code == 403
        assert set(response.json) == {'error'}
        assert response.cache_control.no_store
    conflicts.report.assert_not_called()
    conflicts.submit.assert_not_called()
    archive_worker.wake.assert_not_called()


def test_no_ambient_authority_or_query_key(client, conflicts):
    client.get(URL, headers=OWNER)
    assert client.get(URL, query_string=OWNER).json == {'count': 1}
    assert client.post(URL, query_string=OWNER, json=RECHECK).status_code == 403
    conflicts.submit.assert_not_called()


@pytest.mark.parametrize('problem', [
    'missing', 'foreign', 'shared', 'symlink', 'fifo', 'malformed', 'rotated',
])
def test_key_rechecked_on_post(client, conflicts, key_file, monkeypatch, problem):
    assert client.get(URL, headers=OWNER).status_code == 200
    if problem == 'missing':
        key_file.unlink()
    elif problem == 'foreign':
        monkeypatch.setattr(jobs, '_ROOT_UID', os.getuid() + 1)
    elif problem == 'shared':
        key_file.chmod(0o640)
    elif problem == 'symlink':
        target = key_file.rename(key_file.with_suffix('.real'))
        key_file.symlink_to(target)
    elif problem == 'fifo':
        key_file.unlink()
        os.mkfifo(key_file)
    elif problem == 'malformed':
        key_file.write_text(KEY + '\nextra')
    elif problem == 'rotated':
        key_file.write_text('cd' * 32)

    response = client.post(URL, headers=OWNER, json=RECHECK)
    assert response.status_code == 403
    assert KEY not in response.text
    conflicts.submit.assert_not_called()


@pytest.mark.parametrize('payload', [
    [], {}, {'action': 'recheck'}, {**RECHECK, 'action': 'delete'},
    {**RECHECK, 'revision': 'a' * 63}, {**RECHECK, 'revision': 'z' * 64},
    {**RECHECK, 'revision': []}, {**RECHECK, 'path': '/mnt/other'},
    {**RECHECK, 'action': 'preserve'}, {**PRESERVE, 'confirmed': 1},
    {**PRESERVE, 'confirmed': 'true'}, {**PRESERVE, 'confirmed': False},
])
def test_reject_invalid_decisions(client, conflicts, payload):
    response = client.post(URL, headers=OWNER, json=payload)
    assert response.status_code == 400
    assert response.cache_control.no_store
    conflicts.submit.assert_not_called()
    archive_worker.wake.assert_not_called()


@pytest.mark.parametrize('payload', [RECHECK, PRESERVE])
def test_only_submit_owner_decision_on_reviewed_revision(client, conflicts, payload):
    response = client.post(URL, base_url='http://localhost:8080', json=payload,
                           headers={**OWNER, 'Origin': 'http://localhost:8080',
                                    'Sec-Fetch-Site': 'same-origin'})
    assert response.status_code == 200
    assert response.json == {'message': conflicts.submit.return_value}
    assert response.cache_control.no_store
    conflicts.submit.assert_called_once_with(
        config.MAPPING_DB_PATH, config.ARCHIVE_DIR, payload['revision'], payload['action'])
    archive_worker.wake.assert_called_once_with()


@pytest.mark.parametrize('status', [409, 503])
def test_stale_and_storage_failures_are_private(client, conflicts, status, caplog):
    error = conflicts.Stale if status == 409 else OSError
    conflicts.submit.side_effect = error('/mnt/private/<script>')
    response = client.post(URL, headers=OWNER, json=PRESERVE)
    assert response.status_code == status
    assert response.cache_control.no_store
    assert set(response.json) == {'error'}
    assert 'private' not in response.text + caplog.text
    archive_worker.wake.assert_not_called()


@pytest.mark.parametrize('mime,body', [
    ('application/json', '{'),
    ('text/plain', json.dumps(RECHECK)),
    ('application/json', ' ' * 1024 + json.dumps(RECHECK)),
])
def test_reject_malformed_or_oversized_requests(client, conflicts, mime, body):
    response = client.post(URL, headers=OWNER, data=body, content_type=mime)
    assert response.status_code == 400
    conflicts.submit.assert_not_called()


def test_count_failure_does_not_report_zero_conflicts(client, conflicts):
    conflicts.count.side_effect = OSError('/mnt/private')
    response = client.get(URL)
    assert response.status_code == 503
    assert set(response.json) == {'error'}
    assert 'private' not in response.text


def test_owner_prompt_cannot_be_framed(client, monkeypatch):
    monkeypatch.setattr(jobs, 'get_base_context', dict)
    monkeypatch.setattr(jobs, 'render_template', lambda *args, **kwargs: 'Jobs')
    response = client.get('/jobs')
    assert response.headers['X-Frame-Options'] == 'DENY'
    assert response.cache_control.no_store
