import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

import config
from services import troubleshooting as report
from test_storage_forecast import SECRET, forecast

URL = '/api/storage/troubleshooting'


@pytest.fixture
def sample(forecast, monkeypatch, tmp_path):
    mode = tmp_path / 'state.txt'
    mode.write_text('present\n')
    monkeypatch.setattr(config, 'STATE_FILE', str(mode))
    monkeypatch.setattr(report.session, 'status', lambda: dict(result='interrupted', reason=SECRET))
    monkeypatch.setattr(subprocess, 'check_output', lambda args, **kwargs: {
        'git': 'a' * 40, 'systemctl': 'failed', 'timedatectl': 'no'}[args[0]])
    camera = dict(state='active', age_seconds=3, gaps=1, filename=SECRET)
    monkeypatch.setattr(report.recording_status.monitor, 'cached_health', lambda: camera)
    monkeypatch.setattr(report.media_health, 'snapshot', lambda: dict(
        age_seconds=10, devices=[SECRET], alerts=[dict(code='io', evidence_current=True),
                                                 dict(code='power'), dict(code=SECRET)]))
    cloud = dict(running=False, current_file=SECRET, error=SECRET, ssid=SECRET,
                 progress='Metered upload budget too small')
    monkeypatch.setattr(report.cloud_archive_service, 'get_sync_status', lambda: cloud)
    forecast.camera, forecast.cloud = camera, cloud
    forecast.space[forecast.archive] = forecast.space[forecast.image] = 0
    forecast.worker.update(files_done_session=7, drain_rate_stale=True)
    forecast.worker['disk_pause']['is_paused_now'] = True
    return forecast


def test_full_card_and_private_sources(sample, tmp_path):
    before = set(tmp_path.rglob('*'))
    response = sample.client.get(URL)
    assert response.status_code == 200 and response.cache_control.no_store
    assert SECRET not in response.text and str(tmp_path) not in response.text
    assert len(response.data) < 4096
    assert response.json == dict(
        revision='a' * 40, usb_mode='present', web_service='failed',
        previous_session='interrupted', clock_synchronized='no',
        recording=dict(state='active', age_seconds=3, camera_gaps=1),
        storage=dict(age_seconds=10, archive_free_bytes=0, backing_free_bytes=0,
                     alerts=dict(io='current', power='stale')),
        archive=dict(worker_running=True, copying=True, completed_this_session=7,
                     rate='stale', holds=['disk', 'reserve']),
        cloud=dict(running=False, files_done=None, files_total=None,
                   last_pause='budget', error_present=True))
    assert set(tmp_path.rglob('*')) == before
    assert Path(config.STATE_FILE).read_text() == 'present\n'
    assert sample.client.post(URL).status_code == 405


def test_missing_services_and_untrusted_values(sample, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError(SECRET)

    monkeypatch.setattr(report.archive_worker, 'get_status', offline)
    monkeypatch.setattr(report.media_health, 'snapshot', offline)
    monkeypatch.setattr(subprocess, 'check_output', lambda *args, **kwargs: SECRET)
    Path(config.STATE_FILE).write_text(SECRET)
    sample.camera.update(state='stale', gaps=None)
    sample.cloud.update(progress=SECRET, running=True, files_done=SECRET, files_total=8)
    response = sample.client.get(URL)
    assert SECRET not in response.text
    data = response.json
    assert data['revision'] == data['usb_mode'] == data['web_service'] == 'unavailable'
    assert data['recording']['state'] == 'stale'
    assert data['archive']['worker_running'] == 'unavailable'
    assert data['archive']['holds'] is None
    assert data['storage']['alerts'] is None
    assert data['cloud']['files_done'] is None and data['cloud']['files_total'] == 8


def test_no_telemetry_and_command_timeouts(sample, monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs['timeout'] <= 1
        raise subprocess.TimeoutExpired(SECRET, 1)

    monkeypatch.setattr(report.recording_status.monitor, 'cached_health', lambda: None)
    monkeypatch.setattr(report.cloud_archive_service, 'get_sync_status', lambda: None)
    monkeypatch.setattr(subprocess, 'check_output', timeout)
    sample.worker.update(worker_running=False, paused=True, source_unavailable=True)
    sample.worker['load_pause']['is_paused_now'] = True
    data = sample.client.get(URL).json
    assert data['revision'] == data['clock_synchronized'] == 'unavailable'
    assert data['recording']['state'] == data['cloud']['running'] == 'unavailable'
    assert {'stopped', 'paused', 'load', 'source_unavailable'} <= set(data['archive']['holds'])


def test_stalled_reader_is_bounded_and_recovers(sample, monkeypatch):
    release = threading.Event()
    with monkeypatch.context() as patch:
        patch.setattr(report, 'TIMEOUT', .05)
        patch.setattr(report.media_health, 'snapshot', lambda: release.wait(2) and None)
        try:
            assert sample.client.get(URL).status_code == 503
            assert sample.client.get(URL).status_code == 503
        finally:
            release.set()
            assert report._collecting.acquire(timeout=1)
            report._collecting.release()
    assert sample.client.get(URL).status_code == 200


@pytest.mark.skipif(not shutil.which('node'), reason='Download test requires Node.js')
def test_preview_interruption_and_local_retry(sample):
    template = Path(__file__).parents[1] / 'scripts/web/templates/storage_forecast.html'
    script = template.read_text().rsplit('<script>', 1)[1].split('</script>')[0]
    payload = sample.client.get(URL).json
    driver = """
const assert = require('node:assert/strict');
let click, requests = 0;
const pre = {}, a = {hidden:true, removeAttribute(key) { delete this[key]; }};
const button = {addEventListener(event, fn) { click = fn; }};
const document = {getElementById: () => ({
    dataset:{url:'/api/storage/troubleshooting'}, querySelector:key => ({button, pre, a})[key]
})};
const fetch = async url => {
    assert.equal(url, '/api/storage/troubleshooting');
    if (++requests === 2) return new Response('{"partial":');
    return Response.json(payload);
};
"""
    checks = """
assert.equal(requests, 0);
await click();
assert.equal(a.hidden, false);
assert.equal(await require('node:buffer').resolveObjectURL(a.href).text(), pre.textContent);
assert.deepEqual(JSON.parse(pre.textContent), payload);
await click();
assert.ok(a.hidden && !a.href && !button.disabled);
await click();
assert.equal(requests, 3);
const saved = await require('node:buffer').resolveObjectURL(a.href).text();
assert.equal(saved, pre.textContent);
assert.deepEqual(JSON.parse(saved), payload);
"""
    source = 'const payload = ' + json.dumps(payload) + ';\n' + driver + script + checks
    subprocess.run(['node', '-e', '(async () => {' + source + '})();'], check=True, timeout=10)
