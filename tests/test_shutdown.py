"""Synthetic shutdown checks. Never run a real system command or timer."""

import fcntl
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask
from jinja2 import Environment, FileSystemLoader

from blueprints import mode_control as control
from helpers import admin_gate as gate
from services import shutdown

URL = '/settings/shutdown'
POWER = ['systemctl', 'poweroff', '--no-block']
CONFIRM = {'confirm': True}
WEB = Path(__file__).parents[1] / 'scripts/web'


@pytest.fixture
def pi(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(control.mode_control_bp)
    now = gate.monotonic()
    session = gate.Session(gate._digest('synthetic'), '127.0.0.1', now, now)
    monkeypatch.setattr(gate, '_sessions', [session])

    def client():
        c = app.test_client()
        c.set_cookie(gate.COOKIE, 'synthetic')
        return c

    udc = tmp_path / 'controller'
    udc.mkdir()
    host = udc / 'state'
    host.write_text('suspended')
    monkeypatch.setattr(shutdown.recording_status, 'UDC', tmp_path)
    monkeypatch.setattr(shutdown, 'GADGET_DIR', str(tmp_path), raising=False)
    monkeypatch.setattr(control, '_mode_lock', threading.Lock())
    monkeypatch.setattr(control, '_pending', None)
    monkeypatch.setattr(control.mode_switch, 'read', lambda: (False, None, None))
    monkeypatch.setattr(control.mode_switch, 'start', Mock(side_effect=AssertionError))
    monkeypatch.setattr(shutdown, 'state', shutdown.State('idle'))
    drive = dict(label='cam', writable=False, presented=True, held=True)
    observed = dict(bound=True, smbd=False, legacy=False, drives=[drive])
    monkeypatch.setattr(shutdown.mode_service, 'observe', lambda: observed)
    pi = SimpleNamespace(client=client, host=host, observed=observed, boot='running',
                         quick=False, fsck=False, sessions='{"sessions":{}}',
                         rc=0, queued=False, commands=[], timers=[], pause=Mock(return_value=True), resume=Mock())
    monkeypatch.setattr(shutdown, 'check_operation_in_progress', lambda: dict(in_progress=pi.quick), raising=False)
    monkeypatch.setattr(shutdown.fsck_service, 'get_status', lambda: dict(running=pi.fsck))
    monkeypatch.setattr(control, '_pause_worker_for_mode_switch', pi.pause)
    monkeypatch.setattr(control, '_resume_worker_after_mode_switch', pi.resume)

    # Keep the old implementation on synthetic paths for the regression run.
    monkeypatch.setattr(control, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(control, 'check_operation_in_progress', shutdown.check_operation_in_progress)
    pi.elapsed, pi.stop_after, pi.smb_rc = 0, 0, 0

    def sleep(seconds):
        pi.elapsed += seconds
        assert pi.elapsed <= 30

    monkeypatch.setattr(shutdown, 'time', SimpleNamespace(monotonic=lambda: pi.elapsed, sleep=sleep), raising=False)

    def run(cmd, **kwargs):
        pi.commands.append(cmd)
        if cmd == POWER:
            pi.queued = pi.rc == 0 or isinstance(pi.rc, subprocess.TimeoutExpired)
            if isinstance(pi.rc, Exception):
                raise pi.rc
            return subprocess.CompletedProcess(cmd, pi.rc, '', 'synthetic failure')
        if cmd == ['systemctl', 'is-system-running']:
            if pi.queued and pi.elapsed >= pi.stop_after:
                return subprocess.CompletedProcess(cmd, 1, 'stopping')
            return subprocess.CompletedProcess(cmd, 0, pi.boot)
        assert cmd == ['smbstatus', '--json', '-b']
        return subprocess.CompletedProcess(cmd, pi.smb_rc, pi.sessions)

    def timer(delay, callback, args):
        assert delay == 1
        return SimpleNamespace(start=lambda: pi.timers.append((callback, args[0])))

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(shutdown, 'Timer', timer)
    yield pi
    for _, resources in pi.timers:
        resources.close()
    control.mode_switch.start.assert_not_called()


def edit(pi):
    pi.observed.update(bound=False, smbd=True)
    pi.observed['drives'][0].update(writable=True, presented=False, held=False)


def fire(pi):
    callback, resources = pi.timers[-1]
    callback(resources)


def probe_directory():
    fd = os.open(control.GADGET_DIR, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_admin_confirmation(pi):
    c = pi.client()
    assert c.post(URL, json=CONFIRM, headers={'Origin': 'https://foreign.test'}).status_code == 403
    for body in ({}, None, {'confirm': 1}, {'confirm': False}, ['confirm']):
        assert c.post(URL, json=body, content_type='application/json').status_code == 400
    assert c.application.test_client().post(URL, json=CONFIRM).status_code == 401
    assert not pi.commands and not pi.timers
    pi.pause.assert_not_called()


def test_read_only(pi, monkeypatch):
    c = pi.client().application.test_client()
    monkeypatch.setattr(fcntl, 'flock', Mock(side_effect=AssertionError))
    monkeypatch.setattr(control, 'switch_pending', Mock(side_effect=AssertionError))
    for _ in range(1000):
        assert c.get(URL).json == dict(phase='idle', error='', blockers=[], warnings=[])
    assert POWER not in pi.commands and not pi.timers
    pi.pause.assert_not_called()


@pytest.mark.parametrize('code', ['starting', 'switch', 'quick_edit', 'fsck', 'host', 'shares', 'workers'])
def test_blocked(pi, code):
    if code == 'starting':
        pi.boot = 'starting'
    elif code == 'switch':
        control._pending = 'edit'
    elif code == 'quick_edit':
        pi.quick = True
    elif code == 'fsck':
        pi.fsck = True
    elif code == 'host':
        pi.host.write_text('configured\n')
    elif code == 'shares':
        edit(pi)
        pi.sessions = '{"sessions":{"1":{}}}'
    else:
        pi.pause.return_value = False
    r = pi.client().post(URL, json=CONFIRM)
    assert r.status_code == 409 and r.json['phase'] == 'idle'
    assert [b['code'] for b in r.json['blockers']] == [code]
    assert r.json['blockers'][0]['action']
    assert pi.pause.call_count == int(code == 'workers')
    assert not pi.timers and POWER not in pi.commands
    assert not control._mode_lock.locked()
    probe_directory()


@pytest.mark.parametrize('output', ['invalid', '{}', '{"sessions":null}'])
def test_unreadable_shares(pi, output):
    edit(pi)
    pi.sessions = output
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    pi.pause.assert_not_called()


def test_recheck_after_pause(pi):
    def wake(**kwargs):
        pi.host.write_text('configured')
        return True
    pi.pause.side_effect = wake
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    pi.resume.assert_called_once()
    probe_directory()


def test_mode_lock_timeout(pi, monkeypatch):
    lock = Mock()
    lock.acquire.return_value = False
    monkeypatch.setattr(control, '_mode_lock', lock)
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    lock.acquire.assert_called_once_with(timeout=1)
    lock.release.assert_not_called()
    assert shutdown.state.phase == 'idle'
    pi.pause.assert_not_called()


def test_timer_start_failure(pi, monkeypatch):
    timer = Mock()
    timer.return_value.start.side_effect = RuntimeError
    monkeypatch.setattr(shutdown, 'Timer', timer)
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    assert shutdown.state.phase == 'idle'
    pi.resume.assert_called_once()
    assert not control._mode_lock.locked()
    probe_directory()


def test_manual_script_has_lock(pi):
    fd = os.open(control.GADGET_DIR, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert pi.client().post(URL, json=CONFIRM).status_code == 409
        pi.pause.assert_not_called()
        assert not control._mode_lock.locked()
    finally:
        os.close(fd)


def test_concurrent_confirmations(pi):
    entered, release = threading.Event(), threading.Event()

    def pause(**kwargs):
        entered.set()
        return release.wait(5)

    pi.pause.side_effect = pause
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(pi.client().post, URL, json=CONFIRM)
        assert entered.wait(3)
        try:
            assert not control._request_switch('edit')
            assert pi.client().post(URL, json=CONFIRM).status_code == 409
        finally:
            release.set()
        assert first.result().status_code == 202
    assert len(pi.timers) == 1 and POWER not in pi.commands
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    fire(pi)
    assert pi.client().get(URL).json['phase'] == 'shutting_down'
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    assert pi.commands.count(POWER) == len(pi.timers) == 1
    assert control._mode_lock.locked()
    with pytest.raises(BlockingIOError):
        probe_directory()
    pi.resume.assert_not_called()


def test_failure_and_retry(pi):
    edit(pi)
    c = pi.client()
    pi.rc = 1
    assert c.post(URL, json=CONFIRM).status_code == 202
    fire(pi)
    report = c.get(URL).json
    assert report['phase'] == 'failed' and report['error']
    pi.resume.assert_called_once()
    assert not control._mode_lock.locked()
    probe_directory()
    assert c.post(URL, json={}).status_code == 400
    pi.rc = 0
    assert c.post(URL, json=CONFIRM).status_code == 202
    fire(pi)
    assert pi.commands.count(POWER) == 2
    assert c.get(URL).json['phase'] == 'shutting_down'


def test_mixed_is_a_warning(pi):
    pi.observed['legacy'] = True
    r = pi.client().post(URL, json=CONFIRM)
    assert r.status_code == 202 and r.json['warnings']


def settings(mode):
    templates = Environment(loader=FileSystemLoader(WEB / 'templates'), autoescape=True)
    return templates.get_template('index.html').render(
        url_for=lambda name, filename='': '/unused', mode_token=mode, page='settings', request={'remote_addr': '127.0.0.1'},
        get_flashed_messages=lambda **kw: [], ap_status={}, ap_config={}, cfg_archive={},
        cfg_mapping={'speed_limit_mph': 45}, cfg_network={}, wifi_status={},
    )


@pytest.mark.parametrize('mode', ['present', 'edit'])
def test_system_section(mode):
    panel = settings(mode).split('<summary>System</summary>')[1].split('</details>')[0]
    for text in ('Shut Down', 'Cancel', 'Recording will stop', 'disconnect and reconnect power',
                 'Leave power connected', 'green activity LED', 'other models', 'Unconfirmed'):
        assert text in panel
    assert 'safe to unplug' not in panel.lower()


def test_shutdown_browser():
    browser_api = pytest.importorskip('playwright.sync_api')
    requests = []
    accepted = False
    offline = False

    def serve(route):
        if route.request.url == 'https://pi.test/settings/':
            return route.fulfill(content_type='text/html', body=settings('present'))
        if route.request.url != 'https://pi.test' + URL:
            return route.fulfill(json={})
        requests.append(route.request.method)
        if offline:
            return route.abort()
        if route.request.method == 'GET':
            return route.fulfill(json=dict(phase='idle', blockers=[], warnings=[]))
        assert route.request.post_data_json == CONFIRM
        if accepted:
            return route.fulfill(status=202, json=dict(phase='accepted'))
        return route.fulfill(status=409, json=dict(phase='idle', blockers=[dict(action='Eject shares.')]))

    with browser_api.sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.route('**/*', serve)
        page.goto('https://pi.test/settings/')
        page.locator('summary:text-is("System")').click()
        button = page.locator('#shutdownOpen')
        confirm = page.locator('#shutdownConfirm')
        status = page.locator('#shutdownStatus')
        button.click()
        page.locator('#shutdownCancel').click()
        assert requests == ['GET', 'GET']
        button.click()
        confirm.click()
        browser_api.expect(status).to_contain_text('Shutdown blocked. Eject shares.')
        accepted = True
        button.click()
        confirm.click()
        browser_api.expect(status).to_contain_text('Shutdown accepted')
        offline = True
        browser_api.expect(status).to_contain_text('Unconfirmed')
        assert requests == ['GET', 'GET', 'GET', 'POST', 'GET', 'POST', 'GET']
        browser.close()


@pytest.mark.parametrize('legacy', [True, False])
def test_host_unverified_or_legacy(pi, legacy):
    pi.observed.update(bound=not legacy, legacy=legacy)
    if legacy:
        pi.host.write_text('configured')
    else:
        pi.host.unlink()
    assert pi.client().post(URL, json=CONFIRM).status_code == 409
    pi.pause.assert_not_called()


@pytest.mark.parametrize('phase', ['failed', 'checking', 'accepted', 'shutting_down'])
def test_mode_switch_after_failure(pi, monkeypatch, phase):
    shutdown.state = shutdown.State(phase)
    thread = Mock()
    monkeypatch.setattr(control.threading, 'Thread', thread)
    monkeypatch.setattr(control, '_refused', None)
    assert control._request_switch('present') == (phase == 'failed')
    assert shutdown.state.phase == ('idle' if phase == 'failed' else phase)
    assert thread.return_value.start.called == (phase == 'failed')


@pytest.mark.parametrize('scheduled', [True, False])
def test_cleanup_exception(pi, monkeypatch, scheduled, caplog):
    pi.resume.side_effect = RuntimeError('resume error')
    if scheduled:
        pi.rc = 2
        assert shutdown.start()[1] == 202
        fire(pi)
        assert shutdown.state.phase == 'failed'
    else:
        monkeypatch.setattr(shutdown, 'Timer', Mock(side_effect=RuntimeError))
        assert shutdown.start()[1] == 409
        assert shutdown.state.phase == 'idle'
    assert 'resume error' in caplog.text
    assert not control._mode_lock.locked()
    probe_directory()


def test_timer_failure_never_visible_as_accepted(pi, monkeypatch):
    seen = []
    def timer(*args, **kwargs):
        seen.append(shutdown.state.phase)
        return SimpleNamespace(start=fail)

    def fail():
        seen.append(control._switch_guard.locked())
        raise RuntimeError

    monkeypatch.setattr(shutdown, 'Timer', timer)
    pi.resume.side_effect = lambda: seen.append(shutdown.preview()['phase'])
    assert shutdown.start()[1] == 409
    assert seen == ['checking', True, 'checking']


def test_preview_discards_stale_checks(pi, monkeypatch):
    def observe():
        with control._switch_guard:
            shutdown.state = shutdown.State('accepted')
        return pi.observed

    pi.host.write_text('configured')
    pi.observed['legacy'] = True
    monkeypatch.setattr(shutdown.mode_service, 'observe', observe)
    assert pi.client().get(URL).json == dict(phase='accepted', error='', blockers=[], warnings=[])


def test_late_host_aborts_shutdown(pi):
    assert shutdown.start()[1] == 202
    pi.host.write_text('configured')
    fire(pi)
    assert POWER not in pi.commands
    assert shutdown.state.phase == 'failed' and 'Stop recording' in shutdown.state.error
    pi.resume.assert_called_once()
    assert not control._mode_lock.locked()
    probe_directory()


@pytest.mark.parametrize('delay', [2, 31])
@pytest.mark.parametrize('timeout', [False, True])
def test_wait_for_stopping(pi, delay, timeout):
    if timeout:
        pi.rc = subprocess.TimeoutExpired(POWER, 5)
    pi.stop_after = delay
    assert shutdown.start()[1] == 202
    fire(pi)
    assert pi.elapsed == min(delay, 30)
    assert control._mode_lock.locked() == (delay == 2)
    if delay == 31:
        assert shutdown.state.phase == 'failed'
        pi.resume.assert_called_once()
        probe_directory()
    else:
        assert shutdown.state.phase == 'shutting_down'
        pi.resume.assert_not_called()


def test_shutdown_uses_storage_services_directly(pi, monkeypatch):
    monkeypatch.delattr(control, 'GADGET_DIR')
    monkeypatch.delattr(control, 'check_operation_in_progress')
    assert shutdown.start()[1] == 202


def test_external_switch_preview(pi, monkeypatch):
    monkeypatch.setattr(control.mode_switch, 'read', lambda: (True, None, None))
    assert shutdown.preview()['blockers'][0]['code'] == 'switch'


def test_switch_probe_failure(pi, monkeypatch):
    monkeypatch.setattr(control, 'switch_pending', Mock(side_effect=OSError))
    result, status = shutdown.start()
    assert status == 409 and result['blockers'][0]['code'] == 'busy'


@pytest.mark.parametrize('rc, message', [(7, 'synthetic failure'), (OSError('broken'), 'broken'),
                                         (subprocess.TimeoutExpired(POWER, 5), 'TimeoutExpired')])
def test_poweroff_errors(pi, caplog, rc, message):
    pi.rc = rc
    assert shutdown.start()[1] == 202
    fire(pi)
    assert message in caplog.text
    if isinstance(rc, subprocess.TimeoutExpired):
        assert shutdown.state.phase == 'shutting_down'
        pi.resume.assert_not_called()
    else:
        if rc == 7:
            assert '7' in caplog.text
        assert shutdown.state.phase == 'failed'
        pi.resume.assert_called_once()


def test_boot_and_share_status(pi):
    pi.boot = 'unknown'
    assert shutdown.start()[1] == 409
    edit(pi)
    pi.boot, pi.smb_rc = 'degraded', 1
    assert shutdown.start()[1] == 409
    pi.smb_rc = 0
    assert shutdown.start()[1] == 202


def test_independent_blocker_reports(pi):
    control._pending = 'edit'
    first = shutdown.preview()['blockers'][0]
    assert first is not shutdown.preview()['blockers'][0]


def test_shutdown_operator_guidance():
    root = WEB.parents[1]
    guide = (root / 'docs/operator/MAINTENANCE.md').read_text().split('## Check the installation')[0]
    assert 'green activity LED' in guide and 'other models' in guide


def test_shutdown_changelog_list():
    changes = (WEB.parents[1] / 'CHANGELOG.md').read_text()
    assert changes.split('- [#54]')[1].splitlines()[1].startswith('- [')


@pytest.mark.parametrize('mode', ['present', 'edit'])
@pytest.mark.parametrize('scenario', ['load', 'responses', 'poll', 'warnings'])
def test_shutdown_handlers(mode, scenario):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = settings(mode).split('id="shutdownDialog"')[1].split('<script>')[1].split('</script>')[0]
    harness = """
    const assert = require('node:assert/strict');
    const elements = {};
    let load, poll, gets = 0, posts = 0, response;
    const idle = {phase:'idle', blockers:[], warnings:[]};
    let report = idle;
    const document = {
        addEventListener: (event, fn) => { if (event === 'DOMContentLoaded') load = fn; },
        getElementById: id => elements[id] ??= {
            showModal() { this.open = true; }, close() { this.open = false; }
        }
    };
    const setTimeout = fn => { poll = fn; };
    async function fetchWithTimeout() { gets++; if (!report) throw Error(); return report; }
    async function adminFetch(url, body) {
        assert.deepEqual(body, {confirm:true});
        posts++;
        return response;
    }
    """ + script + """
    (async () => {
        document.getElementById('shutdownWarnings');
        const {shutdownOpen:open, shutdownConfirm:confirm, shutdownStatus:status,
               shutdownWarnings:warnings, shutdownCancel:cancel, shutdownDialog:dialog} = elements;
        const scenario = process.argv[2];
        if (scenario === 'load') {
            report = { ...idle, phase:'failed', error:'Keep connected.' };
            await load();
            assert.match(status.textContent, /Keep connected/);
            await Promise.all([open.onclick(), open.onclick()]);
            assert.equal(gets, 2);
            assert.match(warnings.textContent, /Keep connected/);
            assert.equal(warnings.hidden, false);
            cancel.onclick();
            assert.equal(posts, 0);
            return;
        }
        if (scenario === 'warnings') {
            await open.onclick();
            assert(dialog.open && warnings.hidden);
            return;
        }
        async function submit(code, data) {
            await open.onclick();
            assert(dialog.open);
            response = {status:code, json:async () => {
                if (!data) throw Error();
                return data;
            }};
            const before = posts;
            await Promise.all([confirm.onclick(), confirm.onclick()]);
            assert.equal(posts, before + 1);
        }
        if (scenario === 'responses') {
            for (const [code, data, expected] of [
                [401, null, /denied/], [403, null, /denied/],
                [400, {error:'Confirmation required'}, /rejected.*Confirmation required/],
                [415, null, /rejected/], [429, null, /rejected/],
                [409, {error:'Busy'}, /rejected.*Busy/],
                [409, {blockers:[null]}, /rejected/],
                [409, {blockers:[{action:'Wait'}]}, /blocked.*Wait/],
                [500, null, /Unconfirmed/], [200, {}, /Unconfirmed/]
            ]) {
                await submit(code, data);
                assert.match(status.textContent, expected);
            }
            return;
        }
        await submit(202, {phase:'accepted'});
        assert.match(status.textContent, /Shutdown accepted/);
        report = {...idle, blockers:[{action:'Still starting'}]};
        await poll();
        assert.match(status.textContent, /Unconfirmed/);
        assert.match(status.textContent, /Shutdown accepted/);
        report = idle;
        await submit(202, {phase:'accepted'});
        report = null;
        await poll();
        assert.match(status.textContent, /Unconfirmed/);
        report = {...idle, phase:'shutting_down'};
        await load();
        assert.match(status.textContent, /Shutting down/);
        assert(open.disabled);
        report = {...idle, phase:'failed', error:'Eject shares.'};
        await poll();
        assert.match(status.textContent, /Eject shares/);
        assert(!open.disabled);
    })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    result = subprocess.run([node, '-', scenario], input=harness, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
