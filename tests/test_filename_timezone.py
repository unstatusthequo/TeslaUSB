from datetime import datetime, timezone
import os
import runpy
import shutil
import subprocess
import time

import pytest
import yaml

import config
from helpers import config_updater
from services import file_safety, incident_vault, incident_window, recording_status

PAGE = '/settings/advanced/'
SAVE = PAGE + 'filename-zone'


@pytest.fixture
def settings(tmp_path, monkeypatch):
    from web_control import app

    path = tmp_path / 'config.yaml'
    initial = dict(config.config, incident=dict(timezone='Asia/Kathmandu', before_seconds=60))
    path.write_text(yaml.safe_dump(initial))
    monkeypatch.setattr(config_updater, 'CONFIG_YAML', str(path))
    monkeypatch.setattr(config, 'config', yaml.safe_load(path.read_bytes()))
    monkeypatch.setattr('blueprints.settings_advanced.get_base_context', lambda: {})
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: None)
    monkeypatch.setattr(file_safety, 'VAULT', tmp_path.resolve() / 'vault')
    monkeypatch.setattr(incident_vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(incident_vault, '_free', lambda: 10**7)
    return app.test_client(), path


def test_confirm_then_restart(settings, monkeypatch):
    client, path = settings
    original = path.read_bytes()
    page = client.get(PAGE).get_data(as_text=True)
    assert 'No completed clip' in page and 'Confirm Asia/Kathmandu' in page
    assert 'Confirm America/New_York' in client.get(PAGE + '?zone=America/New_York').text
    for bad in ('', '../UTC', 'No/Such', '+05:45'):
        assert client.post(SAVE, data={'confirm': bad}).status_code == 302
    assert client.post(SAVE, data={'confirm': 'UTC'}, headers={'Origin': 'https://example.org'}).status_code == 403
    assert path.read_bytes() == original
    old = incident_window.preserve()
    assert old['zone'] == 'Asia/Kathmandu'
    assert client.post(SAVE, data={'confirm': 'America/New_York'}).status_code == 302
    monkeypatch.setattr(incident_window, 'authorized', lambda token: token == 'synthetic')
    response = client.post('/api/incident', headers={'Authorization': 'Bearer synthetic'})
    assert response.status_code == 202
    assert response.json['zone'] == 'America/New_York'
    assert incident_window.lookup(old['id']) == old
    assert 'Confirm America/New_York' in client.get(PAGE).text
    wrapper = path.parent / 'scripts' / 'web' / 'config.py'
    wrapper.parent.mkdir(parents=True)
    shutil.copyfile(config.__file__, wrapper)
    restarted = runpy.run_path(str(wrapper))['config']
    assert restarted['incident'] == dict(timezone='America/New_York', before_seconds=60)
    monkeypatch.setattr(config, 'config', restarted)
    new = incident_window.preserve()
    assert new['zone'] == 'America/New_York' and new['id'] != old['id']
    assert incident_window.lookup(old['id']) == old


@pytest.mark.parametrize('incident', [None, {'timezone': None}])
def test_null_zone_defaults_to_utc(settings, incident):
    client, path = settings
    config.config['incident'] = incident
    path.write_text(yaml.safe_dump(config.config))
    page = client.get(PAGE).text
    assert 'Saved zone: <strong>UTC</strong>' in page
    assert 'Confirm UTC' in page
    client.post(SAVE, data={'confirm': 'America/New_York'})
    assert yaml.safe_load(path.read_bytes())['incident']['timezone'] == 'America/New_York'
    assert incident_window.preserve()['zone'] == 'America/New_York'


@pytest.mark.skipif(not shutil.which('node'), reason='Browser suggestion requires Node.js')
def test_travel_and_clock_skew(settings):
    client, path = settings
    page = client.get(PAGE).text
    script = page.split('id="zone-suggestion"', 1)[1].split('<script>', 1)[1].split('</script>', 1)[0]
    harness = """
        const suggestion = {};
        const input = {value: 'Asia/Kathmandu', addEventListener() {}};
        const document = {getElementById: id => id === 'zone-suggestion' ? suggestion : input};
        Date.now = () => 0;
    """
    check = """
        const assert = require('assert');
        assert(suggestion.textContent.includes('America/New_York'));
        assert(suggestion.textContent.includes('clocks differ'));
        assert.equal(input.value, 'Asia/Kathmandu');
    """
    subprocess.run(['node', '-e', harness + script + check], check=True,
                   env=dict(os.environ, TZ='America/New_York'))


def test_preview(settings, monkeypatch):
    client, path = settings
    row = {'last_closed_clip': '2025-11-02_01-30-00'}
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: {'angles': [row]})
    monkeypatch.setattr(time, 'time', lambda: datetime(2025, 11, 1, 19, 46, tzinfo=timezone.utc).timestamp())
    page = client.get(PAGE).text
    assert row['last_closed_clip'] in page and '2025-11-02 01:30:00+05:45' in page
    assert 'sample differs' not in page
    assert 'sample differs' in client.get(PAGE + '?zone=UTC').text
    repeated = client.get(PAGE + '?zone=America/New_York').text
    assert 'Repeated local hour' in repeated and '-04:00' in repeated and '-05:00' in repeated
    assert 'sample differs' in repeated
    row['last_closed_clip'] = '2025-03-09_02-30-00'
    assert 'does not exist' in client.get(PAGE + '?zone=America/New_York').text


@pytest.mark.parametrize('zone, utc, filename, repeated', [
    ('Asia/Kathmandu', '2025-01-01T00:00', '2025-01-01_05-45-00', False),
    ('America/New_York', '2025-03-09T07:00', '2025-03-09_03-00-00', False),
    ('America/New_York', '2025-11-02T05:30', '2025-11-02_01-30-00', True),
    ('America/New_York', '2025-11-02T06:30', '2025-11-02_01-30-00', True),
])
def test_selected_files(settings, tmp_path, monkeypatch, zone, utc, filename, repeated):
    stamp = int(datetime.fromisoformat(utc).replace(tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(time, 'time', lambda: stamp)
    monkeypatch.setitem(config.config, 'incident', dict(timezone=zone, before_seconds=0, after_seconds=60))
    clips = tmp_path.resolve() / 'clips'
    clips.mkdir()
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(clips))
    monkeypatch.setattr(config, 'GADGET_DIR', str(clips))
    monkeypatch.setattr(incident_window, 'recording_mounts', lambda: ())
    row = incident_window.preserve()
    assert ('Repeated local hour' in row.get('warning', '')) == repeated
    assert (row['start'], row['end']) == (stamp, stamp + 60)
    assert incident_window._candidates(row) == {}
    for name in (filename, '2025-03-09_02-00-00', utc.replace('T', '_').replace(':', '-') + '-00'):
        (clips / f'{name}-front.mp4').touch()
    assert incident_window._candidates(row) == {(stamp, 'front'): [f'archive/{filename}-front.mp4']}
