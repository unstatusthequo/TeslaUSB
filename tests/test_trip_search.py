"""Offline diary with synthetic indexed recordings only."""

import json
import os
import sqlite3
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.mapping_migrations import _SCHEMA_SQL
from services.status_service import StatusService

NOW = datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc)
START = NOW - timedelta(hours=2)
STAMP = '2026-11-01_01-30-00'


@pytest.fixture
def library(tmp_path):
    archive = tmp_path / 'ArchivedClips'
    archive.mkdir()
    database = tmp_path / 'geodata.db'
    with sqlite3.connect(database) as db:
        db.executescript(_SCHEMA_SQL)
    return archive, database


def camera(path, start):
    seconds = int(start.timestamp()) + 2082844800
    path.write_bytes(struct.pack('>I4sI4sIII', 28, b'moov', 20, b'mvhd', 0, seconds, seconds))


def recording(library, start=START, stamp=STAMP, folder='RecentClips', trip=1,
              gear='PARK', speed=0, points=((12, 179), (12, -179))):
    archive, database = library
    directory = archive / folder
    directory.mkdir(parents=True, exist_ok=True)
    front = directory / f'{stamp}-front.mp4'
    camera(front, start)
    camera(directory / f'{stamp}-back.mp4', start)
    os.utime(front, (1_700_000_000, 1_700_000_000))
    stat = front.stat()
    messages = []
    relative = 'ArchivedClips/' + front.name
    with sqlite3.connect(database) as db:
        db.execute('INSERT OR IGNORE INTO trips(id,start_time) VALUES (?,?)', (trip, stamp))
        db.execute('INSERT INTO indexed_files(file_path,file_size,file_mtime) VALUES (?,?,?)',
                   (str(front), stat.st_size, stat.st_mtime))
        for i, (lat, lon) in enumerate(points):
            messages.append(dict(frame_index=i, timestamp_ms=i * 59000, latitude_deg=lat,
                                 longitude_deg=lon, heading_deg=0, vehicle_speed_mps=speed,
                                 linear_acceleration_x=0, linear_acceleration_y=0, linear_acceleration_z=0,
                                 steering_wheel_angle=0, accelerator_pedal_position=0, brake_applied=False,
                                 gear_state=gear, autopilot_state='NONE', blinker_on_left=False,
                                 blinker_on_right=False, frame_seq_no=i))
            db.execute('INSERT INTO waypoints(trip_id,timestamp,lat,lon,video_path,frame_offset) '
                       'VALUES (?,?,?,?,?,?)', (trip, stamp, lat, lon, relative, i))
        db.execute("INSERT INTO detected_events(trip_id,timestamp,event_type,video_path,frame_offset) "
                   "VALUES (?,?,'harsh_brake',?,1)", (trip, stamp, relative))
    Path(str(front) + '.sei.json').write_text(json.dumps(dict(
        schema_version=1, sample_rate=30, sei_count=len(points), no_gps_count=0,
        video_size_bytes=stat.st_size, video_mtime_unix=stat.st_mtime,
        mvhd_creation_time_utc=start.isoformat(), messages=messages)))
    return front


def test_diary_is_opt_in(library):
    recording(library)
    owner = StatusService(wall_clock=lambda: NOW.timestamp())
    location = owner.pair(scope='location', ttl_seconds=900)[1]
    media = owner.pair(scope='media', ttl_seconds=900)[1]
    with pytest.raises(PermissionError):
        owner.search_trips(location, media, vehicle='A')


@pytest.fixture
def diary(library):
    from services.trip_search import TripSource

    clock = Mock(return_value=0)
    wall = Mock(return_value=NOW.timestamp())
    owner = StatusService(clock, wall_clock=wall, trip_source=TripSource('A', *library))
    owner.position.enable(retention_seconds=86400)
    handle, location = owner.pair(scope='location', ttl_seconds=900)
    _, media = owner.pair(scope='media', ttl_seconds=900)
    return owner, location, media, handle, clock, wall


def test_frame_filters_and_camera_selection(library, diary):
    front = recording(library, folder=f'SentryClips/{STAMP}')
    camera(front.with_name(f'{STAMP}-left_pillar.mp4'), START + timedelta(hours=1))
    owner, location, media, *_ = diary
    search = lambda **kw: owner.search_trips(location, media, vehicle='A', **kw)
    assert not search(day='2026-11-01', zone='America/Los_Angeles')
    assert not search(event='saved')
    assert not search(event='harsh_brake', bounds=(10, 170, 15, 180))
    assert search(event='sentry')
    sessions = search(day='2026-10-31', zone='America/Los_Angeles',
                      event='harsh_brake', bounds=(10, 170, 15, -170))
    window, = sessions[0].windows
    assert window.start == START
    assert window.seek == 59
    assert window.cameras == ('front', 'back')
    assert window.paths == (f'archive/SentryClips/{STAMP}/{STAMP}-front.mp4',
                            f'archive/SentryClips/{STAMP}/{STAMP}-back.mp4')
    with pytest.raises(PermissionError):
        owner.search_trips(location, media, vehicle='B')


@pytest.mark.parametrize('change', ['pause', 'purge', 'disable', 'revoke', 'expire', 'delete',
                                    'remove', 'replace', 'rollback', 'zone'])
def test_previous_match_is_unusable_after_change(library, diary, change, monkeypatch):
    from services.trip_search import review

    front = recording(library)
    owner, location, media, handle, clock, wall = diary

    def choose(_):
        if change == 'pause':
            owner.position.pause()
        elif change == 'purge':
            owner.position.purge()
        elif change == 'disable':
            owner.position.disable()
        elif change == 'revoke':
            owner.revoke(handle)
        elif change == 'expire':
            clock.return_value += 900
        elif change == 'delete':
            with sqlite3.connect(library[1]) as db:
                db.execute('DELETE FROM trips')
        elif change == 'remove':
            front.unlink()
        elif change == 'replace':
            front.with_name(f'{STAMP}-back.mp4').write_bytes(b'other')
        elif change == 'rollback':
            wall.return_value -= 1
        elif change == 'zone':
            owner.position.enable(retention_seconds=86400, private_zones=[(12, -179, 50)])
        return '1 front'

    monkeypatch.setattr('builtins.input', choose)
    monkeypatch.setattr('subprocess.run', lambda *args, **kw: pytest.fail('stale playback'))
    with pytest.raises(PermissionError):
        review(owner, location, media, vehicle='A')


def test_wrong_scope_other_vehicle_and_pause(library, diary):
    from services.trip_search import TripSource

    recording(library)
    owner, location, media, *_ = diary
    other = StatusService(trip_source=TripSource('B', *library), wall_clock=lambda: NOW.timestamp())
    other.position.enable(retention_seconds=86400)
    for scope in ('media', 'admin', 'status'):
        _, wrong = owner.pair(scope=scope, ttl_seconds=60)
        with pytest.raises(PermissionError):
            owner.search_trips(wrong, media, vehicle='A')
    with pytest.raises(PermissionError):
        owner.search_trips(location, location, vehicle='A')
    with pytest.raises(PermissionError):
        other.search_trips(location, media, vehicle='B')
    owner.position.pause()
    owner.position.resume()
    assert not owner.search_trips(location, media, vehicle='A')


def test_private_sample_outside_query_hides_whole_window(library, diary):
    recording(library)
    owner, location, media, *_ = diary
    owner.position.enable(retention_seconds=86400, private_zones=[(12, -179, 50)])
    assert not owner.search_trips(location, media, vehicle='A', bounds=(11, 178, 13, 180))


def test_clock_age_cannot_be_refreshed_by_polling(library, diary):
    recording(library)
    owner, location, media, _, clock, wall = diary
    owner.position.enable(retention_seconds=7201)
    assert owner.search_trips(location, media, vehicle='A')
    clock.return_value += 1
    assert not owner.search_trips(location, media, vehicle='A')
    wall.return_value -= 30
    owner.position.enable(retention_seconds=86400)
    assert not owner.search_trips(location, media, vehicle='A')
    wall.return_value += 60
    assert not owner.search_trips(location, media, vehicle='A')


def test_group_parking_show_gap_and_dst_fold(library, diary, monkeypatch, capsys):
    from services.trip_search import review

    recording(library)
    recording(library, START + timedelta(minutes=1), '2026-11-01_01-31-00')
    recording(library, START + timedelta(hours=1), '2026-11-01_01-29-59', gear='DRIVE')
    owner, location, media, *_ = diary
    sessions = owner.search_trips(location, media, vehicle='A')
    assert [(row.state, len(row.windows)) for row in sessions] == [
        ('Park reported (unconfirmed)', 2), ('Gap in matches', 0), ('Inferred stop', 1)]
    assert sessions[1].start == START + timedelta(seconds=119)
    assert sessions[1].end == START + timedelta(hours=1)
    monkeypatch.setattr('builtins.input', lambda _: '')
    review(owner, location, media, vehicle='A', zone='America/New_York')
    output = capsys.readouterr().out
    assert '01:30:00-04:00' in output and '01:30:00-05:00' in output
    assert location not in output and media not in output


def test_ambiguous_archived_name_is_not_a_link(library, diary):
    recording(library)
    recording(library, folder=f'SavedClips/{STAMP}')
    owner, location, media, *_ = diary
    assert not owner.search_trips(location, media, vehicle='A')


@pytest.mark.parametrize('point', [(0, 0), (91, 0), (1, float('inf'))])
def test_bad_gps_blocks_the_clip(library, diary, point):
    recording(library, points=[(1, 2), point])
    owner, location, media, *_ = diary
    assert not owner.search_trips(location, media, vehicle='A')


def test_only_independent_confirmation_can_mark_parked(library):
    from services.trip_search import TripSource

    recording(library)
    confirmed = Mock(return_value=True)
    source = TripSource('A', *library, confirmed_park=confirmed)
    owner = StatusService(wall_clock=lambda: NOW.timestamp(), trip_source=source)
    owner.position.enable(retention_seconds=86400)
    _, location = owner.pair(scope='location', ttl_seconds=60)
    _, media = owner.pair(scope='media', ttl_seconds=60)
    assert owner.search_trips(location, media, vehicle='A')[0].state == 'Confirmed parking'
    confirmed.assert_called_once_with(1, START, START + timedelta(seconds=59))


def test_plan_only_the_matched_minute(library, diary, monkeypatch, capsys):
    import config
    from services.trip_search import review

    recording(library)
    recording(library, START + timedelta(minutes=1), '2026-11-01_01-31-00')
    owner, location, media, *_ = diary
    monkeypatch.setattr('builtins.input', lambda _: '2 plan')
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(library[0]))
    review(owner, location, media, vehicle='A')
    assert capsys.readouterr().out.splitlines()[-1] == (
        'sudo python3 scripts/web/incident.py plan archive/RecentClips/2026-11-01_01-31-00-front.mp4 '
        'archive/RecentClips/2026-11-01_01-31-00-back.mp4')


def test_seek_matched_frame_in_pinned_camera(library, diary, monkeypatch):
    from services.trip_search import review

    front = recording(library)
    back = front.with_name(f'{STAMP}-back.mp4')
    owner, location, media, *_ = diary
    monkeypatch.setattr('builtins.input', lambda _: '1 back')
    opened = []

    def play(args, *, pass_fds, check):
        assert check and args[0] == 'ffplay'
        assert args[-3:] == ['-ss', '59.0', f'/proc/self/fd/{pass_fds[0]}']
        opened.append(os.fstat(pass_fds[0]).st_ino)

    monkeypatch.setattr('subprocess.run', play)
    review(owner, location, media, vehicle='A', event='harsh_brake')
    assert opened == [back.stat().st_ino]


def test_disabled_with_bound_source_and_retention(library, diary):
    recording(library)
    owner, location, media, *_ = diary
    owner.position.disable()
    with pytest.raises(PermissionError):
        owner.search_trips(location, media, vehicle='A')
    owner.position.enable(retention_seconds=86400)
    assert not owner.search_trips(location, media, vehicle='A')


@pytest.mark.parametrize('bounds', [(0, 0, -1, 0), (1, 0, 91, 1), (1, 1, 1, float('nan'))])
def test_invalid_rectangle(library, diary, bounds):
    owner, location, media, *_ = diary
    with pytest.raises(ValueError):
        owner.search_trips(location, media, vehicle='A', bounds=bounds)


def test_real_indexer_produces_a_searchable_recording(library, diary, monkeypatch):
    import config
    from services.mapping_service import index_single_file

    archive, database = library
    front = recording(library)
    with sqlite3.connect(database) as db:
        for table in ('waypoints', 'detected_events', 'indexed_files', 'trips'):
            db.execute(f'DELETE FROM {table}')
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(archive))
    result = index_single_file(str(front), str(database), str(archive.parent))
    assert result.waypoints == 2, result
    owner, location, media, *_ = diary
    assert owner.search_trips(location, media, vehicle='A')[0].start == START


def test_private_secondary_telemetry_blocks_even_a_front_match(library, diary):
    front = recording(library)
    back = front.with_name(f'{STAMP}-back.mp4')
    payload = json.loads(Path(str(front) + '.sei.json').read_text())
    payload['video_mtime_unix'] = back.stat().st_mtime
    payload['messages'][0].update(latitude_deg=45, longitude_deg=13)
    Path(str(back) + '.sei.json').write_text(json.dumps(payload))
    owner, location, media, *_ = diary
    owner.position.enable(retention_seconds=86400, private_zones=[(45, 13, 100)])
    assert not owner.search_trips(location, media, vehicle='A')


def test_deleted_trip_cannot_reappear_from_sidecar_or_orphan(library, diary):
    recording(library)
    owner, location, media, *_ = diary
    assert owner.search_trips(location, media, vehicle='A')
    with sqlite3.connect(library[1]) as db:
        db.execute('DELETE FROM trips')
    assert not owner.search_trips(location, media, vehicle='A')
    with sqlite3.connect(library[1]) as db:
        assert db.execute('SELECT count(*) FROM indexed_files').fetchone() == (1,)


def test_wrong_archive_cannot_generate_plan(library, diary, monkeypatch):
    import config
    from services.trip_search import review

    recording(library)
    owner, location, media, *_ = diary
    monkeypatch.setattr('builtins.input', lambda _: '1 plan')
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(library[0] / 'other'))
    with pytest.raises(PermissionError):
        review(owner, location, media, vehicle='A')


def test_expiry_during_scan_suppresses_result(library, diary, monkeypatch):
    from services.trip_search import TripSource

    recording(library)
    owner, location, media, _, clock, _ = diary

    def expire(*args):
        clock.return_value += 901
        return True

    monkeypatch.setattr(owner, '_trip_source', TripSource('A', *library, confirmed_park=expire))
    with pytest.raises(PermissionError):
        owner.search_trips(location, media, vehicle='A')


def test_nested_recording_does_not_create_a_gap(library, diary):
    recording(library)
    recording(library, START + timedelta(seconds=10), '2026-11-01_01-30-10', points=[(12, 179)])
    recording(library, START + timedelta(minutes=1), '2026-11-01_01-31-00')
    owner, location, media, *_ = diary
    sessions = owner.search_trips(location, media, vehicle='A')
    assert all(row.state != 'Gap in matches' for row in sessions)
    assert sum(len(row.windows) for row in sessions) == 3


def test_event_outside_rectangle_is_not_a_label(library, diary):
    recording(library)
    owner, location, media, *_ = diary
    sessions = owner.search_trips(location, media, vehicle='A', bounds=(10, 170, 15, 180))
    assert sessions[0].windows[0].events == ('recent',)
