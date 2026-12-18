import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

import pytest

import config
from services import network_policy, archive_watchdog, cloud_archive_service as svc
from services import pipeline_queue_service as pqs
from services.mapping_migrations import _init_db
from services.cloud_verification import file_stamp


KEY = "SentryClips/2026-05-12_10-00-00"
FRONT = KEY + "/front.mp4"
BACK = KEY + "/back.mp4"


class Simulator:
    def __init__(self, tmp):
        self.root = tmp / "TeslaCam"
        self.db = str(tmp / "cloud.db")
        self.pipeline = str(tmp / "geodata.db")
        self.event = self.root / KEY
        self.event.mkdir(parents=True)
        (self.root / FRONT).write_bytes(b"front")
        (self.root / BACK).write_bytes(b"back")
        self.files = {}
        self.copies = []
        self.listings = []
        self.hashes = ["md5"]
        self.omit_hash = False
        self.fallback = False
        self.case_insensitive = False
        self.free = 10000
        self.failure = None
        self.after_copy = lambda: None
        self.after_listing = lambda: None

    def drain(self):
        return svc._drain_once(str(self.root), self.db, "test")

    def check(self):
        return svc.get_sync_queue()["verification"][0]

    def rows(self):
        with sqlite3.connect(self.db) as conn:
            return conn.execute("SELECT file_path,status FROM cloud_synced_files ORDER BY 1").fetchall()

    def mirrors(self):
        with sqlite3.connect(self.pipeline) as conn:
            return conn.execute(
                "SELECT stage,status,claimed_by FROM pipeline_queue WHERE source_path=?", (KEY,)
            ).fetchall()

    def run(self, cmd, **kwargs):
        assert cmd[0] == "rclone"
        if cmd[1] == "about":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"free": self.free}))
        if cmd[1] == "backend":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"Hashes": self.hashes}))
        assert cmd[1] == "lsjson" and "--hash" in cmd
        root = cmd[cmd.index("--no-mimetype") + 1]
        names = (kwargs.get("input") or "").splitlines()
        local = not root.startswith("teslausb:")
        if local:
            data = {name: (Path(root) / name).read_bytes() for name in names}
        else:
            self.listings.append((root, names))
            if self.fallback and root == "teslausb:test":
                return subprocess.CompletedProcess(cmd, 1, "")
            prefix = root.removeprefix("teslausb:test").strip("/")
            prefix += "/" if prefix else ""
            data = {k[len(prefix):]: v for k, v in self.files.items() if k.startswith(prefix)}
            self.after_listing()
        rows = []
        for name, content in data.items():
            if content is None:
                rows.append(dict(Path=name, Size=-1, IsDir=True))
                continue
            row = dict(Path=name, Size=len(content), IsDir=False)
            if self.hashes and not self.omit_hash:
                row["Hashes"] = {"md5": hashlib.md5(content).hexdigest()}
            rows.append(row)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(rows))

    def popen(self, cmd, **kwargs):
        assert "copy" in cmd and "--size-only" not in cmd
        assert ("--ignore-times" in cmd) != ("--ignore-existing" in cmd)
        assert ("--no-traverse" in cmd) == ("--ignore-existing" in cmd)
        assert cmd[cmd.index("--files-from-raw") + 1] == "-"
        root, dest = cmd[-2:]
        assert dest.startswith("teslausb:test/")
        sim = self

        class Copy:
            returncode = 0

            def communicate(self, stdin=None, timeout=None):
                names = stdin.splitlines()
                sim.copies.append(names)
                if sim.failure == "silent":
                    return None, ""
                for name in names:
                    target = dest.split("/", 1)[1] + "/" + name
                    if sim.case_insensitive:
                        target = next((path for path in sim.files
                                       if path.casefold() == target.casefold()), target)
                    if target in sim.files and "--ignore-existing" in cmd and "--no-traverse" in cmd:
                        continue
                    sim.files[target] = (Path(root) / name).read_bytes()
                    if sim.failure == "interrupt":
                        self.returncode = 5
                        break
                sim.after_copy()
                return None, ""

        return Copy()


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.setattr(network_policy, "current", lambda: network_policy.Link("unmetered", "home"))
    remote = Simulator(tmp_path)
    settings = tmp_path / "config.yaml"
    settings.write_text("cloud_archive: {provider: simulated, remote_path: test}\n")
    monkeypatch.setattr(config, "CONFIG_YAML", str(settings))
    _init_db(remote.pipeline).close()
    monkeypatch.setattr(pqs, "_resolve_pipeline_db", lambda: remote.pipeline)
    monkeypatch.setattr(svc, "CLOUD_ARCHIVE_DB_PATH", remote.db)
    monkeypatch.setattr(svc, "CLOUD_ARCHIVE_RESERVE_GB", 0)
    monkeypatch.setattr(svc, "_startup_recovery_done", False)
    monkeypatch.setattr(svc, "_worker_stop", threading.Event())
    monkeypatch.setattr(svc, "_drain_cancel", threading.Event())
    monkeypatch.setattr(svc, "_sync_status", {})
    monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: ["SentryClips", "SavedClips"])
    monkeypatch.setattr(svc, "_read_sync_non_event_setting", lambda: True)
    monkeypatch.setattr(svc, "_load_geo_hits", lambda: set())
    monkeypatch.setattr(svc, "_load_provider_creds", lambda: {"fake": True})
    monkeypatch.setattr(svc, "_write_rclone_conf", lambda *args: "fake.conf")
    monkeypatch.setattr(svc, "_remove_rclone_conf", lambda *_: None)
    monkeypatch.setattr(svc, "_read_retry_max_attempts_setting", lambda: 3)
    monkeypatch.setattr(svc, "_enqueue_to_pipeline_enabled", lambda: True)
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: True)
    monkeypatch.setattr("services.mapping_service._refresh_ro_mount", lambda *_: None)
    monkeypatch.setattr("services.cloud_rclone_service._capture_refreshed_token", lambda *_: None)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(subprocess, "run", remote.run)
    monkeypatch.setattr(subprocess, "Popen", remote.popen)
    return remote


@pytest.mark.parametrize("fallback", [False, True])
def test_directory_alone_never_proves_a_backup(sim, fallback):
    sim.fallback = fallback
    sim.files[KEY] = None
    sim.free = 0
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert sim.check()["missing"] == ["back.mp4", "front.mp4"]
    assert sim.mirrors() == [("cloud_pending", "pending", None)]
    assert len(sim.listings) == (2 if fallback else 1)
    assert sim.copies == []


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("reader", [False, True])
def test_only_repair_differences_and_verify_again(sim, monkeypatch, fallback, reader):
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: reader)
    sim.fallback = fallback
    sim.files = {FRONT: b"front", BACK: b"baad", KEY + "/event.json": b"",
                 KEY + "/other": b"preserved"}
    (sim.event / "event.json").write_bytes(b"{}")
    (sim.event / "left.mp4").write_bytes(b"abc")
    (sim.event / "right.mp4").write_bytes(b"video")
    sim.files[KEY + "/right.mp4"] = b"v"
    sim.free = 14
    assert sim.drain()
    assert sim.copies == [["left.mp4"], ["back.mp4", "event.json", "right.mp4"]]
    assert sim.files[KEY + "/other"] == b"preserved"
    assert sim.rows() == [(KEY, "synced")]
    assert sim.mirrors() == [("cloud_done", "done", None)]
    assert sim.check() == dict(file_path=KEY, state="verified", level="hash",
                               missing=[], mismatched=[])
    assert not sim.drain()
    assert len(sim.copies) == 2


@pytest.mark.parametrize("fallback", [False, True])
def test_completed_remote_needs_no_space_or_copy(sim, fallback):
    sim.hashes = []
    sim.fallback = fallback
    sim.files = {FRONT: b"front", BACK: b"back"}
    sim.free = 0
    assert sim.drain()
    assert sim.check()["level"] == "size"
    assert len(sim.listings) == (2 if fallback else 1)
    assert not sim.copies


def test_batch_handles_multiple_folders_and_flat_clips(sim, tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "a.mp4").write_bytes(b"clip")
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(svc, "_read_sync_folders_setting",
                        lambda: ["ArchivedClips", "SavedClips", "SentryClips"])
    saved = sim.root / "SavedClips" / sim.event.name
    saved.mkdir(parents=True)
    (saved / "front.mp4").write_bytes(b"saved")
    sim.files = {FRONT: b"front", BACK: b"back", "ArchivedClips/a.mp4": b"clip",
                 f"SavedClips/{saved.name}/front.mp4": b"saved"}
    assert sim.drain()
    assert len(sim.listings) == 1
    assert set(sim.listings[0][1]) == set(sim.files)
    assert len(sim.rows()) == 3
    assert not sim.copies


def test_advertised_hash_cannot_downgrade_to_size(sim):
    sim.files = {FRONT: b"front", BACK: b"baad"}
    sim.omit_hash = True
    assert not sim.drain()
    assert sim.check()["state"] == "failed"
    assert sim.rows() == [(KEY, "failed")]
    assert not sim.copies


@pytest.mark.parametrize("reader", [False, True])
def test_interrupted_repair_relists_before_retry(sim, monkeypatch, reader):
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: reader)
    sim.failure = "interrupt"
    assert not sim.drain()
    assert sim.check()["state"] == "partial"
    assert sim.check()["missing"] == ["front.mp4"]
    assert sim.mirrors() == [("cloud_pending", "pending", None)]
    sim.failure = None
    assert sim.drain()
    assert sim.copies == [["back.mp4", "front.mp4"], ["front.mp4"]]
    assert sim.rows() == [(KEY, "synced")]


def test_successful_exit_without_copy_reaches_cap_and_can_retry(sim):
    sim.failure = "silent"
    for _ in range(4):
        assert not sim.drain()
    assert sim.rows() == [(KEY, "dead_letter")]
    assert sim.mirrors() == [("cloud_pending", "dead_letter", None)]
    assert len(sim.copies) == 3
    assert svc.retry_dead_letter(KEY) == 1
    sim.failure = None
    assert sim.drain()


@pytest.mark.parametrize("change", ["added", "lost", "replaced", "cancelled"])
def test_source_must_stay_stable_across_transfer(sim, change):
    def change_source():
        if change == "lost":
            (sim.root / FRONT).unlink()
        elif change == "added":
            (sim.event / "new.ts").write_bytes(b"new")
        elif change == "replaced":
            (sim.root / BACK).write_bytes(b"edit")
        else:
            svc._drain_cancel.set()

    sim.after_copy = change_source
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert sim.check()["level"] == "none"
    sim.after_copy = lambda: None
    svc._drain_cancel.clear()
    if change == "lost":
        assert not sim.drain()
        assert sim.check()["missing"] == ["front.mp4"]
        (sim.root / FRONT).write_bytes(b"front")
    assert sim.drain()
    if change in ("lost", "cancelled"):
        assert len(sim.copies) == 1


def test_new_camera_after_verification_invalidates_dedup(sim):
    assert sim.drain()
    (sim.event / "late.mp4").write_bytes(b"late")
    assert sim.drain()
    assert sim.copies[-1] == ["late.mp4"]
    assert sim.mirrors() == [("cloud_done", "done", None)]


def test_legacy_directory_success_is_rechecked_after_upgrade(sim):
    with sqlite3.connect(sim.db) as conn:
        conn.executescript(svc._CLOUD_TABLES_SQL)
        conn.execute("INSERT INTO module_versions VALUES ('cloud_archive',5,NULL)")
        conn.execute("INSERT INTO cloud_synced_files(file_path,status) VALUES (?,'synced')", (KEY,))
        conn.execute("DROP TABLE cloud_verification")
    pqs.dual_write_enqueue(source_path=KEY, stage="cloud_done", status="done",
                           legacy_table="cloud_synced_files", priority=4)
    sim.files = {FRONT: b"front"}
    sim.free = 0
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert sim.mirrors() == [("cloud_pending", "pending", None)]
    assert sim.check()["missing"] == ["back.mp4"]
    sim.free = 4
    assert sim.drain()
    assert sim.copies == [["back.mp4"]]


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.usefixtures("synchronized_clock")
def test_partial_event_never_authorizes_age_or_capacity_deletion(sim, tmp_path, monkeypatch, fallback):
    sim.fallback = fallback
    sim.files = {FRONT: b"front", BACK: b""}
    sim.free = 0
    assert not sim.drain()
    assert sim.check()["state"] == "partial"
    assert sim.check()["mismatched"] == ["back.mp4"]
    archive = tmp_path / "archive"
    (archive / KEY).mkdir(parents=True)
    with sqlite3.connect(sim.db) as conn:
        conn.execute("INSERT INTO cloud_synced_files(file_path,status) VALUES (?,'synced')", (FRONT,))
    for key in (FRONT, BACK):
        (archive / key).write_bytes(b"keep")
        os.utime(archive / key, (12345, 12345))
    with sqlite3.connect(sim.db) as conn:
        conn.execute(
            """INSERT INTO cloud_verification(file_path,inventory,target,level,checked_at)
               VALUES (?, ?, ?, 'hash', 0)""",
            (FRONT, json.dumps({"front.mp4": file_stamp(archive / FRONT)}),
             svc._target({"_destination_id": "simulated"})),
        )
    monkeypatch.setattr("services.cloud_rclone_service.PruneCredentials.destination_id",
                        lambda self: "simulated")
    credentials = tmp_path / "credentials"
    credentials.touch()
    monkeypatch.setattr(config, "CLOUD_PROVIDER_CREDS_PATH", str(credentials))
    monkeypatch.setattr(archive_watchdog, "_resolve_cloud_db_path", lambda: sim.db)
    monkeypatch.setattr(archive_watchdog, "_resolve_free_space_target_pct", lambda: 90)
    monkeypatch.setattr(archive_watchdog, "_resolve_max_archive_size_gb", lambda: 0)
    monkeypatch.setattr(archive_watchdog, "_safe_disk_usage",
                        lambda _: type("Usage", (), dict(total=100, free=1, used=99))())
    age = archive_watchdog._run_retention_prune(str(archive), sim.pipeline, 30)
    assert age["kept_unsynced_count"] == 2
    cap = archive_watchdog._run_capacity_prune(str(archive), sim.pipeline)
    assert cap["capacity_kept_unsynced_count"] == 2
    for key in (FRONT, BACK):
        assert (archive / key).read_bytes() == b"keep"


def test_truncated_local_clip_never_replaces_longer_backup(sim):
    assert sim.drain()
    (sim.root / FRONT).write_bytes(b"f")
    assert not sim.drain()
    assert not sim.drain()
    assert sim.files[FRONT] == b"front"
    assert sim.check()["mismatched"] == ["front.mp4"]
    assert len(sim.copies) == 1
    (sim.root / FRONT).write_bytes(b"front")
    assert sim.drain()
    assert len(sim.copies) == 1


def test_account_change_requires_fresh_verification(sim, monkeypatch):
    creds = {"_destination_id": "first", "token": "fake"}
    monkeypatch.setattr(svc, "_load_provider_creds", lambda: creds)
    assert sim.drain()
    creds["token"] = "refreshed"
    assert not sim.drain()
    creds["_destination_id"] = "second"
    sim.files.clear()
    assert sim.check()["state"] == "pending"
    assert sim.drain()
    assert len(sim.copies) == 2


@pytest.mark.parametrize("committed", [False, True])
def test_restart_heals_claim_before_listing_or_after_publication(sim, monkeypatch, committed):
    if committed:
        monkeypatch.setattr(pqs, "finish_cloud_check", lambda *_: None)
        assert sim.drain()
    else:
        svc._enqueue_event_to_pipeline(KEY, event_dir=str(sim.event), event_size=9, score=0)
        pqs.claim_next_for_stage(stage="cloud_pending", claimed_by="cloud_archive")
    assert sim.mirrors() == [("cloud_pending", "in_progress", "cloud_archive")]
    monkeypatch.setattr(svc, "_startup_recovery_done", False)
    assert sim.drain() is not committed
    assert sim.mirrors() == [("cloud_done", "done", None)]
    assert len(sim.copies) == 1


def test_oversized_batch_does_not_starve_later_event(sim):
    for n in range(32):
        path = sim.event.parent / f"2025-01-{n:02d}_10-00-00"
        path.mkdir()
        (path / "big.mp4").write_bytes(b"X" * 50)
        svc._enqueue_event_to_pipeline(f"SentryClips/{path.name}", event_dir=str(path), event_size=50)
    sim.free = 10
    assert not sim.drain()
    assert sim.drain()
    assert sim.files == {FRONT: b"front", BACK: b"back"}


def test_partial_attempt_reserves_space_before_next_event(sim):
    other = sim.event.parent / "2026-05-12_11-00-00"
    other.mkdir()
    (other / "left.mp4").write_bytes(b"later")
    sim.failure = "interrupt"
    sim.free = 10
    assert not sim.drain()
    assert sim.copies == [["back.mp4", "front.mp4"]]


@pytest.mark.parametrize("failure", ["timeout", "malformed", "duplicate", "exit", "missing_hash", "short_hash"])
def test_ambiguous_evidence_cannot_authorize_copy_or_success(sim, monkeypatch, failure):
    sim.files = {FRONT: b"front", BACK: b"back"}

    def unreliable(cmd, **kw):
        if cmd[1] != "lsjson":
            return sim.run(cmd, **kw)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 120)
        result = sim.run(cmd, **kw)
        if failure == "malformed":
            result.stdout = "{"
        elif failure == "duplicate":
            result.stdout = json.dumps(json.loads(result.stdout) * 2)
        elif failure == "exit":
            result.returncode = 3
        elif failure == "short_hash":
            result.stdout = result.stdout.replace(hashlib.md5(b"front").hexdigest(), "abc")
        else:
            result.stdout = result.stdout.replace(hashlib.md5(b"front").hexdigest(), "")
        return result

    monkeypatch.setattr(subprocess, "run", unreliable)
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending" if failure in ("timeout", "exit") else "failed")]
    assert not sim.copies


@pytest.mark.parametrize("invalid", ["empty", "link", "linebreak"])
def test_unsafe_inventory_does_not_start_transfer(sim, invalid):
    if invalid == "empty":
        (sim.root / FRONT).write_bytes(b"")
    elif invalid == "link":
        (sim.event / "link").symlink_to(sim.root / FRONT)
    else:
        (sim.event / "other\nname").write_bytes(b"x")
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert not sim.copies
    assert not sim.listings


def test_source_mutation_during_listing_fails_closed(sim):
    sim.files = {FRONT: b"front", BACK: b"back"}
    sim.after_listing = lambda: (sim.event / "late.mp4").write_bytes(b"late")
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert not sim.copies
    sim.after_listing = lambda: None
    assert sim.drain()
    assert sim.copies == [["late.mp4"]]


def test_queue_api_reports_partial_and_verified(sim, monkeypatch):
    from flask import Flask
    from blueprints import cloud_archive

    app = Flask(__name__)
    app.register_blueprint(cloud_archive.cloud_archive_bp)
    monkeypatch.setattr(cloud_archive, "CLOUD_ARCHIVE_ENABLED", True)
    client = app.test_client()
    sim.files[FRONT] = b"front"
    sim.free = 0
    assert not sim.drain()
    response = client.get("/cloud/api/queue").get_json()["verification"]
    assert response == [dict(file_path=KEY, state="partial", level="none",
                             missing=["back.mp4"], mismatched=[])]
    assert client.post("/cloud/api/sync_status_batch", json={"events": [KEY]}).get_json() == {
        "statuses": {KEY: "partial"}}
    sim.free = 4
    assert sim.drain()
    assert client.get("/cloud/api/queue").get_json()["verification"][0]["state"] == "verified"


def test_replacement_cannot_overwrite_verified_remote(sim):
    assert sim.drain()
    (sim.root / BACK).write_bytes(b"edit")
    assert not sim.drain()
    assert not sim.drain()
    assert sim.files[BACK] == b"back"
    assert sim.check()["mismatched"] == ["back.mp4"]
    (sim.root / BACK).write_bytes(b"back")
    assert sim.drain()
    assert len(sim.copies) == 1


def test_legacy_worker_survives_unavailable_pipeline_schema(sim, monkeypatch):
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: False)
    monkeypatch.setattr(svc, "_enqueue_to_pipeline_enabled", lambda: False)
    with sqlite3.connect(sim.pipeline) as conn:
        conn.execute("DROP TABLE pipeline_queue")
    assert sim.drain()
    assert sim.rows() == [(KEY, "synced")]


def test_protected_pruning_requires_exact_current_clip_proof(sim, tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir()
    clip = archive / "a.mp4"
    clip.write_bytes(b"clip")
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: ["ArchivedClips"])
    current = {"_destination_id": "A"}
    monkeypatch.setattr(svc, "_load_provider_creds", lambda: current)

    monkeypatch.setattr("services.cloud_rclone_service.PruneCredentials.destination_id",
                        lambda self: current["_destination_id"])

    def protected():
        return not archive_watchdog._is_synced_to_cloud(str(clip), str(archive), sim.db)

    with sqlite3.connect(sim.db) as conn:
        conn.execute("CREATE TABLE cloud_synced_files(file_path TEXT, status TEXT)")
        conn.execute("INSERT INTO cloud_synced_files VALUES (?, 'synced')", (str(clip),))
    assert protected()
    with sqlite3.connect(sim.db) as conn:
        conn.execute("DROP TABLE cloud_synced_files")
    assert sim.drain()
    assert not protected()
    current["_destination_id"] = "B"
    assert protected()
    current["_destination_id"] = "A"
    clip.write_bytes(b"edit")
    assert protected()


def test_timeout_does_not_exhaust_upload_retries(sim, monkeypatch):
    def timeout(cmd, **kw):
        if cmd[1] == "lsjson":
            raise subprocess.TimeoutExpired(cmd, 120)
        return sim.run(cmd, **kw)

    with monkeypatch.context() as offline:
        offline.setattr(subprocess, "run", timeout)
        for _ in range(4):
            assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert not sim.copies
    assert sim.drain()


def test_mirror_lock_heals_after_success_in_legacy_worker(sim, monkeypatch):
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: False)

    def busy(*args):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as locked:
        locked.setattr(pqs, "_finish_cloud_check", busy)
        assert sim.drain()
    assert sim.mirrors() == [("cloud_pending", "pending", None)]
    assert not sim.drain()
    assert sim.mirrors() == [("cloud_done", "done", None)]
    assert len(sim.copies) == 1


def test_local_disk_full_at_commit_recovers_without_recopy(sim, monkeypatch):
    record = svc._record_comparison

    def full(conn, key, result):
        record(conn, key, result)
        if result.verified:
            raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as no_space:
        no_space.setattr(svc, "_record_comparison", full)
        assert not sim.drain()
    assert sim.check()["level"] == "none"
    assert sim.mirrors() == [("cloud_pending", "pending", None)]
    monkeypatch.setattr(svc, "_startup_recovery_done", False)
    assert sim.drain()
    assert sim.mirrors() == [("cloud_done", "done", None)]
    assert len(sim.copies) == 1


def test_replaced_clip_cannot_inherit_size_only_evidence(sim):
    sim.hashes = []
    assert sim.drain()
    (sim.root / BACK).write_bytes(b"edit")
    assert not sim.drain()
    assert sim.rows() == [(KEY, "pending")]
    assert sim.check()["level"] == "none"
    assert len(sim.copies) == 1


def test_empty_camera_cannot_disappear_between_attempts(sim):
    (sim.root / BACK).write_bytes(b"")
    assert not sim.drain()
    (sim.root / BACK).unlink()
    assert not sim.drain()
    assert sim.check()["missing"] == ["back.mp4"]
    assert not sim.copies


@pytest.mark.parametrize("change", ["folder", "disconnected", "keep", "invalid"])
@pytest.mark.usefixtures("synchronized_clock")
def test_protected_pruning_follows_live_settings(sim, tmp_path, monkeypatch, change):
    from flask import Flask
    from blueprints import cloud_archive
    from helpers import config_updater

    archive = tmp_path / "archive"
    archive.mkdir()
    clip = archive / "a.mp4"
    clip.write_bytes(b"clip")
    os.utime(clip, (12345, 12345))
    creds = tmp_path / "simulated"
    creds.touch()
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "CLOUD_PROVIDER_CREDS_PATH", str(creds))
    monkeypatch.setattr(config, "CLOUD_ARCHIVE_DELETE_UNSYNCED", True)
    monkeypatch.setattr(config, "CLOUD_ARCHIVE_PROVIDER", "simulated")
    monkeypatch.setattr(config_updater, "CONFIG_YAML", config.CONFIG_YAML)
    monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: ["ArchivedClips"])
    monkeypatch.setattr(archive_watchdog, "_resolve_cloud_db_path", lambda: sim.db)
    monkeypatch.setattr(archive_watchdog, "_resolve_free_space_target_pct", lambda: 90)
    monkeypatch.setattr(archive_watchdog, "_resolve_max_archive_size_gb", lambda: 0)
    monkeypatch.setattr(archive_watchdog, "_safe_disk_usage",
                        lambda _: type("Usage", (), dict(total=100, free=1, used=99))())
    monkeypatch.setattr(svc, "_load_provider_creds", lambda: {"_destination_id": "simulated"})
    monkeypatch.setattr("services.cloud_rclone_service.PruneCredentials.destination_id",
                        lambda self: "simulated")
    if change != "keep":
        assert sim.drain()
    config_updater.update_config_yaml({"cloud_archive.delete_unsynced": False})
    if change == "folder":
        app = Flask(__name__)
        app.register_blueprint(cloud_archive.cloud_archive_bp)
        response = app.test_client().post("/cloud/api/set_remote_path", json={"path": "other"})
        assert response.get_json()["success"]
        assert sim.check()["state"] == "pending"
    elif change == "disconnected":
        creds.unlink()
    elif change == "invalid":
        Path(config.CONFIG_YAML).write_text("cloud_archive: [")
    age = archive_watchdog._run_retention_prune(str(archive), sim.pipeline, 30)
    assert age["kept_unsynced_count"] == 1
    cap = archive_watchdog._run_capacity_prune(str(archive), sim.pipeline)
    assert cap["capacity_kept_unsynced_count"] == 1
    assert clip.read_bytes() == b"clip"
    if change == "folder":
        sim.free = 0
        assert not sim.drain()
        assert sim.listings[-1][0] == "teslausb:other"


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("flat", [False, True])
def test_first_check_never_replaces_a_longer_remote(sim, tmp_path, monkeypatch, fallback, flat):
    sim.fallback = fallback
    key, name = KEY, FRONT
    if flat:
        archive = tmp_path / "archive"
        archive.mkdir()
        (archive / "front.mp4").write_bytes(b"f")
        monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
        monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
        monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: ["ArchivedClips"])
        key = name = "ArchivedClips/front.mp4"
    else:
        (sim.root / FRONT).write_bytes(b"f")
        sim.files[BACK] = b"back"
    sim.files[name] = b"front"
    assert not sim.drain()
    assert not sim.drain()
    assert sim.rows() == [(key, "pending")]
    assert sim.check()["mismatched"] == ["front.mp4"]
    assert sim.files[name] == b"front"
    assert not sim.copies


def test_recover_all_interrupted_claims(sim):
    with svc._init_cloud_tables(sim.db) as cloud:
        for index in range(40):
            key = f"SavedClips/{index}"
            svc._enqueue_event_to_pipeline(key, event_dir=str(sim.event), event_size=9)
            pqs.claim_next_for_stage(stage="cloud_pending", claimed_by="cloud_archive")
            cloud.execute("INSERT INTO cloud_synced_files(file_path,status) VALUES (?,?)",
                          (key, "dead_letter" if index % 2 else "pending"))
        pqs.refresh_cloud_checks([], cloud)
    with sqlite3.connect(sim.pipeline) as conn:
        assert conn.execute(
            "SELECT status,claimed_by,count(*) FROM pipeline_queue GROUP BY status,claimed_by ORDER BY 1"
        ).fetchall() == [("dead_letter", None, 20), ("pending", None, 20)]


@pytest.mark.parametrize("fallback", [False, True])
def test_missing_path_cannot_overwrite_case_insensitive_alias(sim, fallback):
    sim.fallback = fallback
    sim.case_insensitive = True
    alias = KEY + "/Front.mp4"
    sim.files = {alias: b"longer recording", BACK: b"back"}
    assert not sim.drain()
    assert sim.files == {alias: b"longer recording", BACK: b"back"}
    assert sim.check()["level"] == "none"
    assert sim.check()["missing"] == ["front.mp4"]


def test_unknown_link_does_not_touch_remote(sim, monkeypatch):
    monkeypatch.setattr(network_policy, "current", lambda: network_policy.Link("restricted"))
    assert sim.drain() is False
    assert not sim.copies and not sim.listings
    assert (sim.root / FRONT).read_bytes() == b"front"


def test_flapping_defers_then_resumes_without_retry_penalty(sim, monkeypatch):
    link = network_policy.Link("unmetered", "home")
    monkeypatch.setattr(network_policy, "current", lambda: link)

    def disconnect():
        nonlocal link
        link = network_policy.Link("metered", "phone")

    sim.after_listing = disconnect
    assert not sim.drain()
    assert not sim.copies
    assert sim.rows() == [(KEY, "pending")]
    assert all(owner is None for _, _, owner in sim.mirrors())
    for kind in ("offline", "metered", "offline"):
        link = network_policy.Link(kind)
        assert not sim.drain()
    with sqlite3.connect(sim.db) as db:
        assert db.execute("SELECT retry_count FROM cloud_synced_files").fetchone() == (0,)
    sim.after_listing = lambda: None
    link = network_policy.Link("unmetered", "home")
    assert sim.drain()
    assert sim.rows() == [(KEY, "synced")]
    assert sim.files == {FRONT: b"front", BACK: b"back"}


def test_cloud_payload_must_fit_remaining_metered_budget(sim, tmp_path, monkeypatch):
    monkeypatch.setattr(network_policy, "LEDGER", tmp_path / "budget.sqlite")
    link = network_policy.Link("metered", "phone", 8)
    monkeypatch.setattr(network_policy, "current", lambda: link)
    assert not sim.drain()
    assert not sim.copies
    assert sim.rows() == [(KEY, "pending")]
    link = network_policy.Link("metered", "phone", 9)
    assert sim.drain()
    assert network_policy.status()["upload_bytes_remaining"] == 0
    assert sim.files == {FRONT: b"front", BACK: b"back"}
    assert not sim.drain()
    assert len(sim.copies) == 1


@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('reader', [False, True])
def test_archive_uploads_survive_unavailable_recording_mount(sim, tmp_path, monkeypatch, mixed, reader):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "a.mp4").write_bytes(b"clip")
    folders = ["ArchivedClips"]
    if mixed:
        folders.append("SentryClips")
    refreshed = []
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: folders)
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: reader)
    monkeypatch.setattr("services.mapping_service._refresh_ro_mount", refreshed.append)
    assert svc._drain_once(None, sim.db, "auto")
    assert not refreshed
    assert sim.files == {"ArchivedClips/a.mp4": b"clip"}
    assert sim.rows() == [("ArchivedClips/a.mp4", "synced")]
    assert sim.drain() is mixed
    if mixed:
        assert sim.files[FRONT] == b"front" and sim.files[BACK] == b"back"
        assert (KEY, "synced") in sim.rows()
    else:
        assert sim.files == {"ArchivedClips/a.mp4": b"clip"}


@pytest.mark.parametrize("reader", [False, True])
def test_sd_only_drain_preserves_pending_usb_retry(sim, tmp_path, monkeypatch, reader):
    monkeypatch.setattr(svc, "_use_pipeline_reader_enabled", lambda: reader)
    sim.failure = "interrupt"
    assert not sim.drain()
    assert sim.mirrors() == [("cloud_pending", "pending", None)]

    def usb_state():
        with sqlite3.connect(sim.db) as cloud, sqlite3.connect(sim.pipeline) as pipeline:
            return (
                cloud.execute("SELECT * FROM cloud_synced_files WHERE file_path=?", (KEY,)).fetchall(),
                pipeline.execute("SELECT * FROM pipeline_queue WHERE source_path=?", (KEY,)).fetchall(),
            )

    before = usb_state()
    sim.failure = None
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "local.mp4").write_bytes(b"local")
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(svc, "_read_sync_folders_setting", lambda: ["ArchivedClips", "SentryClips"])
    assert svc._drain_once(None, sim.db, "auto")
    assert usb_state() == before
    assert sim.files["ArchivedClips/local.mp4"] == b"local"
    assert FRONT not in sim.files
    assert sim.drain()
    assert sim.copies[-1] == ["front.mp4"]
    assert (KEY, "synced") in sim.rows()
