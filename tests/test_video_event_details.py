from services.video_service import get_event_details, playback_files


MP4_HEADER = b"\x00\x00\x00\x14ftypisom"


def test_event_groups_camera_videos_in_playback_order(tmp_path):
    event = tmp_path / "2026-05-04_08-01-30"
    event.mkdir()
    for name in (
        "2026-05-04_08-02-00-right_pillar.MkV",
        "2026-05-04_08-01-00-front.Mp4",
        "2026-05-04_08-00-00-left_repeater.MOV",
        "event.mp4",
    ):
        (event / name).write_bytes(MP4_HEADER)
    (event / "2026-05-04_08-01-00-back.avi").write_bytes(b"opaque")
    (event / "2026-05-04_08-01-00-left_pillar.json").write_text("{}")

    details = get_event_details(tmp_path, event.name)
    assert details["camera_videos"]["event"] == "event.mp4"
    assert details["starting_clip_index"] == 1
    first, current, last = details["clips"]
    assert first["camera_videos"]["left_repeater"] == "2026-05-04_08-00-00-left_repeater.MOV"
    assert current["camera_videos"]["front"] == "2026-05-04_08-01-00-front.Mp4"
    assert current["camera_videos"]["back"] == "2026-05-04_08-01-00-back.avi"
    assert current["camera_videos"]["left_pillar"] is None
    assert "encrypted_videos" not in current
    assert last["camera_videos"]["right_pillar"] == "2026-05-04_08-02-00-right_pillar.MkV"


def test_invalid_entries_do_not_add_clips_or_cameras_to_grid(tmp_path):
    event = tmp_path / "2026-05-04_08-00-00"
    event.mkdir()
    (event / "event.MP4").write_bytes(MP4_HEADER)
    (event / "2026-05-04_08-01-00-back.mp4").mkdir()
    for name in (
        "thumb.png",
        "unrelated.mp4",
        "front-notes.mp4",
        "2026-05-04_08-02-00-other.mp4",
        "2026-05-04_08-03-00-front.mp4.bak",
        "2026-02-30_08-04-00-front.mp4",
        "2026-5-4_8-5-0-front.mp4",
    ):
        (event / name).touch()

    details = get_event_details(tmp_path, event.name)
    assert details["clips"] == []
    assert [name for name in details["camera_videos"].values() if name] == ["event.MP4"]


def test_untimed_camera_remains_available_without_creating_a_clip(tmp_path):
    event = tmp_path / "2026-05-04_08-00-00"
    event.mkdir()
    (event / "front.mp4").write_bytes(MP4_HEADER)

    details = get_event_details(tmp_path, event.name)
    assert details["camera_videos"]["front"] == "front.mp4"
    assert details["clips"] == []


def test_linked_videos_do_not_create_an_event(tmp_path):
    event = tmp_path / "2026-05-04_08-00-00"
    event.mkdir()
    target = tmp_path / "outside.mp4"
    target.write_bytes(MP4_HEADER)
    (event / f"{event.name}-front.mp4").symlink_to(target)
    (event / "event.mp4").symlink_to(target)

    assert get_event_details(tmp_path, event.name) is None


def test_playback_prefers_mp4_when_multiple_formats_exist(tmp_path):
    stamp = "2026-05-04_08-00-00"
    for name in (f"{stamp}-front.mp4", f"{stamp}-front.AVI", f"{stamp}-Back.MOV"):
        (tmp_path / name).touch()

    assert playback_files(tmp_path) == [{"front": f"{stamp}-front.mp4", "back": f"{stamp}-Back.MOV"}]
