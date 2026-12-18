import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from flask import Flask

from blueprints.api import api_bp

CORE = ('front', 'back', 'left_repeater', 'right_repeater')
SIX = CORE + ('left_pillar', 'right_pillar')
OLD = '2024-05-11_12-00-00'
MID = '2024-05-11_12-01-00'
NEW = '2024-05-11_12-02-00'
NOW = 1800000000
MP4 = b''.join(b'\0\0\0\x0c' + box + b'abcd' for box in (b'ftyp', b'mdat', b'moov'))


def client():
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    return app.test_client()


def test_status_without_media(source, tmp_path, monkeypatch):
    monkeypatch.setattr('config.STATE_FILE', str(tmp_path / 'absent'))
    monkeypatch.setattr('config.RO_MNT_DIR', str(tmp_path))
    response = client().get('/api/recording/status')
    assert response.status_code == 200
    assert response.cache_control.no_store
    assert response.json['state'] == 'inaccessible'
    assert response.json['observed_at'] is None
    assert response.json['observation_age_seconds'] is None


@pytest.fixture
def source(tmp_path, monkeypatch):
    from services import recording_status as status

    mode = tmp_path / 'mode'
    mode.write_text('present')
    mount = tmp_path / 'part1-ro'
    recent = mount / 'TeslaCam' / 'RecentClips'
    recent.mkdir(parents=True)
    udc = tmp_path / 'udc' / 'controller'
    udc.mkdir(parents=True)
    (udc / 'state').write_text('configured')
    monkeypatch.setattr(status.config, 'STATE_FILE', str(mode))
    monkeypatch.setattr(status.config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(status, 'UDC', udc.parent)
    monkeypatch.setattr(os.path, 'ismount', lambda path: str(path) == str(mount))
    monkeypatch.setattr(status, 'monitor', status.RecordingMonitor())
    clock = Mock()
    clock.time.return_value = NOW
    clock.monotonic.return_value = 1000
    monkeypatch.setattr(status, 'time', clock)
    browser = client()

    def read(after=0):
        clock.monotonic.return_value += after
        clock.time.return_value += after
        return browser.get('/api/recording/status').get_json()

    def write(stamp, cameras, age, data=MP4):
        for camera in cameras:
            path = recent / f'{stamp}-{camera}.mp4'
            path.write_bytes(data)
            os.utime(path, (NOW - age, NOW - age))

    return write, read


def rows(snapshot):
    return {row['camera']: row for row in snapshot['angles']}


@pytest.mark.parametrize('angles', [CORE, SIX])
def test_last_closed_by_angle_and_observation_age(source, angles):
    write, read = source
    write(OLD, angles, 140)
    write(MID, angles, 80)
    write(NEW, angles, 20, MP4[:-12])
    sample = read()
    assert sample['state'] == 'active'
    assert tuple(rows(sample)) == angles
    for row in sample['angles']:
        assert row['state'] == 'current'
        assert row['last_closed_clip'] == OLD
    cached = read(15)
    assert cached['observation_age_seconds'] == 15
    assert cached['observed_at'] == sample['observed_at']
    fresh = read(15)
    assert fresh['observation_age_seconds'] == 0
    assert rows(fresh)['front']['last_closed_clip'] == MID


def test_late_then_stopped_angle_and_recovery(source):
    write, read = source
    write(OLD, SIX, 220)
    write(MID, SIX[:-1], 150)
    delayed = rows(read())['right_pillar']
    assert delayed == dict(camera='right_pillar', state='pending',
                           last_closed_clip=OLD, gap_at=None)
    write(NEW, SIX[:-1], 100)
    stopped = rows(read(30))['right_pillar']
    assert stopped == dict(camera='right_pillar', state='gap',
                           last_closed_clip=OLD, gap_at=MID)
    write(NEW, SIX[-1:], 100)
    write('2024-05-11_12-03-00', SIX, 0)
    assert rows(read(30))['right_pillar']['gap_at'] == MID
    write(MID, SIX[-1:], 160)
    assert rows(read(30))['right_pillar']['state'] == 'current'


@pytest.mark.parametrize('data', [b'', MP4[:-12], MP4[:-1], b'encrypted'])
def test_unverified_file_is_neither_closed_nor_missing(source, data):
    write, read = source
    write(OLD, CORE, 220)
    write(MID, CORE, 160)
    write(MID, ['front'], 160, data)
    write(NEW, CORE[1:], 100)
    front = rows(read())['front']
    assert front['last_closed_clip'] == OLD
    assert front['gap_at'] is None
    assert front['state'] == 'unverified'


def test_failed_observation_preserves_age_and_masks_gaps(source, tmp_path):
    write, read = source
    write(MID, CORE[:-1], 160)
    read()
    write(NEW, CORE[:-1], 100)
    sample = read(30)
    assert rows(sample)['right_repeater']['state'] == 'gap'
    recent = tmp_path / 'part1-ro/TeslaCam/RecentClips'
    recent.rename(tmp_path / 'hidden')
    for seconds in (30, 90):
        lost = read(seconds)
        assert lost['state'] == 'inaccessible'
        assert lost['observed_at'] == sample['observed_at']
        assert lost['observation_age_seconds'] == (30 if seconds == 30 else 120)
        assert rows(lost)['front']['last_closed_clip'] == NEW
        assert all(row['gap_at'] is None and row['state'] == 'unknown'
                   for row in lost['angles'])
    (tmp_path / 'hidden').rename(recent)
    assert read(30)['state'] == 'stale'
    write('2024-05-11_12-03-00', CORE, -90)
    assert read(30)['state'] == 'active'


def test_quiet_suspended_and_stale_are_distinct(source, tmp_path):
    write, read = source
    assert read()['state'] == 'waiting'
    write(OLD, CORE[:-1], 700)
    write(MID, CORE[:-1], 640)
    stale = read(30)
    assert stale['state'] == 'stale'
    assert stale['observation_age_seconds'] == 0
    assert rows(stale)['front']['last_closed_clip'] == MID
    assert rows(stale)['right_repeater']['gap_at'] is None
    (tmp_path / 'udc/controller/state').write_text('suspended')
    assert read(30)['state'] == 'sleeping'
    (tmp_path / 'mode').write_text('edit')
    assert read(30)['state'] == 'inaccessible'


def test_six_camera_override_and_read_only_requests(source, tmp_path, monkeypatch):
    from services import archive_watchdog, partition_mount_service, mapping_service
    from services import recording_status as status

    write, read = source
    monkeypatch.setitem(status.config.config['web'], 'recording_cameras', 6)
    monkeypatch.setattr(status, 'monitor', status.RecordingMonitor())
    write(MID, CORE, 150)
    forbidden = Mock(side_effect=AssertionError('unexpected control operation'))
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    monkeypatch.setattr(os, 'system', forbidden)
    monkeypatch.setattr(mapping_service, '_refresh_ro_mount', forbidden)
    monkeypatch.setattr(partition_mount_service, 'check_and_recover_gadget_state', forbidden)
    monkeypatch.setattr(archive_watchdog, 'start_watchdog', forbidden)
    monkeypatch.setattr(archive_watchdog, 'stop_watchdog', forbidden)
    assert rows(read())['left_pillar']['state'] == 'pending'
    write(NEW, CORE, 90)
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    sample = read(30)
    assert tuple(rows(sample)) == SIX
    assert rows(sample)['left_pillar']['state'] == 'gap'
    assert read(30)['state'] == 'active'
    assert client().post('/api/recording/status').status_code == 405
    forbidden.assert_not_called()
    assert before == {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


def test_expectations_survive_rotation_and_reset_on_restart(source, tmp_path, monkeypatch):
    from services import recording_status as status

    write, read = source
    write(OLD, SIX, 220)
    assert tuple(rows(read())) == SIX
    for path in tmp_path.rglob('*pillar.mp4'):
        path.unlink()
    write(MID, CORE, 160)
    write(NEW, CORE, 100)
    assert rows(read(30))['right_pillar']['state'] == 'gap'
    monkeypatch.setattr(status, 'monitor', status.RecordingMonitor())
    assert tuple(rows(read())) == CORE


def test_equal_mtimes_cannot_confirm_a_gap(source):
    write, read = source
    write(MID, CORE[:-1], 100)
    write(NEW, CORE[:-1], 100)
    assert rows(read())['right_repeater']['state'] == 'pending'


def test_unmounted_or_unreadable_source_does_not_confirm_gap(source, monkeypatch):
    write, read = source
    write(MID, CORE[:-1], 160)
    write(NEW, CORE[:-1], 90)
    with monkeypatch.context() as patch:
        patch.setattr(os.path, 'ismount', lambda path: False)
        assert read()['state'] == 'inaccessible'
    with monkeypatch.context() as patch:
        patch.setattr(os, 'scandir', Mock(side_effect=PermissionError()))
        sample = read(30)
        assert sample['state'] == 'inaccessible'
        assert sample['observed_at'] is None
    assert read(30)['state'] == 'active'


def test_clock_skew_and_unsafe_entries(source, tmp_path):
    write, read = source
    recent = tmp_path / 'part1-ro/TeslaCam/RecentClips'
    (recent / f'{NEW}-left_pillar.mp4').symlink_to(tmp_path / 'mode')
    (recent / f'{NEW}-right_pillar.mp4').mkdir()
    write(NEW, CORE, -600)
    sample = read()
    assert tuple(rows(sample)) == CORE
    assert sample['state'] == 'stale'
    assert all(row['last_closed_clip'] is None for row in sample['angles'])


def test_over_limit_is_inaccessible_and_recovers(source, monkeypatch):
    from services import recording_status as status

    write, read = source
    write(OLD, CORE, 120)
    with monkeypatch.context() as patch:
        patch.setattr(status, 'MAX_ENTRIES', 3)
        assert read()['state'] == 'inaccessible'
    assert read(30)['state'] == 'active'


def test_all_unverified_clips_do_not_confirm_a_gap(source):
    write, read = source
    write(OLD, CORE, 180, MP4[:-12])
    write(MID, CORE, 120, MP4[:-12])
    sample = read()
    assert sample['state'] == 'waiting'
    assert all(row['state'] == 'unverified' for row in sample['angles'])


def test_control_changes_mask_cached_success(source, tmp_path):
    write, read = source
    write(OLD, CORE, 120)
    assert read()['state'] == 'active'
    (tmp_path / 'udc/controller/state').write_text('suspended')
    assert read(1)['state'] == 'sleeping'
    (tmp_path / 'mode').write_text('edit')
    assert read(1)['state'] == 'inaccessible'


def test_settings_panel_uses_recording_api(source):
    from flask import render_template
    from web_control import app

    with app.test_request_context('/settings'):
        html = render_template(
            'index.html', page='settings', mode_token='present',
            ap_status={}, ap_config={}, wifi_status={}, wifi_change_status={},
            cfg_archive={}, cfg_mapping={'speed_limit_mph': 55},
            cfg_network={}, system_info={},
        )
    assert 'id="recording-status-section"' in html
    assert 'data-poll-url="/api/recording/status"' in html
    assert 'id="system-health-section"' in html
    assert app.test_client().get('/api/recording/status').json['state'] == 'waiting'


def test_last_clip_uses_each_cameras_own_file_time(source):
    write, read = source
    write(MID, CORE, 140)
    write(NEW, ['front'], 100)
    write(NEW, ['back'], 180)
    sample = rows(read())
    assert sample['front']['last_closed_clip'] == NEW
    assert sample['back']['last_closed_clip'] == MID


def test_last_verified_clip_survives_a_run_of_unverified_files(source):
    write, read = source
    write(OLD, CORE, 280)
    assert rows(read())['front']['last_closed_clip'] == OLD
    for minute in range(1, 5):
        stamp = f'2024-05-11_12-0{minute}-00'
        write(stamp, CORE, 260 - minute * 40)
        write(stamp, ['front'], 260 - minute * 40, MP4[:-12])
    front = rows(read(30))['front']
    assert front['state'] == 'unverified'
    assert front['last_closed_clip'] == OLD


def test_earlier_group_arriving_late_cannot_confirm_gap(source):
    write, read = source
    write(NEW, CORE[1:], 180)
    read()
    write(MID, CORE, 100)
    assert rows(read(30))['front']['state'] == 'pending'


def test_usb_detached_and_detach_during_verification(source, tmp_path, monkeypatch):
    from services import recording_status as status

    write, read = source
    write(OLD, SIX, 110)
    udc = tmp_path / 'udc/controller/state'
    udc.write_text('not attached')
    verify = Mock(return_value=True)
    monkeypatch.setattr(status, '_verify_destination_complete', verify)
    assert read()['state'] == 'inaccessible'
    verify.assert_not_called()
    udc.write_text('configured')

    def detach(path):
        udc.write_text('not attached')
        return True

    verify.side_effect = detach
    interrupted = read(30)
    assert interrupted['state'] == 'inaccessible'
    assert interrupted['observed_at'] is None
    assert tuple(rows(interrupted)) == CORE
    assert verify.call_count == 1
    udc.write_text('configured')
    verify.side_effect = None
    assert read(1)['state'] == 'active'


def test_frozen_readable_view_cannot_confirm_a_gap(source):
    write, read = source
    write(MID, CORE[:-1], 160)
    write(NEW, CORE[:-1], 100)
    write('2024-05-11_12-03-00', CORE[:-1], 0)
    for seconds in (0, 30, 60):
        assert rows(read(seconds))['right_repeater']['state'] == 'pending'
    write('2024-05-11_12-03-00', CORE[:-1], -60)
    frozen = read(70)
    assert frozen['state'] == 'stale'
    assert frozen['observation_age_seconds'] == 0
    assert rows(frozen)['right_repeater']['gap_at'] is None


def test_small_clock_offset_during_write(source):
    write, read = source
    write(MID, CORE, 120)
    write(NEW, CORE, -4, MP4[:-12])
    sample = read()
    assert sample['state'] == 'active'
    assert rows(sample)['front']['last_closed_clip'] == MID


def test_short_clips_do_not_require_unchecked_history(source):
    write, read = source
    for index in range(5):
        write(f'2024-05-11_12-00-0{index}', CORE, 220 - index * 25)
    write('2024-05-11_12-00-00', ['front'], 110)
    assert rows(read())['back']['state'] == 'current'


@pytest.mark.parametrize('offset', [-3600, 3600])
def test_large_clock_offset_fails_closed(source, offset):
    write, read = source
    write(MID, CORE[:-1], offset + 160)
    read()
    write(NEW, CORE[:-1], offset + 100)
    sample = read(30)
    assert sample['state'] == 'stale'
    assert all(row['gap_at'] is None for row in sample['angles'])


def test_parallel_request_does_not_queue_behind_blocked_media_read(source):
    from services.recording_status import monitor

    with ThreadPoolExecutor(max_workers=1) as pool:
        with monitor.lock:
            response = pool.submit(client().get, '/api/recording/status').result(timeout=2)
    assert response.status_code == 503
    assert response.cache_control.no_store
    assert source[1]()['state'] == 'waiting'


def test_delayed_older_group_does_not_hide_a_confirmed_gap(source):
    write, read = source
    write(MID, CORE[:-1], 150)
    assert rows(read())['right_repeater']['state'] == 'pending'
    write(NEW, CORE, 100)
    write(OLD, CORE, 90)
    stopped = rows(read(30))['right_repeater']
    assert stopped['state'] == 'gap'
    assert stopped['gap_at'] == MID


def test_advancing_but_old_incomplete_write_is_stale(source):
    write, read = source
    write(OLD, CORE, 290)
    write(MID, CORE, 230)
    read()
    write(NEW, CORE, 170, MP4[:-12])
    sample = read(30)
    assert sample['state'] == 'stale'
    assert all(row['state'] == 'unknown' for row in sample['angles'])


@pytest.mark.parametrize("cameras", [CORE, SIX])
def test_forecast_uses_complete_intervals_and_expires(source, cameras, tmp_path):
    write, read = source
    write(OLD, cameras, 225)
    write(MID, cameras, 165)
    assert read()['pace'] is None
    write(NEW, cameras, 105)
    size = len(MP4) * len(cameras)
    assert read(30)['pace'] == dict(bytes_per_second=size / 60,
                                    files_per_second=len(cameras) / 60,
                                    recent_bytes=size * 3)
    assert read(160)['pace'] is None
    (tmp_path / 'mode').write_text('edit')
    assert read()['pace'] is None


@pytest.mark.parametrize("bad", ["partial", "missing", "clock", "cadence"])
def test_forecast_rejects_incomplete_or_uncertain_intervals(source, bad):
    write, read = source
    write(OLD, CORE, 225)
    write(MID, CORE[1:] if bad == 'missing' else CORE, 165,
          MP4[:-12] if bad == 'partial' else MP4)
    stamp = {'clock': '2024-13-11_12-02-00', 'cadence': '2024-05-11_12-05-00'}.get(bad, NEW)
    write(stamp, CORE, 105)
    assert read()['pace'] is None


def test_alert_monitor_observes_gap_without_web_requests(source, tmp_path, monkeypatch):
    from services import alert_sources, network_policy, recording_status
    from services.private_alerts import AlertQueue, Subscription

    write, _ = source
    clock = recording_status.time
    queue = AlertQueue(tmp_path / 'alerts.db', clock=clock.time)
    sender = Mock(return_value=204)
    receiver = Subscription(sender)
    write(MID, CORE[:-1], 160)
    assert not list(alert_sources._recording())
    write(NEW, CORE[:-1], 100)
    for _ in range(2):
        clock.monotonic.return_value += 30
        queue.record_many(alert_sources._recording())
    monkeypatch.setattr(network_policy, 'current', lambda: network_policy.Link('unmetered'))
    assert queue.deliver(receiver) == 1
    assert b'"state":"gap"' in sender.call_args.args[1]
