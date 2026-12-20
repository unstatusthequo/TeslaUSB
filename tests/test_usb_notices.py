"""A completed file change and its USB refresh have separate outcomes."""
import io

import pytest
from flask import Flask

from services import mode_service, partition_mount_service as mounts


@pytest.fixture
def client(monkeypatch):
    from blueprints import license_plates, lock_chimes, wraps

    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", TESTING=True)
    for module in (wraps, license_plates, lock_chimes):
        monkeypatch.setattr(module, "IMG_LIGHTSHOW_PATH", __file__)
        monkeypatch.setattr(module, "current_mode", lambda: "present")
        monkeypatch.setattr(module, "get_mount_path", lambda part: None)
    app.register_blueprint(wraps.wraps_bp)
    app.register_blueprint(license_plates.license_plates_bp)
    app.register_blueprint(lock_chimes.lock_chimes_bp)
    monkeypatch.setattr(wraps, "get_wrap_count_any_mode", lambda: 0)
    monkeypatch.setattr(license_plates, "get_plate_count_any_mode", lambda: 0)
    monkeypatch.setattr(mode_service, "current_mode", lambda: "present")
    monkeypatch.setattr(mounts, "quick_edit_part2", lambda *a, **kw: (True, "Saved"))
    return app.test_client()


@pytest.mark.parametrize("path, field", [("wraps", "wrap"), ("license_plates", "plate")])
@pytest.mark.parametrize("ajax", [False, True])
@pytest.mark.parametrize("ok, notice, category", [
    (False, "synthetic error", "warning"),
    (True, mounts.RebindNotice.DEFERRED, "info"),
    (True, mounts.RebindNotice.UNCONFIRMED, "warning"),
    (True, "OK", "success"),
])
def test_batch_notice(client, monkeypatch, path, field, ajax, ok, notice, category):
    from blueprints import license_plates, wraps

    def save(file, name, mount, *, defer_rebind):
        assert defer_rebind
        return True, "Saved", (512, 512)

    monkeypatch.setattr(wraps, "upload_wrap_file", save)
    monkeypatch.setattr(license_plates, "upload_plate_file", save)
    calls = []

    def refresh():
        calls.append(1)
        return ok, notice

    monkeypatch.setattr(mounts, "rebind_usb_gadget", refresh)
    response = client.post(f"/{path}/upload_multiple", data={
        field + "_files": [(io.BytesIO(b"image"), name) for name in ("one.png", "two.png")],
    }, headers={"X-Requested-With": "XMLHttpRequest"} if ajax else {})
    assert calls == [1]
    if ajax:
        assert response.status_code == 200
        assert response.json["success"] and response.json["total_uploaded"] == 2
        assert response.json["usb_warning"] is (category == "warning")
        message = response.json["summary"]
    else:
        assert response.status_code == 302
        with client.session_transaction() as session:
            (flash,) = session["_flashes"]
        assert flash[0] == category
        message = flash[1]
    if not ok:
        assert "Check that Dashcam is recording" in message
        assert "synthetic error" not in message
    elif category != "success":
        assert notice.value in message
    else:
        assert "USB" not in message


@pytest.mark.parametrize("route", [
    "/wraps/delete/part2/one.png", "/license_plates/delete/part2/one.png",
    "/lock_chimes/set/one.wav",
])
def test_single_change_warns_on_exception(client, monkeypatch, route):
    def refresh(**kwargs):
        raise OSError("synthetic error")

    monkeypatch.setattr(mounts, "rebind_usb_gadget", refresh)
    assert client.post(route).status_code == 302
    with client.session_transaction() as session:
        ((category, message),) = session["_flashes"]
    assert "Saved" in message and "Check that Dashcam is recording" in message
    assert category == "warning"
