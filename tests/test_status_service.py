from unittest.mock import Mock

import pytest
from werkzeug.test import Client

from services.status_service import StatusService

URL = '/v1/status'
PRIVATE = '/private/trip.mp4?key=sample-secret&lat=12.345'
OBSERVED = '2026-01-01T00:00:00+00:00'


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


def test_paired_client_reads_only_the_v1_projection(caplog, capsys):
    clock = Mock(return_value=100)
    owner = StatusService(clock=clock)
    _, token = owner.pair(scope='status', ttl_seconds=900)
    client = Client(owner.app)
    headers = bearer(token)
    assert client.get(URL, headers=headers).status_code == 503
    recording = dict(state='active', observed_at=OBSERVED, observation_age_seconds=5,
                     angles=[dict(state='gap', camera=PRIVATE, last_closed_clip=PRIVATE)],
                     location=PRIVATE)
    forecast = dict(pending_files=1, archive_free_bytes=0, recording_seconds=60,
                    last_error=PRIVATE, logs=[PRIVATE], credentials=token)
    owner.publish(recording, forecast)
    recording['angles'].clear()
    forecast['pending_files'] = 10
    clock.return_value += 600
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    assert response.cache_control.no_store
    assert response.json == {
        'version': 1,
        'snapshot_age_seconds': 600,
        'recording': {'state': 'active', 'gap_count': 1, 'observed_at': OBSERVED,
                      'observation_age_seconds': 605},
        'queue': {'pending_files': 1, 'pending_bytes': None},
        'storage': {'archive_free_bytes': 0, 'recording_seconds': 60},
    }
    owner.publish(dict(state=PRIVATE, observed_at=OBSERVED + PRIVATE,
                       observation_age_seconds=-1, angles=[PRIVATE]),
                  dict(pending_files=True, pending_bytes=2**64, archive_free_bytes=PRIVATE))
    redacted = client.get(URL, headers=headers)
    assert redacted.json['recording'] == dict(state='unknown', observed_at=None,
                                              gap_count=None, observation_age_seconds=None)
    assert redacted.json['queue'] == dict(pending_files=None, pending_bytes=None)
    assert redacted.json['storage']['archive_free_bytes'] is None
    assert redacted.json['snapshot_age_seconds'] == 0
    query = client.get(URL, query_string={'token': token}, headers=headers)
    assert query.status_code == 400
    malformed = client.get(URL, headers=bearer(PRIVATE))
    assert malformed.status_code == 401
    for result in (response, redacted, query, malformed):
        visible = result.text + str(result.headers) + caplog.text + str(capsys.readouterr())
        assert PRIVATE not in visible and token not in visible


@pytest.mark.parametrize('scope', ['status', 'media', 'admin'])
def test_only_status_works_and_expiration_applies_to_every_scope(scope):
    clock = Mock(return_value=50)
    owner = StatusService(clock=clock)
    owner.publish(None, None)
    _, token = owner.pair(scope=scope, ttl_seconds=10)
    client = Client(owner.app)
    before = client.get(URL, headers=bearer(token))
    assert before.status_code == (200 if scope == 'status' else 403)
    if scope == 'status':
        assert before.json['recording']['state'] == 'unavailable'
        assert before.json['queue']['pending_files'] is None
    else:
        assert 'recording' not in before.text
    clock.return_value = 60
    assert client.get(URL, headers=bearer(token)).status_code == 401


@pytest.mark.parametrize('scope,ttl', [('status media', 5), ('*', 5), ('status', True),
                                       ('status', 0), ('status', 86401), ('status', float('nan'))])
def test_local_pairing_rejects_invalid_scope_or_lifetime(scope, ttl):
    with pytest.raises(ValueError):
        StatusService().pair(scope=scope, ttl_seconds=ttl)


def test_clients_cannot_manage_grants_or_reach_admin_or_media():
    owner = StatusService()
    owner.publish(None, None)
    handle, token = owner.pair(scope='status', ttl_seconds=30)
    _, other = owner.pair(scope='status', ttl_seconds=30)
    client = Client(owner.app)
    for path in ('/v1/pair', '/v1/revoke', '/v1/media', '/v1/admin', '/v2/status',
                 '/api/recording/status', '/api/storage/forecast', '/static/test'):
        for method in ('GET', 'POST'):
            result = client.open(path, method=method, headers=bearer(token))
            assert result.status_code == 404
            assert 'recording' not in result.text
    for method in ('HEAD', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
        assert client.open(URL, method=method, headers=bearer(token)).status_code == 405
    client.set_cookie('token', token)
    for headers in ({}, bearer(handle), bearer(token + 'x'), bearer('a' * 64),
                    {'Authorization': 'Basic ' + token}, bearer(token + ', Bearer ' + other)):
        denied = client.get(URL, headers=headers)
        assert denied.status_code == 401 and denied.cache_control.no_store
        assert 'recording' not in denied.text
    assert client.get(URL, headers=bearer(token)).status_code == 200
    owner.revoke(handle)
    owner.revoke(handle)
    assert client.get(URL, headers=bearer(token)).status_code == 401
    assert client.get(URL, headers=bearer(other)).status_code == 200
    assert Client(StatusService().app).get(URL, headers=bearer(other)).status_code == 401


def test_polling_never_reaches_device_or_services(monkeypatch):
    owner = StatusService()
    handle, token = owner.pair(scope='status', ttl_seconds=900)
    client = Client(owner.app)
    hooks = (
        'services.recording_status.monitor.snapshot', 'services.storage_forecast.snapshot',
        'services.partition_mount_service.check_and_recover_gadget_state',
        'services.archive_worker.start_worker', 'services.archive_watchdog.start_watchdog',
        'sqlite3.connect', 'shutil.disk_usage', 'os.path.ismount', 'os.scandir', 'os.system',
        'subprocess.Popen', 'threading.Thread.start', 'os.unlink', 'os.remove', 'os.rename',
        'os.replace', 'os.open', 'io.open', 'builtins.open',
    )
    blocked = Mock(side_effect=AssertionError('status attempted device or service I/O'))
    with monkeypatch.context() as guard:
        for hook in hooks:
            guard.setattr(hook, blocked)
        assert client.get(URL, headers=bearer(token)).status_code == 503
        owner.publish(dict(state='sleeping'), dict(pending_bytes=123))
        for _ in range(100):
            assert client.get(URL).status_code == 401
            assert client.get(URL, headers=bearer(token)).json['queue']['pending_bytes'] == 123
        owner.revoke(handle)
        assert client.get(URL, headers=bearer(token)).status_code == 401
    blocked.assert_not_called()
