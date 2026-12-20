"""Run with pytest tests/browser/usb_uploads.py and Playwright Chromium."""
import base64
from pathlib import Path

from jinja2 import DictLoader, Environment
from playwright.sync_api import expect, sync_playwright
import pytest

WEB = Path(__file__).resolve().parents[2] / "scripts/web"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as driver:
        engine = driver.chromium.launch()
        yield engine
        engine.close()


@pytest.mark.parametrize("name,key", [("wraps", "wrap"), ("license_plates", "plate")])
@pytest.mark.parametrize("result", ["saved", "warning", "deferred", "400", "413", "offline"])
def test_mobile_upload(browser, name, key, result):
    template = Environment(loader=DictLoader({
        "base.html": "{% block content %}{% endblock %}",
        "media_hub_nav.html": "",
    })).from_string((WEB / f"templates/{name}.html").read_text())
    html = template.render(
        url_for=lambda endpoint, **kw: "/" + endpoint, max_file_size=1048576,
        min_dimension=16, max_dimension=512, max_filename_length=30,
        max_plate_count=4, max_wrap_count=4, wrap_count=0, plate_count=0,
        plate_width_na=64, plate_height_na=32, plate_width_eu=128, plate_height_eu=32,
    )
    page = browser.new_page(viewport={"width": 390, "height": 800})
    sent, alerts, errors = [], [], []

    def respond(route):
        req = route.request
        if req.url == "https://usb.invalid/":
            return route.fulfill(content_type="text/html", body=html)
        if req.method != "POST":
            return route.abort()
        sent.append((req.url, req.post_data_buffer))
        if result == "offline":
            return route.abort()
        if result in ("400", "413"):
            return route.fulfill(status=int(result), json={"success": False, "error": "Image rejected"})
        return route.fulfill(json=dict(success=True, summary=result,
                                       usb_warning=result == "warning",
                                       usb_notice=result == "deferred"))

    page.route("**/*", respond)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: (alerts.append(dialog.message), dialog.accept()))
    page.goto("https://usb.invalid/")
    page.add_script_tag(path=WEB / "static/js/main.js")
    png = base64.b64decode(page.evaluate("""() => {
        const c = document.createElement('canvas');
        c.width = 64; c.height = 32;
        return c.toDataURL().split(',')[1];
    }"""))
    page.locator(f"#{key}_file").set_input_files(
        dict(name="Test.png", mimeType="image/png", buffer=png))
    button = page.locator(f"#{key}UploadBtn")
    button.click()
    status = page.locator(f"#{key}UploadStatus")
    if result in ("400", "413", "offline"):
        expect(status).to_contain_text("Could not confirm" if result == "offline" else "Image rejected")
        expect(button).to_be_enabled()
    else:
        expect(status).to_have_text(result)
        expect(button).to_be_disabled()
    assert not errors
    assert alerts == (["warning"] if result == "warning" else [])
    (url, body), = sent
    assert url.endswith(f"/{name}.upload_multiple_{key}s")
    assert f'name="{key}_files"'.encode() in body and png in body
    page.close()
