import os
import struct
import time

import pytest
from flask import Flask

import config
from blueprints import videos


def box(kind, data):
    return struct.pack(">I4s", 8 + len(data), kind) + data


FTYP = box(b"ftyp", b"isom\0\0\0\0isom")
MOOV = box(b"moov", b"metadata")
MDAT = box(b"mdat", b"sample")
MP4 = FTYP + MDAT + MOOV
NAME = "2026-05-04_08-00-00-front.mp4"


@pytest.fixture
def client(tmp_path, monkeypatch):
    image = tmp_path / "cam.img"
    image.touch()
    monkeypatch.setattr(videos, "IMG_CAM_PATH", str(image))
    monkeypatch.setattr(videos, "get_teslacam_path", lambda: str(tmp_path))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(tmp_path / "archive"))
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(videos.videos_bp)
    return app.test_client()


def write(path, data, age=3600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    when = time.time() - age
    os.utime(path, (when, when))


def status(client, path):
    response = client.get(f"/videos/clip-status/{path}")
    assert response.status_code == 200
    return response.get_json()["state"]


@pytest.mark.parametrize(("content", "expected"), [
    (b"", "empty"),
    (b"opaque", "unreadable"),
    (b"ftyp not at box offset", "unreadable"),
    (b"RIFF\0\0\0\0AVI ", "unsupported"),
    (b"\x1a\x45\xdf\xa3", "unsupported"),
    (FTYP[:12], "truncated"),
    (FTYP + MDAT, "truncated"),
    (FTYP + MOOV, "truncated"),
    (MP4[:-1], "truncated"),
    (FTYP + MOOV + MDAT[:-1], "truncated"),
    (MP4, "recognized"),
    (FTYP + box(b"moov", b"") + MDAT, "recognized"),
    (FTYP + MOOV + struct.pack(">I4sQ", 1, b"mdat", 17) + b"x", "recognized"),
    (FTYP + MOOV + struct.pack(">I4s", 0, b"mdat") + b"x", "recognized"),
])
def test_clip_status(client, tmp_path, content, expected):
    path = f"SavedClips/event/{NAME}"
    write(tmp_path / path, content)
    assert status(client, path) == expected
    assert (tmp_path / path).read_bytes() == content


def test_nonempty_clip_settles_and_retries(client, tmp_path, monkeypatch):
    path = f"RecentClips/{NAME}"
    monkeypatch.setattr(config, "ARCHIVE_QUEUE_STABLE_WRITE_AGE_SECONDS", 10)
    monkeypatch.setattr(config, "ARCHIVE_QUEUE_RECENT_CLIPS_STABLE_WRITE_AGE_SECONDS", 120)
    write(tmp_path / path, b"", age=0)
    assert status(client, path) == "empty"
    write(tmp_path / path, FTYP + MDAT, age=60)
    assert status(client, path) == "writing"
    write(tmp_path / path, b"opaque", age=-3600)
    assert status(client, path) == "unreadable"
    write(tmp_path / path, MP4)
    assert status(client, path) == "recognized"
    with monkeypatch.context() as patch:
        def read_error(*args):
            raise OSError("device error")
        patch.setattr(os, "pread", read_error)
        assert status(client, path) == "unreadable"
    assert status(client, path) == "recognized"


def test_archive_fallback_matches_stream(client, tmp_path, monkeypatch):
    path = f"RecentClips/{NAME}"
    assert status(client, path) == "missing"
    write(tmp_path / "archive" / NAME, MP4)
    assert status(client, path) == "recognized"
    assert status(client, f"ArchivedClips/{NAME}") == "recognized"
    write(tmp_path / path, b"opaque")
    assert status(client, path) == "unreadable"
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", False)
    assert status(client, f"ArchivedClips/{NAME}") == "missing"


def test_folder_hint_requires_actual_source(client, tmp_path):
    path = f"EncryptedClips/event/{NAME}"
    write(tmp_path / "archive" / NAME, b"opaque")
    assert status(client, path) == "unreadable"
    write(tmp_path / path, b"opaque")
    assert status(client, path) == "possibly_encrypted"
    write(tmp_path / path, FTYP + MDAT)
    assert status(client, path) == "truncated"


def test_flat_session_defers_header_reads(client, tmp_path, monkeypatch):
    recent = tmp_path / "RecentClips"
    write(recent / NAME, b"opaque")
    monkeypatch.setattr(videos, "get_teslacam_folders", lambda: [
        {"name": "RecentClips", "structure": "flat"},
    ])
    monkeypatch.setattr(videos, "get_base_context", lambda: {})
    monkeypatch.setattr(os, "pread", lambda *args: pytest.fail("unexpected list probe"))
    result = client.get("/videos/?folder=RecentClips",
                        headers={"X-Requested-With": "XMLHttpRequest"}).get_json()
    event, = result["events"]
    assert "encrypted_videos" not in event
    assert event["camera_videos"] == {"front": NAME}


@pytest.mark.parametrize(("header", "expected"), [
    (bytes(24), "possibly_encrypted"),
    (b"\x01" + bytes(19) + struct.pack(">I", 1) + bytes(20), "possibly_encrypted"),
    (bytes(23), "recognized"),
    (b"\x01" + bytes(19) + struct.pack(">I", 1) + bytes(4), "recognized"),
    (bytes(23) + b"\x01", "recognized"),
    (b"\x02" + bytes(23), "recognized"),
    (b"\0\0\0\x01" + bytes(20), "recognized"),
])
def test_only_structured_protection_hint(client, tmp_path, header, expected):
    path = f"SavedClips/event/{NAME}"
    write(tmp_path / path, MP4 + box(b"pssh", header))
    assert status(client, path) == expected
    write(tmp_path / path, FTYP + MOOV + box(b"mdat", box(b"pssh", header)))
    assert status(client, path) == "recognized"


def test_clip_status_no_path_escape_or_special_files(client, tmp_path):
    write(tmp_path / "private" / NAME, MP4)
    (tmp_path / "linked").symlink_to(tmp_path / "private")
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / NAME).symlink_to(tmp_path / "private" / NAME)
    os.mkfifo(tmp_path / "private" / "pipe.mp4")
    for path in [f"linked/{NAME}", f"ArchivedClips/{NAME}", "private/pipe.mp4"]:
        assert status(client, path) == "unreadable"
    for path in [f"SavedClips/../{NAME}", f"../{tmp_path.name}/{NAME}", "private/config.yaml"]:
        assert client.get(f"/videos/clip-status/{path}").status_code == 400


def test_unavailable_root_is_not_missing(client, tmp_path, monkeypatch):
    link = tmp_path / "linked"
    link.symlink_to(tmp_path)
    for root in [None, link, tmp_path / "unmounted"]:
        monkeypatch.setattr(videos, "get_teslacam_path", lambda: root)
        response = client.get(f"/videos/clip-status/RecentClips/{NAME}")
        assert response.status_code == 503
        assert "state" not in response.get_json()


def test_probe_does_not_read_payloads_or_scan_unbounded_boxes(client, tmp_path, monkeypatch):
    path = f"SavedClips/event/{NAME}"
    pread = os.pread
    reads = []

    def count_read(fd, size, offset):
        reads.append(size)
        return pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", count_read)
    write(tmp_path / path, FTYP + box(b"mdat", bytes(1024 * 1024)) + MOOV)
    assert status(client, path) == "recognized"
    assert sum(reads) <= 64
    reads.clear()
    write(tmp_path / path, FTYP + box(b"free", b"") * 1000 + MOOV + MDAT)
    assert status(client, path) == "unreadable"
    assert sum(reads) <= 1024
