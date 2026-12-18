import os

import pytest

import config
from services import file_safety, incident_vault as vault, incident_window as window


@pytest.fixture
def client(tmp_path, monkeypatch):
    from web_control import app

    monkeypatch.setattr(file_safety, 'VAULT', tmp_path / 'vault')
    monkeypatch.setattr(vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(vault, '_floor', lambda: 1)
    monkeypatch.setitem(config.config, 'incident', {})
    vault.init_key()
    return app.test_client()


def test_local_action(client):
    page = client.get('/incident')
    assert page.status_code == 200 and b'Preserve incident' in page.data
    assert 'no-store' in page.headers['Cache-Control']
    assert "frame-ancestors 'none'" in page.headers['Content-Security-Policy']
    assert client.post('/api/incident').status_code == 401
    assert not file_safety.incident_requests().exists()
    token = window.web_token()['token']
    headers = {'Authorization': 'Bearer ' + token}
    assert client.get('/api/incident', headers=headers).json is None
    assert client.post('/api/incident?token=' + token).status_code == 401
    assert client.get('/api/incident').status_code == 401
    assert window.latest() is None
    response = client.post('/api/incident', headers=headers)
    assert response.status_code == 202
    assert response.json['state'] == 'received'
    assert token.encode() not in response.data
    assert client.get('/api/incident', headers=headers).json == response.json
    assert client.post('/api/incident', headers=headers).json['taps'] == 2
    window.web_token()
    assert client.post('/api/incident', headers=headers).status_code == 401
    assert window.latest()['taps'] == 2


def test_remote_and_cross_origin_denied(client):
    headers = {'Authorization': 'Bearer ' + window.web_token()['token']}
    for kwargs in [dict(base_url='http://untrusted.example'),
                   dict(environ_overrides={'REMOTE_ADDR': '192.0.2.1'}),
                   dict(environ_overrides={'HTTP_ORIGIN': 'http://untrusted.example'})]:
        assert client.post('/api/incident', headers=headers, **kwargs).status_code == 403
    assert window.latest() is None


def test_no_ack_on_failed_save(client, monkeypatch):
    headers = {'Authorization': 'Bearer ' + window.web_token()['token']}
    monkeypatch.setattr(vault, '_free', lambda: 0)
    assert client.post('/api/incident', headers=headers).status_code == 503
    assert window.latest() is None


def test_newer_request_does_not_hide_prior_result(client, monkeypatch, capsys):
    import json
    import incident

    headers = {'Authorization': 'Bearer ' + window.web_token()['token']}
    monkeypatch.setattr('time.time', lambda: 1700000000)
    first = client.post('/api/incident', headers=headers).json
    monkeypatch.setattr('time.time', lambda: 1700001000)
    second = client.post('/api/incident', headers=headers).json
    assert client.get('/api/incident', headers=headers).json == second
    assert client.get('/api/incident?id=1', headers=headers).json == first
    assert client.get('/api/incident?id=invalid', headers=headers).status_code == 400
    assert incident.main(['request', str(first['id'])]) == 0
    assert json.loads(capsys.readouterr().out) == first
