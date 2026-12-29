import hashlib
import os
import shutil
import stat
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask, request

import config
from blueprints import admin_bp
from helpers import admin_gate as gate
from services.status_service import StatusService
from test_troubleshooting import forecast, sample

SECRET = 'synthetic test phrase'
UNLOCK = '/admin/unlock'
STATUS = '/admin/status'
LOCK = '/admin/lock'


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, 'BOOT_FILE', tmp_path / 'teslausb-admin.txt')
    shared = tmp_path / 'teslausb'
    shared.mkdir()
    shared.chmod(0o755)
    monkeypatch.setattr(gate, 'KEY_FILE', shared / 'admin' / 'admin.key')
    monkeypatch.setattr(gate, '_ROOT_UID', os.getuid())
    monkeypatch.setattr(gate, '_sessions', [])
    monkeypatch.setattr(gate, '_lockout', gate.Lockout())
    monkeypatch.setattr(gate, 'monotonic', Mock(return_value=100))
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(admin_bp)

    @app.route('/protected', methods=['GET', 'PUT'])
    @gate.admin_json()
    def protected():
        return '', 204

    @app.post('/protected')
    @gate.admin_json(step_up_field='fresh')
    def sensitive():
        return '', 204

    return app.test_client()


def unlock(client, phrase=SECRET, **kwargs):
    return client.post(UNLOCK, json={'passphrase': phrase}, **kwargs)


def enroll(client):
    gate.BOOT_FILE.write_text(SECRET)
    assert unlock(client).status_code == 200


def denied(response, status, code, reason=None):
    assert response.status_code == status
    assert response.json == dict(error=code, reason=reason or code)


def test_enrollment_order_and_privacy(client, monkeypatch, caplog):
    caplog.set_level('DEBUG')
    config_before = Path(config.CONFIG_YAML).read_bytes()
    responses = [client.get(STATUS), unlock(client)]
    assert responses[0].json == {'transport': 'loopback', 'enrollment': 'none'}
    denied(responses[1], 403, 'not_enrolled')
    gate.BOOT_FILE.write_bytes((SECRET + '\r\n').encode())
    responses.append(client.get(STATUS))
    assert responses[-1].json == {'transport': 'loopback', 'enrollment': 'file_pending'}
    assert not gate.KEY_FILE.exists()
    events = []
    sync, unlink = os.fsync, Path.unlink

    def track_sync(fd):
        sync(fd)
        events.append('dir' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')

    def track_unlink(path, **kwargs):
        if path == gate.BOOT_FILE:
            assert gate.KEY_FILE.exists()
            events.append('unlink')
        unlink(path, **kwargs)

    monkeypatch.setattr(os, 'fsync', track_sync)
    monkeypatch.setattr(Path, 'unlink', track_unlink)
    responses.append(unlock(client, SECRET + 'wrong'))
    denied(responses[-1], 403, 'wrong_key')
    assert not gate.BOOT_FILE.exists()
    key = gate.KEY_FILE.read_text()
    assert stat.S_IMODE(gate.KEY_FILE.stat().st_mode) == 0o600
    assert stat.S_IMODE(gate.KEY_FILE.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(gate.KEY_FILE.parent.parent.stat().st_mode) == 0o755
    algorithm, n, r, p, salt, digest = key.strip().split('$')
    assert (algorithm, n, r, p) == ('scrypt', '16384', '8', '1')
    assert hashlib.scrypt(SECRET.encode(), salt=bytes.fromhex(salt), n=16384, r=8,
                          p=1, dklen=32).hex() == digest
    responses.extend([unlock(client), client.get(STATUS), client.post(LOCK, json={})])
    assert responses[-2].json == {'transport': 'loopback', 'enrollment': 'enrolled'}
    assert events == ['file', 'dir', 'unlink']
    for response in responses:
        assert response.cache_control.no_store
        assert SECRET not in response.request.url + response.text
    assert Path(config.CONFIG_YAML).read_bytes() == config_before
    assert SECRET not in caplog.text + key + config_before.decode()


@pytest.mark.parametrize('phrase', ['x'*11, 'x'*129, SECRET+'\n\n', SECRET+'\n\r\n',
                                    SECRET+'\nsecond', SECRET+'\0', '😀'*129, SECRET+'\ufeff'])
def test_invalid_enrollment(client, phrase):
    gate.BOOT_FILE.write_text(phrase)
    denied(unlock(client), 403, 'not_enrolled')
    assert gate.BOOT_FILE.read_bytes() == phrase.encode()
    assert not gate.KEY_FILE.exists()


def test_recovery(client):
    enroll(client)
    old = gate.KEY_FILE.read_bytes()
    other = client.application.test_client()
    new = '😀'*128
    gate.BOOT_FILE.write_text(new+'\r\n', encoding='utf-8-sig')
    denied(client.post('/protected', json={'fresh': new}), 403, 'wrong_key')
    assert gate.BOOT_FILE.exists()
    assert unlock(other, new).status_code == 200
    assert gate.KEY_FILE.read_bytes() != old
    denied(client.get('/protected'), 401, 'expired', 'unknown_session')
    denied(unlock(client), 403, 'wrong_key')


@pytest.mark.parametrize('failure', ['file', 'dir', 'rename', 'unlink'])
def test_recover_after_write_failure(client, monkeypatch, failure):
    gate.BOOT_FILE.write_text(SECRET)
    sync, unlink = os.fsync, Path.unlink

    def fail(*args, **kwargs):
        raise OSError('disk full')

    with monkeypatch.context() as patch:
        if failure == 'rename':
            patch.setattr(os, 'replace', fail)
        elif failure == 'unlink':
            patch.setattr(Path, 'unlink', lambda path, **kw:
                          fail() if path == gate.BOOT_FILE else unlink(path, **kw))
        else:
            patch.setattr(os, 'fsync', lambda fd:
                          fail() if stat.S_ISDIR(os.fstat(fd).st_mode) == (failure == 'dir') else sync(fd))
        denied(unlock(client), 403, 'not_enrolled')
    assert gate.BOOT_FILE.exists()
    assert set(gate.KEY_FILE.parent.iterdir()) <= {gate.KEY_FILE}
    assert unlock(client).status_code == 200


def test_directory_and_key_checks(client, monkeypatch):
    directory = gate.KEY_FILE.parent
    directory.mkdir()
    directory.chmod(0o777)
    gate.BOOT_FILE.write_text(SECRET)
    denied(unlock(client), 403, 'not_enrolled')
    directory.chmod(0o755)
    denied(unlock(client), 403, 'not_enrolled')
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    assert gate.BOOT_FILE.exists() and not gate.KEY_FILE.exists()
    directory.chmod(0o700)
    assert unlock(client).status_code == 200
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    gate.KEY_FILE.chmod(0o644)
    denied(unlock(client), 403, 'not_enrolled')
    gate.KEY_FILE.chmod(0o600)
    target = gate.KEY_FILE.rename(directory / 'other')
    gate.KEY_FILE.symlink_to(target)
    denied(unlock(client), 403, 'not_enrolled')
    gate.KEY_FILE.unlink()
    target.rename(gate.KEY_FILE)
    monkeypatch.setattr(gate, '_ROOT_UID', -1)
    denied(unlock(client), 403, 'not_enrolled')


def test_unsafe_admin_owner(client, monkeypatch):
    directory = gate.KEY_FILE.parent
    directory.mkdir(mode=0o700)
    gate.BOOT_FILE.write_text(SECRET)
    lstat = Path.lstat

    def wrong_owner(path):
        info = lstat(path)
        return Mock(st_mode=info.st_mode, st_uid=-1) if path == directory else info

    monkeypatch.setattr(Path, 'lstat', wrong_owner)
    denied(unlock(client), 403, 'not_enrolled')
    assert gate.BOOT_FILE.exists() and not gate.KEY_FILE.exists()


@pytest.mark.parametrize('scheme, address, expected', [
    ('http', '192.0.2.10', 'plain_http'),
    ('http', '127.0.0.2', 'loopback'),
    ('http', '::ffff:127.0.0.1', 'loopback'),
    ('http', '::1', 'loopback'),
    ('https', '192.0.2.10', 'https'),
    ('https', '127.0.0.1', 'https'),
])
def test_status_transport(client, scheme, address, expected):
    response = client.get(STATUS, base_url=scheme+'://localhost',
                          environ_overrides={'REMOTE_ADDR': address},
                          headers={'X-Forwarded-Proto': 'https' if scheme == 'http' else 'http',
                                   'X-Forwarded-For': '127.0.0.1'})
    assert response.json == {'enrollment': 'none', 'transport': expected}
    if expected == 'plain_http':
        gate.BOOT_FILE.write_text(SECRET)
        assert unlock(client, environ_overrides={'REMOTE_ADDR': address}).status_code == 200


def test_anonymous_status_and_address(client):
    denied(client.get('/protected'), 401, 'anonymous')
    _, token = StatusService().pair(scope='status', ttl_seconds=900)
    denied(client.get('/protected', headers={'Authorization': 'Bearer '+token}),
           401, 'anonymous', 'admin_cookie_required')
    client.set_cookie(gate.COOKIE, token)
    denied(client.get('/protected'), 401, 'expired', 'unknown_session')
    enroll(client)
    denied(client.get('/protected', environ_overrides={'REMOTE_ADDR': '192.0.2.1'},
                      headers={'X-Forwarded-For': '127.0.0.1'}), 401, 'expired', 'wrong_address')
    assert client.get('/protected').status_code == 204


@pytest.mark.parametrize('headers,reason', [
    ({'Origin': 'http://elsewhere.invalid'}, 'origin'),
    ({'Origin': 'null'}, 'origin'),
    ({'Origin': 'https://localhost'}, 'origin'),
    ({'Origin': 'http://localhost:81'}, 'origin'),
    ({'Sec-Fetch-Site': 'same-site'}, 'fetch_site'),
    ({'Sec-Fetch-Site': 'cross-site'}, 'fetch_site'),
])
def test_boundary(client, headers, reason):
    gate.BOOT_FILE.write_text(SECRET)
    denied(unlock(client, headers=headers), 403, 'cross_site', reason)
    assert gate.BOOT_FILE.exists()
    assert unlock(client, headers={'Origin': 'http://localhost:80',
                                   'Sec-Fetch-Site': 'same-origin'}).status_code == 200
    denied(client.get('/protected', headers=headers), 403, 'cross_site', reason)
    denied(client.post(LOCK, json={}, headers=headers), 403, 'cross_site', reason)
    assert client.get('/protected').status_code == 204


def test_policy_and_form(client, monkeypatch):
    enroll(client)
    for path in (LOCK, UNLOCK, '/protected'):
        denied(client.post(path, data={'passphrase': SECRET}), 415, 'cross_site', 'json_required')
    denied(client.put('/protected', json={}), 405, 'cross_site', 'method')
    monkeypatch.setattr(gate, 'connection_allowed', lambda req: False)
    denied(client.get('/protected'), 403, 'connection')
    denied(unlock(client), 403, 'connection')


@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_cookie_and_revocation(client, scheme):
    gate.BOOT_FILE.write_text(SECRET)
    response = unlock(client, base_url=scheme+'://localhost', headers={'X-Forwarded-Proto': 'https'})
    cookie = response.headers['Set-Cookie']
    for attr in ('HttpOnly', 'SameSite=Strict', 'Path=/'):
        assert attr in cookie
    assert ('Secure' in cookie) == (scheme == 'https')
    assert 'Expires' not in cookie and 'Max-Age' not in cookie
    token = client.get_cookie(gate.COOKIE).value
    assert token not in response.text + repr(gate._sessions)
    assert client.post(LOCK, json={}).status_code == 200
    assert not client.get_cookie(gate.COOKIE)
    client.set_cookie(gate.COOKIE, token)
    denied(client.get('/protected'), 401, 'expired', 'unknown_session')


def test_idle_and_absolute(client):
    enroll(client)
    gate.monotonic.return_value += 1800
    denied(client.get('/protected'), 401, 'expired')
    assert unlock(client).status_code == 200
    for minute in range(15, 720, 15):
        gate.monotonic.return_value += 900
        assert client.get('/protected').status_code == 204
    gate.monotonic.return_value += 900
    denied(client.get('/protected'), 401, 'expired')


def test_four_sessions(client):
    enroll(client)
    others = [client.application.test_client() for _ in range(4)]
    for other in others:
        assert unlock(other).status_code == 200
    denied(client.get('/protected'), 401, 'expired', 'unknown_session')
    for other in others:
        assert other.get('/protected').status_code == 204


def test_step_up_and_global_backoff(client):
    enroll(client)
    assert client.post('/protected', json={'fresh': SECRET}).status_code == 204
    denied(client.post('/protected', json={'fresh': SECRET+'wrong'}), 403, 'wrong_key')
    other = client.application.test_client()
    for _ in range(3):
        denied(unlock(other, 'bad'), 403, 'wrong_key')
    for delay in (60, 120, 240, 480, 900, 900):
        denied(unlock(other, 'bad'), 429, 'locked')
        gate.monotonic.return_value += delay - 1
        denied(unlock(client), 429, 'locked')
        gate.monotonic.return_value += 1
    assert unlock(client).status_code == 200
    denied(unlock(other, 'bad'), 403, 'wrong_key')


def test_unlock_rotates_previous_session(client):
    enroll(client)
    old = client.get_cookie(gate.COOKIE).value
    assert unlock(client).status_code == 200
    assert client.get_cookie(gate.COOKIE).value != old
    assert client.post(LOCK, json={}).status_code == 200
    client.set_cookie(gate.COOKIE, old)
    denied(client.get('/protected'), 401, 'expired', 'unknown_session')


def test_settings_and_report(client, sample, monkeypatch):
    from flask import render_template
    from web_control import app

    browser = app.test_client()
    root = Path(config.GADGET_DIR)
    boot = root / 'boot/firmware'
    boot.mkdir(parents=True)
    shared = root / 'etc/teslausb'
    shared.mkdir(parents=True)
    monkeypatch.setattr(gate, 'BOOT_FILE', boot / 'teslausb-admin.txt')
    monkeypatch.setattr(gate, 'KEY_FILE', shared / 'admin/admin.key')
    enroll(browser)
    pending = 'pending replacement phrase'
    gate.BOOT_FILE.write_text(pending)
    with app.test_request_context('/settings'):
        page = render_template(
            'index.html', page='settings', mode_token='present',
            ap_status={}, ap_config={}, wifi_status={}, wifi_change_status={},
            cfg_archive={}, cfg_mapping={'speed_limit_mph': 55},
            cfg_network={}, system_info={},
        )
    assert 'id="adminUnlock"' in page and 'id="adminLock"' in page
    assert page.index('This connection is not encrypted. Other devices on this network could see your passphrase when you sign in. On a shared network, use the TeslaUSB hotspot or an SSH tunnel.') < page.index('id="adminPhrase"')
    report = browser.get('/api/storage/troubleshooting')
    assert report.status_code == 200
    assert gate.BOOT_FILE.read_text() == pending
    assert pending not in page + report.text
    assert SECRET not in page + report.text
    assert gate.KEY_FILE.read_text().strip() not in page + report.text


def test_failed_step_up_does_not_refresh(client):
    enroll(client)
    gate.monotonic.return_value += gate.IDLE_TIMEOUT - 1
    denied(client.post('/protected', json={'fresh': 'wrong'}), 403, 'wrong_key')
    gate.monotonic.return_value += 1
    denied(client.get('/protected'), 401, 'expired')


def test_step_up_requires_string(client):
    enroll(client)
    for body in ({}, {'fresh': None}, {'fresh': 1}, []):
        denied(client.post('/protected', json=body), 400, 'invalid_request')
    cookie = client.get_cookie(gate.COOKIE).value
    with client.application.test_request_context(
        environ_base={'REMOTE_ADDR': '127.0.0.1'}, headers={'Cookie': f'{gate.COOKIE}={cookie}'}
    ):
        with pytest.raises(gate.Denied) as exc:
            gate.require_step_up(request, None)
        denied(exc.value.response(), 400, 'invalid_request')


def test_recover_during_lockout(client):
    enroll(client)
    for _ in range(4):
        denied(unlock(client, 'bad'), 403, 'wrong_key')
    denied(unlock(client, 'bad'), 429, 'locked')
    gate.BOOT_FILE.write_text('invalid')
    denied(unlock(client), 403, 'not_enrolled')
    gate.BOOT_FILE.unlink()
    denied(unlock(client), 429, 'locked')
    gate.BOOT_FILE.write_text(SECRET + ' replacement')
    denied(unlock(client), 403, 'wrong_key')
    assert not gate.BOOT_FILE.exists()
    assert unlock(client, SECRET + ' replacement').status_code == 200


def test_legacy_mapped_loopback(client, monkeypatch):
    mapped = Mock(is_loopback=False, ipv4_mapped=Mock(is_loopback=True))
    monkeypatch.setattr('blueprints.admin.ip_address', lambda addr: mapped)
    assert client.get(STATUS, environ_overrides={'REMOTE_ADDR': '::ffff:127.0.0.1'}).json['transport'] == 'loopback'


def test_private_outside_blueprint(client):
    assert client.get('/protected').cache_control.no_store
    enroll(client)
    assert client.get('/protected').cache_control.no_store


@pytest.mark.parametrize('data', ['{', '[]', '{}', '{"passphrase":null}', '{"passphrase":42}'])
def test_invalid_unlock(client, data):
    gate.BOOT_FILE.write_text(SECRET)
    denied(client.post(UNLOCK, data=data, content_type='application/json'), 400, 'invalid_request')
    assert gate.BOOT_FILE.exists() and not gate.KEY_FILE.exists()
    assert gate._lockout.failures == 0


@pytest.mark.parametrize('reason', ['expired', 'unknown_session'])
def test_clear_dead_cookie(client, reason):
    enroll(client)
    if reason == 'expired':
        gate.monotonic.return_value += gate.IDLE_TIMEOUT
    else:
        gate._sessions.clear()
    denied(client.post(LOCK, json={}, headers={'Origin': 'null'}), 403, 'cross_site', 'origin')
    assert client.get_cookie(gate.COOKIE)
    denied(client.post(LOCK, json={}), 401, 'expired', reason)
    assert not client.get_cookie(gate.COOKIE)


def test_origin_without_api_blueprint(client, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'blueprints.api', None)
    assert client.get(STATUS, headers={'Origin': 'http://localhost:80'}).status_code == 200


def test_inherited_setgid(client, monkeypatch):
    directory = gate.KEY_FILE.parent
    chmod, lstat = Path.chmod, Path.lstat
    normalized = False

    def track(path, mode):
        nonlocal normalized
        chmod(path, mode)
        if path == directory:
            normalized = True

    def inherited(path):
        info = lstat(path)
        if path == directory and not normalized:
            return Mock(st_mode=info.st_mode | stat.S_ISGID, st_uid=info.st_uid)
        return info

    monkeypatch.setattr(Path, 'chmod', track)
    monkeypatch.setattr(Path, 'lstat', inherited)
    enroll(client)
    assert stat.S_IMODE(gate.KEY_FILE.parent.stat().st_mode) == 0o700


def test_missing_peer(client):
    gate.BOOT_FILE.write_text(SECRET)
    missing = {'REMOTE_ADDR': ''}
    denied(unlock(client, environ_overrides=missing), 403, 'connection')
    assert gate.BOOT_FILE.exists()
    enroll(client)
    denied(client.get('/protected', environ_overrides=missing), 403, 'connection')


def test_file_grew_after_stat(client, monkeypatch):
    gate.BOOT_FILE.write_bytes(b'ab')
    monkeypatch.setattr(os, 'fstat', lambda fd: Mock(st_size=1, st_mode=stat.S_IFREG))
    with pytest.raises(ValueError):
        gate._read(gate.BOOT_FILE, 1)


def test_head_status(client):
    response = client.head(STATUS)
    assert response.status_code == 200 and not response.data


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node')
@pytest.mark.parametrize('scenario', ['error', 'toggle', 'submit'])
def test_admin_dialog(scenario):
    template = Path(__file__).resolve().parents[1] / 'scripts/web/templates/_admin_unlock.html'
    script = template.read_text().split('<script>')[1].split('</script>')[0]
    subprocess.run(['node', '-e', r"""
const assert = require('node:assert/strict');
const scenario = process.argv[1];
const elements = {};
const element = id => elements[id] ??= {addEventListener(event, fn) { this[event] = fn; }};
const details = element('details'), form = element('adminUnlock'), submit = {};
form.closest = selector => selector === 'details' && details;
form.querySelector = selector => selector === 'button[type="submit"]' ? submit : {};
const warning = element('adminWarning');
let ok = true, transport = 'plain_http';
const fetch = async () => ({ok, json: async () => ok ? {transport, enrollment:'file_pending'} : {}});
require('node:vm').runInNewContext(require('node:fs').readFileSync(0, 'utf8'),
    {document: {getElementById: element}, fetch});
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
    await tick();
    assert.equal(warning.hidden, false);
    if (scenario === 'error') {
        ok = false;
        await element('adminLock').click();
        await tick();
        assert.equal(warning.hidden, false);
        assert.match(element('adminEnrollment').textContent, /unavailable/);
    } else if (scenario === 'toggle') {
        details.open = true;
        for (transport of ['https', 'loopback', 'plain_http']) {
            details.toggle();
            await tick();
            assert.equal(warning.hidden, transport !== 'plain_http');
        }
    } else {
        form.submit({preventDefault() {}});
        assert.equal(submit.disabled, true);
        await tick();
        assert.equal(submit.disabled, false);
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
""", scenario], input=script, text=True, check=True)
