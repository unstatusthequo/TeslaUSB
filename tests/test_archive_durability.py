"""Interruptions on either side of archive completion and deletion."""
from contextlib import closing
import os
import sqlite3

import pytest

import config
from services import archive_queue as queue, archive_worker as worker, archive_watchdog as watchdog
from services import file_safety
from test_archive_worker import replay, _build_minimal_mp4


def test_index_survives_post_commit_cut(replay, monkeypatch):
    job = replay

    def cut(*args):
        raise SystemExit

    monkeypatch.setattr(worker, '_enqueue_indexed', cut)
    with pytest.raises(SystemExit):
        job.run()
    for _ in range(2):
        queue.recover_archive_claims(job.db)
        with closing(sqlite3.connect(job.db)) as conn:
            assert conn.execute('SELECT status FROM archive_queue').fetchone() == ('copied',)
            assert conn.execute('SELECT file_path FROM indexing_queue').fetchall() == [(str(job.dest),)]


def test_index_failure_rolls_back_completion(replay):
    job = replay
    with closing(sqlite3.connect(job.db)) as conn:
        conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON indexing_queue
            BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        assert job.run() == 'pending'
        assert job.dest.read_bytes() == job.src.read_bytes()
        conn.execute('DROP TRIGGER fail')
    queue.recover_archive_claims(job.db)
    assert job.run() == 'copied'


def test_repair_after_lost_name(replay):
    job = replay
    assert job.run() == 'copied'
    job.dest.unlink()
    for _ in range(2):
        queue.recover_archive_claims(job.db)
    assert job.run() == 'copied'
    assert job.dest.read_bytes() == job.src.read_bytes()
    assert job.claim() is None


@pytest.mark.parametrize('action', ['changed', 'manual', 'retention', 'folder'])
@pytest.mark.usefixtures("synchronized_clock")
def test_no_repair_for_new_identity_or_intentional_removal(replay, monkeypatch, action):
    job = replay
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', job.db)
    monkeypatch.setattr(config, 'ARCHIVE_DIR', job.root)
    assert job.run() == 'copied'
    if action == 'changed':
        job.dest.unlink()
        old = job.src.stat()
        job.src.unlink()
        job.src.write_bytes(_build_minimal_mp4(b'BBBB'))
        os.utime(job.src, ns=(old.st_mtime_ns,) * 2)
    elif action == 'manual':
        assert file_safety.safe_delete_archive_video(str(job.dest)).bytes_freed
    elif action == 'folder':
        assert file_safety.safe_rmtree(str(job.dest.parent))
    else:
        monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
        assert watchdog._run_retention_prune(job.root, job.db, 30)['deleted_count'] == 1
    for _ in range(2):
        queue.recover_archive_claims(job.db)
        assert not queue.enqueue_for_archive(str(job.src), db_path=job.db)
        assert job.claim() is None
        assert not job.dest.exists()


@pytest.mark.parametrize('jump', [-90 * 86400, 90 * 86400])
@pytest.mark.usefixtures("synchronized_clock")
def test_clock_change_stops_age_pruning(replay, monkeypatch, jump):
    job = replay
    assert job.run() == 'copied'
    monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
    walk = watchdog._iter_archive_mp4_files
    now = watchdog.time.time()

    def shifted(root):
        yield from walk(root)
        monkeypatch.setattr(watchdog.time, 'time', lambda: now + jump)

    monkeypatch.setattr(watchdog, '_iter_archive_mp4_files', shifted)
    summary = watchdog._run_retention_prune(job.root, job.db, 30)
    assert summary['deleted_count'] == 0
    assert summary['status'] == 'clock_changed'
    assert job.dest.exists()


def test_unverified_boot_defers_age_pruning(replay, tmp_path, monkeypatch):
    from helpers import session

    job = replay
    assert job.run() == 'copied'
    monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
    monkeypatch.setattr(session, 'SYNCED', tmp_path / 'no-sync')
    monkeypatch.setattr(session, 'status', lambda: dict(observed_at=1000, time_confidence='unverified'))
    assert watchdog._run_retention_prune(job.root, job.db, 30)['deleted_count'] == 0
    assert job.dest.exists()


def test_incomplete_clip_reaches_cap_across_restarts(replay, monkeypatch):
    job = replay
    monkeypatch.setattr(worker, '_MOOV_DEFER_CAP', 1)
    neighbor = job.src.with_name('other.mp4')
    neighbor.write_bytes(_build_minimal_mp4())
    os.utime(neighbor, (1650000000, 1650000000))
    assert queue.enqueue_for_archive(str(neighbor), db_path=job.db)

    def incomplete(*args, **kwargs):
        raise worker._CopyMoovIncomplete('not complete')

    for turn in range(6):
        queue.recover_archive_claims(job.db)
        row = job.claim()
        assert row['source_path'] == str(job.src)
        with monkeypatch.context() as fault:
            fault.setattr(worker, '_atomic_copy', incomplete)
            assert job.run(row) == ('dead_letter' if turn == 5 else 'pending')
        if turn == 0:
            other = job.claim(exclude=(str(job.src),))
            assert other['source_path'] == str(neighbor)
            assert job.run(other) == 'copied'
    assert job.claim() is None


def test_unknown_clock_keeps_old_clip(replay, tmp_path, monkeypatch):
    from helpers import session

    assert replay.run() == 'copied'
    monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
    monkeypatch.setattr(session, 'RECORD', tmp_path / 'missing')
    monkeypatch.setattr(session, 'SYNCED', tmp_path / 'not-synced')
    summary = watchdog._run_retention_prune(replay.root, replay.db, 30)
    assert summary['deleted_count'] == 0
    assert replay.dest.exists()


def test_prior_index_claim_cannot_consume_new_archive(replay):
    from services import indexing_queue_service as index

    index.enqueue_for_indexing(replay.db, str(replay.src))
    old = index.claim_next_queue_item(replay.db, 'old')
    assert old and old['file_path'] == str(replay.src)
    assert replay.run() == 'copied'
    assert not index.complete_queue_item(replay.db, old['canonical_key'],
                                         claimed_by='old', claimed_at=old['claimed_at'])
    new = index.claim_next_queue_item(replay.db, 'new')
    assert new['file_path'] == str(replay.dest)


def test_disk_pause_ignores_clock_changes(replay, monkeypatch):
    monkeypatch.setattr(worker, '_check_disk_space_guard', lambda *args: 'critical')
    monkeypatch.setattr(worker, '_disk_space_pause_until', 0)
    monkeypatch.setattr(worker, '_resolve_disk_space_pause_seconds', lambda: 300)
    monkeypatch.setattr(worker.time, 'monotonic', lambda: 1000)
    replay.run()
    monkeypatch.setattr(worker.time, 'time', lambda: 10**10 + 500)
    assert worker.get_disk_pause_state()['is_paused_now']
    monkeypatch.setattr(worker.time, 'time', lambda: 10**10 - 500)
    monkeypatch.setattr(worker.time, 'monotonic', lambda: 1301)
    assert not worker.get_disk_pause_state()['is_paused_now']


@pytest.mark.parametrize('failure', ['none', 'reader', 'interruption'])
def test_usb_migration_cannot_shorten_archive_retention(replay, tmp_path, monkeypatch,
                                                        synchronized_clock, failure):
    import json
    import subprocess
    import time
    from services import cleanup_service

    path = tmp_path / 'config.yaml'
    path.write_text("cleanup: {default_retention_days: 180}\ncloud_archive: {provider: ''}\n")
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    assert replay.run() == 'copied'
    stamp = time.time() - 40 * 86400
    os.utime(replay.dest, (stamp, stamp))

    def prune():
        days = watchdog._resolve_retention_days()
        return watchdog._run_retention_prune(replay.root, replay.db, days)['deleted_count']

    assert prune() == 0
    source = tmp_path / 'cleanup_config.json'
    source.write_text(json.dumps({
        'ArchivedClips': {'enabled': False, 'age_based': {'enabled': False, 'days': 1}},
        'RecentClips': {'enabled': True, 'age_based': {'enabled': True, 'days': 7}},
    }))
    with monkeypatch.context() as patch:
        if failure == 'reader':
            patch.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, b'{}'))
        if failure == 'interruption':
            def cut(*args):
                raise SystemExit
            patch.setattr(cleanup_service, '_retire_legacy', cut)
            with pytest.raises(SystemExit):
                cleanup_service.migrate_legacy_cleanup_config(str(tmp_path))
        else:
            result = cleanup_service.migrate_legacy_cleanup_config(str(tmp_path))
            assert result['migrated'] == (failure == 'none')
    assert prune() == 0
    assert replay.dest.exists()
    cleanup_service.migrate_legacy_cleanup_config(str(tmp_path))
    assert prune() == 0
    assert 'ArchivedClips' not in path.read_text()
    path.write_text("cleanup: {policies: {ArchivedClips: {enabled: true, retention_days: 1}}}\n"
                    "cloud_archive: {provider: ''}\n")
    assert prune() == 1
    assert not replay.dest.exists()


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('enabled', [False, None, 'false', 1, True])
def test_archive_override_requires_explicit_enable(tmp_path, monkeypatch, cached, enabled):
    import yaml

    path = tmp_path / 'config.yaml'
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    policies = {'ArchivedClips': {'enabled': enabled, 'retention_days': 1}}
    if cached:
        monkeypatch.setattr(config, 'CLEANUP_POLICIES', policies)
        monkeypatch.setattr(config, 'CLEANUP_DEFAULT_RETENTION_DAYS', 180)
    else:
        path.write_text(yaml.safe_dump({'cleanup': {'policies': policies, 'default_retention_days': 180}}))
    assert watchdog._resolve_retention_days() == (1 if enabled is True else 180)


def test_live_reset_does_not_revive_cached_archive_override(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    path.write_text("cleanup: {policies: {ArchivedClips: {enabled: false, retention_days: 1}}}\n")
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    monkeypatch.setattr(config, 'CLEANUP_POLICIES', {'ArchivedClips': {'enabled': True, 'retention_days': 1}})
    assert watchdog._resolve_retention_days() == 30


def test_preserve_explicit_quoted_archive_period(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    path.write_text("cleanup: {policies: {ArchivedClips: {enabled: true, retention_days: '180'}}}\n")
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    assert watchdog._resolve_retention_days() == 180


def test_ambiguous_live_archive_switch_cannot_reactivate_cache(replay, tmp_path, monkeypatch, synchronized_clock):
    path = tmp_path / 'config.yaml'
    path.write_text("cleanup: {policies: {ArchivedClips: {enabled: false, enabled: true, retention_days: 1}}}\n"
                    "cloud_archive: {provider: ''}\n")
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    monkeypatch.setattr(config, 'CLEANUP_POLICIES', {'ArchivedClips': {'enabled': True, 'retention_days': 1}})
    assert replay.run() == 'copied'
    monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
    result = watchdog._run_retention_prune(replay.root, replay.db, watchdog._resolve_retention_days())
    assert result['deleted_count'] == 0
    assert result['status'] == 'settings_unverified'
    assert replay.dest.exists()


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('enabled,period,default,expected', [
    (True, 180.0, 30, 180),
    (True, 30.0, 180, 30),
    ('true', 180, 30, 180),
    ('true', 30, 180, 180),
    ('yes', '180', 30, 180),
    (1, 180, 30, 180),
    (False, 180, 30, 30),
    ('false', 30, 180, 180),
    (True, 180.5, 30, 0),
    (True, 'invalid', 30, 0),
])
def test_archive_period_matches_display_and_protects_clips(
        replay, tmp_path, monkeypatch, synchronized_clock, cached, enabled, period, default, expected):
    import time
    import yaml
    from blueprints.storage_retention import _resolve_cleanup_block

    monkeypatch.setattr(watchdog, '_resolve_delete_unsynced', lambda: True)
    assert replay.run() == 'copied'
    stamp = time.time() - 40 * 86400
    os.utime(replay.dest, (stamp, stamp))

    path = tmp_path / 'config.yaml'
    row = {'enabled': enabled, 'retention_days': period}
    cleanup = {'default_retention_days': default, 'policies': {'ArchivedClips': row}}
    cfg = {'cleanup': cleanup, 'cloud_archive': {'provider': ''}}
    monkeypatch.setattr(config, 'CONFIG_YAML', str(path))
    if cached:
        monkeypatch.setattr(config, 'CLEANUP_POLICIES', cleanup['policies'])
        monkeypatch.setattr(config, 'CLEANUP_DEFAULT_RETENTION_DAYS', default)
    else:
        path.write_text(yaml.safe_dump(cfg))

    days = watchdog._resolve_retention_days()
    result = watchdog._run_retention_prune(replay.root, replay.db, days)
    assert replay.dest.exists() == (expected != 30)
    assert days == expected
    assert result['deleted_count'] == int(expected == 30)
    if not expected:
        assert result['status'] == 'settings_unverified'
    else:
        displayed = _resolve_cleanup_block(cfg)['policies']['ArchivedClips']
        assert (displayed['retention_days'] if displayed['enabled'] else default) == expected
