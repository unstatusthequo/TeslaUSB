import errno
from pathlib import Path
import sqlite3
import threading

import pytest

from services import archive_queue as queue, archive_worker as worker
from services.mapping_service import _init_db
from test_archive_worker import replay


@pytest.fixture
def interrupted(tmp_path):
    path = str(tmp_path / 'geodata.db')
    _init_db(path).close()
    source = tmp_path / 'TeslaCam' / 'SavedClips' / 'clip.mp4'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'original')
    assert queue.enqueue_for_archive(str(source), db_path=path)
    row = worker._claim_via_pipeline_reader('previous', path)
    assert row
    with sqlite3.connect(path) as db:
        db.execute("UPDATE archive_queue SET claimed_at='2099-01-01', attempts=2")
        db.execute("UPDATE pipeline_queue SET claimed_at=4102444800")
        db.execute("""INSERT INTO pipeline_queue(source_path, stage, status, enqueued_at, claimed_by)
                      VALUES ('upload', 'cloud_pending', 'in_progress', 0, 'uploader')""")
    return path, source, row


def test_restart_before_claim_timeout(interrupted, tmp_path, monkeypatch):
    path, source, row = interrupted
    stop = threading.Event()
    monkeypatch.setattr(worker, '_stop_event', stop)
    monkeypatch.setattr(worker, '_apply_low_priority', lambda: None)
    monkeypatch.setattr(worker, '_drain_queue', lambda *_: None)
    for _ in range(2):
        worker._run_worker_loop(path, str(tmp_path / 'archive'), None, 'next')
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT status, attempts, claimed_by FROM archive_queue').fetchone() == (
                'pending', 2, None)
            assert db.execute('SELECT status, attempts, claimed_by FROM pipeline_queue ORDER BY id').fetchall() == [
                ('pending', 1, None), ('in_progress', 0, 'uploader')]
    assert source.read_bytes() == b'original'


def test_unavailable_recording_drive_is_not_a_lost_clip(interrupted, tmp_path):
    path, source, row = interrupted
    drive = tmp_path / 'TeslaCam'
    drive.rename(tmp_path / 'offline')
    result = worker.process_one_claim(row, path, str(tmp_path / 'archive'), None,
                                      chunk_size=1024, max_attempts=3)
    assert result == 'pending'
    assert queue.list_queue(db_path=path)[0]['attempts'] == 2
    assert (tmp_path / 'offline' / 'SavedClips' / source.name).read_bytes() == b'original'


def test_cut_between_legacy_commit_and_mirror(interrupted):
    path, source, row = interrupted
    with sqlite3.connect(path) as db:
        db.execute("UPDATE archive_queue SET status='copied'")
    for _ in range(2):
        queue.recover_archive_claims(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stage, status FROM pipeline_queue WHERE source_path=?",
                          (str(source),)).fetchone() == ('archive_done', 'done')


def test_second_cut_rolls_back_both_claims(interrupted):
    path, source, row = interrupted
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TRIGGER cut BEFORE UPDATE ON pipeline_queue
                      BEGIN SELECT RAISE(ABORT, 'cut'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        queue.recover_archive_claims(path)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status FROM archive_queue').fetchone() == ('claimed',)
        db.execute('DROP TRIGGER cut')
    assert queue.recover_archive_claims(path)['requeued'] == 1
    assert queue.recover_archive_claims(path)['requeued'] == 0


@pytest.mark.parametrize('error', [errno.ENOSPC, errno.EXDEV])
def test_recovery_retries_without_draining_on_storage_errors(interrupted, tmp_path, monkeypatch, error):
    from blueprints import system_health
    from services import archive_watchdog

    path, source, _ = interrupted
    archive = tmp_path / 'archive'
    archive.mkdir()
    partial = archive / 'clip.mp4.partial'
    partial.write_bytes(b'incomplete')
    rename = worker.os.rename
    reports = []

    def fail_move(*args, **kwargs):
        raise OSError(error, 'cannot preserve partial')

    def retry(timeout):
        reports.append(system_health._archive_block())
        assert partial.read_bytes() == b'incomplete'
        assert queue.list_queue(db_path=path)[0]['status'] == 'claimed'
        monkeypatch.setattr(worker.os, 'rename', rename)
        return False

    stop = threading.Event()
    monkeypatch.setattr(worker, '_state', worker._state.copy())
    monkeypatch.setattr(worker, '_worker_thread', threading.current_thread())
    monkeypatch.setattr(worker, '_stop_event', stop)
    monkeypatch.setattr(stop, 'wait', retry)
    monkeypatch.setattr(worker, '_apply_low_priority', lambda: None)
    monkeypatch.setattr(worker.os, 'rename', fail_move)
    monkeypatch.setattr(worker, '_drain_queue', lambda *_: reports.append(system_health._archive_block()))
    monkeypatch.setattr(archive_watchdog, 'get_status', lambda: {})
    monkeypatch.setattr(queue, 'get_queue_status', lambda *args: {})
    monkeypatch.setattr(queue, 'count_source_gone_recent', lambda *_: 0)
    worker._run_worker_loop(path, str(archive), None, 'next')
    blocked, ready = reports
    assert blocked['severity'] == 'error'
    assert blocked['recovery']['status'] == 'blocked'
    assert blocked['recovery']['cause'] == errno.errorcode[error]
    if error == errno.EXDEV:
        assert 'another filesystem' in blocked['message']
    assert ready['severity'] == 'warn'
    assert ready['recovery']['partials'] == ready['recovery']['requeued'] == 1
    assert source.read_bytes() == b'original'
    assert next(archive.rglob('*.partial')).read_bytes() == b'incomplete'


def test_configured_archive_root_can_be_a_symlink(tmp_path):
    storage = tmp_path / 'storage'
    storage.mkdir()
    (storage / 'clip.partial').write_bytes(b'staged')
    root = tmp_path / 'archive'
    root.symlink_to(storage)
    assert worker._preserve_partial_copies(str(root)) == 1
    assert next((storage / '.staging/recovered').rglob('*.partial')).read_bytes() == b'staged'


def test_late_mount_keeps_event_directory(tmp_path):
    source = tmp_path / 'TeslaCam' / 'SavedClips' / 'event' / 'front.mp4'
    archive = tmp_path / 'archive'
    assert worker.compute_dest_path(str(source), str(archive), None) == str(
        archive / 'SavedClips' / 'event' / 'front.mp4')


def test_mixed_rescan_cannot_duplicate_completed_work(interrupted, tmp_path):
    path, source, row = interrupted
    assert queue.mark_copied(row['id'], 'archive/clip.mp4', db_path=path)
    other = str(tmp_path / 'other.mp4')
    assert queue.enqueue_many_for_archive([str(source), other], db_path=path) == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stage FROM pipeline_queue WHERE source_path=?",
                          (str(source),)).fetchall() == [('archive_done',)]
        db.execute("""INSERT INTO pipeline_queue(source_path, stage, status, enqueued_at,
                      legacy_table, legacy_id) VALUES (?, 'archive_pending', 'pending', 1,
                      'archive_queue', ?)""", (str(source), row['id']))
    for _ in range(2):
        queue.recover_archive_claims(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stage FROM pipeline_queue WHERE source_path=?",
                          (str(source),)).fetchall() == [('archive_done',)]
    assert worker._claim_via_pipeline_reader('new', path)['source_path'] == other


def test_cut_before_pipeline_enqueue_is_repaired_once(interrupted):
    path, source, _ = interrupted
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM pipeline_queue WHERE stage='archive_pending'")
    assert queue.recover_archive_claims(path)['mirrors_restored'] == 1
    assert queue.recover_archive_claims(path)['mirrors_restored'] == 0
    row = worker._claim_via_pipeline_reader('next', path)
    assert row['source_path'] == str(source)
    assert row['expected_size'] == len(b'original')


def test_unmounted_stale_folder_does_not_prove_rotation(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    drive = tmp_path / 'part1-ro' / 'TeslaCam'
    drive.mkdir(parents=True)
    path = str(tmp_path / 'geodata.db')
    _init_db(path).close()
    assert queue.enqueue_for_archive(str(drive / 'missing.mp4'), db_path=path)

    def claim():
        row = queue.claim_next_for_worker('worker', db_path=path)
        return worker.process_one_claim(row, path, str(tmp_path / 'archive'), str(drive),
                                        chunk_size=1024, max_attempts=3)

    assert claim() == 'pending'
    drive.rmdir()
    monkeypatch.setattr(worker.os.path, 'ismount', lambda p: Path(p) == drive.parent)
    assert claim() == 'source_gone'


@pytest.mark.parametrize('stalled', [False, True])
def test_sigterm_waits_for_archive_or_reports_failure(tmp_path, stalled):
    import subprocess
    import sys

    child = """
import os, signal, sys, threading, time
from pathlib import Path
from services import archive_worker as worker
from web_control import _stop_web
from waitress import create_server
import urllib.request

def finish_chunk():
    worker._stop_event.wait()
    time.sleep(30 if sys.argv[2] == 'True' else 0.1)
    Path(sys.argv[1]).write_bytes(b'finished')

worker._worker_thread = threading.Thread(target=finish_chunk, daemon=True)
worker._worker_thread.start()
signal.signal(signal.SIGTERM, _stop_web)
def application(environ, start_response):
    start_response('200 OK', [('Content-Type', 'text/plain')])
    os.kill(os.getpid(), signal.SIGTERM)
    return [b'ok']

server = create_server(application, host='127.0.0.1', port=0, threads=1)
def trigger():
    try:
        urllib.request.urlopen('http://127.0.0.1:' + server.effective_port, timeout=3)
    except OSError:
        pass

threading.Thread(target=trigger, daemon=True).start()
server.run()
"""
    output = tmp_path / 'last-chunk'
    result = subprocess.run([sys.executable, '-c', child, output, str(stalled)],
                            cwd=Path(worker.__file__).parents[1], timeout=15)
    assert result.returncode == int(stalled)
    if stalled:
        assert not output.exists()
    else:
        assert output.read_bytes() == b'finished'


def test_reenqueued_source_replaces_old_terminal_mirror(interrupted, tmp_path):
    path, source, row = interrupted
    assert queue.mark_source_gone(row['id'], db_path=path)
    assert queue.enqueue_for_archive(str(tmp_path / 'other.mp4'), db_path=path)
    assert queue.delete_source_gone(db_path=path, set_dismissal_tombstone=False) == 1
    assert queue.enqueue_for_archive(str(source), db_path=path)
    current = queue.claim_next_for_worker('worker', db_path=path)
    assert current['source_path'] == str(source)
    assert current['id'] != row['id']
    assert queue.mark_copied(current['id'], 'copy', db_path=path)
    for _ in range(2):
        queue.recover_archive_claims(path)
    with sqlite3.connect(path) as db:
        assert db.execute("""SELECT legacy_id, stage, status FROM pipeline_queue
                             WHERE source_path=?""", (str(source),)).fetchall() == [
            (current['id'], 'archive_done', 'done')]


@pytest.mark.parametrize('restart', [False, True])
def test_reused_archive_id_cannot_claim_the_wrong_source(interrupted, tmp_path, restart):
    path, source, row = interrupted
    other = str(tmp_path / 'other.mp4')
    with sqlite3.connect(path) as db:
        db.execute("UPDATE pipeline_queue SET status='pending' WHERE source_path=?", (str(source),))
        db.execute("DELETE FROM archive_queue")
    assert queue.enqueue_for_archive(other, db_path=path)
    assert queue.list_queue(db_path=path)[0]['id'] == row['id']
    if restart:
        for _ in range(2):
            queue.recover_archive_claims(path)
    claim = worker._claim_via_pipeline_reader('new', path)
    if claim is None:
        assert not restart
        assert queue.list_queue(db_path=path)[0]['status'] == 'pending'
    else:
        assert claim['source_path'] == other


@pytest.mark.parametrize('bad', ['missing_id', 'failed', 'done'])
def test_stale_mirror_cannot_mask_a_retried_clip(interrupted, bad):
    path, source, row = interrupted
    with sqlite3.connect(path) as db:
        if bad == 'missing_id':
            db.execute("UPDATE pipeline_queue SET legacy_id=NULL WHERE stage='archive_pending'")
        elif bad == 'failed':
            db.execute("UPDATE pipeline_queue SET status='failed' WHERE stage='archive_pending'")
        else:
            db.execute("""UPDATE pipeline_queue SET stage='archive_done',status='dead_letter'
                          WHERE stage='archive_pending'""")
    for _ in range(2):
        queue.recover_archive_claims(path)
    assert worker._claim_via_pipeline_reader('next', path)['id'] == row['id']
    assert queue.mark_copied(row['id'], 'dest', db_path=path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stage, status FROM pipeline_queue WHERE source_path=?",
                          (str(source),)).fetchall() == [('archive_done', 'done')]


def test_mount_alias_does_not_flatten_events(tmp_path):
    archive = tmp_path / 'archive'
    active = tmp_path / 'part1' / 'TeslaCam'
    queued = tmp_path / 'part1-ro' / 'TeslaCam'
    for rel in ('SavedClips/one/front.mp4', 'SentryClips/two/front.mp4'):
        assert worker.compute_dest_path(str(queued / rel), str(archive), str(active)) == str(archive / rel)


@pytest.mark.parametrize('edit_first', [False, True])
def test_fresh_database_recovers_before_late_teslacam_mount(tmp_path, monkeypatch, edit_first):
    import config
    from services import archive_producer as producer, mapping_service, video_service

    path = str(tmp_path / 'geodata.db')
    archive = tmp_path / 'archive'
    archive.mkdir()
    mount = tmp_path / 'part1-ro' / 'TeslaCam'
    stop = threading.Event()
    monkeypatch.setattr(worker, '_stop_event', stop)
    monkeypatch.setattr(worker, '_state', worker._state.copy())
    monkeypatch.setattr(worker, '_apply_low_priority', lambda: None)
    monkeypatch.setattr(worker, '_drain_queue', lambda *_: None)
    monkeypatch.setattr(stop, 'wait', lambda timeout: True)
    worker._run_worker_loop(path, str(archive), None, 'new')
    assert worker.get_status()['recovery']['status'] == 'complete'

    monkeypatch.setattr(producer, '_state', producer._state.copy())
    monkeypatch.setattr(producer, '_stop_event', stop)
    monkeypatch.setattr(mapping_service, '_refresh_ro_mount', lambda *_: None)
    edit = tmp_path / 'part1' / 'TeslaCam'

    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(worker.os.path, 'ismount', lambda p: Path(p) == mount.parent)
    monkeypatch.setattr(video_service, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(video_service, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(video_service, 'current_mode', lambda: 'edit' if edit.exists() else 'present')
    if edit_first:
        edit.mkdir(parents=True)
    clips = (
        'SavedClips/one/front.mp4', 'SavedClips/TeslaCam/front.mp4',
        'SentryClips/two/front.mp4',
    )

    def after_scan(timeout):
        if edit.is_symlink():
            return True
        if mount.exists():
            edit.parent.mkdir(exist_ok=True)
            edit.symlink_to(mount, target_is_directory=True)
            return False
        if edit_first:
            edit.rmdir()
        for rel in clips:
            source = mount / rel
            source.parent.mkdir(parents=True)
            source.write_bytes(bytes.fromhex('000000106674797069736f6d00000000000000086d6f6f76')
                               + (8 + len(rel)).to_bytes(4, 'big') + b'mdat' + rel.encode())
        return False

    monkeypatch.setattr(stop, 'wait', after_scan)
    monkeypatch.setattr(producer, '_thread', None)
    assert producer.start_producer(None, db_path=path, rescan_interval_seconds=1)
    producer._thread.join(timeout=5)
    assert not producer._thread.is_alive()
    assert {row['source_path'] for row in queue.list_queue(db_path=path)} == {
        str(mount / rel) for rel in clips
    }
    monkeypatch.setattr(worker, '_enqueue_indexed', lambda *_: None)
    for _ in clips:
        row = worker._claim_via_pipeline_reader('new', path)
        assert row is not None
        assert worker.process_one_claim(row, path, str(archive), None, chunk_size=512,
                                        max_attempts=3, now_fn=lambda: 10**10) == 'copied'
    for rel in clips:
        assert (archive / rel).read_bytes() == (mount / rel).read_bytes()


@pytest.mark.parametrize('status', ['copied', 'source_gone', 'dead_letter', 'skipped_stationary'])
def test_all_terminal_statuses_recover_without_new_attempts(interrupted, status):
    path, source, _ = interrupted
    with sqlite3.connect(path) as db:
        db.execute("UPDATE archive_queue SET status=?, claimed_at=NULL", (status,))
    expected = 'done' if status == 'copied' else status
    assert queue.recover_archive_claims(path)['mirrors_completed'] == 1
    assert not any(queue.recover_archive_claims(path).values())
    with sqlite3.connect(path) as db:
        assert db.execute("""SELECT stage, status, attempts FROM pipeline_queue
                             WHERE source_path=?""", (str(source),)).fetchone() == (
                                 'archive_done', expected, 1)
    assert source.read_bytes() == b'original'


@pytest.mark.parametrize('offline_first', [False, True])
def test_sigterm_during_real_copy_preserves_partial_and_blocks_restart(tmp_path, offline_first):
    import subprocess
    import sys

    source = tmp_path / 'TeslaCam' / 'SavedClips' / 'event' / 'clip.mp4'
    source.parent.mkdir(parents=True)
    from test_archive_worker import _build_minimal_mp4
    original = _build_minimal_mp4(b'synthetic footage' * 1024)
    source.write_bytes(original)
    archive = tmp_path / 'archive'
    destination = archive / 'SavedClips' / 'event' / source.name
    destination.parent.mkdir(parents=True)
    previous = destination.with_name('previous.mp4')
    previous.write_bytes(b'previous')
    path = str(tmp_path / 'geodata.db')
    _init_db(path).close()
    if offline_first:
        offline = tmp_path / 'unmounted' / 'TeslaCam' / 'SentryClips' / 'earlier.mp4'
        assert queue.enqueue_for_archive(str(offline), db_path=path, priority=0)
    assert queue.enqueue_for_archive(str(source), db_path=path)
    child = """
import os, signal, sys, threading
from services import archive_worker as worker
from web_control import _stop_web
path, archive = sys.argv[1:]
copy = worker._atomic_copy
ready = threading.Event()
def pause(_):
    assert ready.wait(3)
    os.kill(os.getpid(), signal.SIGTERM)
    assert worker._stop_event.wait(3)
def interruptible(*args, **kwargs):
    kwargs.update(sleep_fn=pause, chunk_pause_always=True, chunk_pause_seconds=0.1)
    return copy(*args, **kwargs)
worker._atomic_copy = interruptible
worker._read_config_or_defaults = lambda: (1024, 3, 1, 0, 0, 1, 0.1, 60)
signal.signal(signal.SIGTERM, _stop_web)
worker.start_worker(path, archive)
try:
    ready.set()
    signal.pause()
except SystemExit as stopped:
    assert stopped.code == 0
    assert not worker.start_worker(path, archive), 'late mode switch restarted the worker'
else:
    raise AssertionError('missed SIGTERM')
"""
    subprocess.run([sys.executable, '-c', child, path, archive], check=True, timeout=15,
                   cwd=Path(worker.__file__).parents[1])
    rows = queue.list_queue(db_path=path)
    assert len(rows) == 1 + int(offline_first)
    assert all((row['status'], row['attempts']) == ('pending', 0) for row in rows)
    assert source.read_bytes() == original
    assert previous.read_bytes() == b'previous'
    assert not destination.exists()
    assert worker._preserve_partial_copies(str(archive)) == 1
    partial, = (archive / '.staging/recovered').rglob('*.partial')
    assert partial.read_bytes() == original[:1024]
    assert worker._preserve_partial_copies(str(archive)) == 1
    assert partial.read_bytes() == original[:1024]


def test_general_startup_recovery_leaves_archive_to_its_transaction(interrupted):
    from services import pipeline_queue_service as pipeline

    path, source, _ = interrupted
    with sqlite3.connect(path) as db:
        db.execute('UPDATE pipeline_queue SET claimed_at=1')
    assert pipeline.recover_stale_claims_pipeline(
        db_path=path, exclude_stage=pipeline.STAGE_ARCHIVE_PENDING) == 1
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status FROM pipeline_queue WHERE source_path=?',
                          (str(source),)).fetchone() == ('in_progress',)
        assert db.execute('SELECT status FROM archive_queue').fetchone() == ('claimed',)
    actions = queue.recover_archive_claims(path)
    assert actions['requeued'] == actions['mirrors_released'] == 1


def test_unavailable_drive_waits_between_claims(interrupted, tmp_path, monkeypatch):
    path, source, _ = interrupted
    (tmp_path / 'TeslaCam').rename(tmp_path / 'offline')
    stop = threading.Event()
    monkeypatch.setattr(worker, '_stop_event', stop)
    monkeypatch.setattr(worker, '_pause_event', threading.Event())
    monkeypatch.setattr(worker, '_state', worker._state.copy())
    monkeypatch.setattr(worker, '_apply_low_priority', lambda: None)
    monkeypatch.setattr(worker, '_read_config_or_defaults', lambda: (128, 3, 1, 0, 0, 30, 0, 60))
    monkeypatch.setattr(worker, '_use_pipeline_reader_enabled', lambda: True)
    waits = []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) >= 3:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, 'wait', wait)
    worker._run_worker_loop(path, str(tmp_path / 'archive'), None, 'new')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status, attempts FROM pipeline_queue WHERE source_path=?',
                          (str(source),)).fetchone() == ('pending', 2)
        assert db.execute('SELECT status, attempts FROM archive_queue').fetchone() == ('pending', 2)
    assert worker.get_status()['source_unavailable']
    assert sum(waits) > 0


@pytest.mark.parametrize('failure', ['queue', 'mirror', 'ignored_delete'])
def test_replay_commit_failure_is_not_indexed(replay, failure):
    job = replay
    with sqlite3.connect(job.db) as db:
        if failure == 'queue':
            db.execute("""CREATE TRIGGER cut BEFORE UPDATE ON archive_queue
                          WHEN NEW.status='copied' BEGIN SELECT RAISE(ABORT,'cut'); END""")
        elif failure == 'ignored_delete':
            db.execute("""CREATE TRIGGER cut BEFORE DELETE ON pipeline_queue
                          BEGIN SELECT RAISE(IGNORE); END""")
        else:
            db.execute("""CREATE TRIGGER cut BEFORE INSERT ON pipeline_queue
                          WHEN NEW.stage='archive_done' BEGIN SELECT RAISE(ABORT,'cut'); END""")
            db.execute("""CREATE TRIGGER cut_update BEFORE UPDATE ON pipeline_queue
                          WHEN NEW.stage='archive_done' BEGIN SELECT RAISE(ABORT,'cut'); END""")
    assert job.run() == 'pending'
    inode = job.dest.stat().st_ino
    with sqlite3.connect(job.db) as db:
        assert db.execute('SELECT * FROM indexing_queue').fetchall() == []
        assert db.execute('SELECT status,attempts FROM archive_queue').fetchall() == [('pending', 0)]
        assert db.execute('SELECT stage,status FROM pipeline_queue').fetchall() == [('archive_pending', 'pending')]
        db.execute('DROP TRIGGER cut')
        db.execute('DROP TRIGGER IF EXISTS cut_update')
    for _ in range(2):
        queue.recover_archive_claims(job.db)
    assert job.run() == 'copied'
    assert job.dest.stat().st_ino == inode
    with sqlite3.connect(job.db) as db:
        assert db.execute('SELECT file_path FROM indexing_queue').fetchall() == [(str(job.dest),)]
        assert db.execute('SELECT stage,status FROM pipeline_queue WHERE legacy_table="archive_queue"').fetchall() == [
            ('archive_done', 'done')]


@pytest.mark.parametrize('offline', [False, True])
def test_replay_unavailable_source_never_certifies_archive(replay, offline):
    job = replay
    job.publish()
    original = job.dest.read_bytes()
    inode = job.dest.stat().st_ino
    if offline:
        job.mounted.clear()
    else:
        job.src.unlink()
    for _ in range(2):
        assert job.run() == 'pending'
        queue.recover_archive_claims(job.db)
        assert job.dest.read_bytes() == original and job.dest.stat().st_ino == inode
        with sqlite3.connect(job.db) as db:
            assert db.execute('SELECT * FROM indexing_queue').fetchall() == []
            assert db.execute('SELECT status,attempts FROM archive_queue').fetchall() == [('pending', 0)]
    if offline:
        assert job.report()['count'] == 0
        job.mounted.add(job.src.parents[3])
    else:
        case, = job.report()['cases']
        assert 'unverified' in case['reason'] and not case['can_preserve']
        job.src.write_bytes(original)
    assert job.run() == 'copied'
    assert job.report()['count'] == 0
