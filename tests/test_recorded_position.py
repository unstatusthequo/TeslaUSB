import math
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from werkzeug.test import Client

from services.sei_parser import SeiMessage, SeiSidecar
from services.status_service import StatusService


URL = '/v1/position'
NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
POINT = (12.34567, -45.67891)


def clip(seconds_ago=62, point=POINT):
    frame = SeiMessage(
        frame_index=1, timestamp_ms=2000, latitude_deg=point[0], longitude_deg=point[1],
        heading_deg=0, vehicle_speed_mps=0, linear_acceleration_x=0, linear_acceleration_y=0,
        linear_acceleration_z=0, steering_wheel_angle=0, accelerator_pedal_position=0,
        brake_applied=False, gear_state='PARK', autopilot_state='NONE', blinker_on_left=False,
        blinker_on_right=False, frame_seq_no=1, video_path='/private/parked.mp4',
    )
    return SeiSidecar(1, 1, 1, 0, NOW - timedelta(seconds=seconds_ago), [frame], 100, 0)


def pair(owner, scope='location'):
    handle, token = owner.pair(scope=scope, ttl_seconds=3600)
    return handle, {'Authorization': f'Bearer {token}'}


def test_sharing_rejects_invalid_zone_and_hidden_fix():
    from services.recorded_position import shareable_position, validated_zones

    with pytest.raises(ValueError):
        validated_zones([(10, 20, 0)])
    assert not shareable_position(10, 20, validated_zones([(10, 20, 50)]))


def test_position_has_separate_permission_and_is_off_by_default():
    owner = StatusService(wall_clock=Mock(return_value=NOW.timestamp()))
    client = Client(owner.app)
    assert client.get(URL).status_code == 401
    _, headers = pair(owner)
    owner.position.publish(clip())
    response = client.get(URL, headers=headers)
    assert response.status_code == 503
    assert response.json == {'error': 'unavailable'}
    assert response.cache_control.no_store
    owner.position.enable(retention_seconds=900)
    assert client.get(URL, headers=headers).status_code == 503
    assert client.get('/v1/status', headers=headers).status_code == 403
    for scope in ('status', 'media', 'admin'):
        _, wrong = pair(owner, scope)
        assert client.get(URL, headers=wrong).status_code == 403


@pytest.fixture
def service():
    clock = Mock(return_value=100)
    wall = Mock(return_value=NOW.timestamp())
    owner = StatusService(clock=clock, wall_clock=wall)
    handle, headers = pair(owner)
    client = Client(owner.app)
    owner.position.enable(retention_seconds=900)
    yield owner, client, headers, clock, wall, handle
    owner.position.disable()


def test_parked_clip_ages_from_frame_time_across_polls_and_replay(service):
    owner, client, headers, clock, wall, _ = service
    sample = clip()
    owner.position.publish(sample)
    sample.messages[0].latitude_deg = 88
    result = client.get(URL, headers=headers)
    assert result.cache_control.no_store
    assert result.json == dict(
        version=1, source='clip_sei', state='recorded', live=False,
        recorded_at='2026-01-01T11:59:00+00:00', observed_at=NOW.isoformat(),
        age_seconds=60, latitude=POINT[0], longitude=POINT[1],
    )
    clock.return_value += 240
    wall.return_value += 240
    owner.position.publish(clip())
    owner.position.publish(clip(120))
    stale = client.get(URL, headers=headers)
    assert stale.json == dict(result.json, state='stale', age_seconds=300)
    text = client.get(URL, headers=dict(headers, Accept='text/plain'))
    assert text.mimetype == 'text/plain' and text.cache_control.no_store
    for field in ('Recorded position', 'not live', 'clip SEI', 'stale', '300 s',
                  result.json['recorded_at'], result.json['observed_at'], str(POINT[0])):
        assert field in text.text
    clock.return_value += 600
    assert client.get(URL, headers=headers).status_code == 503
    owner.position.publish(clip())
    assert client.get(URL, headers=headers).status_code == 503


def test_new_observation_of_old_clip_is_already_stale(service):
    owner, client, headers, *_ = service
    owner.position.publish(clip(602))
    result = client.get(URL, headers=headers)
    assert result.json['state'] == 'stale'
    assert result.json['age_seconds'] == 600
    assert result.json['live'] is False
    owner.position.purge()
    owner.position.publish(clip(602))
    assert client.get(URL, headers=headers).status_code == 503


def test_only_new_recordings_after_pause_or_disable(service):
    owner, client, headers, clock, wall, _ = service
    owner.position.publish(clip())
    assert client.get(URL, headers=headers).status_code == 200
    owner.position.pause()
    assert client.get(URL, headers=headers).status_code == 503
    wall.return_value += 60
    clock.return_value += 60
    owner.position.publish(clip(-10))
    owner.position.resume()
    owner.position.publish(clip(-10))
    assert client.get(URL, headers=headers).status_code == 503
    wall.return_value += 60
    clock.return_value += 60
    owner.position.publish(clip(-70))
    assert client.get(URL, headers=headers).status_code == 200
    owner.position.disable()
    owner.position.resume()
    owner.position.publish(clip(-90))
    assert client.get(URL, headers=headers).status_code == 503
    wall.return_value += 60
    owner.position.enable(retention_seconds=900)
    owner.position.publish(clip(-145))
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize('point,zone', [
    (POINT, (*POINT, 100)),
    (POINT, (12.34568, -45.67891, 100)),
    ((1, 179.9999), (1, -179.9999, 100)),
    ((90, 90), (90, -90, 100)),
    ((10 + math.degrees(100 / 6_371_000), 1), (10, 1, 100)),
    ((10.00226, 20), (10, 20, 250)),
    ((0.00902, 20), (0, 20, 1000)),
])
def test_private_zone_suppresses_entire_sample_and_old_cache(service, point, zone, caplog):
    owner, client, headers, *_ = service
    zones = [zone]
    owner.position.enable(retention_seconds=900, private_zones=zones)
    zones.clear()
    owner.position.publish(clip(120, (10, 10)))
    assert client.get(URL, headers=headers).status_code == 200
    sample = clip(point=point)
    sample.messages.append(clip(point=(10, 10)).messages[0])
    sample.messages[1].timestamp_ms = 100
    owner.position.publish(sample)
    owner.position.publish(clip(120, (10, 10)))
    for accept in ('application/json', 'text/plain'):
        result = client.get(URL, headers=dict(headers, Accept=accept))
        assert result.status_code == 503
        assert result.json == {'error': 'unavailable'}
        assert result.cache_control.no_store
        assert 'parked.mp4' not in str(result.headers) + caplog.text
    assert str(point[0]) not in caplog.text
    owner.publish({'location': sample}, {})
    _, status = pair(owner, 'status')
    assert 'latitude' not in client.get('/v1/status', headers=status).text


@pytest.mark.parametrize('point', [(0, 0), (91, 1), (1, -181), (float('nan'), 0),
                                   (0, float('inf')), (False, 2), ('12', 1)])
def test_invalid_or_missing_gps_clears_position(service, point):
    owner, client, headers, *_ = service
    owner.position.publish(clip(120))
    owner.position.publish(clip(point=point))
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize('invalid', ['none', 'empty', 'naive', 'no_start', 'future',
                                     'expired', 'bad_offset', 'huge_offset'])
def test_unusable_telemetry_never_publishes(service, invalid):
    owner, client, headers, *_ = service
    sample = clip()
    if invalid == 'none':
        sample = None
    elif invalid == 'empty':
        sample.messages.clear()
    elif invalid == 'naive':
        sample.mvhd_creation_time_utc = NOW.replace(tzinfo=None)
    elif invalid == 'no_start':
        sample.mvhd_creation_time_utc = None
    elif invalid == 'future':
        sample = clip(1)
    elif invalid == 'expired':
        sample = clip(902)
    elif invalid == 'bad_offset':
        sample.messages[0].timestamp_ms = -1
    else:
        sample.messages[0].timestamp_ms = 10**1000
    owner.position.publish(sample)
    assert client.get(URL, headers=headers).status_code == 503


def test_permission_rechecks_on_every_read(service):
    owner, client, headers, clock, _, handle = service
    owner.position.publish(clip())
    for method in ('HEAD', 'POST', 'DELETE', 'OPTIONS'):
        assert client.open(URL, method=method, headers=headers).status_code == 405
    assert client.get(URL + '?token=x', headers=headers).status_code == 400
    for scope in ('admin', 'media', 'status'):
        _, wrong = pair(owner, scope)
        assert client.get(URL, headers=dict(wrong, Accept='text/plain')).status_code == 403
    owner.revoke(handle)
    assert client.get(URL, headers=headers).status_code == 401
    _, second = pair(owner)
    clock.return_value += 3600
    assert client.get(URL, headers=second).status_code == 401


def test_a_wall_clock_correction_cannot_make_a_stale_fix_recent(service):
    owner, client, headers, _, wall, _ = service
    owner.position.publish(clip())
    wall.return_value += 300
    assert client.get(URL, headers=headers).json['state'] == 'stale'
    wall.return_value -= 300
    assert client.get(URL, headers=headers).status_code == 503
    owner.position.publish(clip())
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize('same_clip', [True, False])
def test_conflicting_fixes_at_one_time_are_unavailable(service, same_clip):
    owner, client, headers, *_ = service
    owner.position.enable(retention_seconds=300, private_zones=[(*POINT, 100)])
    public = clip(point=(1, 2))
    private = clip()
    if same_clip:
        public.messages.extend(private.messages)
        owner.position.publish(public)
    else:
        owner.position.publish(public)
        owner.position.publish(private)
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize('policy', [
    dict(retention_seconds=True), dict(retention_seconds=0), dict(retention_seconds=86401),
    dict(retention_seconds=60, private_zones=[(0, 200, 10)]),
    dict(retention_seconds=60, private_zones=[(1, 2, float('nan'))]),
    dict(retention_seconds=60, private_zones=[(1, 2, 0)]),
])
def test_invalid_policy_fails_closed(service, policy):
    owner, client, headers, *_ = service
    owner.position.publish(clip())
    with pytest.raises(ValueError):
        owner.position.enable(**policy)
    owner.position.publish(clip(30))
    assert client.get(URL, headers=headers).status_code == 503


def test_idle_expiry_removes_the_only_cached_fix(service):
    owner, client, headers, *_ = service
    owner.position.enable(retention_seconds=1)
    owner.position.publish(clip(2))
    assert client.get(URL, headers=headers).status_code == 200
    timer = owner.position._timer
    timer.join(timeout=3)
    assert not timer.is_alive()
    assert owner.position._fix is None
    assert client.get(URL, headers=headers).status_code == 503


@contextmanager
def no_io(monkeypatch):
    blocked = Mock(side_effect=AssertionError('unexpected I/O'))
    with monkeypatch.context() as guard:
        for hook in ('builtins.open', 'io.open', 'os.open', 'os.scandir', 'sqlite3.connect',
                     'subprocess.Popen', 'threading.Thread.start', 'socket.socket',
                     'services.sei_parser.read_sei_sidecar'):
            guard.setattr(hook, blocked)
        yield
    blocked.assert_not_called()


def test_no_data_access_during_disabled_publish_or_polls(service, monkeypatch):
    owner, client, headers, *_ = service
    owner.position.disable()
    with no_io(monkeypatch):
        owner.position.publish(clip())
        owner.position.enable(retention_seconds=600)
        for _ in range(10):
            assert client.get(URL, headers=headers).status_code == 503


def test_readers_cannot_restore_a_fix_after_a_zone_change(service):
    owner, client, headers, *_ = service
    owner.position.publish(clip())
    assert client.get(URL, headers=headers).status_code == 200
    owner.position.enable(retention_seconds=600, private_zones=[(*POINT, 100)])
    owner.position.publish(clip())
    owner.position.publish(clip(30))
    for _ in range(10):
        assert client.get(URL, headers=headers).json == {'error': 'unavailable'}
    owner.position.publish(clip(15, (1, 2)))
    assert client.get(URL, headers=headers).json['latitude'] == 1


def test_polls_never_open_media_start_jobs_or_contact_a_service(service, monkeypatch):
    owner, client, headers, *_ = service
    owner.position.publish(clip())
    with no_io(monkeypatch):
        for _ in range(10):
            assert client.get(URL, headers=headers).json['age_seconds'] == 60
            assert client.get(URL).status_code == 401
