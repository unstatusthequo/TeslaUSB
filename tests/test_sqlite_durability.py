"""Interrupted migrations and cloud recovery on disposable databases."""
from contextlib import closing
import errno
import os
import sqlite3

import pytest

import config
from services import cloud_archive_service as cloud, mapping_migrations as geo
from test_mapping_wave3 import _build_v14_db, _seed_waypoints


@pytest.mark.parametrize("kind", ["migration", "clock"])
def test_committed_wal_in_snapshot(tmp_path, kind):
    from services import clock_skew_repair
    db = str(tmp_path / 'wal.db')
    with closing(sqlite3.connect(db)) as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('CREATE TABLE marker(id INTEGER)')
        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        c.execute('INSERT INTO marker VALUES(1)')
        c.commit()
        backup = geo._backup_db(db, 99) if kind == 'migration' else clock_skew_repair._backup_db(db)
        with closing(sqlite3.connect(backup)) as copy:
            assert copy.execute('PRAGMA integrity_check').fetchone() == ('ok',)
            assert copy.execute('SELECT * FROM marker').fetchall() == [(1,)]


def test_busy_database_with_no_quarantine_space(tmp_path, monkeypatch):
    db = str(tmp_path / 'cloud.db')
    with closing(sqlite3.connect(db)) as c:
        c.execute('CREATE TABLE marker(id INTEGER)')
    connect = sqlite3.connect

    def busy(path, *args, **kw):
        if path == db and kw.get('timeout') == 5:
            raise sqlite3.OperationalError('database is locked')
        return connect(path, *args, **kw)

    def blocked(*args):
        raise OSError(errno.ENOSPC, 'no space')

    monkeypatch.setattr(sqlite3, 'connect', busy)
    monkeypatch.setattr(os, 'rename', blocked)
    with pytest.raises(sqlite3.OperationalError, match='locked'):
        cloud._init_cloud_tables(db)
    with closing(connect(db)) as c:
        assert c.execute('SELECT * FROM marker').fetchall() == []


def test_unreadable_tracking_stays_in_place(tmp_path):
    db = tmp_path / 'cloud.db'
    db.write_bytes(b'damaged header')
    with pytest.raises(sqlite3.DatabaseError):
        cloud._init_cloud_tables(str(db))
    assert db.read_bytes() == b'damaged header'


def test_v12_priority_and_version_move_together(tmp_path, monkeypatch):
    db = str(tmp_path / 'geo.db')
    _build_v14_db(db)
    _seed_waypoints(db, trip_id=1, count=2)
    with closing(sqlite3.connect(db)) as c:
        # Archive DDL from the v12 schema immediately before 6a6bd95.
        c.executescript("""
            UPDATE schema_version SET version=12;
            CREATE TABLE IF NOT EXISTS archive_queue (
                id INTEGER PRIMARY KEY,
                source_path TEXT UNIQUE NOT NULL,
                dest_path TEXT,
                priority INTEGER DEFAULT 3,
                status TEXT DEFAULT 'pending',
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                previous_last_error TEXT,
                enqueued_at TEXT NOT NULL,
                claimed_at TEXT,
                claimed_by TEXT,
                copied_at TEXT,
                expected_size INTEGER,
                expected_mtime REAL
            );
            INSERT INTO archive_queue(source_path, priority, enqueued_at)
                VALUES ('test.mp4', 2, '0');
        """)

    def cut(conn):
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(geo, '_migrate_v14_to_v15', cut)
        with pytest.raises(SystemExit):
            geo._init_db(db)
    query = 'SELECT version,priority FROM schema_version, archive_queue'
    with closing(sqlite3.connect(db)) as c:
        assert c.execute(query).fetchone() == (12, 2)
    for _ in range(2):
        with closing(geo._init_db(db)) as c:
            assert tuple(c.execute(query).fetchone()) == (geo._SCHEMA_VERSION, 1)
            assert c.execute('SELECT count(*) FROM waypoints').fetchone()[0] == 2


def test_snapshot_failure_blocks_migration(tmp_path, monkeypatch):
    db = str(tmp_path / 'geo.db')
    _build_v14_db(db)
    monkeypatch.setattr(geo, '_backup_db', lambda *_: None)
    with pytest.raises(sqlite3.DatabaseError):
        geo._init_db(db)
    with closing(sqlite3.connect(db)) as c:
        assert c.execute('SELECT version FROM schema_version').fetchone() == (14,)


@pytest.mark.parametrize('cut_after_commit', [False, True])
def test_upload_recovery_retries_and_repairs_mirror(tmp_path, monkeypatch, cut_after_commit):
    db = str(tmp_path / 'cloud.db')
    pipeline = str(tmp_path / 'geo.db')
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', pipeline)
    monkeypatch.setattr(cloud, '_startup_recovery_done', True)
    with closing(geo._init_db(pipeline)) as c:
        c.execute("""INSERT INTO pipeline_queue
            (source_path,stage,status,legacy_table,enqueued_at,claimed_by,claimed_at)
            VALUES ('test','cloud_pending','in_progress','cloud_synced_files',0,'cloud_archive',1)""")
        c.commit()
    with closing(cloud._init_cloud_tables(db)) as c:
        c.executescript("""
            INSERT INTO cloud_synced_files(file_path,status,retry_count) VALUES('test','uploading',2);
            CREATE TRIGGER fail BEFORE UPDATE ON cloud_synced_files
                BEGIN SELECT RAISE(ABORT,'injected failure'); END;
        """)
    cloud._startup_recovery_done = False
    with pytest.raises(sqlite3.IntegrityError):
        cloud._init_cloud_tables(db)
    with closing(sqlite3.connect(db)) as c:
        c.execute('DROP TRIGGER fail')
        # A prior process committed the reset and died before the mirror update.
        if cut_after_commit:
            c.execute("UPDATE cloud_synced_files SET status='pending'")
        c.commit()
    for _ in range(2):
        with closing(cloud._init_cloud_tables(db)) as c:
            assert tuple(c.execute('SELECT status,retry_count FROM cloud_synced_files').fetchone()) == ('pending', 2)
        with closing(sqlite3.connect(pipeline)) as c:
            assert c.execute('SELECT status,claimed_by,claimed_at FROM pipeline_queue').fetchone() == ('pending', None, None)
