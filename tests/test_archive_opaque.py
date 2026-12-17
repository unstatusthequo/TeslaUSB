"""Automatic preservation exercises the real scan, both readers and the SD worker."""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import archive_producer, archive_queue, archive_watchdog, archive_worker
from services.mapping_service import _init_db

OPAQUE = bytes(range(256)) * 128
FTYP = b'\0\0\0\x10ftypisom\0\0\0\0'
MDAT = b'\0\0\0\x0cmdatdata'
MOOV = b'\0\0\0\x08moov'


@pytest.fixture
def archive(tmp_path, monkeypatch):
    for name in ('_stop_event', '_pause_event'):
        monkeypatch.setattr(archive_worker, name, threading.Event())
    monkeypatch.setattr('services.mapping_service._refresh_ro_mount', lambda _: None)
    db = str(tmp_path / 'test.db')
    _init_db(db).close()
    cam = tmp_path / 'TeslaCam'
    root = tmp_path / 'ArchivedClips'
    root.mkdir()

    def write(folder='SavedClips/event', data=OPAQUE, age=7200):
        clip = cam / folder / '2026-01-01_10-00-00-front.mp4'
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(data)
        old = time.time() - age
        os.utime(clip, (old, old))
        return clip

    def scan():
        return archive_producer._scan_once(str(cam), db)

    def process(pipeline=False, *, state=None, budget=0, pause=0.25):
        claim = (archive_worker._claim_via_pipeline_reader if pipeline
                 else archive_queue.claim_next_for_worker)
        row = claim('synthetic-worker', db_path=db)
        assert row is not None
        return archive_worker.process_one_claim(
            row, db, str(root), str(cam), chunk_size=8192, max_attempts=3,
            state=state or archive_worker._CopyState(), time_budget_seconds=budget, chunk_pause_seconds=pause,
        )

    def status():
        return archive_queue.list_queue(db_path=db)[0]

    return SimpleNamespace(db=db, cam=cam, root=root, write=write, scan=scan,
                           process=process, status=status)


@pytest.mark.parametrize('folder', ['SavedClips/event', 'SentryClips/event', 'RecentClips', 'EncryptedClips'])
@pytest.mark.parametrize('pipeline', [False, True])
def test_preserves_original_outside_playable_archive(archive, folder, pipeline, monkeypatch):
    source = archive.write(folder)
    monkeypatch.setattr(archive_producer, '_peek_clip_for_gps', lambda _: False)
    monkeypatch.setattr(archive_worker, '_clip_has_gps_signal', lambda _: False)
    monkeypatch.setattr(archive_worker, '_enqueue_indexed', lambda *_: pytest.fail('indexed'))
    monkeypatch.setattr(archive_worker, '_write_inline_sei_sidecar', lambda *_: pytest.fail('SEI'))
    assert archive.scan()['enqueued'] == 1
    assert archive.process(pipeline) == 'preserved'
    job = archive.status()
    assert job['status'] == 'preserved' and job['claimed_by'] is None
    output = Path(job['dest_path'])
    assert output.parent.parent == archive.root / '.opaque'
    assert output.read_bytes() == source.read_bytes() == OPAQUE
    assert not (archive.root / source.relative_to(archive.cam)).exists()
    assert not list(archive_watchdog._iter_archive_mp4_files(str(archive.root)))
    assert not archive_worker._verify_destination_complete(str(output))
    with sqlite3.connect(archive.db) as conn:
        assert conn.execute('SELECT stage, status, dest_path FROM pipeline_queue').fetchall() == [
            ('archive_done', 'preserved', str(output))]
    assert archive.scan()['enqueued'] == 0
    assert not any(archive_queue.recover_archive_claims(archive.db).values())
    source.unlink()
    assert output.read_bytes() == OPAQUE


@pytest.mark.parametrize('data', [b'', b'\0' * 4096, b'\0\0\0\x10fty', FTYP + MDAT, FTYP + MOOV,
                                  FTYP + MOOV + MDAT[:-2], MDAT + MOOV, MOOV + MDAT])
def test_incomplete_never_preserved(archive, data):
    source = archive.write(data=data)
    archive.scan()
    assert archive.process() == 'pending'
    assert archive.status()['attempts'] == 0
    assert not list(archive.root.rglob('*.clip'))
    assert not list(archive.root.rglob('*.mp4'))
    assert source.read_bytes() == data


@pytest.mark.parametrize('age', [-300, 0, 30])
def test_recent_age_gate_applies_even_when_metadata_matches(archive, age, monkeypatch):
    monkeypatch.setattr(archive_worker, '_clip_has_gps_signal', lambda _: True)
    source = archive.write('RecentClips', age=age)
    archive.scan()
    assert archive.process() == 'pending'
    assert not list(archive.root.rglob('*.clip'))
    source.write_bytes(FTYP + MDAT + MOOV)
    os.utime(source, (1000, 1000))
    assert archive.process() == 'copied'
    assert Path(archive.status()['dest_path']).read_bytes() == FTYP + MDAT + MOOV


def test_drift_requires_another_observation(archive):
    source = archive.write()
    archive.scan()
    source.write_bytes(OPAQUE + b'late bytes')
    os.utime(source, (1000, 1000))
    assert archive.process() == 'pending'
    assert not list(archive.root.rglob('*.clip'))
    assert archive.process(True) == 'preserved'
    assert Path(archive.status()['dest_path']).read_bytes() == source.read_bytes()


def test_low_space_then_recovery(archive, monkeypatch):
    archive.write()
    archive.scan()
    with monkeypatch.context() as patch:
        patch.setattr(archive_worker, '_check_disk_space_guard', lambda *_: 'insufficient')
        assert archive.process() == 'pending'
    assert not list(archive.root.rglob('*.clip'))
    assert archive.status()['attempts'] == 0
    assert archive.process() == 'preserved'


def test_interrupted_after_publish_revalidates_existing_snapshot(archive, monkeypatch):
    source = archive.write()
    archive.scan()
    with monkeypatch.context() as patch:
        def power_cut(*args, **kwargs):
            raise KeyboardInterrupt
        patch.setattr(archive_queue, 'complete_opaque', power_cut)
        with pytest.raises(KeyboardInterrupt):
            archive.process()
    [output] = archive.root.rglob('*.clip')
    inode = output.stat().st_ino
    monkeypatch.setattr(archive_worker, '_check_disk_space_guard',
                        lambda root, remaining: 'insufficient' if remaining else 'ok')
    assert archive_queue.recover_archive_claims(archive.db)['requeued'] == 1
    assert archive.process(True) == 'preserved'
    assert output.stat().st_ino == inode
    assert output.read_bytes() == source.read_bytes() == OPAQUE


def test_lost_claim_cannot_complete_or_release_another_worker(archive, monkeypatch):
    from services import archive_versions
    archive.write()
    archive.scan()
    preserve = archive_versions.preserve_opaque

    def reclaim(*args, **kwargs):
        result = preserve(*args, **kwargs)
        archive_queue.recover_archive_claims(archive.db)
        assert archive_queue.claim_next_for_worker('new-owner', db_path=archive.db)
        return result

    monkeypatch.setattr(archive_versions, 'preserve_opaque', reclaim)
    assert archive.process() == 'pending'
    assert archive.status()['claimed_by'] == 'new-owner'
    assert archive.status()['status'] == 'claimed'


@pytest.mark.parametrize('prior', ['dead_letter', 'skipped_stationary'])
def test_scan_recovers_opaque_sources_left_behind_by_old_worker(archive, prior):
    source = archive.write('RecentClips')
    archive.scan()
    row = archive_queue.claim_next_for_worker('previous', db_path=archive.db)
    if prior == 'dead_letter':
        archive_queue.mark_failed(row['id'], 'copy: moov-incomplete after 11 defers',
                                  max_attempts=1, db_path=archive.db)
    else:
        archive_queue.mark_skipped_stationary(row['id'], db_path=archive.db)
    assert archive.status()['status'] == prior
    assert archive.scan()['enqueued'] == 1
    assert archive.process(True) == 'preserved'
    assert Path(archive.status()['dest_path']).read_bytes() == source.read_bytes()


def test_new_version_after_snapshot_keeps_both_originals(archive):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    first = Path(archive.status()['dest_path'])
    source.write_bytes(OPAQUE + b'more')
    os.utime(source, (1000, 1000))
    assert archive.scan()['enqueued'] == 1
    assert archive.process(True) == 'preserved'
    assert first.read_bytes() == OPAQUE
    assert Path(archive.status()['dest_path']).read_bytes() == OPAQUE + b'more'
    assert archive.scan()['enqueued'] == 0


@pytest.mark.parametrize('prior', ['preserved', 'skipped_stationary', 'dead_letter'])
@pytest.mark.parametrize('pipeline', [False, True])
def test_scan_recovers_lone_edit_job_from_recording_mount(
        archive, tmp_path, monkeypatch, prior, pipeline):
    import config
    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', archive.db)
    recording = tmp_path / 'part1-ro'
    monkeypatch.setattr(os.path, 'ismount', lambda path: Path(path) == recording)
    source = archive.write('RecentClips')
    recording.mkdir()
    archive.cam.rename(recording / 'TeslaCam')
    edit_path = tmp_path / 'part1' / source.relative_to(tmp_path)
    with sqlite3.connect(archive.db) as conn:
        conn.execute("""
            INSERT INTO archive_queue (source_path, status, enqueued_at, expected_size,
                                       expected_mtime, dest_path, last_error)
            VALUES (?, ?, '2000-01-01T00:00:00', 16, 1000, ?, 'copy: moov-incomplete')
        """, (str(edit_path), prior, str(archive.root / '.opaque/earlier/original.mp4.clip')))
    if pipeline:
        visible = recording / source.relative_to(tmp_path)
        result = archive_producer.enqueue_with_peek([str(visible)], db_path=archive.db)
    else:
        result = archive_producer.run_boot_catchup_once(str(recording / 'TeslaCam'))
    assert result['enqueued'] == 1
    assert archive.process(pipeline) == 'preserved'
    assert archive.status()['source_path'] == str(edit_path)
    assert Path(archive.status()['dest_path']).read_bytes() == OPAQUE
    assert len(archive_queue.list_queue(db_path=archive.db)) == 1


def test_budget_yields_during_copy_and_verification(archive, monkeypatch):
    from services import archive_versions
    source = archive.write()
    archive.scan()
    ticks = iter(range(1000))
    monkeypatch.setattr(archive_versions, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    state = archive_worker._CopyState()
    for _ in range(11):
        assert archive.process(state=state, budget=1) == 'pending'
        assert not list(archive.root.rglob('*.clip'))
    assert archive.process(state=state, budget=1) == 'preserved'
    assert archive.status()['attempts'] == 0
    assert Path(archive.status()['dest_path']).read_bytes() == source.read_bytes() == OPAQUE


def test_replacement_at_same_size_and_mtime_keeps_both(archive):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    original = Path(archive.status()['dest_path'])
    previous = source.stat()
    replacement = source.with_suffix('.new')
    replacement.write_bytes(OPAQUE[::-1])
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(source)
    assert archive.scan()['enqueued'] == 1
    assert archive.process(True) == 'preserved'
    assert original.read_bytes() == OPAQUE
    assert Path(archive.status()['dest_path']).read_bytes() == OPAQUE[::-1]


def test_stationary_cache_cannot_hide_replacement(archive, monkeypatch):
    source = archive.write('RecentClips', FTYP + MDAT + MOOV)
    monkeypatch.setattr(archive_producer, '_peek_clip_for_gps', lambda _: False)
    assert archive.scan()['skipped_stationary'] == 1
    info = source.stat()
    source.write_bytes(OPAQUE[:info.st_size])
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert archive.scan()['enqueued'] == 1
    assert archive.process() == 'preserved'


@pytest.mark.parametrize('pipeline', [False, True])
@pytest.mark.parametrize('after_scan', [False, True])
def test_existing_playable_copy_survives_snapshot_and_later_drift(archive, pipeline, after_scan):
    source = archive.write()
    normal = archive.root / source.relative_to(archive.cam)
    normal.parent.mkdir(parents=True)
    normal.write_bytes(FTYP + MDAT + MOOV)
    archive.scan()
    assert archive.process(pipeline) == 'preserved'
    original = Path(archive.status()['dest_path'])
    if after_scan:
        source.write_bytes(OPAQUE + b'more')
        assert archive.scan()['enqueued'] == 1
    source.write_bytes(FTYP + MOOV + MDAT)
    os.utime(source, (1000, 1000))
    if not after_scan:
        assert archive.scan()['enqueued'] == 1
    for expected in ('pending', 'pending', 'dead_letter'):
        assert archive.process(pipeline) == expected
    assert original.read_bytes() == OPAQUE
    assert normal.read_bytes() == FTYP + MDAT + MOOV


def test_missing_output_recovered_from_source(archive):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    output = Path(archive.status()['dest_path'])
    output.unlink()
    assert archive.scan()['enqueued'] == 1
    assert archive.process() == 'preserved'
    assert output.read_bytes() == source.read_bytes()


@pytest.mark.parametrize('pipeline', [False, True])
def test_settling_cannot_release_newer_claim(archive, monkeypatch, pipeline):
    from services import archive_opaque
    archive.write('RecentClips', age=2)
    archive.scan()
    check = archive_opaque.candidate

    def reclaim(path, info):
        archive_queue.recover_archive_claims(archive.db)
        assert archive_queue.claim_next_for_worker('new-owner', db_path=archive.db)
        return check(path, info)

    monkeypatch.setattr(archive_opaque, 'candidate', reclaim)
    assert archive.process(pipeline) == 'pending'
    assert archive.status()['claimed_by'] == 'new-owner'


def test_first_snapshot_syncs_archive_parent(archive, monkeypatch):
    archive.root.rmdir()
    archive.write()
    archive.scan()
    synced = []
    sync = os.fsync

    def record(fd):
        if os.path.samestat(os.fstat(fd), archive.root.parent.stat()):
            synced.append(True)
        sync(fd)

    monkeypatch.setattr(os, 'fsync', record)
    assert archive.process() == 'preserved'
    assert synced


def test_persistent_header_read_failure_reaches_failed_jobs(archive, monkeypatch):
    from services import archive_opaque

    source = archive.write(data=FTYP + MOOV + MDAT)
    archive.scan()

    def fail(*args):
        raise PermissionError('unreadable source')

    monkeypatch.setattr(archive_opaque, 'candidate', fail)
    for expected in ('pending', 'pending', 'dead_letter'):
        assert archive.process() == expected
    assert not list(archive.root.rglob('*.clip'))
    assert source.read_bytes() == FTYP + MOOV + MDAT


def test_same_size_corrupt_snapshot_cannot_satisfy_job(archive):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    output = Path(archive.status()['dest_path'])
    output.write_bytes(OPAQUE[::-1])
    assert archive.scan()['enqueued'] == 1
    for expected in ('pending', 'pending', 'dead_letter'):
        assert archive.process() == expected
    assert not archive.scan()['enqueued']
    assert source.read_bytes() == OPAQUE
    assert output.read_bytes() == OPAQUE[::-1]


@pytest.mark.parametrize('pipeline', [False, True])
def test_opaque_source_that_closes_later_enters_strict_archive(archive, pipeline):
    source = archive.write()
    archive.scan()
    assert archive.process(pipeline) == 'preserved'
    original = Path(archive.status()['dest_path'])
    source.write_bytes(FTYP + MOOV + MDAT)
    os.utime(source, (1000, 1000))
    assert archive.scan()['enqueued'] == 1
    assert archive.process(pipeline) == 'copied'
    assert Path(archive.status()['dest_path']).read_bytes() == source.read_bytes()
    assert original.read_bytes() == OPAQUE


def test_long_throttle_pause_releases_worker_slot(archive, monkeypatch):
    archive.write()
    archive.scan()
    monkeypatch.setattr(archive_worker, '_disk_fullness_pct', lambda _: 90)
    monkeypatch.setattr(archive_worker._stop_event, 'wait', lambda _: pytest.fail('blocked in slot'))
    state = archive_worker._CopyState()
    assert archive.process(state=state, budget=0.5, pause=2) == 'pending'
    assert state.pause_due == 2
    monkeypatch.setattr(archive_worker, '_disk_fullness_pct', lambda _: 20)
    assert archive.process(state=state) == 'preserved'


def test_readback_mutation_at_yield_invalidates_progress(archive, monkeypatch):
    from services import archive_versions
    archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    output = Path(archive.status()['dest_path'])
    output.touch()
    assert archive.scan()['enqueued'] == 1
    check = archive_versions.CopySlice.check_budget

    injected = False

    def corrupt(policy, *args, **kwargs):
        nonlocal injected
        if kwargs['before'] is None:
            return check(policy, *args, **kwargs)
        injected = True
        with output.open('r+b') as f:
            f.write(b'!')
        policy.deadline = 0
        check(policy, *args, **kwargs)

    state = archive_worker._CopyState()
    with monkeypatch.context() as patch:
        patch.setattr(archive_versions.CopySlice, 'check_budget', corrupt)
        assert archive.process(state=state) == 'pending'
    assert injected
    assert archive.process(state=state) == 'pending'
    assert archive.status()['status'] != 'preserved'


@pytest.mark.parametrize('side', ['source', 'output'])
def test_different_inode_with_identical_timestamps_requires_recheck(archive, side):
    from services import archive_opaque
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    job = archive.status()
    with sqlite3.connect(archive.db) as conn:
        job['payload_json'], = conn.execute("SELECT payload_json FROM pipeline_queue").fetchone()
    info = source.stat()
    assert archive_opaque._unchanged(job, info)
    proof = json.loads(job['payload_json'])
    proof[side + '_stamp'][1] += 1
    job['payload_json'] = json.dumps(proof)
    assert not archive_opaque._unchanged(job, info)


def test_remounted_source_reuses_verified_snapshot(archive, monkeypatch):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    output = Path(archive.status()['dest_path'])
    inode = output.stat().st_ino
    original = source.stat()
    stamp = archive_worker._stamp

    def remounted(info):
        current = stamp(info)
        if os.path.samestat(info, original):
            return current._replace(inode=current.inode + generation)
        return current

    monkeypatch.setattr(archive_worker, '_stamp', remounted)
    for generation in range(1, 11):
        assert archive.scan()['enqueued'] == 1
        assert archive.process() == 'preserved'
        assert Path(archive.status()['dest_path']) == output
        assert archive.scan()['enqueued'] == 0
    assert list(output.parent.parent.rglob('*.clip')) == [output]
    assert output.stat().st_ino == inode
    assert output.read_bytes() == OPAQUE


@pytest.mark.parametrize('pipeline', [False, True])
def test_restart_after_playable_promotion(archive, monkeypatch, pipeline):
    source = archive.write()
    archive.scan()
    assert archive.process(pipeline) == 'preserved'
    snapshot = Path(archive.status()['dest_path'])
    source.write_bytes(FTYP + MDAT + MOOV)
    os.utime(source, (1000, 1000))
    assert archive.scan()['enqueued'] == 1
    copy = archive_worker._atomic_copy

    def power_cut(*args, **kwargs):
        copy(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(archive_worker, '_atomic_copy', power_cut)
        with pytest.raises(KeyboardInterrupt):
            archive.process(pipeline)
    normal = archive.root / source.relative_to(archive.cam)
    inode = normal.stat().st_ino
    assert archive_queue.recover_archive_claims(archive.db)['requeued'] == 1
    assert archive.process(pipeline) == 'copied'
    assert archive.status()['dest_path'] == str(normal)
    assert normal.stat().st_ino == inode
    assert normal.read_bytes() == source.read_bytes()
    assert snapshot.read_bytes() == OPAQUE


def test_rearmed_clip_cannot_replace_unrelated_playable_destination(archive):
    source = archive.write()
    archive.scan()
    row = archive_queue.claim_next_for_worker('old', db_path=archive.db)
    archive_queue.mark_failed(row['id'], 'copy: moov-incomplete after 11 defers',
                              max_attempts=1, db_path=archive.db)
    assert archive.scan()['enqueued'] == 1
    normal = archive.root / source.relative_to(archive.cam)
    normal.parent.mkdir(parents=True)
    normal.write_bytes(FTYP + MDAT + MOOV)
    source.write_bytes(FTYP + MOOV + MDAT)
    os.utime(source, (1000, 1000))
    assert archive.process(True) == 'pending'
    assert normal.read_bytes() == FTYP + MDAT + MOOV


def test_playable_retry_releases_anonymous_space_first(archive, monkeypatch):
    from services import archive_versions
    source = archive.write()
    archive.scan()
    ticks = iter(range(1000))
    monkeypatch.setattr(archive_versions, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    state = archive_worker._CopyState()
    assert archive.process(state=state, budget=1) == 'pending'
    for _ in range(4):
        assert archive.process(state=state, budget=1) == 'pending'
    partial = state.opaque[1].partial
    assert not partial.closed
    source.write_bytes(FTYP + MDAT + MOOV)
    os.utime(source, (1000, 1000))
    monkeypatch.setattr(archive_worker, '_check_disk_space_guard',
                        lambda *_: 'ok' if partial.closed else 'insufficient')
    assert archive.process(state=state) == 'copied'
    assert partial.closed


def test_upgrade_keeps_queued_jobs_and_adds_restart_guard(archive, monkeypatch):
    import errno
    from services import mapping_migrations

    def full_card(src, dst):
        Path(dst).write_bytes(b'partial')
        raise OSError(errno.ENOSPC, 'no space for full database backup')

    monkeypatch.setattr(mapping_migrations.shutil, 'copy2', full_card)
    source = archive.write()
    archive.scan()
    with sqlite3.connect(archive.db) as conn:
        conn.execute("ALTER TABLE archive_queue DROP COLUMN opaque_seen")
        conn.execute("UPDATE schema_version SET version=19")
    for _ in range(2):
        _init_db(archive.db).close()
        assert archive.status()['source_path'] == str(source)
        assert archive.status()['opaque_seen'] == 0
        assert not list(Path(archive.db).parent.glob('*.bak.*'))
    assert archive.process(True) == 'preserved'
    assert archive.status()['opaque_seen'] == 1


@pytest.mark.parametrize('pipeline', [False, True])
def test_first_peek_guards_later_playable_copy(archive, pipeline, monkeypatch):
    source = archive.write('RecentClips')
    normal = archive.root / source.relative_to(archive.cam)
    normal.parent.mkdir(parents=True)
    normal.write_bytes(FTYP + MDAT + MOOV)
    archive.scan()
    source.write_bytes(FTYP + MOOV + MDAT)
    os.utime(source, (1000, 1000))
    monkeypatch.setattr(archive_worker, '_clip_has_gps_signal', lambda _: True)
    assert archive.process(pipeline) == 'pending'
    assert normal.read_bytes() == FTYP + MDAT + MOOV


def test_remounted_source_with_new_bytes_and_same_times_keeps_both(archive, monkeypatch):
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    first = Path(archive.status()['dest_path'])
    stamp = archive_worker._stamp
    before = stamp(source.stat())
    source.write_bytes(OPAQUE[::-1])
    os.utime(source, ns=(before.mtime_ns, before.mtime_ns))
    after = source.stat()

    def coarse_clock(info):
        if os.path.samestat(info, after):
            return before._replace(inode=before.inode + 1)
        return stamp(info)

    monkeypatch.setattr(archive_worker, '_stamp', coarse_clock)
    assert archive.scan()['enqueued'] == 1
    assert archive.process() == 'preserved'
    assert Path(archive.status()['dest_path']).read_bytes() == OPAQUE[::-1]
    assert first.read_bytes() == OPAQUE


@pytest.mark.parametrize('exists', [False, True])
def test_playable_verification_resumes_under_budget(archive, monkeypatch, exists):
    from services import archive_versions
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    data = FTYP + MOOV + (len(OPAQUE) + 8).to_bytes(4, 'big') + b'mdat' + OPAQUE
    source.write_bytes(data)
    os.utime(source, (1000, 1000))
    archive.scan()
    normal = archive.root / source.relative_to(archive.cam)
    if exists:
        normal.parent.mkdir(parents=True)
        normal.write_bytes(data)
    ticks = iter(range(1000))
    monkeypatch.setattr(archive_versions, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    state = archive_worker._CopyState()
    assert archive.process(state=state, budget=1) == 'pending'
    assert normal.read_bytes() == data
    for _ in range(6):
        if archive.process(state=state, budget=1) == 'copied':
            break
    assert archive.status()['status'] == 'copied'
    assert archive.status()['attempts'] == 0


def test_playable_mismatch_cannot_fail_newer_claim(archive, monkeypatch):
    from services import archive_versions
    source = archive.write()
    archive.scan()
    assert archive.process() == 'preserved'
    source.write_bytes(FTYP + MOOV + MDAT)
    os.utime(source, (1000, 1000))
    archive.scan()
    normal = archive.root / source.relative_to(archive.cam)
    normal.parent.mkdir(parents=True)
    normal.write_bytes(FTYP + MDAT + MOOV)
    compare = archive_versions.verify_playable

    def reclaim(*args):
        assert archive_queue.recover_archive_claims(archive.db)['requeued'] == 1
        assert archive_queue.claim_next_for_worker('new-owner', db_path=archive.db)
        compare(*args)

    monkeypatch.setattr(archive_versions, 'verify_playable', reclaim)
    assert archive.process(True) == 'pending'
    assert archive.status()['claimed_by'] == 'new-owner'
    assert archive.status()['attempts'] == 0
