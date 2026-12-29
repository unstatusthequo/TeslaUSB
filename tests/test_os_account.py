import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import config
from blueprints import account_bp
from helpers import admin_gate as gate
from services import os_account as account
from services.status_service import StatusService
from test_admin_gate import SECRET, client, enroll, unlock

VIEW = '/admin/account'
CHANGE = VIEW + '/password'
USER = 'exampleowner'
NEW = 'synthetic: password $é'
BODY = dict(passphrase=SECRET, new=NEW, confirm=NEW)
OLD = f'{USER}:fake-old:1:0:99999:7:::\n'
TEMPLATE = Path(__file__).resolve().parents[1] / 'scripts/web/templates/_account.html'


@pytest.fixture
def system(client, monkeypatch, tmp_path):
    client.application.register_blueprint(account_bp)
    monkeypatch.setattr(config, 'TARGET_USER', USER)
    user = SimpleNamespace(pw_name=USER, pw_uid=1000, pw_dir=str(tmp_path))
    monkeypatch.setattr(account, 'pwd', SimpleNamespace(getpwnam=Mock(return_value=user)))
    shadow = tmp_path / 'shadow'
    shadow.write_text(OLD)
    monkeypatch.setattr(account, 'SHADOW', shadow)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b'', b''))
    monkeypatch.setattr(account, 'subprocess', SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return run


def test_dashboard_registration(system):
    from flask import render_template
    from web_control import app

    browser = app.test_client()
    assert browser.get(VIEW).status_code == 401
    assert browser.post(CHANGE, json=BODY).status_code == 401
    assert browser.post(VIEW + '/rename', json={}).status_code == 401
    with app.test_request_context('/settings'):
        page = render_template(
            'index.html', page='settings', mode_token='present',
            ap_status={}, ap_config={}, wifi_status={}, wifi_change_status={},
            cfg_archive={}, cfg_mapping={'speed_limit_mph': 55},
            cfg_network={}, system_info={},
        )
    section = page.split('<summary>Administrator</summary>')[1].split('</details>')[0]
    assert section.index('id="adminUnlock"') < section.index('id="accountChange"')
    assert USER not in section
    system.assert_not_called()


def test_view(client, system, tmp_path):
    enroll(client)
    keys = tmp_path / '.ssh' / 'authorized_keys'
    keys.parent.mkdir()
    keys.write_text(' # comment\n\nssh-ed25519 private-marker\nssh-rsa second-marker\n')
    system.side_effect = [
        subprocess.CompletedProcess([], 0, f'{USER} P 01/01/2026'.encode()),
        subprocess.CompletedProcess([], 0, b'passwordauthentication no\n'),
    ]
    response = client.get(VIEW)
    assert response.cache_control.no_store
    assert response.json == dict(username=USER, uid=1000, home=str(tmp_path),
                                 account_state='P', ssh_password_login=False, authorized_keys=2)
    assert 'marker' not in response.text
    assert [call.args[0] for call in system.call_args_list] == [
        ['/usr/bin/passwd', '-S', USER], ['/usr/sbin/sshd', '-T', '-C', f'user={USER},host=localhost,addr=127.0.0.1']]
    page = TEMPLATE.read_text()
    for label in ('Raspberry Pi OS login (SSH)', 'Dashboard administrator passphrase',
                  'Samba password (Network Sharing)', 'Wi-Fi and hotspot', 'Username (read-only)',
                  'Existing SSH keys still work', 'teslausb-admin.txt'):
        assert label in page


def test_unavailable_policy_and_unsafe_keys(client, system, tmp_path):
    enroll(client)
    system.side_effect = OSError()
    (tmp_path / '.ssh').mkdir()
    (tmp_path / '.ssh/authorized_keys').symlink_to(account.SHADOW)
    result = client.get(VIEW).json
    assert result['authorized_keys'] is result['account_state'] is result['ssh_password_login'] is None


@pytest.mark.parametrize('state', ['L', 'NP'])
def test_view_states(client, system, state):
    enroll(client)
    system.side_effect = [
        subprocess.CompletedProcess([], 0, f'{USER} {state}'.encode()),
        subprocess.CompletedProcess([], 0, b'passwordauthentication yes'),
    ]
    result = client.get(VIEW).json
    assert result['account_state'] == state
    assert result['ssh_password_login'] is True
    assert result['authorized_keys'] == 0


@pytest.mark.parametrize('kind', ['large', 'directory_link', 'fifo'])
def test_unsafe_keys(tmp_path, kind):
    directory = tmp_path / '.ssh'
    if kind == 'directory_link':
        directory.symlink_to(tmp_path)
    else:
        directory.mkdir()
        keys = directory / 'authorized_keys'
        if kind == 'large':
            keys.write_bytes(b'x' * (1024 * 1024 + 1))
        else:
            os.mkfifo(keys)
    assert account._key_count(str(tmp_path)) is None


@pytest.mark.parametrize('home', ['', 'relative'])
def test_invalid_home(home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert account._key_count(home) is None


def test_denials(client, system):
    def check(status, **options):
        assert client.get(VIEW, **options).status_code == status
        assert client.post(CHANGE, json=BODY, **options).status_code == status
        assert client.post(VIEW + '/rename', json={}, **options).status_code == status

    check(401)
    _, token = StatusService().pair(scope='status', ttl_seconds=900)
    check(401, headers={'Authorization': 'Bearer ' + token})
    enroll(client)
    check(403, headers={'Origin': 'https://other.invalid'})
    check(403, headers={'Sec-Fetch-Site': 'cross-site'})
    check(401, environ_overrides={'REMOTE_ADDR': '192.0.2.5'})
    assert client.post(CHANGE, data=BODY).status_code == 415
    assert client.post(CHANGE, json=dict(new=NEW, confirm=NEW)).status_code == 400
    assert client.post(CHANGE, json=dict(BODY, passphrase='wrong passphrase')).status_code == 403
    gate.monotonic.return_value += gate.IDLE_TIMEOUT
    check(401)
    system.assert_not_called()


@pytest.mark.parametrize('value', [None, [], 1, 'a' * 11, 'b' * 129, USER, 'raspberry',
                                   ' ' + NEW, NEW + ' ', NEW + '\ud800', USER.upper(),
                                   '\u00a0' + NEW, NEW + '\u00a0'] +
                         [NEW + chr(code) + 'x' for code in [*range(32), 127, 128, 133, 159, 0x2028, 0x2029]])
def test_invalid_password(system, value):
    with pytest.raises(account.InvalidPassword):
        account.change_password(value, value)
    system.assert_not_called()


def test_validation_before_lock(system, monkeypatch):
    monkeypatch.setattr(account, '_change_lock', None)
    with pytest.raises(account.InvalidPassword, match='factory default'):
        account.change_password('Raspberry', 'Raspberry')


def test_non_object_request(client, system):
    from blueprints.account import password

    enroll(client)
    with client.application.test_request_context(CHANGE, method='POST', json=[]):
        assert password.__wrapped__()[1] == 400
    system.assert_not_called()


def test_unknown_field(client, system):
    enroll(client)
    assert client.post(CHANGE, json=dict(BODY, typo=True)).status_code == 400
    system.assert_not_called()


def test_bad_target(client, system, monkeypatch):
    enroll(client)
    monkeypatch.setattr(config, 'TARGET_USER', 'root')
    for response in (client.get(VIEW), client.post(VIEW + '/rename', json={})):
        assert response.status_code == 409
        assert response.json['message'] == 'Invalid installation account.'
    system.assert_not_called()


def test_confirmation_and_rename(client, system):
    enroll(client)
    assert client.post(CHANGE, json=dict(BODY, confirm='different')).status_code == 400
    for path, body in [(VIEW + '/rename', {'username': name}) for name in ('root', '', 'newowner')] + [
            (CHANGE, {**BODY, key: 'other'}) for key in ('username', 'user', 'login', 'name')]:
        response = client.post(path, json=body)
        assert response.status_code == 409
        assert 'Reinstall under the new user' in response.json['message']
    system.assert_not_called()
    assert account.SHADOW.read_text() == OLD


@pytest.mark.parametrize('name,uid', [('root', 1000), (USER, 999), ('missing', None),
                                      ('nobody', 65534), ('nobody', 1000), (USER, 60001)])
def test_unsafe_account(system, monkeypatch, name, uid):
    monkeypatch.setattr(config, 'TARGET_USER', name)
    if uid is None:
        account.pwd.getpwnam.side_effect = KeyError()
    else:
        account.pwd.getpwnam.return_value = SimpleNamespace(pw_name=name, pw_uid=uid)
    account.SHADOW.write_text(OLD.replace(USER, name))
    with pytest.raises(account.AccountError):
        account.change_password(NEW, NEW)
    system.assert_not_called()


@pytest.mark.parametrize('outcome', ['policy', 'pam', 'unchanged', 'timeout', 'missing', 'exec', 'lost'])
def test_failure(client, system, outcome, caplog):
    enroll(client)
    caplog.set_level('DEBUG')
    if outcome == 'missing':
        account.SHADOW.unlink()

    def update(command, **kwargs):
        if outcome == 'exec':
            raise PermissionError()
        if outcome == 'timeout':
            raise subprocess.TimeoutExpired(command, 10, stderr=NEW.encode())
        if outcome == 'lost':
            account.SHADOW.unlink()
        errors = {
            'pam': b'chpasswd: (user exampleowner) pam_chauthtok() failed, error: Authentication token manipulation error',
            'policy': b'BAD PASSWORD: too short',
        }
        return subprocess.CompletedProcess(command, int(outcome in errors), b'', errors.get(outcome, b'') + NEW.encode())

    system.side_effect = update
    response = client.post(CHANGE, json=BODY)
    assert response.status_code == 409
    if outcome in ('missing', 'exec'):
        assert response.json['message'] == 'Password update could not start. Your current password was not changed.'
    elif outcome in ('lost', 'timeout'):
        assert response.json['message'].startswith('Cannot confirm')
    elif outcome == 'pam':
        assert response.json['message'] == 'Password update failed. Your current password still works.'
    elif outcome == 'policy':
        assert response.json['message'] == 'Rejected by system policy. Your current password still works.'
    if outcome == 'missing':
        system.assert_not_called()
    elif outcome != 'lost':
        assert account.SHADOW.read_text() == OLD
    assert NEW not in caplog.text + response.text


@pytest.mark.parametrize('field', ['', '!locked', '*'])
def test_unusable_password(client, system, field):
    enroll(client)

    def update(command, **kwargs):
        account.SHADOW.write_text(OLD.replace('fake-old', field))
        return subprocess.CompletedProcess(command, 0)

    system.side_effect = update
    assert client.post(CHANGE, json=BODY).status_code == 409


@pytest.mark.parametrize('password', ['a' * 12, NEW, 'é' * 128])
def test_boot_recovery_and_privacy(client, system, password, caplog):
    caplog.set_level('DEBUG')
    before = Path(config.CONFIG_YAML).read_bytes()
    enroll(client)
    replacement = 'replacement dashboard phrase'
    gate.BOOT_FILE.write_text(replacement)
    response = unlock(client, replacement)
    assert response.status_code == 200 and not gate.BOOT_FILE.exists()

    def update(command, **kwargs):
        account.SHADOW.write_text(OLD.replace('fake-old', 'fake-new'))
        return subprocess.CompletedProcess(command, 0, b'', b'')

    system.side_effect = update
    changed = client.post(CHANGE, json=dict(passphrase=replacement, new=password, confirm=password))
    assert changed.status_code == 200 and changed.cache_control.no_store
    system.assert_called_once_with(['/usr/sbin/chpasswd'], input=f'{USER}:{password}\n'.encode(),
                                   capture_output=True, timeout=10)
    assert Path(config.CONFIG_YAML).read_bytes() == before
    for secret in (password, replacement, 'fake-old', 'fake-new'):
        assert secret not in caplog.text + response.text + changed.text + changed.request.url + before.decode()
        assert secret not in str(changed.json)


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for UI behavior')
@pytest.mark.parametrize('scenario', ['normal', 'missing', 'mismatch', 'race', 'nonjson', 'errors'])
def test_account_form(scenario):
    script = TEMPLATE.read_text().split('<script>')[1].split('</script>')[0]
    subprocess.run(['node', '-e', """
const assert = require('node:assert/strict');
const scenario = process.argv[1];
const nodes = {};
function element(id) {
    return nodes[id] ??= {
        addEventListener(name, fn) { this[name] = fn; },
        querySelector() { return element('submit'); },
        reset() { for (const id of ['accountPhrase','accountNew','accountConfirm']) element(id).value = ''; }
    };
}
const window = element('window'), document = {
    getElementById: id => scenario === 'missing' && id.startsWith('admin') ? null : element(id)
};
const calls = [];
async function adminFetch(url, body) {
    calls.push([url, body]);
    return {ok:true, json:async () => body ? {message:'Changed'} :
        {username:'owner', account_state:'L', authorized_keys:2, ssh_password_login:false}};
}
""" + script + """
(async () => {
    await element('accountShow').click();
    assert.match(element('accountIdentity').textContent, /owner.*password locked.*entries: 2/);
    assert.match(element('accountPolicy').textContent, /will not enable/);
    element('accountPhrase').value = 'phrase';
    element('accountNew').value = element('accountConfirm').value = 'new-value';
    const show = element('accountShow'), panel = element('accountPanel'), message = element('accountMessage');
    const submit = () => element('accountChange').submit({preventDefault(){}});
    if (scenario === 'mismatch') {
        element('accountConfirm').value = 'different';
        await submit();
        assert.equal(calls.length, 1);
        assert.match(message.textContent, /same password twice/);
        return;
    }
    if (scenario === 'race') {
        const pending = [];
        adminFetch = () => new Promise(resolve => pending.push(resolve));
        const first = submit();
        element('adminLock').click();
        element('adminUnlock').submit();
        assert.equal(show.disabled, false);
        const second = show.click();
        pending[0]({status:401, json:async () => ({error:'expired'})});
        await first;
        assert.equal(show.disabled, true);
        assert.equal(element('submit').disabled, true);
        pending[1]({ok:true, json:async () => ({username:'fresh'})});
        await second;
        assert.match(element('accountIdentity').textContent, /fresh/);
        const stale = show.click();
        element('adminLock').click();
        const latest = show.click();
        pending[3]({ok:true, json:async () => ({username:'latest'})});
        await latest;
        pending[2]({status:401, json:async () => ({error:'expired'})});
        await stale;
        assert.match(element('accountIdentity').textContent, /latest/);
        window.pagehide();
        assert.equal(panel.hidden, true);
        assert.equal(element('accountIdentity').textContent, '');
        return;
    }
    if (scenario === 'nonjson') {
        adminFetch = async () => ({status:401, json:async () => { throw Error(); }});
        await submit();
        assert.equal(panel.hidden, true);
        assert.equal(element('accountIdentity').textContent, '');
        return;
    }
    if (scenario === 'errors') {
        const success = adminFetch;
        adminFetch = async () => { throw Error(); };
        await submit();
        assert.match(message.textContent, /Change unconfirmed/);
        for (const [status, result, expected] of [
            [400, {message:'Invalid request'}, /Invalid request/],
            [403, {error:'wrong_key'}, /Incorrect/],
            [409, {message:'Rejected'}, /Rejected/],
            [429, {error:'locked'}, /Too many/],
            [401, {error:'anonymous'}, /Unlock Administrator/],
            [401, {error:'expired'}, /Session expired/]
        ]) {
            adminFetch = success;
            await show.click();
            adminFetch = async () => ({status, json:async () => result});
            await submit();
            assert.match(message.textContent, expected);
            assert.equal(panel.hidden, status === 401);
        }
        return;
    }
    await submit();
    assert.deepEqual(calls, [['/admin/account',undefined],
        ['/admin/account/password',{passphrase:'phrase',new:'new-value',confirm:'new-value'}]]);
    assert.equal(element('accountNew').value, '');
    assert.equal(element('accountPhrase').value, '');
    assert.equal(element('accountPanel').hidden, true);
    if (scenario === 'missing') return;
    await element('accountShow').click();
    element('adminLock').click();
    assert.equal(element('accountIdentity').textContent, '');
})();
""", scenario], check=True)
