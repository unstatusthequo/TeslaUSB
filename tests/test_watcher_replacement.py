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
