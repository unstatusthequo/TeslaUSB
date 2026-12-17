"""Historical mount alias rows bypass current enqueue admission."""
import errno
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from services import archive_queue, archive_worker
from services.mapping_service import _init_db
from test_archive_worker import _build_minimal_mp4, replay


@pytest.fixture(params=['legacy', 'pipeline'])
def historical_pair(request, tmp_path, monkeypatch):
    db = str(tmp_path / 'geodata.db')
    _init_db(db).close()
    archive = tmp_path / 'archive'
    relative = 'SavedClips/event/front.mp4'
    edit, recording = [tmp_path / name for name in ('part1', 'part1-ro')]
    mounted = {recording}
    clip = _build_minimal_mp4(b'original')
    paths = [mount / 'TeslaCam' / relative for mount in (edit, recording)]
    paths[1].parent.mkdir(parents=True)
    paths[1].write_bytes(clip)
    os.utime(paths[1], (1000, 1000))
    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(os.path, 'ismount', lambda path: Path(path) in mounted)
    monkeypatch.setattr(archive_worker, '_pause_event', threading.Event())
    monkeypatch.setattr(archive_worker, '_stop_event', threading.Event())
    monkeypatch.setattr(archive_worker, '_disk_fullness_pct', lambda _: 0.0)
    with sqlite3.connect(db) as conn:
        for job_id, source in enumerate(paths, 1):
            conn.execute("""
                INSERT INTO archive_queue
                    (id, source_path, priority, enqueued_at, expected_size, expected_mtime)
                VALUES (?, ?, 1, '2000-01-01T00:00:00', ?, 1000)
            """, (job_id, str(source), len(clip)))
            conn.execute("""
                INSERT INTO pipeline_queue
                    (source_path, stage, priority, enqueued_at, legacy_table, legacy_id)
                VALUES (?, 'archive_pending', 1, ?, 'archive_queue', ?)
            """, (str(source), job_id, job_id))

    def claim():
        if request.param == 'pipeline':
            return archive_worker._claim_via_pipeline_reader('worker', db)
        return archive_queue.claim_next_for_worker('worker', db_path=db)

    def process(row=None, *, state=None):
        row = row if row is not None else claim()
        assert row is not None
        return archive_worker.process_one_claim(
            row, db, str(archive), None, chunk_size=32, max_attempts=3,
            state=state, now_fn=lambda: 2000,
        )

    return SimpleNamespace(
        db=db, edit=edit, mounted=mounted, paths=paths, clip=clip, claim=claim,
        process=process, dest=archive / relative, reader=request.param,
    )


def _statuses(pair):
    with sqlite3.connect(pair.db) as conn:
        return conn.execute('SELECT status, attempts FROM archive_queue ORDER BY id').fetchall()


def _existing_archive(pair, content):
    pair.dest.parent.mkdir(parents=True)
    pair.dest.write_bytes(content)


def _no_copy(monkeypatch):
    def unexpected_copy(*args, **kwargs):
        pytest.fail('copy attempted for a historical mount pair')
    monkeypatch.setattr(archive_worker, '_atomic_copy', unexpected_copy)


def test_verified_archive_needs_no_copy(historical_pair, monkeypatch):
    pair = historical_pair
    _existing_archive(pair, pair.clip)
    _no_copy(monkeypatch)
    assert pair.process() == 'reconciled'
    assert _statuses(pair) == [('copied', 0), ('copied', 0)]
    assert pair.dest.read_bytes() == pair.clip
    assert pair.claim() is None
    assert not any(archive_queue.recover_archive_claims(pair.db).values())
    assert not archive_queue.enqueue_many_for_archive(map(str, pair.paths), db_path=pair.db)


def test_distinct_mounted_alias_bytes_with_equal_metadata_stay_pending(
    historical_pair, monkeypatch,
):
    pair = historical_pair
    before = _build_minimal_mp4(b'distinct')
    assert len(before) == len(pair.clip)
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(before)
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert not pair.dest.exists()
    assert pair.paths[0].read_bytes() == before
    assert pair.paths[1].read_bytes() == pair.clip


def test_changed_queued_version_keeps_conflicting_archive(historical_pair, monkeypatch):
    pair = historical_pair
    old = _build_minimal_mp4(b'prior-version')
    _existing_archive(pair, old)
    with sqlite3.connect(pair.db) as conn:
        conn.execute("""
            UPDATE archive_queue
               SET status='copied', dest_path=?, expected_size=?, expected_mtime=900
             WHERE id=2
        """, (str(pair.dest), len(old)))
    archive_queue.recover_archive_claims(pair.db)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    assert pair.dest.read_bytes() == old
    assert _statuses(pair) == [('pending', 0), ('copied', 0)]


@pytest.mark.parametrize('failed_status', ['dead_letter', 'source_gone'])
def test_failed_alias_does_not_suppress_retry(historical_pair, failed_status):
    pair = historical_pair
    with sqlite3.connect(pair.db) as conn:
        conn.execute('UPDATE archive_queue SET status=?, attempts=2 WHERE id=1', (failed_status,))
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'copied'
    assert pair.dest.read_bytes() == pair.clip
    assert _statuses(pair) == [(failed_status, 2), ('copied', 0)]


@pytest.mark.parametrize('active_mirror', [False, True])
def test_peer_claim_is_preserved(historical_pair, monkeypatch, active_mirror):
    pair = historical_pair
    with sqlite3.connect(pair.db) as conn:
        if active_mirror:
            conn.execute("""
                UPDATE pipeline_queue SET status='in_progress', claimed_by='other', claimed_at=7
                 WHERE legacy_id=2
            """)
        else:
            conn.execute("""
                UPDATE archive_queue SET status='claimed', claimed_by='other', claimed_at='old'
                 WHERE id=2
            """)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    with sqlite3.connect(pair.db) as conn:
        if active_mirror:
            assert conn.execute("""
                SELECT status, claimed_by, claimed_at FROM pipeline_queue WHERE legacy_id=2
            """).fetchone() == ('in_progress', 'other', 7)
        else:
            assert conn.execute("""
                SELECT status, claimed_by, claimed_at FROM archive_queue WHERE id=2
            """).fetchone() == ('claimed', 'other', 'old')


def test_unmounted_sources_are_not_probed(historical_pair, monkeypatch):
    pair = historical_pair
    pair.mounted.clear()
    _no_copy(monkeypatch)

    def unexpected_stat(path):
        pytest.fail(f'source probed without a mount: {path}')

    monkeypatch.setattr(archive_worker, '_safe_stat', unexpected_stat)
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert not pair.dest.exists()


def test_interrupted_reconciliation_rolls_back_and_recovery_repairs_stale_mirror(
    historical_pair, monkeypatch,
):
    pair = historical_pair
    _existing_archive(pair, pair.clip)
    _no_copy(monkeypatch)
    with sqlite3.connect(pair.db) as conn:
        conn.execute("UPDATE pipeline_queue SET legacy_id=999 WHERE legacy_id=2")
        conn.execute("""
            INSERT INTO pipeline_queue
                (source_path, stage, status, priority, attempts, enqueued_at, legacy_table, legacy_id)
            VALUES (?, 'archive_done', 'done', 1, 1, 0, 'archive_queue', 1)
        """, (str(pair.paths[0]),))
        conn.execute("""
            CREATE TRIGGER interrupt_mount_reconciliation BEFORE INSERT ON pipeline_queue
            WHEN NEW.stage='archive_done'
            BEGIN SELECT RAISE(ABORT, 'synthetic interruption'); END
        """)
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute("""
            SELECT legacy_id, attempts FROM pipeline_queue WHERE stage='archive_done'
        """).fetchall() == [(1, 1)]
        conn.execute('DROP TRIGGER interrupt_mount_reconciliation')
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'reconciled'
    assert not any(archive_queue.recover_archive_claims(pair.db).values())
    assert not archive_queue.enqueue_many_for_archive(map(str, pair.paths), db_path=pair.db)
    with sqlite3.connect(pair.db) as conn:
        results = conn.execute("""
            SELECT legacy_id, stage, status, attempts FROM pipeline_queue
             WHERE legacy_table='archive_queue' ORDER BY legacy_id
        """).fetchall()
    assert [(job_id, stage, status) for job_id, stage, status, _ in results] == [
        (1, 'archive_done', 'done'), (2, 'archive_done', 'done'),
    ]
    # Pipeline attempts measure claims. The aborted run and the restart
    # each claimed one row, and the repair must not add stale mirror counts.
    assert results[0][3] == (2 if pair.reader == 'pipeline' else 0)
    assert results[1][3] == 0


def test_peer_cannot_resume_or_retire_checkpoint_owner(historical_pair):
    pair = historical_pair
    state = archive_worker._CopyState()
    archive_worker._pause_event.set()
    current = pair.claim()
    assert current['id'] == 1
    assert pair.process(current, state=state) == 'pending'
    checkpoint = state.checkpoint
    assert checkpoint and checkpoint.row_id == 1
    partial = Path(checkpoint.partial)
    assert partial.read_bytes() == pair.clip[:32]
    archive_worker._pause_event.clear()

    peer = archive_queue.claim_specific_pending(2, 'worker', db_path=pair.db)
    assert peer is not None
    assert pair.process(peer, state=state) == 'pending'
    assert state.checkpoint is checkpoint
    assert partial.read_bytes() == pair.clip[:32]
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    owner = archive_queue.claim_specific_pending(1, 'worker', db_path=pair.db)
    assert owner is not None
    assert pair.process(owner, state=state) == 'copied'
    assert pair.dest.read_bytes() == pair.clip
    assert _statuses(pair) == [('copied', 0), ('copied', 0)]


def test_historical_mount_pair_copies_once(historical_pair, monkeypatch):
    pair = historical_pair
    copies = []
    copy = archive_worker._atomic_copy

    def count_copy(src, dest, *args, **kwargs):
        copy(src, dest, *args, **kwargs)
        copies.append(dest)

    monkeypatch.setattr(archive_worker, '_atomic_copy', count_copy)
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'copied'
    assert pair.claim() is None
    assert copies == [str(pair.dest)]
    assert pair.dest.read_bytes() == pair.paths[1].read_bytes() == pair.clip
    assert _statuses(pair) == [('copied', 0), ('copied', 0)]
    assert not any(archive_queue.recover_archive_claims(pair.db).values())


def test_same_filename_in_different_events_copies_both(historical_pair):
    pair = historical_pair
    different_rel = Path('SavedClips/other/front.mp4')
    edit_path = pair.edit / 'TeslaCam' / different_rel
    source = pair.paths[1].parents[2] / different_rel
    source.parent.mkdir(parents=True)
    different_clip = _build_minimal_mp4(b'different event')
    source.write_bytes(different_clip)
    os.utime(source, (1000, 1000))
    with sqlite3.connect(pair.db) as conn:
        conn.execute('UPDATE archive_queue SET source_path=?, expected_size=? WHERE id=1',
                     (str(edit_path), len(different_clip)))
        conn.execute('UPDATE pipeline_queue SET source_path=? WHERE legacy_id=1', (str(edit_path),))
    assert pair.process() == 'copied'
    assert pair.process() == 'copied'
    assert pair.claim() is None
    assert pair.dest.read_bytes() == pair.clip
    assert pair.dest.parents[2].joinpath(different_rel).read_bytes() == different_clip


def test_copy_published_before_queue_commit_is_reused(historical_pair, monkeypatch):
    pair = historical_pair
    with sqlite3.connect(pair.db) as conn:
        conn.execute("""
            CREATE TRIGGER cut_after_copy BEFORE INSERT ON pipeline_queue
            WHEN NEW.stage='archive_done'
            BEGIN SELECT RAISE(ABORT, 'cut after copy'); END
        """)
    assert pair.process() == 'pending'
    assert pair.dest.read_bytes() == pair.clip
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DROP TRIGGER cut_after_copy')
    archive_queue.recover_archive_claims(pair.db)
    _no_copy(monkeypatch)
    assert pair.process() == 'reconciled'
    assert pair.claim() is None
    assert _statuses(pair) == [('copied', 0), ('copied', 0)]


def test_settled_clip_is_preserved_when_both_queued_versions_differ(historical_pair, monkeypatch):
    pair = historical_pair
    settled = _build_minimal_mp4(b'original plus final bytes')
    pair.paths[1].write_bytes(settled)
    os.utime(pair.paths[1], (1100, 1100))

    assert pair.process() == 'pending'
    assert pair.dest.read_bytes() == pair.paths[1].read_bytes() == settled
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]

    archive_queue.recover_archive_claims(pair.db)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    assert pair.dest.read_bytes() == settled
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


def test_settled_clip_that_changes_during_validation_is_not_published(historical_pair, monkeypatch):
    pair = historical_pair
    pair.paths[1].write_bytes(_build_minimal_mp4(b'a newer version'))
    os.utime(pair.paths[1], (1100, 1100))
    verify = archive_worker._verify_destination_complete

    def replace_while_verifying(path):
        assert verify(path)
        pair.paths[1].write_bytes(_build_minimal_mp4(b'changed version'))
        os.utime(pair.paths[1], (1100, 1100))
        return True

    def unexpected_index(*args):
        pytest.fail('published a clip that changed during validation')

    monkeypatch.setattr(archive_worker, '_verify_destination_complete', replace_while_verifying)
    monkeypatch.setattr(archive_worker, '_enqueue_indexed', unexpected_index)
    assert pair.process() == 'pending'
    assert not pair.dest.exists()
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


@pytest.mark.parametrize('missing', [False, True])
def test_mount_conflict_survives_recovery_with_one_alias(historical_pair, monkeypatch, missing):
    pair = historical_pair
    other = _build_minimal_mp4(b'distinct')
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(other)
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'

    pair.mounted.remove(pair.edit)
    if missing:
        pair.paths[1].unlink()
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert not pair.dest.exists()


def test_missing_mounted_alias_does_not_retire_available_clip(historical_pair, monkeypatch):
    pair = historical_pair
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[1].rename(pair.paths[0])
    pair.mounted.add(pair.edit)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert pair.paths[0].read_bytes() == pair.clip


def test_superseded_claim_cannot_replace_archive(historical_pair, monkeypatch):
    pair = historical_pair
    row = pair.claim()
    old = _build_minimal_mp4(b'prior archive')
    _existing_archive(pair, old)
    assert archive_queue.mark_copied(row['id'], str(pair.dest), db_path=pair.db)
    _no_copy(monkeypatch)
    assert pair.process(row) == 'pending'
    assert pair.dest.read_bytes() == old


def test_foreign_claim_is_retained_after_failed_verification(historical_pair, monkeypatch):
    pair = historical_pair
    row = pair.claim()
    _existing_archive(pair, pair.clip)
    compare = archive_worker._same_clip_bytes

    def claim_changed(*paths):
        with sqlite3.connect(pair.db) as conn:
            conn.execute("UPDATE archive_queue SET claimed_by='other' WHERE id=?", (row['id'],))
            conn.execute("UPDATE pipeline_queue SET claimed_by='other' WHERE legacy_id=?", (row['id'],))
        return compare(*paths)

    monkeypatch.setattr(archive_worker, '_same_clip_bytes', claim_changed)
    assert pair.process(row) == 'pending'
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute('SELECT status, claimed_by FROM archive_queue WHERE id=?',
                            (row['id'],)).fetchone() == ('claimed', 'other')
        assert conn.execute('SELECT status, claimed_by FROM pipeline_queue WHERE legacy_id=?',
                            (row['id'],)).fetchone() == ('in_progress', 'other')


def test_failed_peer_does_not_allow_replacing_an_archive(historical_pair, monkeypatch):
    pair = historical_pair
    with sqlite3.connect(pair.db) as conn:
        conn.execute("UPDATE archive_queue SET status='dead_letter', attempts=3 WHERE id=2")
    archive_queue.recover_archive_claims(pair.db)
    old = _build_minimal_mp4(b'prior archive')
    _existing_archive(pair, old)
    _no_copy(monkeypatch)
    assert pair.process() == 'pending'
    assert pair.dest.read_bytes() == old
    assert _statuses(pair) == [('pending', 0), ('dead_letter', 3)]


def test_source_replacement_before_copy_cannot_publish(historical_pair, monkeypatch):
    pair = historical_pair
    replacement = _build_minimal_mp4(b'replaced')
    copy = archive_worker._atomic_copy

    def changed_source(*args, **kwargs):
        temp = pair.paths[1].with_suffix('.new')
        temp.write_bytes(replacement)
        os.utime(temp, (1000, 1000))
        temp.replace(pair.paths[1])
        return copy(*args, **kwargs)

    monkeypatch.setattr(archive_worker, '_atomic_copy', changed_source)
    assert pair.process() == 'pending'
    assert pair.process() == 'pending'
    assert not pair.dest.exists()
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


@pytest.mark.parametrize('replace', [False, True])
def test_owned_partial_survives_replacement_or_low_space(historical_pair, monkeypatch, replace):
    pair = historical_pair
    state = archive_worker._CopyState()
    archive_worker._pause_event.set()
    assert pair.process(state=state) == 'pending'
    checkpoint = state.checkpoint
    archive_worker._pause_event.clear()

    if replace:
        temp = pair.paths[1].with_suffix('.new')
        temp.write_bytes(_build_minimal_mp4(b'replaced'))
        os.utime(temp, (1000, 1000))
        temp.replace(pair.paths[1])
    else:
        monkeypatch.setattr(archive_worker, '_check_disk_space_guard', lambda *args: 'insufficient')
    assert pair.process(state=state) == 'pending'
    assert state.checkpoint is None
    partial, = Path(checkpoint.partial).parent.joinpath('recovered').rglob('*.partial')
    assert partial.read_bytes() == pair.clip[:32]
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


def test_existing_queue_is_upgraded_before_historical_jobs_drain(historical_pair):
    pair = historical_pair
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DROP TABLE archive_mount_conflicts')
        conn.execute('UPDATE schema_version SET version=17')
    for _ in range(2):
        _init_db(pair.db).close()
        archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'copied'
    assert pair.claim() is None
    assert _statuses(pair) == [('copied', 0), ('copied', 0)]


def test_stat_failure_preserves_owned_partial(historical_pair, monkeypatch):
    pair = historical_pair
    state = archive_worker._CopyState()
    archive_worker._pause_event.set()
    assert pair.process(state=state) == 'pending'
    checkpoint = state.checkpoint
    archive_worker._pause_event.clear()
    with sqlite3.connect(pair.db) as conn:
        conn.execute('UPDATE archive_queue SET attempts=2 WHERE id=1')

    def failed_stat(_):
        raise OSError(errno.EIO, 'source I/O error')

    monkeypatch.setattr(archive_worker, '_safe_stat', failed_stat)
    assert pair.process(state=state) == 'dead_letter'
    assert state.checkpoint is None
    partial, = Path(checkpoint.partial).parent.joinpath('recovered').rglob('*.partial')
    assert partial.read_bytes() == pair.clip[:32]
    assert _statuses(pair) == [('dead_letter', 3), ('pending', 0)]


def test_failed_alias_does_not_redirect_a_live_source(historical_pair):
    pair = historical_pair
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(pair.clip)
    pair.paths[1].write_bytes(_build_minimal_mp4(b'other version'))
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    with sqlite3.connect(pair.db) as conn:
        conn.execute("UPDATE archive_queue SET status='dead_letter' WHERE id=2")
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'copied'
    assert pair.dest.read_bytes() == pair.clip
    assert _statuses(pair) == [('copied', 0), ('dead_letter', 0)]


@pytest.mark.parametrize('missing', [False, True])
def test_resume_keeps_partial_if_source_changes_during_open(historical_pair, monkeypatch, missing):
    pair = historical_pair
    state = archive_worker._CopyState()
    archive_worker._pause_event.set()
    assert pair.process(state=state) == 'pending'
    checkpoint = state.checkpoint
    archive_worker._pause_event.clear()

    copy = archive_worker._atomic_copy

    def change_source(*args, **kwargs):
        if missing:
            pair.paths[1].unlink()
        else:
            temp = pair.paths[1].with_suffix('.new')
            temp.write_bytes(_build_minimal_mp4(b'replaced'))
            os.utime(temp, (1000, 1000))
            temp.replace(pair.paths[1])
        return copy(*args, **kwargs)

    monkeypatch.setattr(archive_worker, '_atomic_copy', change_source)
    assert pair.process(state=state) == 'pending'
    assert Path(checkpoint.partial).read_bytes() == pair.clip[:32]
    assert pair.process(state=state) == 'pending'
    partial, = Path(checkpoint.partial).parent.joinpath('recovered').rglob('*.partial')
    assert partial.read_bytes() == pair.clip[:32]
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


def test_conflicting_destination_is_visible_after_restart(historical_pair, monkeypatch):
    from blueprints import system_health

    pair = historical_pair
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', pair.db)
    old = _build_minimal_mp4(b'distinct')
    assert len(old) == len(pair.clip)
    _existing_archive(pair, old)
    assert pair.process() == 'pending'
    archive_queue.recover_archive_claims(pair.db)
    health = system_health._archive_block()
    assert health['queue_depth'] == 2
    assert health['dead_letter_count'] == 0
    assert health.get('conflict_count', 0) == 1
    assert pair.dest.read_bytes() == old
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]


def _review(pair):
    from services import archive_conflicts
    return archive_conflicts.report(pair.db, str(pair.dest.parents[2]))


def test_owner_preservation_resumes_after_publication(historical_pair, monkeypatch):
    from services import archive_conflicts

    pair = historical_pair
    old = _build_minimal_mp4(b'distinct')
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(old)
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    pair.dest.parents[2].mkdir()
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert case['path'] == 'SavedClips/event/front.mp4'
    assert case['can_preserve']
    assert {job['id'] for job in case['jobs']} == {1, 2}
    root = str(pair.dest.parents[2])
    args = pair.db, root, case['revision'], 'preserve'
    assert archive_conflicts.submit(*args) == archive_conflicts.submit(*args)
    assert pair.claim() is None
    with sqlite3.connect(pair.db) as conn:
        conn.execute("""
            CREATE TRIGGER cut_review BEFORE UPDATE OF stage ON pipeline_queue
            WHEN NEW.stage='archive_done'
            BEGIN SELECT RAISE(ABORT, 'power cut'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match='power cut'):
        archive_conflicts.run_next(pair.db, root, None)
    copies = {p: p.stat().st_ino for p in Path(root).rglob('*.clip')}
    assert len(copies) == 2
    assert {p.read_bytes() for p in copies} == {old, pair.clip}
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DROP TRIGGER cut_review')
    for _ in range(2):
        archive_queue.recover_archive_claims(pair.db)
        assert pair.claim() is None
        archive_conflicts.run_next(pair.db, root, None)
        assert pair.claim() is None
    assert _statuses(pair) == [('preserved', 0), ('preserved', 0)]
    assert {p: p.stat().st_ino for p in Path(root).rglob('*.clip')} == copies
    assert not pair.dest.exists()
    assert pair.paths[0].read_bytes() == old
    assert pair.paths[1].read_bytes() == pair.clip
    assert not archive_queue.enqueue_many_for_archive(map(str, pair.paths), db_path=pair.db)
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute('SELECT stage,status FROM pipeline_queue').fetchall() == [
            ('archive_done', 'preserved'), ('archive_done', 'preserved')]
    assert archive_conflicts.submit(*args) == _review(pair)['history'][0]['result']
    assert len(_review(pair)['history']) == 1
    assert _review(pair)['count'] == 0


@pytest.mark.parametrize('change', ['claim', 'mirror', 'mount', 'file', 'metadata', 'partial'])
def test_stale_review_refuses_changed_evidence(historical_pair, change):
    from services import archive_conflicts

    pair = historical_pair
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert case['can_recheck'] and case['can_preserve']
    root = pair.dest.parents[2]
    with sqlite3.connect(pair.db) as conn:
        if change == 'claim':
            conn.execute("UPDATE archive_queue SET status='claimed',claimed_by='other' WHERE id=1")
        elif change == 'mirror':
            conn.execute("UPDATE pipeline_queue SET claimed_by='other' WHERE legacy_id=1")
        elif change == 'mount':
            pair.mounted.clear()
        elif change == 'file':
            replacement = pair.paths[1].with_suffix('.new')
            replacement.write_bytes(_build_minimal_mp4(b'replaced'))
            os.utime(replacement, (1000, 1000))
            replacement.replace(pair.paths[1])
        elif change == 'metadata':
            conn.execute('UPDATE archive_queue SET expected_mtime=3 WHERE id=2')
        else:
            partial = Path(archive_worker._staging_partial_path(str(root / '.staging'), str(pair.dest)))
            partial.parent.mkdir()
            partial.write_bytes(b'owned')
    before = _review(pair)
    for action in ('recheck', 'preserve'):
        with pytest.raises(archive_conflicts.Stale):
            archive_conflicts.submit(pair.db, str(root), case['revision'], action)
    assert _review(pair) == before
    assert not (root / '.conflicts').exists()
    if change == 'partial':
        assert not before['cases'][0]['can_preserve']
        assert partial.read_bytes() == b'owned'


def test_legacy_conflict_requires_both_sources_after_upgrade(historical_pair):
    from services import archive_conflicts

    pair = historical_pair
    _existing_archive(pair, pair.clip)
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(_build_minimal_mp4(b'distinct'))
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    assert pair.process() == 'pending'
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DROP TABLE archive_reviews')
        conn.execute('DROP TABLE archive_decisions')
        conn.execute('UPDATE schema_version SET version=18')
    _init_db(pair.db).close()
    pair.mounted.remove(pair.edit)
    case, = _review(pair)['cases']
    assert not case['can_preserve']
    root = str(pair.dest.parents[2])
    with pytest.raises(archive_conflicts.Stale):
        archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    pair.mounted.add(pair.edit)
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert len(_review(pair)['history'][0]['outputs']) == 3
    assert _statuses(pair) == [('preserved', 0), ('preserved', 0)]


@pytest.mark.parametrize('failure', ['disk', 'drift', 'pause'])
def test_worker_revalidates_reserved_pairs(historical_pair, monkeypatch, failure):
    from services import archive_conflicts

    pair = historical_pair
    old = _build_minimal_mp4(b'prior archive')
    _existing_archive(pair, old)
    with sqlite3.connect(pair.db) as conn:
        conn.execute("UPDATE archive_queue SET status='copied',dest_path=? WHERE id=1",
                     (str(pair.dest),))
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    root = str(pair.dest.parents[2])
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    if failure == 'disk':
        monkeypatch.setattr(archive_worker, '_check_disk_space_guard', lambda *a: 'insufficient')
    elif failure == 'drift':
        pair.paths[1].unlink()
    else:
        archive_worker._pause_event.set()
    archive_conflicts.run_next(pair.db, root, None)
    assert pair.dest.read_bytes() == old
    assert not list(Path(root).rglob('*.clip'))
    if failure == 'pause':
        archive_worker._pause_event.clear()
        archive_queue.recover_archive_claims(pair.db)
        archive_conflicts.run_next(pair.db, root, None)
        assert _statuses(pair) == [('copied', 0), ('preserved', 0)]
        assert len(_review(pair)['history'][0]['outputs']) == 2
    else:
        assert _statuses(pair) == [('copied', 0), ('pending', 0)]
        assert _review(pair)['count'] == 1
        assert pair.claim()['id'] == 2


def test_decisions_are_separate_for_identical_names(historical_pair):
    from services import archive_conflicts

    pair = historical_pair
    root = pair.dest.parents[2]
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    other = 'SavedClips/other/front.mp4'
    with sqlite3.connect(pair.db) as conn:
        for idx, source in enumerate(pair.paths, 1):
            path = source.parents[2] / other
            if idx == 2:
                path.parent.mkdir(parents=True)
                path.write_bytes(pair.clip)
                os.utime(path, (1000, 1000))
            conn.execute("""
                INSERT INTO archive_queue
                    (id,source_path,priority,enqueued_at,expected_size,expected_mtime)
                VALUES (?,?,1,'2000-01-01',?,1000)
            """, (idx + 2, str(path), len(pair.clip)))
    archive_queue.recover_archive_claims(pair.db)
    dest = root / other
    dest.parent.mkdir()
    dest.write_bytes(_build_minimal_mp4(b'distinct'))
    assert pair.process(archive_queue.claim_specific_pending(3, 'worker', db_path=pair.db)) == 'pending'
    report = _review(pair)
    assert {c['path'] for c in report['cases']} == {'SavedClips/event/front.mp4', other}
    assert str(root.parent) not in str(report)
    revision = next(c['revision'] for c in report['cases'] if c['path'] == other)
    archive_conflicts.submit(pair.db, str(root), revision, 'recheck')
    requested = archive_conflicts.run_next(pair.db, str(root), None)
    assert requested.endswith(other)
    assert _statuses(pair) == [('pending', 0)] * 4
    assert len(_review(pair)['history']) == 1


def test_completed_claim_history_does_not_block_preservation(historical_pair):
    from services import archive_conflicts

    pair = historical_pair
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    completed = pair.claim()
    assert archive_queue.mark_copied(completed['id'], str(pair.dest), db_path=pair.db)
    archive_queue.recover_archive_claims(pair.db)
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert case['can_preserve'] and case['can_recheck']
    root = str(pair.dest.parents[2])
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('copied', 0), ('preserved', 0)]


def test_retry_reuses_copy_after_space_runs_out(historical_pair, monkeypatch):
    from services import archive_conflicts

    pair = historical_pair
    root = pair.dest.parents[2]
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    link = os.link

    def stop_on_second(src, dest, **kwargs):
        if dest == 'archive.clip':
            raise OSError(errno.ENOSPC, 'disk full')
        return link(src, dest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'link', stop_on_second)
        archive_conflicts.run_next(pair.db, str(root), None)
    published, = root.rglob('*.clip')
    inode = published.stat().st_ino
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert str(published.relative_to(root)) in _review(pair)['history'][0]['outputs']
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, str(root), None)
    assert published.stat().st_ino == inode
    assert len(list(root.rglob('*.clip'))) == 2
    assert _statuses(pair) == [('pending', 0), ('preserved', 0)]


@pytest.mark.parametrize('lost', ['claimed', 'removed'])
def test_lost_reservation_does_not_block_another_decision(historical_pair, lost):
    from services import archive_conflicts

    pair = historical_pair
    root = str(pair.dest.parents[2])
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    with sqlite3.connect(pair.db) as conn:
        if lost == 'claimed':
            conn.execute("UPDATE pipeline_queue SET status='in_progress',claimed_by='other' WHERE legacy_id=1")
        else:
            conn.execute('DELETE FROM pipeline_queue WHERE legacy_id=1')
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute('SELECT count(*) FROM archive_decisions WHERE result IS NULL').fetchone()[0] == 0
        if lost == 'claimed':
            assert conn.execute('SELECT claimed_by FROM pipeline_queue WHERE legacy_id=1').fetchone()[0] == 'other'
        else:
            assert conn.execute('SELECT status FROM pipeline_queue WHERE legacy_id=1').fetchone() == ('pending',)
    archive_queue.recover_archive_claims(pair.db)
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('pending', 0), ('preserved', 0)]


@pytest.mark.parametrize('retained', [True, False])
def test_unobserved_alias_survives_until_remounted(historical_pair, retained):
    from services import archive_conflicts

    pair = historical_pair
    root = str(pair.dest.parents[2])
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert case['covered'] == [2]
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('pending', 0), ('preserved', 0)]
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert not case['can_preserve']
    first = {p: p.read_bytes() for p in Path(root).rglob('*.clip')}
    if not retained:
        pair.dest.unlink()
    replacement = _build_minimal_mp4(b'replaced')
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(replacement)
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.clear()
    pair.mounted.add(pair.edit)
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert case['covered'] == [1]
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('preserved', 0), ('preserved', 0)]
    assert all(p.read_bytes() == data for p, data in first.items())
    assert replacement in {p.read_bytes() for p in Path(root).rglob('*.clip')}
    assert pair.claim() is None


def test_reapproval_after_remount_reuses_verified_bytes(historical_pair, monkeypatch):
    from services import archive_conflicts, archive_versions

    pair = historical_pair
    root = str(pair.dest.parents[2])
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    mount_id = archive_versions._mount_id
    publish = archive_versions.preserve

    def remount_after_publish(*args):
        outputs = publish(*args)
        monkeypatch.setattr(archive_versions, '_mount_id', lambda fd: mount_id(fd) + 1)
        return outputs

    monkeypatch.setattr(archive_versions, 'preserve', remount_after_publish)
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    report = _review(pair)
    assert len(report['history'][0]['outputs']) == 2
    assert 'unverified' in report['history'][0]['result']
    refreshed, = report['cases']
    assert refreshed['revision'] != case['revision']
    copies = {p: p.stat().st_ino for p in Path(root).rglob('*.clip')}
    monkeypatch.setattr(archive_versions, 'preserve', publish)
    archive_conflicts.submit(pair.db, root, refreshed['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, root, None)
    assert {p: p.stat().st_ino for p in Path(root).rglob('*.clip')} == copies
    assert _statuses(pair) == [('pending', 0), ('preserved', 0)]


def test_changed_mount_config_keeps_review_visible(historical_pair, monkeypatch):
    from services import archive_conflicts

    pair = historical_pair
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    original, = _review(pair)['cases']
    monkeypatch.setattr(config, 'MNT_DIR', '/private/moved')
    report = _review(pair)
    assert report['count'] == archive_conflicts.count(pair.db) == 1
    case, = report['cases']
    assert not case['can_preserve'] and not case['can_recheck']
    assert {j['id'] for j in case['jobs']} == {1, 2}
    assert '/private' not in str(report) and str(pair.edit.parent) not in str(report)
    with pytest.raises(archive_conflicts.Stale):
        archive_conflicts.submit(pair.db, str(pair.dest.parents[2]), original['revision'], 'preserve')


def test_backfill_while_reserved_restores_retry(historical_pair):
    from services import archive_conflicts, pipeline_queue_service

    pair = historical_pair
    root = str(pair.dest.parents[2])
    _existing_archive(pair, _build_minimal_mp4(b'distinct'))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, root, case['revision'], 'preserve')
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DELETE FROM pipeline_queue WHERE legacy_id=1')
    assert pipeline_queue_service._backfill_archive_queue(pair.db) == 1
    assert pair.claim() is None
    archive_conflicts.run_next(pair.db, root, None)
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute("SELECT status, claimed_by FROM pipeline_queue").fetchall() == [
            ('pending', None), ('pending', None)]
    assert _review(pair)['cases'][0]['can_preserve']


def test_opaque_aliases_require_conflict_review(historical_pair):
    pair = historical_pair
    pair.paths[1].write_bytes(bytes(range(len(pair.clip))))
    os.utime(pair.paths[1], (1000, 1000))
    assert pair.process() == 'pending'
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]
    assert not pair.dest.exists()
    with sqlite3.connect(pair.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM archive_reviews").fetchone()[0] == 1


@pytest.mark.usefixtures("synchronized_clock")
def test_reserved_prune(historical_pair, monkeypatch):
    from hashlib import sha256
    from services import archive_conflicts, archive_watchdog

    pair = historical_pair
    root = pair.dest.parents[2]
    old = _build_minimal_mp4(b'distinct')
    _existing_archive(pair, old)
    os.utime(pair.dest, (1000, 1000))
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    archive_queue.recover_archive_claims(pair.db)
    monkeypatch.setattr(archive_watchdog, '_resolve_delete_unsynced', lambda: True)
    summary = archive_watchdog._run_retention_prune(str(root), pair.db, 30)
    archive_conflicts.run_next(pair.db, str(root), None)
    assert summary['deleted_count'] == 0
    assert pair.dest.read_bytes() == old
    assert sorted(sha256(p.read_bytes()).digest() for p in root.rglob('*.clip')) == sorted(
        sha256(data).digest() for data in (old, pair.clip))
    assert _statuses(pair) == [('pending', 0), ('preserved', 0)]
    assert archive_watchdog._run_retention_prune(str(root), pair.db, 30)['deleted_count'] == 0
    assert pair.dest.read_bytes() == old


@pytest.mark.parametrize('reserve_on_acquire', [1, 2], ids=['after_scan', 'during_yield'])
def test_capacity_sees_new_reservation(historical_pair, monkeypatch, reserve_on_acquire):
    from services import archive_conflicts, archive_watchdog, task_coordinator

    pair = historical_pair
    root = pair.dest.parents[2]
    old = _build_minimal_mp4(b'distinct')
    _existing_archive(pair, old)
    os.utime(pair.dest, (1000, 1000))
    other = root / 'SavedClips/other/front.mp4'
    other.parent.mkdir()
    other.write_bytes(pair.clip)
    os.utime(other, (900, 900))
    monkeypatch.setattr(archive_watchdog, '_resolve_delete_unsynced', lambda: True)
    monkeypatch.setattr(archive_watchdog, '_resolve_free_space_target_pct', lambda: 10)
    monkeypatch.setattr(archive_watchdog, '_resolve_max_archive_size_gb', lambda: 0)
    monkeypatch.setattr(archive_watchdog, '_safe_disk_usage',
                        lambda _: SimpleNamespace(total=10**6, free=0))
    monkeypatch.setattr(archive_watchdog, '_RETENTION_YIELD_EVERY_N_FILES', 1)
    acquire = task_coordinator.acquire_task
    calls = 0

    def reserve(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == reserve_on_acquire:
            assert pair.process() == 'pending'
            case, = _review(pair)['cases']
            archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
        return acquire(*args, **kwargs)

    monkeypatch.setattr(task_coordinator, 'acquire_task', reserve)
    result = archive_watchdog._run_capacity_prune(str(root), pair.db)
    assert calls >= reserve_on_acquire
    assert result['capacity_deleted_count'] == 1
    assert result['capacity_freed_bytes'] == len(pair.clip)
    assert not other.exists()
    assert pair.dest.read_bytes() == old
    archive_conflicts.run_next(pair.db, str(root), None)
    assert {p.read_bytes() for p in root.rglob('*.clip')} == {old, pair.clip}


@pytest.mark.usefixtures("synchronized_clock")
def test_cleanup_during_interrupted_preservation(historical_pair, monkeypatch):
    from hashlib import sha256
    from services import archive_conflicts, archive_watchdog

    pair = historical_pair
    root = pair.dest.parents[2]
    edit = _build_minimal_mp4(b'editview')
    pair.paths[0].parent.mkdir(parents=True)
    pair.paths[0].write_bytes(edit)
    os.utime(pair.paths[0], (1000, 1000))
    pair.mounted.add(pair.edit)
    old = _build_minimal_mp4(b'distinct')
    _existing_archive(pair, old)
    os.utime(pair.dest, (1000, 1000))
    monkeypatch.setattr(archive_watchdog, '_resolve_delete_unsynced', lambda: True)

    def prune():
        return archive_watchdog._run_retention_prune(str(root), pair.db, 30)['deleted_count']

    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    assert prune() == 0
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    with sqlite3.connect(pair.db) as conn:
        conn.execute("""
            CREATE TRIGGER cut BEFORE UPDATE OF result ON archive_decisions
            BEGIN SELECT RAISE(ABORT, 'power cut'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match='power cut'):
        archive_conflicts.run_next(pair.db, str(root), None)
    with sqlite3.connect(pair.db) as conn:
        conn.execute('DROP TRIGGER cut')

    def outputs():
        return {p: (p.stat().st_ino, sha256(p.read_bytes()).digest()) for p in root.rglob('*.clip')}

    copies = outputs()
    assert len(copies) == 3
    assert {digest for _, digest in copies.values()} == {
        sha256(data).digest() for data in (old, edit, pair.clip)}
    for _ in range(2):
        archive_queue.recover_archive_claims(pair.db)
        assert prune() == 0
        assert pair.dest.read_bytes() == old
    for _ in range(2):
        archive_conflicts.run_next(pair.db, str(root), None)
        archive_queue.recover_archive_claims(pair.db)
    assert _statuses(pair) == [('preserved', 0), ('preserved', 0)]
    assert _review(pair)['count'] == 0
    assert prune() == 1
    assert not pair.dest.exists()
    assert outputs() == copies
    assert [p.read_bytes() for p in pair.paths] == [edit, pair.clip]


def test_critical_cleanup_after_preservation_runs_out_of_space(historical_pair, monkeypatch):
    from services import archive_conflicts, archive_watchdog

    pair = historical_pair
    root = pair.dest.parents[2]
    old = _build_minimal_mp4(b'distinct')
    _existing_archive(pair, old)
    assert pair.process() == 'pending'
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    disk = SimpleNamespace(total=10**9, free=0, used=10**9)
    monkeypatch.setattr(archive_worker.shutil, 'disk_usage', lambda _: disk)
    monkeypatch.setattr(archive_worker, '_resolve_disk_thresholds_mb', lambda: (2, 1))
    monkeypatch.setattr(archive_worker, '_disk_space_pause_until', 0)
    monkeypatch.setattr(archive_worker, '_state', archive_worker._state.copy())
    archive_conflicts.run_next(pair.db, str(root), None)
    assert 'Insufficient space' in _review(pair)['history'][0]['result']
    assert _statuses(pair) == [('pending', 0), ('pending', 0)]

    other = root / 'SavedClips/other/front.mp4'
    other.parent.mkdir()
    other.write_bytes(pair.clip)
    monkeypatch.setattr(archive_watchdog, '_archive_root', str(root))
    monkeypatch.setattr(archive_watchdog, '_db_path', pair.db)
    monkeypatch.setattr(archive_watchdog, '_retention_state', archive_watchdog._retention_state.copy())
    monkeypatch.setattr(archive_watchdog, '_resolve_delete_unsynced', lambda: True)
    monkeypatch.setattr(archive_watchdog, '_resolve_free_space_target_pct', lambda: 10)
    monkeypatch.setattr(archive_watchdog, '_resolve_max_archive_size_gb', lambda: 0)
    monkeypatch.setattr(archive_worker, '_maybe_trigger_critical_cleanup',
                        lambda _: archive_watchdog.force_prune_now())
    source = pair.paths[1].with_name('next.mp4')
    source.write_bytes(pair.clip)
    os.utime(source, (1000, 1000))
    assert archive_queue.enqueue_for_archive(str(source), priority=0, db_path=pair.db)
    claim = pair.claim()
    assert claim['source_path'] == str(source)
    assert pair.process(claim) == 'pending'
    assert archive_worker.get_disk_pause_state()['last_free_mb'] == 0
    assert not other.exists()
    assert pair.dest.read_bytes() == old
    assert _statuses(pair) == [('pending', 0)] * 3
    disk.free, disk.used = disk.total, 0
    case, = _review(pair)['cases']
    archive_conflicts.submit(pair.db, str(root), case['revision'], 'preserve')
    archive_conflicts.run_next(pair.db, str(root), None)
    assert {p.read_bytes() for p in root.rglob('*.clip')} == {old, pair.clip}


@pytest.mark.usefixtures("synchronized_clock")
def test_single_replay_review_survives_low_space_and_another_cut(replay, monkeypatch):
    from hashlib import sha256
    from services import archive_conflicts, archive_watchdog

    job = replay
    job.publish()
    first = job.dest.read_bytes()
    second = _build_minimal_mp4(b'BBBB')
    job.src.write_bytes(second)
    os.utime(job.src, ns=(job.dest.stat().st_mtime_ns,) * 2)
    monkeypatch.setattr(archive_watchdog, '_resolve_delete_unsynced', lambda: True)

    def prune():
        return archive_watchdog._run_retention_prune(job.root, job.db, 30)['deleted_count']

    def reserve():
        case, = job.report()['cases']
        assert case['path'] == job.relative and case['covered'] == [case['jobs'][0]['id']]
        args = job.db, job.root, case['revision'], 'preserve'
        assert archive_conflicts.submit(*args) == archive_conflicts.submit(*args)
        assert job.claim() is None

    def copies():
        return {p: (p.stat().st_ino, sha256(p.read_bytes()).digest()) for p in Path(job.root).rglob('*.clip')}

    assert prune() == 0
    assert job.run() == 'pending'
    assert prune() == 0
    reserve()
    link = os.link

    def full(src, dest, **kwargs):
        if dest == 'archive.clip':
            raise OSError(errno.ENOSPC, 'disk full')
        return link(src, dest, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', full)
        archive_conflicts.run_next(job.db, job.root, None)
    assert 'Insufficient space' in job.report()['history'][0]['result']
    partial = copies()
    assert len(partial) == 1
    for _ in range(2):
        archive_queue.recover_archive_claims(job.db)
        assert prune() == 0
        assert job.dest.read_bytes() == first and job.src.read_bytes() == second
        assert job.run() == 'pending'
        assert copies() == partial
    reserve()
    with sqlite3.connect(job.db) as db:
        db.execute("""CREATE TRIGGER cut BEFORE UPDATE OF result ON archive_decisions
                      BEGIN SELECT RAISE(ABORT, 'power cut'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='power cut'):
        archive_conflicts.run_next(job.db, job.root, None)
    with sqlite3.connect(job.db) as db:
        db.execute('DROP TRIGGER cut')
    full_set = copies()
    assert partial.items() <= full_set.items()
    assert len(full_set) == 2
    assert {h for _, h in full_set.values()} == {sha256(data).digest() for data in (first, second)}
    for _ in range(2):
        archive_queue.recover_archive_claims(job.db)
        assert prune() == 0
    for _ in range(2):
        archive_conflicts.run_next(job.db, job.root, None)
        assert job.claim() is None
    assert job.report()['count'] == 0
    with sqlite3.connect(job.db) as db:
        assert db.execute('SELECT status,attempts FROM archive_queue').fetchall() == [('preserved', 0)]
        assert db.execute('SELECT stage,status FROM pipeline_queue').fetchall() == [('archive_done', 'preserved')]
        assert db.execute('SELECT file_path FROM indexing_queue').fetchall() == []
    assert job.dest.read_bytes() == first and job.src.read_bytes() == second
    assert prune() == 1
    assert copies() == full_set


def test_single_replay_review_checks_edit_mount_at_decision_time(replay):
    from services import archive_conflicts

    job = replay
    job.publish()
    job.src.write_bytes(_build_minimal_mp4(b'edit'))
    assert job.run() == 'pending'
    case, = job.report()['cases']
    mount, = job.mounted
    edit = mount.with_name('part1')
    mount.rename(edit)
    job.mounted.clear()
    job.mounted.add(edit)
    with pytest.raises(archive_conflicts.Stale):
        archive_conflicts.submit(job.db, job.root, case['revision'], 'preserve')
    current, = job.report()['cases']
    assert current['can_preserve'] and len(current['jobs']) == 1
    archive_conflicts.submit(job.db, job.root, current['revision'], 'preserve')
    archive_conflicts.run_next(job.db, job.root, None)
    assert job.report()['count'] == 0
    assert {p.name for p in Path(job.root).rglob('*.clip')} == {'part1.clip', 'archive.clip'}


def test_single_replay_preservation_shares_worker_with_neighbor(replay, monkeypatch):
    from services import archive_conflicts, archive_versions, task_coordinator

    job = replay
    job.src.write_bytes(_build_minimal_mp4(b'A' * 256))
    job.publish()
    job.src.write_bytes(_build_minimal_mp4(b'B' * 256))
    assert job.run() == 'pending'
    case, = job.report()['cases']
    archive_conflicts.submit(job.db, job.root, case['revision'], 'preserve')
    neighbor = job.src.with_name('neighbor.ts')
    neighbor.write_bytes(b'neighbor')
    assert archive_queue.enqueue_for_archive(str(neighbor), db_path=job.db)
    now = 0
    turns = []
    pauses = []
    stop = threading.Event()
    acquire = task_coordinator.acquire_task
    release = task_coordinator.release_task
    started = None

    def start(*args, **kwargs):
        nonlocal started
        assert acquire(*args, **kwargs)
        started = now
        return True

    def finish(name):
        nonlocal started
        release(name)
        turns.append(now - started)
        started = None
        if job.report()['count'] == 0 or len(turns) > 110:
            stop.set()

    def wait(timeout):
        nonlocal now
        if started is None:
            pauses.append(timeout)
        now += timeout
        return stop.is_set()

    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: 10**10 + now)
    monkeypatch.setattr(archive_versions, 'time', clock)
    monkeypatch.setattr(archive_worker, 'time', clock)
    monkeypatch.setattr(archive_versions, '_CHUNK', 32)
    monkeypatch.setattr(config, 'ARCHIVE_QUEUE_COPY_CHUNK_BYTES', 32)
    monkeypatch.setattr(archive_worker, '_read_config_or_defaults', lambda: (32, 3, 1, 0.1, 0, 1, 0.25, 1))
    monkeypatch.setattr(archive_worker, '_disk_fullness_pct', lambda _: 95)
    monkeypatch.setattr(archive_worker, '_stop_event', stop)
    monkeypatch.setattr(archive_worker, '_wait_with_wake', wait)
    monkeypatch.setattr(stop, 'wait', wait)
    monkeypatch.setattr(task_coordinator, 'acquire_task', start)
    monkeypatch.setattr(task_coordinator, 'release_task', finish)
    monkeypatch.setattr(archive_worker, '_use_pipeline_reader_enabled', lambda: job.pipeline)
    archive_worker._drain_queue(job.db, job.root, None, 'worker', archive_worker._CopyState())
    assert max(turns) <= 1 and 0.5 in pauses
    assert job.report()['count'] == 0
    assert job.dest.with_name(neighbor.name).read_bytes() == neighbor.read_bytes()
    assert {p.read_bytes() for p in Path(job.root).rglob('*.clip')} == {job.src.read_bytes(), job.dest.read_bytes()}
