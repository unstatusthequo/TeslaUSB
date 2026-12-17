from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from test_storage_health import URL, client, dashboard

WEB = Path(__file__).parents[2] / 'scripts/web'


def settings():
    routes = {'api.storage_health': URL, 'jobs.failed_jobs_page': '/jobs'}
    templates = Environment(loader=FileSystemLoader(WEB / 'templates'), autoescape=True)
    return templates.get_template('index.html').render(
        url_for=lambda name, filename='': '/static/' + filename if filename else routes.get(name, '/unused'),
        get_flashed_messages=lambda **kw: [], ap_status={}, ap_config={}, cfg_archive={},
        cfg_mapping={'speed_limit_mph': 45}, cfg_network={}, wifi_status={},
    )


@pytest.mark.parametrize('width', [320, 390, 1280])
def test_storage_health(dashboard, width):
    requests = []
    offline = False

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == '/settings':
            return route.fulfill(content_type='text/html', body=settings())
        if path.startswith('/static/'):
            return route.fulfill(path=WEB / path[1:])
        if path == URL:
            requests.append(route.request.method)
            if offline:
                return route.fulfill(status=503)
            return route.fulfill(json=dashboard.client.get(URL).json)
        return route.fulfill(json={})

    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={'width': width, 'height': 850})
        page.set_default_timeout(3000)
        page.route('**/*', serve)
        page.goto('https://pi.test/settings')
        panel = page.locator('#storage-health')
        status = panel.get_by_role('status')
        refresh = panel.get_by_role('button', name='Refresh')

        def check_layout():
            assert panel.evaluate('el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth')
            expect(panel.get_by_role('button')).to_have_count(1)

        assert not requests
        panel.locator('summary').click()
        expect(status).to_contain_text('Healthy')
        expect(panel).to_contain_text('hash')
        expect(panel).to_contain_text('wear data unavailable')
        expect(panel.get_by_role('link')).to_have_attribute('href', '/jobs#archive-conflicts')
        check_layout()

        dashboard.checks[1] = ('failed', 2)
        dashboard.backup = None
        dashboard.recording = None
        refresh.click()
        expect(status).to_contain_text('Unknown')
        expect(panel).to_contain_text('failed')
        expect(panel).not_to_contain_text('hash')
        check_layout()

        dashboard.media['alerts'] = [dict(code='io', roles=['camera'], evidence_current=True)]
        refresh.click()
        expect(status).to_contain_text('Critical')
        expect(panel).to_contain_text('I/O error')
        check_layout()

        dashboard.media['alerts'] = []
        dashboard.media['devices'][0]['write_latency_ms'] = None
        refresh.click()
        expect(panel).to_contain_text('latency unknown')
        expect(panel).not_to_contain_text('I/O error')
        check_layout()

        offline = True
        refresh.click()
        expect(status).to_contain_text('retry')
        expect(panel.locator('article')).to_have_count(0)
        assert requests == ['GET'] * 5
        browser.close()
