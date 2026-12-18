"""Tests for cloud_rclone_service — rclone token handling."""

import json
import pytest

from services import cloud_rclone_service as svc


# ---------------------------------------------------------------------------
# Token Parsing
# ---------------------------------------------------------------------------

class TestParseRcloneToken:
    """Tests for parse_rclone_token()."""

    def test_parses_raw_json(self):
        """Parses a raw JSON token object."""
        raw = json.dumps({
            "access_token": "ya29.xxx",
            "token_type": "Bearer",
            "refresh_token": "1//0g",
            "expiry": "2026-04-05T12:00:00Z",
        })
        token = svc.parse_rclone_token(raw)
        assert token["access_token"] == "ya29.xxx"
        assert token["refresh_token"] == "1//0g"

    def test_parses_rclone_paste_markers(self):
        """Extracts token from between rclone ---> and <---End paste markers."""
        raw = '''Some rclone output
Paste the following into your remote machine --->
{"access_token":"ya29.xxx","token_type":"Bearer","refresh_token":"1//0g","expiry":"2026-04-05T12:00:00Z"}
<---End paste
Done.'''
        token = svc.parse_rclone_token(raw)
        assert token["access_token"] == "ya29.xxx"

    def test_rejects_invalid_json(self):
        """Raises ValueError for non-JSON input."""
        with pytest.raises(ValueError, match="Could not parse"):
            svc.parse_rclone_token("not json at all")

    def test_rejects_missing_access_token(self):
        """Raises ValueError when access_token is missing."""
        raw = json.dumps({"token_type": "Bearer", "refresh_token": "ref"})
        with pytest.raises(ValueError, match="missing.*access_token"):
            svc.parse_rclone_token(raw)

    def test_rejects_non_object(self):
        """Raises ValueError when token is not a dict."""
        with pytest.raises(ValueError, match="JSON object"):
            svc.parse_rclone_token('"just a string"')

    def test_handles_whitespace(self):
        """Handles leading/trailing whitespace."""
        raw = '  {"access_token":"abc","token_type":"Bearer"}  '
        token = svc.parse_rclone_token(raw)
        assert token["access_token"] == "abc"

    def test_handles_multiline_paste(self):
        """Handles token pasted with extra newlines."""
        raw = '\n\n{"access_token":"abc","token_type":"Bearer"}\n\n'
        token = svc.parse_rclone_token(raw)
        assert token["access_token"] == "abc"


# ---------------------------------------------------------------------------
# Provider Metadata
# ---------------------------------------------------------------------------

class TestProviders:
    """Tests for provider configuration."""

    def test_all_providers_have_required_fields(self):
        """Each provider has label, rclone_type, and authorize_cmd.

        Issue #165 added the ``generic`` provider where ``rclone_type``
        and ``authorize_cmd`` are intentionally ``None`` (no static
        backend type, no OAuth flow). All other providers must still
        carry the rclone-authorize CLI string so the OAuth UX works.
        """
        for key, meta in svc.PROVIDERS.items():
            assert "label" in meta, f"{key} missing label"
            assert "rclone_type" in meta, f"{key} missing rclone_type"
            assert "authorize_cmd" in meta, f"{key} missing authorize_cmd"
            if key == "generic":
                assert meta["rclone_type"] is None
                assert meta["authorize_cmd"] is None
                continue
            assert "rclone authorize" in meta["authorize_cmd"]

    def test_onedrive_metadata(self):
        """OneDrive provider metadata is correct."""
        assert svc.PROVIDERS["onedrive"]["rclone_type"] == "onedrive"
        assert 'rclone authorize "onedrive"' == svc.PROVIDERS["onedrive"]["authorize_cmd"]

    def test_google_drive_metadata(self):
        """Google Drive uses 'drive' as rclone type."""
        assert svc.PROVIDERS["google-drive"]["rclone_type"] == "drive"
        assert 'rclone authorize "drive"' == svc.PROVIDERS["google-drive"]["authorize_cmd"]

    def test_dropbox_metadata(self):
        """Dropbox provider metadata is correct."""
        assert svc.PROVIDERS["dropbox"]["rclone_type"] == "dropbox"


# ---------------------------------------------------------------------------
# Connection Status
# ---------------------------------------------------------------------------

class TestGetConnectionStatus:
    """Tests for get_connection_status()."""

    def test_no_provider_configured(self):
        """Returns not connected when no provider is set."""
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("services.cloud_rclone_service.CLOUD_PROVIDER_CREDS_PATH",
                        "/nonexistent/creds")
            # Patch the config import
            import config
            original = getattr(config, 'CLOUD_ARCHIVE_PROVIDER', '')
            mp.setattr(config, 'CLOUD_ARCHIVE_PROVIDER', '')
            try:
                status = svc.get_connection_status()
                assert not status["connected"]
            finally:
                mp.setattr(config, 'CLOUD_ARCHIVE_PROVIDER', original)


# ---------------------------------------------------------------------------
# Phase 2.2 (#97) — Manual upload waits for task_coordinator slot
# ---------------------------------------------------------------------------


class TestManualUploadCoordination:
    """Verify _archive_worker uses task_coordinator before any rclone work.

    The contract is documented in cloud_rclone_service._archive_worker
    docstring: the manual-upload worker MUST acquire
    ``'cloud_manual_upload'`` from ``task_coordinator`` (with a 60 s
    blocking wait) before doing any rclone subprocess. If the slot
    cannot be acquired, the worker exits cleanly with a "system busy"
    error in the status dict and never spawns rclone.

    These tests pin that contract so a future refactor can't quietly
    re-introduce the May 12 06:11 race condition (#109).
    """

    @pytest.fixture(autouse=True)
    def _reset_coordinator_and_status(self, tmp_path, monkeypatch):
        """Reset task_coordinator + _archive_status between tests."""
        from services import network_policy
        import subprocess
        monkeypatch.setattr(network_policy, "current", lambda: network_policy.Link("unmetered"))
        monkeypatch.setattr(network_policy, "run_unmetered", lambda *a, **kw: subprocess.run(*a, **kw))
        from services import task_coordinator
        config = tmp_path / "config.yaml"
        config.write_text("cloud_archive: {provider: onedrive, remote_path: OldFolder}")
        monkeypatch.setattr("config.CONFIG_YAML", str(config))
        monkeypatch.setattr(svc, "_load_creds", lambda: {"type": "onedrive"})
        with task_coordinator._lock:
            task_coordinator._current_task = None
            task_coordinator._task_started = 0.0
            task_coordinator._waiter_count = 0
        svc._archive_status.update({
            "running": False,
            "event_name": "",
            "folder": "",
            "file_count": 0,
            "files_done": 0,
            "current_file": "",
            "total_size": 0,
            "bytes_done": 0,
            "started_at": None,
            "error": None,
            "completed": False,
        })
        svc._archive_cancel.clear()
        yield
        with task_coordinator._lock:
            task_coordinator._current_task = None
            task_coordinator._task_started = 0.0
            task_coordinator._waiter_count = 0

    def test_worker_blocks_when_other_task_holds_slot(self, monkeypatch):
        """When indexer holds the slot, the manual upload bails after timeout."""
        from services import task_coordinator

        # Pre-acquire the lock as a different task. The manual upload
        # worker should wait for it (we'll use a tiny wait_seconds via
        # monkeypatch so the test runs fast).
        assert task_coordinator.acquire_task('indexer') is True

        # Patch acquire_task wait window to 0.2 s so the test is quick.
        original_acquire = task_coordinator.acquire_task

        def quick_acquire(name, wait_seconds=0.0, **kw):
            if name == 'cloud_manual_upload' and wait_seconds > 0:
                return original_acquire(name, wait_seconds=0.2, **kw)
            return original_acquire(name, wait_seconds=wait_seconds, **kw)

        monkeypatch.setattr(task_coordinator, 'acquire_task', quick_acquire)
        # Re-import path used inside _archive_worker
        monkeypatch.setattr(
            'services.task_coordinator.acquire_task', quick_acquire,
        )

        # Track whether subprocess.run was called — it MUST NOT be.
        subprocess_calls = []

        def fail_subprocess(*args, **kwargs):
            subprocess_calls.append(args)
            raise AssertionError(
                "subprocess.run called even though slot was unavailable!"
            )

        monkeypatch.setattr('subprocess.run', fail_subprocess)

        svc._archive_status['running'] = True  # caller would have set this

        # Run the worker synchronously (no thread).
        svc._archive_worker(
            local_path='/tmp/fake',
            rel_path='SentryClips/2026-05-12_06-00',
            files=['front.mp4'],
            total_size=1000,
            creds={'type': 'onedrive'},
            is_event_dir=True,
        )

        # Worker bailed out: status reflects busy, no rclone fired.
        assert svc._archive_status['running'] is False
        assert 'busy' in (svc._archive_status['error'] or '').lower()
        assert subprocess_calls == []

        # Indexer slot was never released by us — clean up.
        task_coordinator.release_task('indexer')

    @pytest.mark.parametrize("provider, backend", [
        ("onedrive", "onedrive"), ("google-drive", "drive"), ("generic", "s3"),
    ])
    def test_worker_acquires_slot_when_idle(self, tmp_path, monkeypatch, provider, backend):
        """When no other task holds the slot, worker acquires & runs."""
        from services import task_coordinator

        (tmp_path / "config.yaml").write_text(f"cloud_archive: {{provider: {provider}}}")
        monkeypatch.setattr(svc, "_load_creds", lambda: {"type": backend})

        # Make the rclone subprocess calls succeed without actually invoking rclone.
        class _FakeResult:
            def __init__(self, returncode=0, stderr='', stdout=''):
                self.returncode = returncode
                self.stderr = stderr
                self.stdout = stdout

        def fake_subprocess(*args, **kwargs):
            return _FakeResult()

        monkeypatch.setattr('subprocess.run', fake_subprocess)
        # Skip actual conf write/remove and token capture
        monkeypatch.setattr(svc, '_write_temp_conf', lambda creds: '/tmp/fake.conf')
        monkeypatch.setattr(svc, '_remove_temp_conf', lambda: None)
        monkeypatch.setattr(svc, '_capture_refreshed_token', lambda creds: None)

        svc._archive_status['running'] = True

        svc._archive_worker(
            local_path='/tmp/fake',
            rel_path='SentryClips/2026-05-12_06-00',
            files=['front.mp4'],
            total_size=1000,
            creds={'type': backend},
            is_event_dir=True,
        )

        # Worker completed cleanly.
        assert svc._archive_status['running'] is False
        assert svc._archive_status['error'] is None
        assert svc._archive_status['completed'] is True

        # Coordinator slot was released so other tasks can run.
        assert task_coordinator.is_busy() is False

    def test_worker_releases_slot_on_exception(self, monkeypatch):
        """If rclone raises an unexpected exception, the slot is still released."""
        from services import task_coordinator

        def boom(*args, **kwargs):
            raise RuntimeError("simulated rclone crash")

        monkeypatch.setattr('subprocess.run', boom)
        monkeypatch.setattr(svc, '_write_temp_conf', lambda creds: '/tmp/fake.conf')
        monkeypatch.setattr(svc, '_remove_temp_conf', lambda: None)
        monkeypatch.setattr(svc, '_capture_refreshed_token', lambda creds: None)

        svc._archive_status['running'] = True

        svc._archive_worker(
            local_path='/tmp/fake',
            rel_path='SentryClips/2026-05-12_06-00',
            files=['front.mp4'],
            total_size=1000,
            creds={'type': 'onedrive'},
            is_event_dir=True,
        )

        # Status reflects the failure but slot is released.
        assert svc._archive_status['running'] is False
        # Either the worker captured the error or the finally cleared running.
        assert task_coordinator.is_busy() is False

    @pytest.mark.parametrize("settings, account", [
        ("cloud_archive: {provider: onedrive, remote_path: []}", "onedrive"),
        ("cloud_archive: {provider: onedrive, remote_path: ''}", "onedrive"),
        ("cloud_archive: {}", "onedrive"),
        ("cloud_archive: {provider: dropbox}", "dropbox"),
        ("cloud_archive: {provider: dropbox}", "onedrive"),
        ("cloud_archive: {provider: generic}", "onedrive"),
    ])
    def test_worker_stops_if_destination_invalid_or_account_changed(
            self, tmp_path, monkeypatch, settings, account):
        from services import task_coordinator
        from unittest.mock import Mock

        (tmp_path / "config.yaml").write_text(settings)
        monkeypatch.setattr(svc, "_load_creds", lambda: {"type": account})
        transport = Mock()
        monkeypatch.setattr(svc.subprocess, "run", transport)
        monkeypatch.setattr(svc, "_write_temp_conf", Mock())
        monkeypatch.setattr(svc, "_remove_temp_conf", lambda: None)
        svc._archive_worker(str(tmp_path), "RecentClips/event", ["event-front.mov"],
                            10, {"type": "onedrive"}, False)
        transport.assert_not_called()
        svc._write_temp_conf.assert_not_called()
        assert svc.get_archive_status()["error"]
        assert not svc.get_archive_status()["completed"]
        assert not task_coordinator.is_busy()

    @pytest.mark.parametrize("folder, suffix", [
        ("SavedClips", "mp4"), ("RecentClips", "mp4"), ("SavedClips", "mov"),
    ])
    def test_manual_archive_passes_opaque_original_to_transport(self, tmp_path, monkeypatch, folder, suffix):
        from pathlib import Path
        from subprocess import CompletedProcess
        from unittest.mock import Mock

        event = "2026-05-04_08-00-00"
        directory = tmp_path / folder
        if folder == "SavedClips":
            directory /= event
        directory.mkdir(parents=True)
        clip = directory / f"{event}-front.{suffix}"
        original = bytes(range(256)) * 128
        clip.write_bytes(original)
        other = directory / f"{event}-back.AVI"
        other.write_bytes(b"other camera")
        if folder == "RecentClips":
            (directory / f"{event}0-front.mp4").write_bytes(b"unrelated")
            (directory / f"{event}-link.mp4").symlink_to(clip)
        if suffix == "mov":
            (directory / "notes.txt").write_text("unrelated")
            (directory / "other").mkdir()
            (directory / "other/old.mp4").write_bytes(b"unrelated")
        transferred = {}
        destination = f"{svc.RCLONE_REMOTE_NAME}:NewFolder/{folder}"
        if folder == "SavedClips":
            destination += f"/{event}"

        def transport(command, **kwargs):
            if "copy" in command:
                assert command[-1] == destination
                root = Path(command[-2])
                files = [p for p in root.rglob("*") if p.is_file()]
                transferred.update({p.name: p.read_bytes() for p in files})
            if "copyto" in command:
                source = Path(command[-2])
                assert command[-1] == f"{destination}/{source.name}"
                transferred[source.name] = source.read_bytes()
            return CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(svc, "_write_temp_conf", lambda _: "unused")
        monkeypatch.setattr(svc, "_remove_temp_conf", lambda: None)
        monkeypatch.setattr(svc, "_capture_refreshed_token", lambda _: None)
        monkeypatch.setattr("services.mapping_service._refresh_ro_mount", lambda _: None)
        monkeypatch.setattr(svc.subprocess, "run", transport)
        thread = Mock()
        monkeypatch.setattr(svc.threading, "Thread", thread)
        assert not svc.archive_event("..", event, str(tmp_path))[0]
        thread.assert_not_called()
        assert svc.archive_event(folder, event, str(tmp_path))[0]
        thread.return_value.start.assert_called_once()
        (tmp_path / "config.yaml").write_text("cloud_archive: {provider: onedrive, remote_path: NewFolder}")
        worker = thread.call_args.kwargs
        worker["target"](*worker["args"])
        assert svc.get_archive_status()["completed"]
        assert transferred == {clip.name: original, other.name: b"other camera"}
        assert clip.read_bytes() == original


@pytest.mark.parametrize("disconnect", [True, False])
def test_manual_upload_real_runner_handles_policy_pause(tmp_path, monkeypatch, disconnect):
    import os
    from services import network_policy, task_coordinator
    fake = tmp_path / "rclone"
    fake.write_text('#!/bin/sh\nif [ "$1" = copy ]; then echo copying > "$MARKER"; sleep "$DELAY"; fi\n')
    fake.chmod(0o755)
    marker = tmp_path / "started"
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("MARKER", str(marker))
    monkeypatch.setenv("DELAY", "10" if disconnect else "0")
    settings = tmp_path / "config.yaml"
    settings.write_text("cloud_archive: {provider: onedrive, remote_path: OldFolder}")
    monkeypatch.setattr("config.CONFIG_YAML", str(settings))
    monkeypatch.setattr(svc, "_archive_status", dict(running=True))
    monkeypatch.setattr(svc, "_load_creds", lambda: {"type": "onedrive"})
    monkeypatch.setattr(svc, "_write_temp_conf", lambda creds: "fake.conf")
    monkeypatch.setattr(svc, "_remove_temp_conf", lambda: None)
    monkeypatch.setattr(svc, "_capture_refreshed_token", lambda creds: None)
    monkeypatch.setattr(network_policy, "current", lambda: network_policy.Link(
        "metered" if disconnect and marker.exists() else "unmetered"))
    svc._archive_worker(str(tmp_path), "SavedClips/event", ["front.mp4"], 10,
                        {"type": "onedrive"}, True)
    assert marker.exists() and not svc._archive_status["running"]
    assert task_coordinator._current_task is None
    if disconnect:
        assert "Network changed" in svc._archive_status["error"]
    else:
        assert svc._archive_status["completed"]
