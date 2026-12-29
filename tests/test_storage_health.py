import time
from types import SimpleNamespace

import pytest
from flask import Flask

import config
from blueprints.api import api_bp
from helpers import session
from services import archive_conflicts, backup_health, fsck_service, media_health, recording_status, storage_forecast

URL = '/api/storage/health'
PRIVATE = '/private/camera.mp4'
MIB = 1024 ** 2


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(api_bp)
    return app.test_client()


@pytest.fixture
def dashboard(client, monkeypatch):
    values = SimpleNamespace(
        client=client,
        forecast=dict(camera_free_bytes=900 * MIB, backing_free_bytes=800 * MIB,
                      archive_free_bytes=700 * MIB, reserve_bytes=100 * MIB,
                      recording_seconds=350, recording_bytes_per_second=2 * MIB,
                      pending_files=0, holds=[], falling_behind=None),
        recording=dict(state='active', gaps=0, age_seconds=5),
        media=dict(version=1, age_seconds=8, kernel_window_complete=True, power=False,
                   devices=[dict(roles=['os', 'camera', 'lightshow'], identified=True,
                                 io=0, timeout=0, crc=0, remounts=0, repairs=None,
                                 write_latency_ms=10)], alerts=[],
                   mounts={name: dict(read_only=False, space=False)
                           for name in ('os', 'camera', 'lightshow')}),
        previous=dict(result='orderly', observed_at=int(time.time()) - 90,
                      time_confidence='synchronized', reason=PRIVATE),
        backup=('hash', time.time() - 120),
        checks={1: ('clean', 1), 2: ('clean', 2)},
        conflicts=0,
    )
    monkeypatch.setattr(config, 'MUSIC_ENABLED', False)
    monkeypatch.setattr(storage_forecast, 'snapshot', lambda: values.forecast)
    monkeypatch.setattr(recording_status.monitor, 'cached_health', lambda: values.recording)
    monkeypatch.setattr(media_health, 'snapshot', lambda: values.media)
    monkeypatch.setattr(session, 'status', lambda: values.previous)
    monkeypatch.setattr(fsck_service, 'get_presentation', lambda: None)
    monkeypatch.setattr(fsck_service, 'latest_result', lambda part, report: values.checks[part])
    monkeypatch.setattr(archive_conflicts, 'count', lambda path: values.conflicts)
    monkeypatch.setattr(backup_health, 'latest_verified', lambda: values.backup)
    return values


def report(client, overall):
    response = client.get(URL)
    assert response.status_code == 200
    assert response.cache_control.no_store
    assert PRIVATE not in response.text
    assert response.json['overall'] == overall
    findings = response.json['findings']
    for row in findings:
        assert row.keys() == {'title', 'level', 'observation', 'guidance'}
        assert all(isinstance(value, str) and value for value in row.values())
    return {row['title']: row for row in findings}


def test_read_only_report(dashboard):
    rows = report(dashboard.client, 'healthy')
    assert dashboard.client.post(URL).status_code == 405
    assert '700' in rows['Storage pressure']['observation']
    assert 'MiB/s' in rows['Workload']['observation']
    assert '5 s' in rows['Recording gaps']['observation']
    assert '8 s' in rows['Storage monitor']['observation']
    assert 'hash' in rows['Latest verified backup']['observation']
    assert 'Music filesystem' not in rows


def test_stale_or_missing_evidence_is_never_a_clean_bill(dashboard):
    dashboard.recording['age_seconds'] = 90
    dashboard.media = dashboard.backup = None
    dashboard.checks = {1: ('failed', 2), 2: ('clean', -1)}
    dashboard.previous.update(result='unknown', time_confidence='unverified')
    rows = report(dashboard.client, 'unknown')
    for title in ('Storage monitor', 'Latest verified backup', 'Recording gaps',
                  'TeslaCam filesystem', 'LightShow filesystem', 'Previous session'):
        assert rows[title]['level'] == 'unknown'
    assert 'failed' in rows['TeslaCam filesystem']['observation']
    assert 'offline' in rows['TeslaCam filesystem']['guidance']


def test_interruption_gap_and_bad_image_escalate_independently(dashboard, monkeypatch):
    dashboard.previous.update(result='interrupted', time_confidence='unverified')
    dashboard.backup = ('size', time.time() - 10)
    rows = report(dashboard.client, 'warning')
    assert 'unverified' in rows['Previous session']['observation']
    assert 'size' in rows['Latest verified backup']['observation']
    dashboard.recording['gaps'] = 2
    assert report(dashboard.client, 'degraded')['Recording gaps']['level'] == 'degraded'
    monkeypatch.setattr(config, 'MUSIC_ENABLED', True)
    dashboard.checks = {1: (PRIVATE, 10), 3: ('errors', 3)}
    rows = report(dashboard.client, 'critical')
    assert rows['LightShow filesystem']['level'] == 'unknown'
    assert rows['TeslaCam filesystem']['level'] == 'unknown'
    assert 'offline' in rows['Music filesystem']['guidance']


def test_pressure_and_review_remain_visible_when_database_fails(dashboard, monkeypatch):
    dashboard.forecast.update(holds=['review', 'reserve'], pending_files=5)
    dashboard.conflicts = 2
    assert '2' in report(dashboard.client, 'warning')['Archive conflicts']['observation']

    def unavailable(*args):
        raise OSError(PRIVATE)

    monkeypatch.setattr(archive_conflicts, 'count', unavailable)
    dashboard.forecast.update(archive_free_bytes=0, camera_free_bytes=None)
    rows = report(dashboard.client, 'critical')
    assert rows['Archive conflicts']['level'] == 'warning'
    assert rows['Storage pressure']['level'] == 'critical'
    monkeypatch.setattr(storage_forecast, 'snapshot', unavailable)
    monkeypatch.setattr(media_health, 'snapshot', unavailable)
    monkeypatch.setattr(backup_health, 'latest_verified', unavailable)
    rows = report(dashboard.client, 'unknown')
    assert rows['Archive conflicts']['level'] == 'unknown'
    assert rows['Recording gaps']['level'] == 'healthy'


def test_alerts_distinguish_current_evidence_and_replacement(dashboard):
    alert = dict(id=PRIVATE, roles=['camera'], code='io', action=PRIVATE, evidence_current=True)
    dashboard.media['alerts'] = [alert]
    assert 'I/O' in str(report(dashboard.client, 'critical'))
    alert['evidence_current'] = False
    assert 'unconfirmed' in str(report(dashboard.client, 'warning'))
    dashboard.media['alerts'] = []
    dashboard.media['devices'][0]['write_latency_ms'] = None
    rows = report(dashboard.client, 'unknown')
    assert 'I/O error' not in str(rows)
    assert 'latency unknown' in str(rows)


def test_incomplete_sample_keeps_active_alerts_and_other_checks(dashboard):
    del dashboard.media['mounts']
    dashboard.media['alerts'] = [dict(code='power', evidence_current=True)]
    dashboard.backup = ('hash', time.time() + 1000)
    dashboard.checks[1] = ('clean', 31 * 24)
    rows = report(dashboard.client, 'warning')
    assert rows['Storage monitor']['level'] == 'unknown'
    assert rows['Latest verified backup']['level'] == 'unknown'
    assert rows['TeslaCam filesystem']['level'] == 'unknown'
    assert 'power supply' in rows['Low voltage']['guidance']


@pytest.mark.parametrize('outcome', ['timeout', 'unsupported', 'skipped', 'inconclusive', 'busy', 'cancelled'])
def test_incomplete_check_cannot_confirm_health(dashboard, outcome):
    dashboard.checks[1] = (outcome, 0)
    assert outcome in report(dashboard.client, 'unknown')['TeslaCam filesystem']['observation']


def test_most_urgent_action_comes_first(dashboard):
    dashboard.checks[2] = ('dirty', 1)
    dashboard.forecast.update(camera_free_bytes=None)
    dashboard.recording['gaps'] = 1
    findings = dashboard.client.get(URL).json['findings']
    assert [f['level'] for f in findings[:3]] == ['critical', 'degraded', 'unknown']


def test_partial_mount_observations_cannot_confirm_health(dashboard):
    dashboard.media['mounts']['camera']['read_only'] = None
    assert report(dashboard.client, 'unknown')['Storage monitor']['level'] == 'unknown'


def test_no_data_after_early_boot_or_unreadable_database(client, monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_DB_PATH', str(tmp_path / 'broken.db'))
    monkeypatch.setattr(backup_health.cloud.PruneDestination, 'current_target', lambda self: 'test')
    (tmp_path / 'broken.db').write_bytes(b'interrupted')
    monkeypatch.setattr(storage_forecast, 'snapshot', lambda: None)
    monkeypatch.setattr(media_health, 'snapshot', lambda: None)
    monkeypatch.setattr(recording_status.monitor, 'cached_health', lambda: None)
    monkeypatch.setattr(session, 'status', lambda: None)
    monkeypatch.setattr(fsck_service, 'PRESENTATION_FILE', tmp_path / 'missing')
    monkeypatch.setattr(fsck_service, 'FSCK_HISTORY_FILE', tmp_path / 'missing')
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', str(tmp_path / 'missing'))
    rows = report(client, 'unknown')
    assert all(row['level'] == 'unknown' for row in rows.values())
    assert not (tmp_path / 'missing').exists()


@pytest.mark.parametrize('hold', ['recovery', 'stopped'])
def test_blocked_worker_even_without_pending_copies(dashboard, hold):
    dashboard.forecast['holds'] = [hold]
    assert report(dashboard.client, 'warning')['Workload']['level'] == 'warning'


@pytest.mark.parametrize('holds', [[], ['unknown_size']])
def test_backlog_with_no_drain_estimate_is_unknown(dashboard, holds):
    dashboard.forecast.update(holds=holds, pending_files=3)
    assert report(dashboard.client, 'unknown')['Workload']['level'] == 'unknown'


def test_disk_with_unresolved_read_only_alert_is_not_healthy(dashboard):
    dashboard.media['alerts'] = [dict(code='read_only', roles=['camera'], evidence_current=False)]
    rows = report(dashboard.client, 'warning')
    assert rows['OS, TeslaCam, LightShow']['level'] == 'warning'


def test_pending_image_warns_and_explains_how_to_finish(dashboard):
    dashboard.checks[1] = ('pending', 2)
    row = report(dashboard.client, 'warning')['TeslaCam filesystem']
    assert row['level'] == 'warning'
    assert 'has not finished' in row['observation']
    assert 'While parked, switch to Network Sharing' in row['guidance']
