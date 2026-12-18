"""Regression tests for replacing the archive watcher when TeslaCam appears."""

import select
import sys
import threading

import pytest

from services import file_watcher_service as watcher


def test_join_timeout_keeps_worker_until_exit(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def blocked_scan(generation):
        entered.set()
        release.wait(10)

    monkeypatch.setattr(watcher, "_watcher_loop", blocked_scan)
    paths = [str(tmp_path)]
    assert watcher.start_watcher(paths)
    worker = watcher._watcher_thread
    try:
        assert entered.wait(2)
        assert not watcher.stop_watcher(timeout=0.01)
        assert not watcher.start_watcher(paths)
        assert watcher._watcher_stop.is_set()
        # A mount retry must not hold the mode lock for a second join.
        with monkeypatch.context() as patch:
            patch.setattr(worker, "join", lambda **kw: pytest.fail("joined twice"))
            assert not watcher.restart_watcher(paths)
    finally:
        release.set()
        worker.join(2)
        watcher.stop_watcher()

    assert watcher.start_watcher(paths)
    assert watcher.stop_watcher()


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux inotify")
def test_idle_inotify_stops_without_a_filesystem_event(tmp_path, monkeypatch):
    waiting = threading.Event()
    real_select = select.select

    def observe_wait(*args):
        if threading.current_thread() is watcher._watcher_thread:
            waiting.set()
        return real_select(*args)

    monkeypatch.setattr(select, "select", observe_wait)
    assert watcher.start_watcher([str(tmp_path)])
    worker = watcher._watcher_thread
    try:
        assert waiting.wait(3)
        assert watcher.get_watcher_status()["mode"] == "inotify"
        assert watcher.stop_watcher(timeout=2)
        assert not worker.is_alive()
    finally:
        (tmp_path / "wake").touch()
        worker.join(2)
        watcher.stop_watcher()


def test_mode_switch_retries_after_slow_worker_exits(tmp_path, monkeypatch):
    import config
    from blueprints import mode_control as mode

    archive = tmp_path / "ArchivedClips"
    media = tmp_path / "TeslaCam"
    archive.mkdir()
    media.mkdir()
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(archive))
    monkeypatch.setattr(mode, "startup_teslacam_path", lambda: str(media))
    monkeypatch.setattr(mode, "_waiting_for_mount", threading.Event())
    monkeypatch.setattr(mode, "_stopping", threading.Event())

    entered = threading.Event()
    release = threading.Event()
    attached = threading.Event()
    scan = watcher._scan_for_new_files

    def delay_first_scan(paths, known):
        if not entered.is_set():
            entered.set()
            release.wait(10)
        elif set(paths) == {str(archive), str(media)}:
            attached.set()
        return scan(paths, known)

    monkeypatch.setattr(watcher, "_scan_for_new_files", delay_first_scan)
    stop = watcher.stop_watcher
    assert watcher.start_watcher([str(archive)])
    try:
        assert entered.wait(2)
        with monkeypatch.context() as patch:
            patch.setattr(watcher, "stop_watcher", lambda: stop(timeout=0.01))
            with mode._mode_lock:
                mode._restart_watcher_after_mode_switch()
        release.set()
        assert attached.wait(4)
        with mode._mode_lock:
            assert not mode._waiting_for_mount.is_set()
            assert watcher.get_watcher_status()["running"]
    finally:
        release.set()
        mode.stop_mount_watch()
        with mode._mode_lock:
            stop()
