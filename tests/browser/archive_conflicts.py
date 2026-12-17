"""Run with pytest tests/browser/archive_conflicts.py after installing Playwright and Chromium."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright


WEB = Path(__file__).parents[2] / "scripts/web"
KEY = "a" * 64
CASE = {
    "revision": "b" * 64, "path": "SavedClips/first/front.mp4",
    "reason": "Changed <img src=x> source", "directory": ".conflicts/" + "d"*64, "covered": [12],
    "jobs": [{"id": 12, "alias": "part1", "status": "pending", "size": 16, "mtime": 1}],
    "sources": [{"alias": "part1", "status": "present", "size": 19}],
    "archive": {"status": "different", "size": 20},
    "partials": ["recovered/<old>.partial"], "next_step": "Review both versions.",
    "can_preserve": True, "can_recheck": True,
}


def render(name):
    templates = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True)
    routes = {"jobs.failed_jobs_page": "/jobs", "system_health.api_system_health": "/health"}
    return templates.get_template(name).render(
        get_flashed_messages=lambda **kw: [],
        url_for=lambda name, filename="": "/static/" + filename if filename else routes.get(name, "/unused"),
        ap_status={}, ap_config={}, cfg_archive={}, cfg_mapping={"speed_limit_mph": 45}, cfg_network={}, wifi_status={},
    )


@pytest.fixture
def browser():
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        yield browser
        browser.close()


@pytest.mark.parametrize("width, origin, lost_response", [
    (375, "http://localhost", True),
    (1280, "https://pi.test", False),
])
def test_archive_review(browser, width, origin, lost_response):
    page = browser.new_page(viewport={"width": width, "height": 850})
    page.set_default_timeout(2500)
    posts = []
    other = dict(CASE, path="SavedClips/second/front.mp4", revision="c" * 64,
                 can_recheck=False, can_preserve=False, next_step="Reconnect the drive.")
    report = {"count": 2, "cases": [CASE, other], "history": []}

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        assert KEY not in request.url
        if path == "/api/jobs/conflicts":
            assert request.method == "GET" or request.headers.get("x-archive-key") == KEY
            if "x-archive-key" not in request.headers:
                return route.fulfill(json={"count": report["count"]})
            if request.headers["x-archive-key"] != KEY:
                return route.fulfill(status=403, json={"error": "Invalid key."})
            if request.method == "GET":
                return route.fulfill(json=report)
            posts.append(request.post_data_json)
            if len(posts) == 1:
                return route.fulfill(status=409, json={"error": "Stale <img src=x> view"})
            report.update(count=1, cases=[other], history=[{
                "when": "12:30 UTC", "action": "preserve", "path": CASE["path"],
                "result": "Saved", "outputs": [".conflicts/" + CASE["revision"] + "/one.mp4"],
            }])
            if lost_response:
                return route.abort()
            return route.fulfill(json={"message": "Preservation requested."})
        assert "x-archive-key" not in request.headers
        if path in ("/", "/jobs"):
            name = "index.html" if path == "/" else "failed_jobs.html"
            return route.fulfill(content_type="text/html", body=render(name))
        if path == "/health":
            return route.fulfill(json={"archive": {"conflict_count": 2}})
        if path.startswith("/static/"):
            return route.fulfill(path=WEB / path[1:])
        return route.fulfill(json={})

    page.route("**/*", serve)
    page.goto("http://pi.test/jobs#archive-conflicts")
    review = page.locator("#archive-conflicts")
    expect(review).to_contain_text("2 open")
    expect(review.get_by_label("Archive review key")).not_to_be_visible()
    page.goto(origin + "/")
    link = page.get_by_role("link", name="Archive conflicts", exact=False)
    expect(link).to_contain_text("2")
    link.click()
    expect(page).to_have_url(origin + "/jobs#archive-conflicts")
    review.get_by_label("Archive review key").fill("d" * 64)
    review.get_by_role("button", name="Unlock").click()
    expect(review).to_contain_text("Invalid key.")
    expect(review).not_to_contain_text(CASE["path"])
    review.get_by_label("Archive review key").fill(KEY)
    review.get_by_role("button", name="Unlock").click()
    for value in (CASE["path"], other["path"], CASE["reason"], "#12", CASE["partials"][0], other["next_step"]):
        expect(review).to_contain_text(value)
    expect(review.locator("img")).to_have_count(0)
    assert not posts

    def click(name):
        review.get_by_role("button", name=name, exact=True).click()

    click("Preserve versions")
    expect(review).to_contain_text(CASE["directory"])
    expect(review).to_contain_text("Unavailable jobs stay pending")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    click("Leave pending")
    click("Recheck")
    expect(review).to_contain_text("Stale <img src=x> view")
    expect(review.locator("img")).to_have_count(0)
    for name in ("Recheck", "Preserve versions", "Confirm preservation"):
        expect(review.get_by_role("button", name=name)).to_have_count(0)
    assert posts == [{"revision": CASE["revision"], "action": "recheck"}]
    click("Refresh")
    click("Preserve versions")
    assert len(posts) == 1
    click("Confirm preservation")
    if lost_response:
        expect(review).to_contain_text("Refresh to check recent activity.")
        click("Refresh")
    else:
        expect(review).to_contain_text("Preservation requested.")
    expect(review).to_contain_text("1 open")
    expect(review).to_contain_text(".conflicts/" + CASE["revision"] + "/one.mp4")
    assert posts[1:] == [{"revision": CASE["revision"], "action": "preserve", "confirmed": True}]
    assert KEY not in page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    click("Lock")
    expect(review).not_to_contain_text(CASE["path"])
    expect(review.get_by_label("Archive review key")).to_have_value("")
