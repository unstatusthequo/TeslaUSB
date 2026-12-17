from contextlib import contextmanager
import os

from services.clip_status import clip_state
from services.video_service import get_event_details


HEADER = b"\x00\x00\x00\x14ftypisom"


def test_event_cameras_and_clips_use_same_directory_entries(tmp_path, monkeypatch):
    event = tmp_path / "2026-05-04_08-00-00"
    event.mkdir()
    front = event / f"{event.name}-front.mp4"
    front.write_bytes(HEADER)
    scandir = os.scandir

    @contextmanager
    def replace_after_listing(path):
        with scandir(path) as entries:
            yield entries
        if path == str(event) and front.exists():
            front.rename(event / "2026-05-04_08-01-00-front.mp4")

    monkeypatch.setattr(os, "scandir", replace_after_listing)
    details = get_event_details(tmp_path, event.name)
    assert not front.exists()
    assert details["camera_videos"]["front"] == details["clips"][0]["camera_videos"]["front"]


def test_camera_state_matches_selected_file(tmp_path, monkeypatch):
    event = tmp_path / "2026-05-04_08-00-00"
    event.mkdir()
    (event / f"{event.name}-FRONT.mov").write_bytes(b"bad")
    valid = event / f"{event.name}-front.mp4"
    valid.write_bytes(HEADER)
    os.utime(valid, (1, 1))
    scandir = os.scandir

    @contextmanager
    def sorted_entries(path):
        with scandir(path) as entries:
            yield sorted(entries, key=lambda entry: entry.name)

    monkeypatch.setattr(os, "scandir", sorted_entries)
    clip = get_event_details(tmp_path, event.name)["clips"][0]
    assert clip["camera_videos"]["front"] == valid.name
    assert clip_state(tmp_path, event.name, clip["camera_videos"]["front"]) == "truncated"
