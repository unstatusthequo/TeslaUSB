"""Run with pytest tests/browser/shutdown.py after installing Playwright and Chromium."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from playwright import sync_api as browser_api

URL = '/settings/shutdown'
CONFIRM = {'confirm': True}
WEB = Path(__file__).resolve().parents[2] / 'scripts/web'


def settings(mode):
    templates = Environment(loader=FileSystemLoader(WEB / 'templates'), autoescape=True)
    return templates.get_template('index.html').render(
        url_for=lambda name, filename='': '/unused', mode_token=mode, page='settings', request={'remote_addr': '127.0.0.1'},
        get_flashed_messages=lambda **kw: [], ap_status={}, ap_config={}, cfg_archive={},
        cfg_mapping={'speed_limit_mph': 45}, cfg_network={}, wifi_status={},
    )


def test_shutdown_browser():
    requests = []
    accepted = False
    offline = False

    def serve(route):
        if route.request.url == 'https://pi.test/settings/':
            return route.fulfill(content_type='text/html', body=settings('present'))
        if route.request.url != 'https://pi.test' + URL:
            return route.fulfill(json={})
        requests.append(route.request.method)
        if offline:
            return route.abort()
        if route.request.method == 'GET':
            return route.fulfill(json=dict(phase='idle', blockers=[], warnings=[]))
        assert route.request.post_data_json == CONFIRM
        if accepted:
            return route.fulfill(status=202, json=dict(phase='accepted'))
        return route.fulfill(status=409, json=dict(phase='idle', blockers=[dict(action='Eject shares.')]))

    with browser_api.sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page()
        page.route('**/*', serve)
        page.goto('https://pi.test/settings/')
        page.locator('summary:text-is("System")').click()
        button = page.locator('#shutdownOpen')
        confirm = page.locator('#shutdownConfirm')
        status = page.locator('#shutdownStatus')
        button.click()
        page.locator('#shutdownCancel').click()
        assert requests == ['GET', 'GET']
        button.click()
        confirm.click()
        browser_api.expect(status).to_contain_text('Shutdown blocked. Eject shares.')
        accepted = True
        button.click()
        confirm.click()
        browser_api.expect(status).to_contain_text('Shutdown accepted')
        offline = True
        browser_api.expect(status).to_contain_text('Unconfirmed')
        assert requests == ['GET', 'GET', 'GET', 'POST', 'GET', 'POST', 'GET']
        browser.close()
