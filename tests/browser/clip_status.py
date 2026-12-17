import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from flask import Flask
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright
import pytest

import config
from blueprints import mapping, videos

WEB = Path(__file__).parents[2] / "scripts/web"
EVENT = "2026-05-04_08-00-00"
OPAQUE = b"opaque camera data"


@pytest.fixture
def viewer(tmp_path, monkeypatch):
    image = tmp_path / "cam.img"
    image.touch()
    for module in (mapping, videos):
        monkeypatch.setattr(module, "IMG_CAM_PATH", str(image))
        monkeypatch.setattr(module, "get_teslacam_path", lambda: str(tmp_path))
    monkeypatch.setattr(config, "ARCHIVE_ENABLED", False)
    app = Flask(__name__)
    app.register_blueprint(videos.videos_bp)
    app.register_blueprint(mapping.mapping_bp)
    client = app.test_client()
    html = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True).get_template(
        "mapping.html"
    ).render(
        get_flashed_messages=lambda **kw: [],
        url_for=lambda name, filename="": "/static/" + filename if filename else "/unused",
        ap_status={}, ap_config={}, cfg_archive={}, cfg_mapping={}, cfg_network={}, wifi_status={},
        cloud_provider_connected=True,
    )
    archives = []

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/":
            return route.fulfill(content_type="text/html", body=html)
        if path.startswith("/static/"):
            return route.fulfill(path=WEB / path[1:])
        if path.startswith(("/videos/", "/api/event-clips/")):
            with client.get(path, headers=req.headers) as response:
                return route.fulfill(status=response.status_code, headers=dict(response.headers),
                                     body=response.data)
        if path == "/cloud/api/archive_file":
            archives.append(req.post_data_json)
            return route.fulfill(json={"success": True})
        return route.fulfill(json={})

    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
        page.route("**/*", serve)
        page.goto("http://pi.test/")
        page.evaluate("window.warnings = []; window.showToast = msg => { if (msg) warnings.push(msg); }")
        yield page, archives
        browser.close()


def write_clip(event, angle, data, fresh=False):
    path = event / f"{EVENT}-{angle}.mp4"
    path.write_bytes(data)
    if not fresh:
        os.utime(path, (1000, 1000))
    return path


def test_original_and_archive_survive_playback_failure(viewer, tmp_path):
    page, archives = viewer
    event = tmp_path / "SavedClips" / EVENT
    event.mkdir(parents=True)
    write_clip(event, "front", OPAQUE)
    write_clip(event, "back", b"")
    write_clip(event, "left_repeater", b"\x00\x00\x00\x20ftypisom")
    write_clip(event, "right_repeater", OPAQUE, fresh=True)
    page.evaluate("name => openVideoFromPanel('SavedClips', name)", EVENT)
    status = page.locator("#clipStatus")
    page.wait_for_function("document.querySelector('video')?.error != null")
    assert 'overwritten' not in str(page.evaluate("warnings"))
    expect(status).to_contain_text("Unreadable")
    expect(status).not_to_contain_text("encrypted")
    with page.expect_download() as download:
        status.get_by_text("Download original").click()
    assert download.value.path().read_bytes() == OPAQUE
    page.locator("#archiveNavBtn").click()
    assert archives == [{"folder": "SavedClips", "event": EVENT}]
    for angle, text in (("back", "Empty"), ("left_repeater", "incomplete"),
                        ("right_repeater", "still be writing"), ("left_pillar", "missing")):
        page.locator(f'[data-angle="{angle}"]').click()
        expect(status).to_contain_text(text)
    page.locator("#videoOverlay .close-btn").click()
    assert 'overwritten' not in str(page.evaluate("warnings"))


def test_camera_change_to_playable_video(viewer, tmp_path):
    page, _ = viewer
    folder = tmp_path / "EncryptedClips" / EVENT
    folder.mkdir(parents=True)
    write_clip(folder, "front", OPAQUE)
    path = folder / f"{EVENT}-back.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1",
                    "-c:v", "libvpx-vp9", str(path)], check=True)
    page.evaluate("name => openVideoFromPanel('EncryptedClips', name)", EVENT)
    expect(page.locator("#clipStatus")).to_contain_text("Possibly encrypted")
    page.locator('[data-angle="back"]').click()
    page.wait_for_function("document.querySelector('video').videoWidth === 64")
    expect(page.locator("#clipStatus")).to_be_hidden()


def test_navigation_ignores_late_status_and_closed_overlay(viewer, tmp_path):
    page, archives = viewer
    event = tmp_path / "RecentClips"
    event.mkdir(parents=True)
    first = write_clip(event, "front", OPAQUE)
    second = event / "2026-05-04_08-01-00-front.AVI"
    second.write_bytes(b"RIFF\0\0\0\0AVI ")
    os.utime(second, (1000, 1000))
    pending = []
    page.route("**/clip-status/**/" + first.name, lambda route: pending.append(route))
    paths = [{"video_path": p.relative_to(tmp_path).as_posix()} for p in (first, second)]
    page.route("**/api/waypoints-for-clip?*", lambda route: route.fulfill(json={"waypoints": paths}))
    with page.expect_request("**/clip-status/**/" + first.name):
        page.evaluate("name => openVideoFromPanel('RecentClips', name)", EVENT)
    page.get_by_title("Next clip").click()
    status = page.locator("#clipStatus")
    expect(status).to_contain_text("Unsupported")
    with page.expect_response("**/clip-status/**/" + first.name) as response:
        pending.pop().fulfill(json={"state": "missing"})
    response.value.finished()
    page.locator("#archiveNavBtn").click()
    assert archives == []
    expect(status).to_contain_text("Unsupported")
    with page.expect_download() as download:
        page.get_by_title("Download original").click()
    assert download.value.path().read_bytes() == second.read_bytes()
    with page.expect_request("**/clip-status/**/" + first.name):
        page.get_by_title("Previous clip").click()
    expect(status).to_be_hidden()
    page.locator("#videoOverlay .close-btn").click()
    pending.pop().fulfill(json={"state": "missing"})
    expect(page.locator("#videoOverlay")).to_have_count(0)


def test_back_only_session_opens_actual_filename(viewer, tmp_path):
    page, _ = viewer
    folder = tmp_path / "RecentClips"
    folder.mkdir()
    path = folder / f"{EVENT}-back.AVI"
    path.write_bytes(b"RIFF\0\0\0\0AVI ")
    os.utime(path, (1000, 1000))
    page.evaluate("name => openVideoFromPanel('RecentClips', name)", EVENT)
    expect(page.locator("#clipStatus")).to_contain_text("Unsupported", timeout=2000)
    expect(page.locator("#clipStatus a")).to_have_attribute("href", f"/videos/download/RecentClips/{path.name}")


def test_untimed_angles_keep_their_filenames(viewer, tmp_path):
    page, _ = viewer
    event = tmp_path / "SavedClips" / EVENT
    event.mkdir(parents=True)
    for name in ("front.mp4", "Back.MOV"):
        (event / name).write_bytes(OPAQUE)
        os.utime(event / name, (1000, 1000))
    page.evaluate("name => openVideoFromPanel('SavedClips', name)", EVENT)
    page.locator('[data-angle="back"]').click()
    expect(page.locator("#clipStatus")).to_contain_text("Unreadable", timeout=2000)
    expect(page.locator("#clipStatus a")).to_have_attribute("href", f"/videos/download/SavedClips/{EVENT}/Back.MOV")


def test_event_navigation_without_telemetry(viewer, tmp_path):
    page, _ = viewer
    event = tmp_path / "SavedClips" / EVENT
    event.mkdir(parents=True)
    write_clip(event, "front", OPAQUE)
    second = event / "2026-05-04_08-01-00-Back.MOV"
    second.write_bytes(b"second camera")
    os.utime(second, (1000, 1000))
    page.evaluate("name => openVideoFromPanel('SavedClips', name)", EVENT)
    page.get_by_title("Next clip").click()
    page.locator('[data-angle="back"]').click()
    status = page.locator("#clipStatus")
    expect(status).to_contain_text("Unreadable", timeout=2000)
    with page.expect_download(timeout=3000) as download:
        status.get_by_text("Download original").click()
    assert download.value.path().read_bytes() == second.read_bytes()
