"""Guide and checklist with native links, enhanced navigation and narrow reflow."""
import os

import pytest

from browser_helpers import submit_native
from job_radar.platform import sessions
from job_radar.platform.store import Store
from test_browser import dashboard_server
from test_dashboard import platform


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_guide_configuration_navigation_and_reflow(browser_factory, browser_artifacts, platform, width, engine, javascript):
    from playwright.sync_api import expect
    db, key, alice, _ = platform
    with Store(db) as store:
        token = sessions.issue(store, alice)
    captures = browser_artifacts; captures.mkdir(exist_ok=True)
    with dashboard_server(platform) as origin:
        browser = browser_factory(engine)
        context = browser.new_context(viewport={'width': width, 'height': 1000}, java_script_enabled=javascript)
        context.add_cookies([{'name': 'jr_session', 'value': token, 'url': origin}])
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page = context.new_page(); errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(origin+'/overview')
        warning = page.locator('.overview-configuration')
        expect(warning).to_be_visible()
        expect(warning.locator('.configuration-missing [data-setup-part="anthropic"]')).to_be_visible()
        assert not warning.locator('.configuration-ready').evaluate('e => e.open')
        expect(warning.locator('[data-setup-part="anthropic"] input')).not_to_be_checked()
        assert warning.locator('input').evaluate_all('items => items.every(i => i.disabled && !i.name)')
        # The overview warning uses the existing yellow/ochre notice token.
        assert warning.evaluate('e => getComputedStyle(e).borderInlineStartColor') == 'rgb(224, 188, 112)'
        page.evaluate('window.guideNavigationMarker = 1')
        warning.get_by_role('link', name='How it works', exact=False).click()
        expect(page).to_have_url(origin+'/how-it-works')
        expect(page.get_by_role('heading', name='How it works.')).to_be_visible()
        if javascript: assert page.evaluate('window.guideNavigationMarker') == 1
        for path, name in [('/how-it-works', 'guide'), ('/overview', 'overview')]:
            page.goto(origin+path)
            for scale in ('100%', '200%'):
                page.evaluate('value => document.documentElement.style.fontSize = value', scale)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, name, scale)
                if name == 'guide':
                    boxes = page.locator('.how-it-works-steps > li').evaluate_all('items => items.map(i => { const r = i.getBoundingClientRect(); return {left:r.left, width:r.width, top:r.top, bottom:r.bottom}; })')
                    assert len(boxes) == 6
                    assert all(abs(b['left']-boxes[0]['left']) < 1 and abs(b['width']-boxes[0]['width']) < 1 for b in boxes)
                    assert all(a['bottom'] < b['top'] for a, b in zip(boxes, boxes[1:]))
            page.evaluate('document.documentElement.style.fontSize = "100%"')
            page.screenshot(path=str(captures/f'{name}-{width}.png'), full_page=True)
        menu = page.locator('[data-menu]')
        if menu.is_visible(): menu.click()
        page.locator('#main-navigation a[href="/how-it-works"]').click()
        expect(page).to_have_url(origin+'/how-it-works')
        expect(page.locator('nav a[aria-current="page"]')).to_have_attribute('href', '/how-it-works')
        expect(page.locator('.guide-navigation svg')).to_have_count(0)
        page.goto(origin+'/setup')
        expect(page).to_have_url(origin+'/how-it-works')
        expect(page.locator('.page-heading a')).to_have_count(0)
        expect(page.locator('.guide-cta a[href="/overview"]')).to_be_visible()
        page.get_by_role('link', name='Go to Overview', exact=False).click()
        expect(page).to_have_url(origin+'/overview')
        warning.locator('.configuration-ready > summary').click()
        warning.locator('[data-setup-part="execution"] a').click()
        page.get_by_label('First-pass screening').select_option('rules')
        page.get_by_label('Review criteria and write summaries with text model').uncheck()
        submit_native(page, page.get_by_role('button', name='Save AI evaluation', exact=True))
        page.goto(origin+'/schedule')
        page.get_by_label('Manual only', exact=True).check()
        submit_native(page, page.get_by_role('button', name='Save schedule', exact=True))
        page.goto(origin+'/overview')
        expect(page.locator('.overview-configuration')).to_have_count(0)
        expect(page.get_by_role('button', name='Run pipeline', exact=True)).to_be_visible()
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not errors
