"""Sectioned overview, exact count destinations and native/mobile interactions."""
import os

import pytest

from browser_helpers import reveal_navigation, submit_native
from job_radar.platform import sessions
from job_radar.platform.store import Store
from test_application_tracker import state
from test_browser import dashboard_server
from test_dashboard import empty_platform, platform
from test_overview_sections import overview_pool


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_overview_sections_counts_destinations_and_reflow(browser_factory, browser_artifacts, platform, overview_pool, width, engine, javascript):
    from playwright.sync_api import expect

    db, _, alice, _ = platform
    with Store(db) as store:
        token = sessions.issue(store, alice)
    captures = browser_artifacts
    captures.mkdir(exist_ok=True)
    with dashboard_server(platform) as origin:
        browser = browser_factory(engine)
        context = browser.new_context(viewport={'width': width, 'height': 1000}, java_script_enabled=javascript)
        context.add_cookies([{'name': 'jr_session', 'value': token, 'url': origin}])
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(origin + '/overview')
        summary = page.locator('.overview-workspace')
        assert summary.locator('h2').all_text_contents() == ['Inbox', 'Want to Apply', 'Tracking']
        assert page.locator('.overview-grid > section h2').all_text_contents() == ['Pipeline', 'Budget']
        expect(page.locator('[data-pipeline-summary]').get_by_role('heading', name='Latest runs', exact=True)).to_be_visible()
        assert not page.locator('[data-pipeline-summary] .overview-runs-disclosure').evaluate('e => e.open')
        expect(page.locator('[data-budget-summary]')).to_contain_text('This month $0.000 / $20.00')
        expect(page.locator('[data-budget-summary] .budget-detail')).to_have_css('opacity', '0')
        if width >= 1024:
            page.locator('[data-budget-summary]').hover()
            expect(page.locator('[data-budget-summary] .budget-detail')).to_have_css('opacity', '1')
            # Collapsed Pipeline card matches Budget card height and aligns headings, disclosure, and links flush-left.
            geom = page.evaluate('''() => {
                const p = document.querySelector('[data-pipeline-summary]');
                const b = document.querySelector('[data-budget-summary]');
                const pr = p.getBoundingClientRect();
                const br = b.getBoundingClientRect();
                const h = p.querySelector('#pipeline-heading').getBoundingClientRect();
                const s = p.querySelector('.overview-runs-summary').getBoundingClientRect();
                const links = Array.from(p.querySelectorAll('.overview-card-actions a')).map(a => a.getBoundingClientRect());
                return {
                    pTop: pr.top, bTop: br.top, pHeight: pr.height, bHeight: br.height,
                    pRight: pr.right, hLeft: h.left, sLeft: s.left, sRight: s.right,
                    links: links.map(r => ({left: r.left, right: r.right}))
                };
            }''')
            assert abs(geom['pHeight'] - geom['bHeight']) < 1, geom
            assert abs(geom['sLeft'] - geom['hLeft']) < 1, geom
            assert geom['links'] and abs(geom['links'][0]['left'] - geom['hLeft']) < 1, geom
            assert all(r['right'] <= geom['pRight'] for r in geom['links']), geom
            assert geom['sRight'] <= geom['pRight'], geom
        selected = summary.locator('a[href="/?view=match"]')
        review = summary.locator('a[href="/?view=review"]')
        processing = summary.locator('a[href="/?view=pending"]')
        expect(selected.locator('strong')).to_have_text('3')
        expect(review.locator('strong')).to_have_text('1')
        expect(processing.locator('strong')).to_have_text('0')
        expect(processing).to_contain_text('In processing now')
        assert selected.locator('strong').evaluate('e => getComputedStyle(e).color') == 'rgb(151, 199, 123)'
        assert review.locator('strong').evaluate('e => getComputedStyle(e).color') == 'rgb(231, 156, 112)'
        for scale in ['100%', '200%']:
            page.evaluate('value => document.documentElement.style.fontSize = value', scale)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, scale)
        page.evaluate('document.documentElement.style.fontSize = "100%"')
        page.screenshot(path=str(captures / f'populated-{width}.png'), full_page=True)
        selected.click()
        expect(page.locator('.job-card')).to_have_count(3)
        expect(page.locator('.budget-pill')).to_have_count(0)
        expect(page.get_by_role('button', name='Run job radar')).to_have_count(0)
        expect(page.locator('.filter-more')).to_have_count(0)
        if javascript:
            expect(page.get_by_role('button', name='Filter', exact=True)).to_be_hidden()
            # Reactive sort keeps the undecided scope immediately without clicking Filter.
            page.get_by_label('Sort', exact=True).select_option('newest')
            page.wait_for_url(lambda url: 'sort=newest' in url)
            expect(page.locator('.job-card')).to_have_count(3)
        else:
            # A native filter submit keeps the undecided scope even when More remains collapsed.
            page.get_by_role('button', name='Filter', exact=True).click()
            page.wait_for_url(lambda url: 'sort=match' in url)
            expect(page.locator('.job-card')).to_have_count(3)
        card = page.locator('.job-card').filter(has=page.get_by_role('link', name='selected-position', exact=True))
        submit_native(page, card.get_by_role('button', name='Want to apply', exact=True))
        expect(page.locator('.job-card')).to_have_count(2)
        reveal_navigation(page, '/overview').click()
        expect(selected.locator('strong')).to_have_text('2')
        expect(summary.locator('a[href="/matches"] strong')).to_have_text('2')
        summary.locator('a[href="/tracking?view=open&stage=offer"]').click()
        expect(page.get_by_role('heading', name='Offer · 1', exact=True)).to_be_visible()
        assert page.locator('.application-title').all_text_contents() == ['open-offer']
        reveal_navigation(page, '/overview').click()
        summary.locator('a[href="/tracking?view=followups"]').click()
        expect(page.get_by_role('heading', name='Follow-ups due · 2', exact=True)).to_be_visible()
        assert page.locator('.application-title').all_text_contents() == ['applied-position', 'screening-position']
        page.locator('.application-title').first.click()
        expect(page.locator('.back-link')).to_have_attribute('href', '/tracking?view=followups')
        # Removing all remaining decisions mutes zeros; preliminary jobs do not turn into selections.
        with Store(db) as store:
            for name in ['old-match', 'stale-match', 'review-position']:
                state(store, alice, overview_pool[name], 'ignore')
        page.goto(origin + '/overview')
        expect(selected.locator('strong')).to_have_text('0')
        expect(review.locator('strong')).to_have_text('0')
        assert selected.locator('strong').evaluate('e => getComputedStyle(e).color') == 'rgb(153, 153, 153)'
        page.screenshot(path=str(captures / f'empty-inbox-{width}.png'), full_page=True)
        assert not errors


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_incomplete_setup_stacks_groups_and_never_claims_worker_readiness(browser_factory, browser_artifacts, empty_platform, width, engine, javascript):
    from playwright.sync_api import expect
    import time

    db, _, alice, _ = empty_platform
    with Store(db) as store:
        token = sessions.issue(store, alice)
        with store.db:
            store.db.execute('INSERT INTO worker_state VALUES (1,?)', (time.time(),))
    with dashboard_server(empty_platform) as origin:
        browser = browser_factory(engine)
        context = browser.new_context(viewport={'width': width, 'height': 1000}, java_script_enabled=javascript)
        context.add_cookies([{'name': 'jr_session', 'value': token, 'url': origin}])
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(origin + '/overview')
        panel = page.locator('[data-pipeline-summary]')
        expect(panel.locator('[data-pipeline-state="setup"]')).to_have_text('Setup incomplete')
        expect(panel.get_by_text('6 settings left.', exact=True)).to_be_visible()
        expect(page.get_by_text('Worker online', exact=True)).to_have_count(0)
        expect(page.get_by_role('button', name='Run pipeline', exact=True)).to_have_count(0)
        warning = page.locator('.overview-configuration')
        expect(warning.locator('.configuration-missing > section')).to_have_count(4)
        assert not warning.locator('.configuration-ready').evaluate('e => e.open')
        panel.get_by_role('link', name='Finish setup', exact=False).click()
        expect(page.locator('#overview-configuration-heading')).to_be_focused()
        warning.locator('.configuration-ready > summary').click()
        for scale in ('100%', '200%'):
            page.evaluate('value => document.documentElement.style.fontSize = value', scale)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, scale)
            for grid in warning.locator('.configuration-grid').all():
                boxes = grid.locator(':scope > section').evaluate_all('items => items.map(e => { const r = e.getBoundingClientRect(); return {left:r.left, width:r.width, top:r.top, bottom:r.bottom}; })')
                assert len(boxes) >= 3
                assert all(abs(box['left'] - boxes[0]['left']) < 1 and abs(box['width'] - boxes[0]['width']) < 1 for box in boxes)
                assert all(a['bottom'] < b['top'] for a, b in zip(boxes, boxes[1:]))
        page.evaluate('document.documentElement.style.fontSize = "100%"')
        page.screenshot(path=str(browser_artifacts / f'setup-{width}.png'), full_page=True)
        assert not errors
