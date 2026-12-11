from browser_helpers import submit_native, reveal_navigation
import os
import re

import pytest

from test_dashboard import platform, PASSWORD
from test_browser import dashboard_server


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit browser check')
@pytest.mark.parametrize('width',[390,1440])
def test_quick_actions_filters_mobile_menu_and_trusted_signin(browser_factory, browser_artifacts, platform,width):
    from playwright.sync_api import expect
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':width,'height':900})
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        page.get_by_label('Keep me signed in',exact=True).check()
        submit_native(page, page.get_by_role('button',name='Sign in',exact=True))
        expect(page).to_have_url(origin+'/overview')
        reveal_navigation(page, '/').click()
        page.locator('.job-title').scroll_into_view_if_needed()
        assert page.locator('.job-title').is_visible()
        page.locator('.job-card').get_by_role('button',name='Want to apply',exact=True).click()
        page.get_by_role('button',name='Undo',exact=True).click()
        expect(page.locator('.job-card').get_by_role('button',name='Want to apply',exact=True)).to_be_enabled()
        page.locator('.job-card').get_by_role('button',name='Want to apply',exact=True).click()
        reveal_navigation(page, '/matches').click()
        assert page.get_by_text('Pending AI',exact=True).count()==0
        page.locator('.job-title').click()
        assert page.get_by_role('button',name='Evaluate this job',exact=False).count()==0
        assert page.get_by_role('button',name='Retry evaluation',exact=True).count()==0
        assert page.get_by_text('Evaluation pending',exact=True).count()==0
        expect(page.get_by_role('link',name='Original posting',exact=False)).to_be_visible()
        page.locator('#original-description > summary').click()
        expect(page.locator('#original-description').get_by_role('link',name='Open original posting',exact=False)).to_be_visible()
        desc_box = page.locator('#original-description .description').evaluate('el => ({maxHeight: getComputedStyle(el).maxHeight, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight})')
        assert desc_box['maxHeight'] == 'none' and desc_box['scrollHeight'] <= desc_box['clientHeight'] + 1
        reveal_navigation(page,'/matches').click()
        submit_native(page, page.locator('.job-card').get_by_role('button',name='Mark applied',exact=True))
        page.goto(origin+'/tracking?view=applied&q=backend')
        page.get_by_role('link',name='Senior Backend Engineer',exact=True).click()
        page.wait_for_load_state('networkidle')
        assert page.locator('.application-controls').bounding_box()['y']<900
        page.locator('details.application-maintenance > summary').click()
        page.get_by_label('Applied on',exact=True).fill('2026-11-01')
        page.locator('.stage-pills').get_by_role('button',name='Screening',exact=True).click()
        dialog = page.locator('#unsaved-dialog')
        expect(dialog).to_be_visible()
        dialog.get_by_role('button',name='Stay',exact=True).click()
        expect(dialog).to_be_hidden()
        assert page.get_by_label('Applied on',exact=True).input_value()=='2026-11-01'
        submit_native(page,page.get_by_role('button',name='Save dates',exact=True))
        page.locator('.back-link').click()
        expect(page).to_have_url(re.compile(r'/tracking\?view=applied'))
        assert 'view=applied' in page.url and 'q=backend' in page.url
        reveal_navigation(page, '/account').click()
        expect(page.get_by_role('heading',name='Signed-in devices',exact=True)).to_be_visible()
        assert page.get_by_text('Trusted',exact=True).count()==1
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        browser_artifacts.mkdir(exist_ok=True)
        page.screenshot(path=str(browser_artifacts / f'account-{width}.png'),full_page=True)

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit browser check')
def test_settings_unsaved_guard_inline_errors_and_direct_active_run(browser_factory, browser_artifacts, platform):
    from playwright.sync_api import expect
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':390,'height':844})
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button',name='Sign in',exact=True))
        page.goto(origin+'/connections')
        cards=page.locator('.connection-card')
        cards.nth(0).locator('[name=token]').fill('fake-browser-key')
        page.get_by_text('Optional collection credential',exact=True).click()
        freehire_token=page.locator('form[action="/connections/credentials/freehire"] [name=token]')
        freehire_token.fill('another-unsaved-fake-key')
        cards.nth(0).get_by_role('button',name='Save securely',exact=True).click()
        dialog = page.locator('#unsaved-dialog')
        expect(dialog).to_be_visible()
        dialog.get_by_role('button',name='Stay',exact=True).click()
        expect(dialog).to_be_hidden()
        assert freehire_token.input_value()=='another-unsaved-fake-key'
        freehire_token.fill('')
        submit_native(page, cards.nth(0).get_by_role('button',name='Save securely',exact=True))
        assert 'fake-browser-key' not in page.content()
        assert page.get_by_text('Saved · not verified',exact=True).count()==1
        page.goto(origin+'/preferences/compensation')
        page.locator('form[action="/preferences/compensation"]').evaluate('form => form.noValidate = true')
        page.locator('[name=salary_min]').fill('-1')
        submit_native(page, page.get_by_role('button',name='Save compensation',exact=False))
        assert page.get_by_role('alert').is_visible()
        assert page.locator('[name=salary_min]').input_value()=='-1'
        page.goto(origin+'/runs')
        submit_native(page, page.get_by_role('button',name='Evaluate stored jobs',exact=True))
        assert page.url == origin + '/runs'
        assert page.get_by_text('Run in progress',exact=True).is_visible()
        page.locator('a[href^="/runs/"]:visible').first.click()
        expect(page).to_have_url(__import__('re').compile('/runs/[0-9a-f-]{36}$'))
        expect(page.get_by_role('button',name='Cancel run',exact=True)).to_be_visible()
        browser_artifacts.mkdir(exist_ok=True)
        page.screenshot(path=str(browser_artifacts / f'active-run-mobile.png'),full_page=True)

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit browser check')
def test_progress_resumes_after_hidden_without_reloading_or_losing_expanded_evidence(browser_factory, platform):
    from job_radar.platform.store import Store
    from job_radar.platform.models import Assessment
    from job_radar.platform.results import record_result
    with Store(platform[0]) as store:
        run=store.enqueue(platform[2],'evaluate')
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        record_result(store,platform[2],run,job,Assessment(summary='Synthetic progress summary.'),store.settings(platform[2]))
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':390,'height':844})
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button',name='Sign in',exact=True))
        page.clock.install()
        page.goto(origin+'/runs/'+run)
        page.get_by_text('Ratings & supporting evidence',exact=True).click()
        page.evaluate("window.reviewMarker=1; window.reviewHidden=true; Object.defineProperty(document,'hidden',{get:()=>window.reviewHidden}); document.dispatchEvent(new Event('visibilitychange'))")
        scroll=page.evaluate('scrollY')
        with Store(platform[0]) as store,store.db:
            before=store.db.execute('SELECT last_seen_at FROM session_devices ORDER BY created_at DESC').fetchone()[0]
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(run,))
        page.clock.fast_forward(5500)
        assert page.locator('[data-live=run-summary]').get_by_text('Queued',exact=True).count()==1
        page.evaluate("window.reviewHidden=false; document.dispatchEvent(new Event('visibilitychange'))")
        page.clock.run_for(500)
        page.locator('[data-live=run-summary]').get_by_text('Complete',exact=True).wait_for(timeout=5000)
        assert page.evaluate('window.reviewMarker')==1
        assert page.locator('.run-result details').first.get_attribute('open') is not None
        assert abs(page.evaluate('scrollY')-scroll)<5
        with Store(platform[0]) as store:
            assert store.db.execute('SELECT last_seen_at FROM session_devices ORDER BY created_at DESC').fetchone()[0]==before


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit browser check')
def test_reauth_popup_handles_password_and_google_only_accounts(browser_factory, platform):
    from playwright.sync_api import expect
    from job_radar.platform.store import Store
    from job_radar.platform import sessions

    db, key, alice, bob = platform
    with Store(db) as store, store.transaction():
        store.db.execute('UPDATE users SET password_enabled=0 WHERE id=?', (bob,))
        store.db.execute("INSERT INTO google_identities VALUES ('sub-bob-modal',?,'bob@example.test','2026-11-21')", (bob,))
        bob_token = sessions.issue(store, bob)
        store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?', (bob,))
    with dashboard_server(platform) as origin:
        browser = browser_factory('chromium')
        # 1) Password account: no inline password box on Connections; modal prompts on Save securely.
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        page.set_default_timeout(10000)
        page.goto(origin + '/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button', name='Sign in', exact=True))
        with Store(db) as store, store.transaction():
            store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?', (alice,))
        page.goto(origin + '/connections?section=keys')
        assert page.locator('input[name="current_password"]').count() == 0
        or_card = page.locator('.connection-card').first
        or_card.locator('input[name="token"]').fill('synthetic-modal-key')
        or_card.get_by_role('button', name='Save securely', exact=True).click()
        dialog = page.locator('#reauth-dialog')
        expect(dialog).to_be_visible()
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_be_hidden()
        with Store(db) as store:
            before_secret = store.secret_status(alice).get('anthropic')
        or_card.get_by_role('button', name='Save securely', exact=True).click()
        expect(dialog).to_be_visible()
        dialog.get_by_label('Current password', exact=True).fill(PASSWORD)
        submit_native(page, dialog.get_by_role('button', name='Confirm & continue', exact=True))
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        with Store(db) as store:
            assert store.secret_status(alice).get('anthropic') != before_secret
        page.close()

        # 2) Google-only account: popup shows "Continue with Google →" and no password field.
        context = browser.new_context(viewport={'width': 1280, 'height': 900})
        context.add_cookies([{'name': 'jr_session', 'value': bob_token, 'url': origin}])
        page = context.new_page()
        page.set_default_timeout(10000)
        page.goto(origin + '/connections?section=keys')
        assert page.get_by_role('link', name='Confirm with Google →').count() == 0
        or_card = page.locator('.connection-card').first
        or_card.locator('input[name="token"]').fill('synthetic-google-key')
        or_card.get_by_role('button', name='Save securely', exact=True).click()
        dialog = page.locator('#reauth-dialog')
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role('link', name='Continue with Google →', exact=True)).to_be_visible()
        expect(dialog.locator('input[name="reauth_password"]')).to_be_hidden()
        context.close()
