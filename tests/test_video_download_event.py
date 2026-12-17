import errno
from io import BytesIO
from zipfile import ZipFile

import pytest
from flask import Flask


EVENT = "2026-12-16_14-02-00"


@pytest.fixture
def teslacam(tmp_path):
    root = tmp_path / "part1" / "TeslaCam"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def client(tmp_path, monkeypatch):
    import config
    from blueprints import videos
    from services import video_service

    image = tmp_path / "cam.img"
    image.touch()
    monkeypatch.setattr(videos, "IMG_CAM_PATH", str(image))
    monkeypatch.setattr(video_service, "current_mode", lambda: "edit")
    monkeypatch.setattr(video_service, "MNT_DIR", str(tmp_path))
    monkeypatch.setattr(config, "GADGET_DIR", str(tmp_path))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(tmp_path / "archive"))
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(videos.videos_bp)
    return app.test_client()


def _check_download(client, folder, directory, names):
    expected = {name: b"\x00\x00\x00\x14ftypisom" + name.encode() for name in names}
    for name, data in expected.items():
        (directory / name).write_bytes(data)

    with client.get(f"/videos/download_event/{folder}/{EVENT}") as response:
        assert response.status_code == 200
        assert response.mimetype == "application/zip"
        with ZipFile(BytesIO(response.data)) as archive:
            assert sorted(archive.namelist()) == sorted(names)
            for name, data in expected.items():
                assert archive.read(name) == data


@pytest.mark.parametrize("folder", ["SavedClips", "SentryClips"])
def test_download_event_includes_every_minute_and_camera(client, teslacam, folder):
    event = teslacam / folder / EVENT
    event.mkdir(parents=True)
    cameras = ("front", "back", "left_repeater", "right_repeater", "left_pillar", "right_pillar")
    names = [
        f"2026-12-16_14-{minute:02d}-00-{camera}.mp4"
        for minute in range(3) for camera in cameras
    ]
    _check_download(client, folder, event, names)


def test_download_partial_event_with_grid_and_sidecars(client, teslacam):
    event = teslacam / "SavedClips" / EVENT
    event.mkdir(parents=True)
    (event / "event.json").write_text("{}")
    (event / "thumb.png").touch()
    (event / f"{EVENT}-back.json").touch()
    (event / "nested.mp4").mkdir()
    (event / "nested.mp4" / "front.mp4").touch()
    names = [
        "2026-12-16_14-01-00-front.mp4", f"{EVENT}-front.MP4",
        f"{EVENT}-left_repeater.mov", "event.mp4",
    ]
    _check_download(client, "SavedClips", event, names)


def test_download_event_without_videos_returns_404(client, teslacam):
    event = teslacam / "SavedClips" / EVENT
    event.mkdir(parents=True)
    (event / "event.json").write_text("{}")
    assert client.get(f"/videos/download_event/SavedClips/{EVENT}").status_code == 404


def test_download_event_ignores_symlinked_file(client, teslacam):
    event = teslacam / "SavedClips" / EVENT
    event.mkdir(parents=True)
    (teslacam / "back.mp4").touch()
    (event / "back.mp4").symlink_to(teslacam / "back.mp4")
    _check_download(client, "SavedClips", event, ["front.mp4"])


@pytest.mark.parametrize("path", ["SavedClips/linked", "linked/event", "../outside", "SavedClips/.."])
def test_download_event_rejects_directory_links_and_parent_paths(client, teslacam, path):
    saved = teslacam / "SavedClips"
    (saved / "event").mkdir(parents=True)
    (saved / "event" / "back.mp4").touch()
    (teslacam / "back.mp4").touch()
    outside = teslacam.parent / "outside"
    outside.mkdir()
    (outside / "back.mp4").touch()
    (saved / "linked").symlink_to(outside, target_is_directory=True)
    (teslacam / "linked").symlink_to(saved, target_is_directory=True)
    assert client.get(f"/videos/download_event/{path}").status_code == 404


@pytest.mark.parametrize("folder", ["RecentClips", "ArchivedClips"])
def test_download_flat_session_excludes_other_timestamps(client, tmp_path, teslacam, folder):
    directory = tmp_path / "archive" if folder == "ArchivedClips" else teslacam / folder
    directory.mkdir()
    (directory / "2026-12-16_14-01-00-front.mp4").touch()
    _check_download(client, folder, directory, [f"{EVENT}-front.mp4", f"{EVENT}-back.mp4"])


def test_download_event_cleans_up_after_disk_full_and_retry(client, tmp_path, teslacam, monkeypatch):
    event = teslacam / "SavedClips" / EVENT
    event.mkdir(parents=True)
    video = event / f"{EVENT}-front.mp4"
    video.write_bytes(b"original footage")
    url = f"/videos/download_event/SavedClips/{EVENT}"
    staging = tmp_path / ".cache" / "zip_temp"
    write = ZipFile.write

    def disk_full(archive, *args, **kwargs):
        write(archive, *args, **kwargs)
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(ZipFile, "write", disk_full)
        patch.setitem(client.application.config, "PROPAGATE_EXCEPTIONS", False)
        with client.get(url) as response:
            assert not list(staging.iterdir())
            assert response.status_code == 507
            assert b"space" in response.data.lower()
    assert video.read_bytes() == b"original footage"

    with client.get(url) as response:
        assert response.status_code == 200
        assert f"filename={EVENT}.zip" in response.headers["Content-Disposition"]
        with ZipFile(BytesIO(response.data)) as archive:
            assert archive.read(video.name) == b"original footage"
    assert not list(staging.iterdir())


def test_event_space_uses_download_selection_without_creating_zip(client, teslacam, tmp_path, monkeypatch):
    event = teslacam / "SavedClips" / EVENT
    event.mkdir(parents=True)
    (event / "event.mp4").write_bytes(b"x" * 1500000)
    (event / "front.mov").write_bytes(b"x" * 500000)
    (event / "event.json").write_text("private coordinates")
    (event / "other.mp4").symlink_to(event / "event.mp4")
    url = f"/videos/download_event/SavedClips/{EVENT}?space=1"
    response = client.get(url)
    assert response.cache_control.no_store
    assert 2000000 < response.json["estimated_bytes"] < 2200000
    assert response.json["free_bytes"] > 0
    assert "event" not in response.text and "front" not in response.text
    assert not (tmp_path / ".cache").exists()
    staging = tmp_path / ".cache/zip_temp"
    staging.mkdir(parents=True)
    usage = type("Full", (), {"free": 0})
    monkeypatch.setattr("shutil.disk_usage", lambda path: usage if path == staging else None)
    assert client.get(url).json["free_bytes"] == 0
    assert not list(staging.iterdir())


@pytest.mark.parametrize("folder", ["RecentClips", "SavedClips"])
def test_opaque_clip_download_and_zip_keep_original_bytes(client, teslacam, folder):
    directory = teslacam / folder
    if folder == "SavedClips":
        directory /= EVENT
    directory.mkdir(parents=True)
    clip = directory / f"{EVENT}-front.mp4"
    original = bytes(range(256)) * 128
    clip.write_bytes(original)
    with client.get(f"/videos/download/{clip.relative_to(teslacam)}") as response:
        assert response.data == original
    with client.get(f"/videos/download_event/{folder}/{EVENT}") as response:
        with ZipFile(BytesIO(response.data)) as archive:
            assert archive.read(clip.name) == original
    assert clip.read_bytes() == original
