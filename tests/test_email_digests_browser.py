"""Offline notification preferences, background delivery state and email layout."""
from browser_helpers import submit_native, reveal_navigation
import os
import time
from pathlib import Path

import pytest
from job_radar.platform import email_digests,mail
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.store import Store
from test_dashboard import platform,PASSWORD
from test_email_digests import enable
from test_browser import dashboard_server
from job_radar.platform import scheduling,unsubscribe


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit offline browser check')
@pytest.mark.parametrize('width',[375,1440])
def test_channels_and_live_delivery_status_with_formatted_email(browser_factory, browser_artifacts, platform,width):
    from playwright.sync_api import expect
    db,key,alice,bob=platform
    output=browser_artifacts;output.mkdir(exist_ok=True)
    with Store(db) as store:
        enable(store,alice,email=False)
        with store.db:store.db.execute("INSERT INTO mail_state VALUES (1,'ready',?)",(time.time(),))
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':width,'height':900})
        page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button',name='Sign in',exact=True))
        page.goto(origin+'/connections?section=notifications')
        for email,telegram in [(True,False),(True,True),(False,True),(False,False),(True,False)]:
            page.get_by_label('Keep website only',exact=True).uncheck()
            page.get_by_label('Send email digests',exact=True).set_checked(email)
            page.get_by_label('Send digests and run alerts',exact=True).set_checked(telegram)
            submit_native(page, page.get_by_role('button',name='Save notifications',exact=True))
            expect(page.get_by_label('Keep website only',exact=True)).to_be_visible()
            with Store(db) as store:
                assert (store.settings(alice).email_enabled,store.settings(alice).telegram_enabled)==(email,telegram)
                assert not store.settings(bob).email_enabled
        for scale in ['100%','200%']:
            page.evaluate('(scale)=>document.documentElement.style.fontSize=scale',scale)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.screenshot(path=str(output/f'notifications-{width}.png'),full_page=True)
        page.goto(origin+'/runs')
        submit_native(page, page.get_by_role('button',name='Send available digest',exact=True))
        expect(page).to_have_url(origin+'/runs')
        page.locator('a[href^="/runs/"]:visible').first.click()
        expect(page).to_have_url(__import__('re').compile('/runs/[0-9a-f-]{36}$'))
        with Store(db) as store:
            assert execute_run(store,Vault(key),store.claim())=='complete'
        delivery=page.locator('[data-live=run-summary] .delivery-row .tag')
        expect(delivery).to_have_text('Queued',timeout=10000)
        sent_payloads=[]
        with Store(db) as store:
            config=mail.Config('smtp.example.test',587,'user','synthetic-only','sender@example.test',origin)
            assert email_digests.process_one(store,config,lambda _cfg,row:(sent_payloads.append(row['payload']) or ('sent',None)))
        expect(delivery).to_have_text('Accepted',timeout=10000)
        page.screenshot(path=str(output/f'accepted-{width}.png'),full_page=True)
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
            assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0]==1
        email_page=browser.new_page(viewport={'width':width,'height':900})
        email_page.route('**/*',lambda route:route.abort())
        assert len(sent_payloads)==1 and sent_payloads[0]['jobs']
        _,_,html=email_digests.content(sent_payloads[0],origin)
        email_page.set_content(html)
        assert email_page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert email_page.get_by_role('heading',name=sent_payloads[0]['jobs'][0]['title'],exact=True).is_visible()
        assert email_page.get_by_role('link',name='Open Overview',exact=False).count()==1
        assert email_page.locator('script,iframe').count()==0
        img_srcs=email_page.locator('img').evaluate_all('els => els.map(e => e.getAttribute("src"))')
        assert img_srcs==[f'{origin}{mail.BRAND_ICON_STATIC_PATH}']
        email_page.screenshot(path=str(output/f'email-{width}.png'),full_page=True)

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit offline browser check')
@pytest.mark.parametrize('width,javascript,engine', [(320, True, 'chromium'), (1440, True, 'chromium'), (375, False, 'chromium'), (375, True, 'webkit')])
def test_notification_layout_and_website_only(browser_factory, browser_artifacts, platform, width, javascript, engine):
    from playwright.sync_api import expect
    from job_radar.platform import shared_telegram
    db, key, alice, bob = platform
    with Store(db) as store:
        shared_telegram.apply_token_change(store, Vault(key), alice, '123456:' + 'a' * 35,
                                          {'status': 'valid', 'username': 'JobRadarOfficialBot', 'bot_id': 123456}, icon_source='default')
        settings = enable(store, alice, email=True, telegram=True)
        settings.telegram_mode = 'managed'
        settings.telegram_commands_enabled = True
        settings.telegram_command_user = '123456'
        store.save_settings(alice, settings)
        with store.transaction():
            store.db.execute("INSERT INTO mail_state VALUES (1,'ready',?)", (time.time(),))
    with dashboard_server(platform) as origin:
        browser = browser_factory(engine)
        page = browser.new_page(viewport={'width': width, 'height': 900}, java_script_enabled=javascript)
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
        page.goto(origin + '/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button', name='Sign in', exact=True))
        page.goto(origin + '/connections?section=notifications')
        website = page.get_by_label('Keep website only', exact=True)
        digest = page.locator('[data-digest-selection]')
        expect(page.get_by_text('Connected', exact=True)).to_be_visible()
        expect(page.get_by_label('Allow bot commands', exact=True)).to_be_checked()
        expect(page.get_by_role('button', name='Disconnect Telegram', exact=True)).not_to_be_visible()
        expect(digest).to_be_visible()
        expect(digest).to_contain_text('Applies to email and Telegram digests.')
        email_heading = page.get_by_role('heading', name='Email', exact=True).bounding_box()
        email_toggle = page.get_by_label('Send email digests', exact=True).bounding_box()
        assert email_toggle['y'] > email_heading['y'] + email_heading['height']
        for scale in ['100%', '200%']:
            page.evaluate('(scale) => document.documentElement.style.fontSize = scale', scale)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.evaluate('document.documentElement.style.fontSize = "100%"')
        page.screenshot(path=str(browser_artifacts / f'connected-notifications-{width}-{javascript}.png'), full_page=True)
        website.check()
        expect(page.locator('[data-notification-options]')).not_to_be_visible()
        website.uncheck()
        expect(page.get_by_label('Send email digests', exact=True)).to_be_checked()
        expect(page.get_by_label('Send digests and run alerts', exact=True)).to_be_checked()
        # Only digests reveal shared preferences; bot commands alone do not.
        page.get_by_label('Send email digests', exact=True).uncheck()
        page.get_by_label('Send digests and run alerts', exact=True).uncheck()
        expect(digest).not_to_be_visible()
        expect(page.get_by_label('Allow bot commands', exact=True)).to_be_visible()
        website.check()
        submit_native(page, page.locator('[data-notifications-submit]'))
        expect(website).to_be_checked()
        expect(page.locator('[data-notification-options]')).not_to_be_visible()
        with Store(db) as store:
            actual = store.settings(alice)
            assert not actual.email_enabled and not actual.telegram_enabled and not actual.telegram_commands_enabled
            assert actual.telegram_chat == '123456' and actual.telegram_command_user == '123456'
            assert not store.settings(bob).email_enabled
        page.screenshot(path=str(browser_artifacts / f'website-only-{width}-{javascript}.png'), full_page=True)
        website.uncheck()
        expect(page.get_by_text('Connected', exact=True)).to_be_visible()
        expect(page.get_by_label('Allow bot commands', exact=True)).not_to_be_checked()
        expect(digest).not_to_be_visible()
        if javascript:
            page.get_by_label('Allow bot commands', exact=True).check()
            page.locator('.settings-tabs a[href="/connections?section=keys"]').click()
            expect(page.locator('#unsaved-dialog')).to_be_visible()
            page.locator('[data-unsaved-save]').click()
            expect(page.get_by_role('heading', name='Anthropic', exact=True)).to_be_visible()
            with Store(db) as store:
                assert store.settings(alice).telegram_commands_enabled
                assert not store.settings(alice).email_enabled and not store.settings(alice).telegram_enabled


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit offline browser check')
@pytest.mark.parametrize('width',[375,1440])
def test_schedule_and_anonymous_unsubscribe(browser_factory, browser_artifacts, platform,width):
    from playwright.sync_api import expect
    db,key,alice,_=platform
    output=browser_artifacts;output.mkdir(exist_ok=True)
    with Store(db) as store:enable(store,alice)
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':width,'height':900})
        page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button',name='Sign in',exact=True))
        reveal_navigation(page, '/schedule').click()
        page.get_by_label('Automatic',exact=True).check()
        page.get_by_label('Run every',exact=True).fill('3')
        submit_native(page,page.get_by_role('button',name='Save schedule',exact=True))
        expect(page.get_by_text('Waiting for your confirmation on Overview to start the first run and activate the schedule.',exact=True)).to_be_visible()
        with Store(db) as store:
            assert scheduling.get(store,alice)['interval_days']==3
            assert scheduling.get(store,alice)['enabled']
        for scale in ['100%','200%']:
            page.evaluate('(scale)=>document.documentElement.style.fontSize=scale',scale)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.screenshot(path=str(output/f'schedule-{width}.png'),full_page=True)
        page.get_by_label('Manual only',exact=True).check()
        submit_native(page,page.get_by_role('button',name='Save schedule',exact=True))
        with Store(db) as store:assert not scheduling.get(store,alice)['enabled']
        anon=browser.new_context(viewport={'width':width,'height':900})
        anon.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        optout=anon.new_page()
        optout.goto(unsubscribe.link(Vault(key),alice,'alice@example.test',origin))
        expect(optout).to_have_url(origin+'/email/unsubscribe')
        expect(optout.get_by_role('button',name='Unsubscribe',exact=True)).to_be_visible()
        with Store(db) as store:assert store.settings(alice).email_enabled
        optout.get_by_role('button',name='Unsubscribe',exact=True).click()
        expect(optout.get_by_role('heading',name='Email stopped.',exact=True)).to_be_visible()
        assert optout.evaluate('document.documentElement.scrollWidth<=innerWidth')
        optout.screenshot(path=str(output/f'unsubscribed-{width}.png'),full_page=True)
        with Store(db) as store:
            assert not store.settings(alice).email_enabled
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        assert not any(cookie['name']=='jr_session' for cookie in anon.cookies())
