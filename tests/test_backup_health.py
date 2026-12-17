import json
import sqlite3
import time
from contextlib import closing

import pytest

import config
from services import cloud_archive_service as cloud, cloud_rclone_service as rclone, crypto_utils


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / 'cloud.db'
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_DB_PATH', str(path))
    settings = tmp_path / 'config.yaml'
    settings.write_text('cloud_archive: {provider: simulated, remote_path: sample}')
    monkeypatch.setattr(config, 'CONFIG_YAML', str(settings))
    monkeypatch.setattr(rclone, 'CLOUD_PROVIDER_CREDS_PATH', str(tmp_path / 'credentials'))
    monkeypatch.setattr(crypto_utils, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(crypto_utils, '_get_machine_id', lambda: 'simulated')
    monkeypatch.setattr(crypto_utils, '_get_pi_serial', lambda: 'simulated')
    return path


def test_no_salt_or_database_creation(database, tmp_path):
    from services.backup_health import latest_verified

    (tmp_path / 'credentials').write_bytes(b'unreadable')
    assert latest_verified() is None
    assert not database.exists()
    database.touch()
    assert latest_verified() is None
    assert not (tmp_path / 'tesla_salt.bin').exists()
    assert not database.read_bytes()


@pytest.mark.parametrize('level', ['size', 'hash'])
def test_latest_verification_is_complete_and_destination_specific(database, level):
    from services.backup_health import latest_verified

    rclone.save_credentials('simulated', {'access_token': 'disposable'})
    target = cloud._current_target()
    assert target
    now = int(time.time())
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript(cloud._CLOUD_TABLES_SQL)

        def insert(age, *, status='synced', destination=target, proof=level,
                   missing=(), mismatched=(), inventory='{"front":[42,1,2,3,4]}'):
            key = f'private/{age}'
            conn.execute('INSERT INTO cloud_synced_files(file_path,status) VALUES(?,?)', (key, status))
            conn.execute("""INSERT INTO cloud_verification
                (file_path, inventory, target, level, missing, mismatched, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (key, inventory, destination, proof, json.dumps(missing), json.dumps(mismatched), now-age))

        insert(100, proof='size')
        insert(90)
        insert(80, missing=['front'])
        insert(70, mismatched=['front'])
        insert(60, proof='none')
        insert(50, status='pending')
        insert(40, destination='other')
        insert(30, inventory='{}')
        insert(-60)
        conn.commit()

    before = database.read_bytes()
    assert latest_verified() == (level, now-90)
    rclone.save_credentials('simulated', {'access_token': 'changed'})
    assert latest_verified() is None
    assert database.read_bytes() == before
