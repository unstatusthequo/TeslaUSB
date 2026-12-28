"""One confirmed camera layout drives recording checks and incident requests (#111)."""

import os
from pathlib import Path
import runpy
import shutil
import threading

import pytest
import yaml

import config
from helpers import config_updater
from services import camera_layout, file_safety, incident_window, recording_status
from services import incident_vault as vault
from tests.test_incident_window import NOW as TAP, clip
from tests.test_recording_status import CORE, MID, NEW, OLD, SIX, source

LATER = '2024-05-11_12-03-00'


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    shipped = yaml.safe_load((Path(__file__).parents[1] / 'config.yaml').read_text())
    shipped['incident'].update(before_seconds=60, after_seconds=0)
    path.write_text(yaml.safe_dump(shipped, sort_keys=False))
    monkeypatch.setattr(config_updater, 'CONFIG_YAML', str(path))
    # Register the key so teardown also removes what a save adds in memory.
    monkeypatch.setitem(config.config, 'camera_layout', None)
    monkeypatch.delitem(config.config, 'camera_layout')
    monkeypatch.delitem(config.config['web'], 'recording_cameras', raising=False)
    monkeypatch.setitem(config.config, 'incident', dict(before_seconds=60, after_seconds=0))
    return path


@pytest.fixture
def archive(tmp_path_factory, monkeypatch):
    # The vault may not sit inside the recording mount that ``source`` fakes.
    base = tmp_path_factory.mktemp('evidence')
    root = base / 'archive'
    root.mkdir()
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(root))
    monkeypatch.setattr(file_safety, 'VAULT', base / 'vault')
    monkeypatch.setattr(vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(vault, '_floor', lambda: 1)
    vault.init_key()
    return root


@pytest.fixture
def browser(settings, source):
    from web_control import app

    return app.test_client()


def restart(monkeypatch, path):
    """Reload settings from disk through config.py and discard all monitor memory."""
    wrapper = path.parent / 'scripts' / 'web' / 'config.py'
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(config.__file__, wrapper)
    monkeypatch.setattr(config, 'config', runpy.run_path(str(wrapper))['config'])
    monkeypatch.setattr(recording_status, 'monitor', recording_status.RecordingMonitor())


def confirm(browser, cameras):
    response = browser.post('/settings/cameras/', data={'camera': list(cameras)},
                            follow_redirects=True)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def recording_gaps(source, cameras):
    write, read = source
    write(MID, cameras, 160)
    read()
    write(NEW, cameras, 100)
    return {row['camera'] for row in read(30)['angles'] if row['state'] == 'gap'}


def incident_gaps(archive, monkeypatch, cameras, tap):
    for camera in cameras:
        clip(archive, tap - TAP - 60, camera)
    monkeypatch.setattr('time.time', lambda: tap)
    key = incident_window.preserve()['id']
    monkeypatch.setattr('time.time', lambda: tap + 500)
    incident_window.collect()
    report = incident_window.lookup(key)
    return {gap['angle'] for gap in report['missing']}, report


@pytest.mark.parametrize('layout,present', [
    (CORE, CORE),
    (CORE, CORE[:-1]),
    (SIX, CORE),
    (SIX, CORE + ('left_pillar',)),
    (SIX, CORE + ('right_pillar',)),
])
def test_both_reports_flag_the_same_gaps_across_restart(
        browser, settings, source, archive, monkeypatch, layout, present):
    confirm(browser, layout)
    restart(monkeypatch, settings)
    missing = set(layout) - set(present)
    assert recording_gaps(source, present) == missing
    gaps, first = incident_gaps(archive, monkeypatch, present, TAP)
    assert gaps == missing
    assert set(first['angles']) == set(layout)

    write, read = source
    write(LATER, layout, 50)
    write('2024-05-11_12-04-00', layout, 0)
    restart(monkeypatch, settings)
    read()
    assert {row['camera'] for row in read(30)['angles']} == set(layout)
    gaps, _ = incident_gaps(archive, monkeypatch, layout, TAP + 3600)
    assert gaps == set()
    assert incident_window.lookup(first['id']) == first


@pytest.mark.parametrize('layout', [CORE, SIX])
def test_no_recordings_keep_the_confirmed_layout(browser, source, archive, monkeypatch, layout):
    confirm(browser, layout)
    sample = source[1]()
    assert sample['state'] == 'waiting'
    assert tuple(row['camera'] for row in sample['angles']) == layout
    gaps, report = incident_gaps(archive, monkeypatch, (), TAP)
    assert report['state'] == 'failed'
    assert gaps == set(layout)


def test_confirmed_four_still_collects_an_unexpected_pillar(browser, archive, monkeypatch):
    confirm(browser, CORE)
    gaps, report = incident_gaps(archive, monkeypatch, CORE + ('left_pillar',), TAP)
    assert report['state'] == 'protected'
    assert set(report['angles']) == set(CORE) | {'left_pillar'}
    assert len(report['ids']) == 5 and not gaps


def test_page_separates_observed_from_expected_and_suggests(browser, source):
    write, _ = source
    page = browser.get('/settings/cameras/').get_data(as_text=True)
    assert 'do not show enough to suggest' in page
    write(OLD, CORE, 120)
    recording_status.monitor.attempt = None
    page = browser.get('/settings/cameras/').get_data(as_text=True)
    assert 'Suggested: four cameras' in page
    write(MID, ['left_pillar'], 100)
    recording_status.monitor.attempt = None
    page = browser.get('/settings/cameras/').get_data(as_text=True)
    assert 'Suggested: six cameras' in page
    assert 'value="right_pillar" checked' in page
    assert 'camera_layout' not in config.config


def test_a_missing_expected_camera_is_never_suggested_away(browser, source, monkeypatch):
    monkeypatch.setitem(config.config['web'], 'recording_cameras', 6)
    monkeypatch.setattr(recording_status, 'monitor', recording_status.RecordingMonitor())
    source[0](OLD, CORE, 120)
    page = browser.get('/settings/cameras/').get_data(as_text=True)
    assert 'Suggested: four' not in page
    assert 'Expected but not observed' in page
    assert 'value="left_pillar" checked' in page
    assert 'No longer expected: Left pillar, Right pillar.' in confirm(browser, CORE)


def test_conflicting_older_settings_are_explained_then_resolved(
        browser, settings, source, monkeypatch):
    monkeypatch.setitem(config.config['web'], 'recording_cameras', 6)
    config.config['incident']['expected_cameras'] = list(CORE)
    monkeypatch.setattr(recording_status, 'monitor', recording_status.RecordingMonitor())
    assert camera_layout.current().angles == SIX
    assert source[1]()['layout_conflict']
    page = browser.get('/settings/cameras/').get_data(as_text=True)
    assert 'Your older camera settings disagree' in page
    assert 'web.recording_cameras' in page and 'incident.expected_cameras' in page

    before = yaml.safe_load(settings.read_text())
    confirm(browser, CORE)
    assert yaml.safe_load(settings.read_text()) == {**before, 'camera_layout': list(CORE)}
    sample = source[1]()
    assert not sample['layout_conflict']
    assert tuple(row['camera'] for row in sample['angles']) == CORE


@pytest.mark.parametrize('name,value,expected', [
    ('recording_cameras', 6, SIX),
    ('expected_cameras', ['back', 'front'], ('front', 'back')),
])
def test_one_older_setting_applies_to_both_reports(
        settings, source, archive, monkeypatch, name, value, expected):
    section = 'web' if name == 'recording_cameras' else 'incident'
    monkeypatch.setitem(config.config[section], name, value)
    monkeypatch.setattr(recording_status, 'monitor', recording_status.RecordingMonitor())
    assert tuple(row['camera'] for row in source[1]()['angles']) == expected
    _, report = incident_gaps(archive, monkeypatch, (), TAP)
    assert set(report['angles']) == set(expected)


def test_rejected_save_and_invalid_setting(browser, settings, source):
    original = settings.read_bytes()
    assert 'Nothing was saved' in confirm(browser, ())
    assert 'Nothing was saved' in confirm(browser, ['roof'])
    assert settings.read_bytes() == original
    config.config['camera_layout'] = 'six'
    with pytest.raises(ValueError):
        incident_window.preserve()
    assert 'not valid' in browser.get('/settings/cameras/').get_data(as_text=True)


def checked_cameras(page):
    return tuple(camera for camera in SIX if f'value="{camera}" checked' in page)


@pytest.mark.parametrize('layout', [CORE, CORE[:3]])
def test_the_form_shows_exactly_the_confirmed_cameras(browser, source, layout):
    source[0](OLD, SIX, 120)
    page = confirm(browser, layout)
    assert checked_cameras(page) == layout
    assert 'Suggested:' not in page and 'to suggest a layout' not in page
    assert 'Observed but not expected' in page


def test_saving_keeps_the_running_monitor_and_its_stall_history(browser, source):
    write, read = source
    write(OLD, CORE, 120)
    read()
    assert read(recording_status.STALE_SECONDS)['state'] == 'stale'
    before = recording_status.monitor
    confirm(browser, CORE[:3])
    assert recording_status.monitor is before
    sample = read(recording_status.CACHE_SECONDS)
    assert sample['state'] == 'stale'
    assert tuple(row['camera'] for row in sample['angles']) == CORE[:3]


@pytest.mark.parametrize('method', ['get', 'post'])
def test_the_page_waits_for_an_observation_in_progress(browser, source, method):
    request = threading.Thread(
        target=lambda: getattr(browser, method)('/settings/cameras/', data={'camera': 'front'}),
        daemon=True)
    with recording_status.monitor.lock:
        request.start()
        request.join(1)
        assert request.is_alive()
    request.join(10)
    assert not request.is_alive()


@pytest.mark.parametrize('web', ['missing', None])
def test_a_missing_or_empty_web_section_does_not_block_either_check(
        settings, source, archive, monkeypatch, web):
    if web is None:
        monkeypatch.setitem(config.config, 'web', None)
    else:
        monkeypatch.delitem(config.config, 'web')
    assert recording_status.RecordingMonitor().expected == CORE
    _, report = incident_gaps(archive, monkeypatch, (), TAP)
    assert set(report['angles']) == set(CORE)


def test_a_failed_save_does_not_show_the_error_text(browser, source, monkeypatch, caplog):
    def fail(updates):
        raise OSError('/private/synthetic/config.yaml')

    monkeypatch.setattr(config_updater, 'update_config_yaml', fail)
    page = confirm(browser, CORE)
    assert 'Could not save the camera layout' in page
    assert '/private/synthetic' not in page
    assert '/private/synthetic' in caplog.text


def test_shipped_config_leaves_the_layout_unconfirmed():
    shipped = yaml.safe_load((Path(__file__).parents[1] / 'config.yaml').read_text())
    assert 'camera_layout' not in shipped
    assert 'expected_cameras' not in shipped['incident']
    assert 'recording_cameras' not in shipped['web']
