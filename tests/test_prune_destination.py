import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from services import archive_watchdog as watchdog, cloud_archive_service as cloud
from services import cloud_rclone_service as rclone, crypto_utils, file_safety
from services.cloud_verification import file_stamp
from services.mapping_migrations import _init_db


@pytest.fixture(params=["age", "capacity"])
def prune(request, tmp_path, monkeypatch, synchronized_clock):
    archive = tmp_path / "archive"
    archive.mkdir()
    settings = tmp_path / "config.yaml"
    settings.write_text("cloud_archive: {provider: simulated, remote_path: test, delete_unsynced: false}")
    credentials = str(tmp_path / "credentials")
    db = str(tmp_path / "cloud.db")
    pipeline = str(tmp_path / "pipeline.db")
    _init_db(pipeline).close()
    monkeypatch.setattr(config, "CONFIG_YAML", str(settings))
    monkeypatch.setattr(config, "CLOUD_ARCHIVE_DB_PATH", db)
    monkeypatch.setattr(config, "CLOUD_PROVIDER_CREDS_PATH", credentials)
    monkeypatch.setattr(rclone, "CLOUD_PROVIDER_CREDS_PATH", credentials)
    monkeypatch.setattr(crypto_utils, "GADGET_DIR", str(tmp_path))
    monkeypatch.setattr(crypto_utils, "_get_machine_id", lambda: "simulated")
    monkeypatch.setattr(crypto_utils, "_get_pi_serial", lambda: "simulated")
    monkeypatch.setattr(watchdog, "_resolve_free_space_target_pct", lambda: 10)
    monkeypatch.setattr(watchdog, "_resolve_max_archive_size_gb", lambda: 0)
    disk = SimpleNamespace(total=10**6, used=10**6, free=0)
    monkeypatch.setattr(watchdog, "_safe_disk_usage", lambda _: disk)
    rclone.save_credentials("simulated", {"access_token": "disposable"})
    target = cloud._current_target()
    assert target

    def run():
        if request.param == "age":
            return watchdog._run_retention_prune(str(archive), pipeline, 30)["deleted_count"]
        return watchdog._run_capacity_prune(str(archive), pipeline)["capacity_deleted_count"]

    def prepare(count):
        clips = [archive / f"{i}.mp4" for i in range(count)]
        with sqlite3.connect(db) as conn:
            conn.executescript(cloud._CLOUD_TABLES_SQL)
            for clip in clips:
                clip.write_bytes(b"clip")
                os.utime(clip, (12345, 12345))
                key = "ArchivedClips/" + clip.name
                conn.execute("INSERT INTO cloud_synced_files(file_path,status) VALUES (?,'synced')", (key,))
                conn.execute(
                    """INSERT INTO cloud_verification(file_path,inventory,target,level,checked_at)
                       VALUES (?,?,?,'hash',0)""",
                    (key, json.dumps({clip.name: file_stamp(clip)}), target),
                )
        return clips

    return prepare, run


@pytest.mark.parametrize("count", [20, 100])
def test_stable_destination(prune, count, monkeypatch, request):
    prepare, run = prune
    clips = prepare(count)
    derive = crypto_utils.derive_encryption_key
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return derive(*args, **kwargs)

    monkeypatch.setattr(crypto_utils, "derive_encryption_key", counted)
    started = time.monotonic()
    deleted = run()
    elapsed = time.monotonic() - started
    print(f"{request.node.name}: {deleted} deleted, {calls} derivations, {elapsed:.4f}s")
    assert deleted == count
    assert not any(clip.exists() for clip in clips)
    assert calls == 1


@pytest.mark.parametrize("change", [
    "provider", "folder", "replace", "disconnect", "corrupt", "salt", "invalid",
    "credentials_io", "settings_io", "local", "pending",
])
def test_recheck_after_yield(prune, monkeypatch, change, tmp_path, caplog):
    prepare, run = prune
    clips = prepare(2)
    credentials = Path(config.CLOUD_PROVIDER_CREDS_PATH)
    settings = Path(config.CONFIG_YAML)
    original = credentials.read_bytes()
    real_yield = watchdog._yield_retention_lock

    def change_after_first_clip():
        assert real_yield()
        monkeypatch.setattr(watchdog, "_yield_retention_lock", real_yield)
        clip, = [clip for clip in clips if clip.exists()]
        if change == "provider":
            settings.write_text(settings.read_text().replace("simulated", "different"))
        elif change == "folder":
            settings.write_text(settings.read_text().replace("test", "new"))
        elif change == "replace":
            stamp = credentials.stat().st_mtime_ns
            rclone.save_credentials("simulated", {"access_token": "substitute"})
            os.utime(credentials, ns=(stamp, stamp))
            assert credentials.stat().st_size == len(original)
        elif change == "disconnect":
            rclone.remove_credentials()
        elif change == "corrupt":
            credentials.write_bytes(b"invalid")
        elif change == "salt":
            (tmp_path / "tesla_salt.bin").unlink()
        elif change == "invalid":
            settings.write_text("cloud_archive: [")
        elif change.endswith("_io"):
            unreadable = credentials if change == "credentials_io" else settings
            read = Path.read_bytes

            def fail_read(path):
                if path == unreadable:
                    raise OSError("read failed")
                return read(path)

            monkeypatch.setattr(Path, "read_bytes", fail_read)
        elif change == "local":
            clip.write_bytes(b"edit")
            os.utime(clip, (12345, 12345))
        elif change == "pending":
            with sqlite3.connect(config.CLOUD_ARCHIVE_DB_PATH) as conn:
                conn.execute("UPDATE cloud_synced_files SET status='pending'")
        return True

    monkeypatch.setattr(watchdog, "_RETENTION_YIELD_EVERY_N_FILES", 1)
    monkeypatch.setattr(watchdog, "_yield_retention_lock", change_after_first_clip)
    assert run() == 1
    kept, = [clip for clip in clips if clip.exists()]
    assert kept.read_bytes() == (b"edit" if change == "local" else b"clip")
    assert "disposable" not in caplog.text and "substitute" not in caplog.text
    if change == "disconnect":
        assert run() == 0
        credentials.write_bytes(original)
        assert run() == 1
    if change == "salt":
        assert not (tmp_path / "tesla_salt.bin").exists()


def test_replacement_during_derivation(prune, monkeypatch):
    prepare, run = prune
    clip, = prepare(1)
    derive = crypto_utils.derive_encryption_key

    def replace(*args, **kwargs):
        key = derive(*args, **kwargs)
        Path(config.CLOUD_PROVIDER_CREDS_PATH).write_bytes(b"interrupted")
        return key

    monkeypatch.setattr(crypto_utils, "derive_encryption_key", replace)
    assert run() == 0
    assert clip.read_bytes() == b"clip"


def test_missing_destination_id_cannot_authorize_deletion(prune):
    prepare, run = prune
    clip, = prepare(1)
    rclone._write_encrypted_creds({"type": "simulated"})
    with sqlite3.connect(config.CLOUD_ARCHIVE_DB_PATH) as conn:
        conn.execute("UPDATE cloud_verification SET target=?", (cloud._target(),))
    assert run() == 0
    assert clip.read_bytes() == b"clip"


def test_verified_clip_still_obeys_local_guard(prune, monkeypatch):
    prepare, run = prune
    protected, eligible = prepare(2)
    monkeypatch.setattr(file_safety, "is_protected_file", lambda path: path == str(protected))
    assert run() == 1
    assert protected.read_bytes() == b"clip"
    assert not eligible.exists()


def test_folder_change_while_waiting_for_proof(prune, monkeypatch):
    prepare, run = prune
    clip, = prepare(1)
    settings = Path(config.CONFIG_YAML)
    connect = sqlite3.connect

    def change_folder(sql):
        if sql.lstrip().upper().startswith("SELECT"):
            settings.write_text(settings.read_text().replace("test", "moved"))

    def traced_connect(database, *args, **kwargs):
        conn = connect(database, *args, **kwargs)
        if database == config.CLOUD_ARCHIVE_DB_PATH:
            conn.set_trace_callback(change_folder)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    assert run() == 0
    assert "moved" in settings.read_text()
    assert clip.read_bytes() == b"clip"
