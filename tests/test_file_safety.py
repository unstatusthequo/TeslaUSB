"""Tests for services.file_safety — the single doorway for protected/safe deletes.

Phase 2.1 (issue #97) introduces ``safe_delete_archive_video`` as the only
sanctioned way to delete a clip from the local archive. These tests cover
both the existing helpers (``is_protected_file``, ``safe_remove``,
``safe_rmtree``) and the new helper.

The protection contract (must never break):

* A ``*.img`` file inside ``GADGET_DIR`` MUST NEVER be deleted by any
  helper in this module, regardless of its containing directory's mtime
  or any caller policy.
* ``safe_delete_archive_video`` returns a :class:`DeleteResult` whose
  ``outcome`` distinguishes DELETED / PROTECTED / MISSING / ERROR — the
  4-state contract callers rely on for accurate accounting and
  user-facing messages without re-probing the filesystem.
"""

from __future__ import annotations

import os

import pytest

from services import file_safety
from services.file_safety import DeleteOutcome


@pytest.fixture
def reset_gadget_dir(monkeypatch, tmp_path):
    """Force file_safety to use a tmp_path-based GADGET_DIR for the test."""
    fake_gadget = tmp_path / "gadget"
    fake_gadget.mkdir()
    # Reset the lazily-cached gadget dir and patch the lookup function.
    monkeypatch.setattr(file_safety, "_gadget_dir", None)
    monkeypatch.setattr(
        file_safety, "_get_gadget_dir",
        lambda: os.path.realpath(str(fake_gadget)),
    )
    return str(fake_gadget)


# ---------------------------------------------------------------------------
# is_protected_file
# ---------------------------------------------------------------------------


class TestIsProtectedFile:
    def test_img_in_gadget_is_protected(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "usb_cam.img")
        # Create the file so realpath resolves correctly.
        open(path, "wb").close()
        assert file_safety.is_protected_file(path) is True

    def test_img_outside_gadget_is_NOT_protected(self, tmp_path, reset_gadget_dir):
        path = str(tmp_path / "stranger.img")
        open(path, "wb").close()
        assert file_safety.is_protected_file(path) is False

    def test_mp4_in_gadget_is_NOT_protected(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "fake.mp4")
        open(path, "wb").close()
        assert file_safety.is_protected_file(path) is False

    def test_case_insensitive_extension(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "USB_CAM.IMG")
        open(path, "wb").close()
        assert file_safety.is_protected_file(path) is True

    def test_nonexistent_path_does_not_crash(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "ghost.img")
        # File never created — realpath still resolves; check should still
        # return True because the path syntactically points into GADGET_DIR.
        assert file_safety.is_protected_file(path) is True


# ---------------------------------------------------------------------------
# safe_delete_archive_video — the Phase 2.1 single doorway
# ---------------------------------------------------------------------------


class TestSafeDeleteArchiveVideo:
    def test_deletes_normal_archived_clip(self, tmp_path, reset_gadget_dir):
        path = str(tmp_path / "2026-05-12_06-00-00-front.mp4")
        with open(path, "wb") as f:
            f.write(b"X" * 1024)

        result = file_safety.safe_delete_archive_video(path)

        assert result.outcome is DeleteOutcome.DELETED
        assert result.bytes_freed == 1024
        assert not os.path.exists(path)

    def test_refuses_protected_img_in_gadget(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "usb_cam.img")
        with open(path, "wb") as f:
            f.write(b"X" * 1024)

        result = file_safety.safe_delete_archive_video(path)

        assert result.outcome is DeleteOutcome.PROTECTED
        assert result.bytes_freed == 0
        assert os.path.exists(path), (
            "Protected IMG file was deleted — Phase 2.1 contract violated"
        )

    def test_missing_file_returns_missing(self, tmp_path, reset_gadget_dir):
        path = str(tmp_path / "ghost.mp4")
        result = file_safety.safe_delete_archive_video(path)
        assert result.outcome is DeleteOutcome.MISSING
        assert result.bytes_freed == 0

    def test_returns_size_before_deletion(self, tmp_path, reset_gadget_dir):
        path = str(tmp_path / "clip.mp4")
        size = 4096
        with open(path, "wb") as f:
            f.write(b"X" * size)

        result = file_safety.safe_delete_archive_video(path)
        assert result.outcome is DeleteOutcome.DELETED
        assert result.bytes_freed == size

    def test_zero_byte_file_is_deleted_with_zero_bytes_freed(
        self, tmp_path, reset_gadget_dir
    ):
        # The 4-state outcome enum disambiguates "0-byte deleted file"
        # (outcome=DELETED, bytes_freed=0) from "didn't delete" — callers
        # that use ``outcome is DELETED`` (per docstring) handle this
        # correctly. The ``bytes_freed > 0`` heuristic from the original
        # API is no longer necessary; tests pin the new contract.
        path = str(tmp_path / "empty.mp4")
        open(path, "wb").close()

        result = file_safety.safe_delete_archive_video(path)
        assert result.outcome is DeleteOutcome.DELETED
        assert result.bytes_freed == 0
        assert not os.path.exists(path)

    def test_oserror_on_remove_returns_error_outcome(
        self, tmp_path, reset_gadget_dir, monkeypatch
    ):
        path = str(tmp_path / "blocked.mp4")
        with open(path, "wb") as f:
            f.write(b"X" * 100)

        def boom(_):
            raise PermissionError("EACCES")

        monkeypatch.setattr(os, "remove", boom)
        result = file_safety.safe_delete_archive_video(path)
        assert result.outcome is DeleteOutcome.ERROR
        assert result.bytes_freed == 0
        # File still exists because remove was patched.
        assert os.path.exists(path)

    def test_oserror_on_stat_returns_error_outcome(
        self, tmp_path, reset_gadget_dir, monkeypatch
    ):
        path = str(tmp_path / "weird.mp4")
        with open(path, "wb") as f:
            f.write(b"X" * 100)

        def stat_boom(_):
            raise PermissionError("stat EACCES")

        monkeypatch.setattr(os.path, "getsize", stat_boom)
        result = file_safety.safe_delete_archive_video(path)
        assert result.outcome is DeleteOutcome.ERROR
        assert result.bytes_freed == 0


# ---------------------------------------------------------------------------
# safe_remove (existing helper) — quick regression coverage
# ---------------------------------------------------------------------------


class TestSafeRemove:
    def test_removes_unprotected_file(self, tmp_path, reset_gadget_dir):
        path = str(tmp_path / "x.txt")
        open(path, "wb").close()
        assert file_safety.safe_remove(path) is True
        assert not os.path.exists(path)

    def test_refuses_protected_file(self, reset_gadget_dir):
        path = os.path.join(reset_gadget_dir, "u.img")
        open(path, "wb").close()
        assert file_safety.safe_remove(path) is False
        assert os.path.exists(path)

    def test_missing_file_returns_false(self, tmp_path, reset_gadget_dir):
        assert file_safety.safe_remove(str(tmp_path / "ghost")) is False


# ---------------------------------------------------------------------------
# safe_rmtree (existing helper) — quick regression coverage
# ---------------------------------------------------------------------------


class TestSafeRmtree:
    def test_removes_clean_tree(self, tmp_path, reset_gadget_dir):
        d = tmp_path / "tree"
        d.mkdir()
        (d / "a.txt").write_bytes(b"x")
        (d / "b.txt").write_bytes(b"y")
        assert file_safety.safe_rmtree(str(d)) is True
        assert not d.exists()

    def test_refuses_tree_containing_protected_file(self, reset_gadget_dir):
        # Create a subtree containing a protected .img file. The helper
        # MUST refuse to remove the parent — both the tree and the file
        # must still exist after the call.
        sub = os.path.join(reset_gadget_dir, "sub")
        os.makedirs(sub)
        img_path = os.path.join(sub, "u.img")
        open(img_path, "wb").close()
        assert file_safety.safe_rmtree(sub) is False
        assert os.path.exists(img_path)
        assert os.path.isdir(sub)

    def test_missing_dir_returns_false(self, tmp_path, reset_gadget_dir):
        assert file_safety.safe_rmtree(str(tmp_path / "ghost")) is False


@pytest.fixture
def reserved(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    vault = archive / "incidents"
    monkeypatch.setattr(file_safety, "VAULT", vault)
    conflict = archive / ".conflicts" / "revision" / "front.mp4"
    locked = vault / "selection" / "front.mp4"
    for path in (locked, conflict):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"original")
        os.utime(path, (1000, 1000))
    return locked, conflict


def test_private_tree_aliases_cannot_be_deleted(tmp_path, reserved):
    for index, clip in enumerate(reserved):
        alias = tmp_path / str(index)
        alias.symlink_to(clip.parent)
        path = str(alias / clip.name)
        assert file_safety.safe_delete_archive_video(path) == (DeleteOutcome.PROTECTED, 0)
        assert not file_safety.safe_remove(path)
        assert not file_safety.safe_rmtree(str(alias))
        assert clip.read_bytes() == b"original"


def test_alias_cannot_remove_outgoing_link_from_reserved_tree(tmp_path, reserved):
    ordinary = tmp_path / "ordinary.mp4"
    ordinary.touch()
    for index, clip in enumerate(reserved):
        alias = tmp_path / str(index)
        alias.symlink_to(clip.parent)
        link = clip.parent / "link.mp4"
        link.symlink_to(ordinary)
        assert not file_safety.safe_remove(str(alias / link.name))
        assert link.is_symlink()


def test_resolution_error_cannot_authorize_deletion(tmp_path):
    loop = tmp_path / "recursive.mp4"
    loop.symlink_to(loop)
    assert file_safety.safe_delete_archive_video(str(loop)).outcome is DeleteOutcome.PROTECTED
    assert not file_safety.safe_remove(str(loop))
    assert loop.is_symlink()


def test_incomplete_scan_blocks_recursive_delete(tmp_path, monkeypatch):
    event = tmp_path / "event"
    event.mkdir()
    scan = os.scandir

    def fail_subtree(path):
        if path == str(event):
            raise PermissionError()
        return scan(path)

    monkeypatch.setattr(os, "scandir", fail_subtree)
    assert not file_safety.safe_rmtree(str(tmp_path))
    assert event.exists()


@pytest.mark.parametrize("name", ["incidents", ".conflicts"])
def test_manual_event_delete_refuses_empty_reserved_tree(tmp_path, monkeypatch, name):
    from flask import Flask
    from blueprints import videos

    event = tmp_path / "SavedClips" / "event"
    (event / name).mkdir(parents=True)
    clip = event / "front.mp4"
    clip.write_bytes(b"ordinary")
    monkeypatch.setattr(file_safety, "VAULT", event / "incidents")
    monkeypatch.setattr(videos, "current_mode", lambda: "edit")
    monkeypatch.setattr(videos, "get_teslacam_path", lambda: str(tmp_path))
    monkeypatch.setattr(videos, "get_teslacam_folders", lambda: [])
    app = Flask(__name__)
    with app.test_request_context(method="POST"):
        response = app.make_response(videos.delete_event("SavedClips", "event"))
    assert response.status_code == 403
    assert response.get_json()["success"] is False
    assert (event / name).is_dir()
    assert clip.read_bytes() == b"ordinary"


@pytest.mark.parametrize("delete_unsynced", [True, False])
@pytest.mark.usefixtures("synchronized_clock")
def test_forced_age_and_capacity_cleanup_preserve_private_trees(
    tmp_path, reserved, monkeypatch, delete_unsynced,
):
    from types import SimpleNamespace
    from services import archive_watchdog as watchdog
    from services.mapping_service import _init_db

    archive = tmp_path / "archive"
    old, new = archive / "old.mp4", archive / "new.mp4"
    old.write_bytes(b"expired")
    os.utime(old, (1000, 1000))
    new.write_bytes(b"recent")
    db = str(tmp_path / "geodata.db")
    _init_db(db).close()
    monkeypatch.setattr(watchdog, "_archive_root", str(archive))
    monkeypatch.setattr(watchdog, "_db_path", db)
    monkeypatch.setattr(watchdog, "_retention_state", watchdog._retention_state.copy())
    monkeypatch.setattr(watchdog, "_capacity_thresholds_logged", False)
    monkeypatch.setattr(watchdog, "_resolve_retention_days", lambda: 1)
    monkeypatch.setattr(watchdog, "_resolve_free_space_target_pct", lambda: 20)
    monkeypatch.setattr(watchdog, "_resolve_max_archive_size_gb", lambda: 0)
    monkeypatch.setattr(watchdog, "_safe_disk_usage", lambda _: SimpleNamespace(total=1000, free=0))
    monkeypatch.setattr(watchdog, "_resolve_delete_unsynced", lambda: delete_unsynced)
    credentials = tmp_path / "credentials"
    credentials.touch()
    monkeypatch.setattr("config.CLOUD_PROVIDER_CREDS_PATH", str(credentials))
    monkeypatch.setattr(watchdog, "_resolve_cloud_db_path", lambda: str(tmp_path / "cloud.db"))
    monkeypatch.setattr(watchdog, "_is_synced_to_cloud", lambda *args: True)

    result = watchdog.force_prune_now()

    assert result["deleted_count"] == 1
    assert result["freed_bytes"] == len(b"expired")
    assert result["capacity"]["capacity_deleted_count"] == 1
    assert result["capacity"]["capacity_freed_bytes"] == len(b"recent")
    assert not old.exists() and not new.exists()
    for path in reserved:
        assert path.read_bytes() == b"original"
