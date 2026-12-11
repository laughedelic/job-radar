"""Native and enhanced views of private actionable run failures."""
import os

import pytest

from job_radar.platform.store import Store
from test_browser import dashboard_server
from test_dashboard import platform, PASSWORD
from test_run_failure_alerts import setup, fail_run


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit offline browser check')
@pytest.mark.parametrize('width,javascript',[(320,False),(1440,True)])
def test_completed_assessment_issues_and_backlog_are_readable(browser_factory,platform,payload,width,javascript):
    import json
    from playwright.sync_api import expect
    from anthropic_fakes import client as fake_client
    from job_radar.platform.security import Vault
    from test_failure_isolation import prepare,perform,malformed
    db,key,owner,_=platform
    with Store(db) as store,fake_client(lambda r:malformed(r,'schema')) as client:
        prepare(store,Vault(key),owner,payload,count=1)
        _,run,_,_=perform(store,Vault(key),owner,client)
        with store.transaction():
            store.db.execute('''INSERT INTO ingestion_runs(id,batch_id,search_id,config_json,started_at,status,app_run_id,errors)
                VALUES ('browser-failed-search','batch','S01',?,'now','failed',?,?)''',
                (json.dumps({'search':{'name':'Backend query'}}),run['id'],json.dumps(['http_error: private-source-token (HTTP 429)'])))
    with dashboard_server(platform) as origin:
        browser=browser_factory('chromium')
        page=browser.new_page(viewport={'width':width,'height':1000},java_script_enabled=javascript)
        page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        with page.expect_event('load'):page.get_by_role('button',name='Sign in',exact=True).click()
        for path in ['/overview','/runs','/runs/'+run['id']]:
            page.goto(origin+path)
            if path=='/overview':
                page.locator('[data-pipeline-summary] .overview-runs-summary').click()
            expect(page.locator('span.tag:visible').filter(has_text='Completed with assessment issues').first).to_be_visible()
            if path!='/runs/'+run['id']:expect(page.locator('[data-assessment-backlog]')).to_have_count(0)
            else:
                expect(page.locator('[data-assessment-recovery]')).to_contain_text('Eligible after')
                expect(page.locator('[data-assessment-event]')).to_contain_text('One automatic recovery attempt did not produce an accepted assessment.')
                expect(page.locator('[data-assessment-outcome]')).to_contain_text('1 failed assessment in this run')
                expect(page.locator('[data-technical-details]')).not_to_have_attribute('open')
                expect(page.locator('[data-live=discovery-coverage]')).to_contain_text('rate-limited this search')
                assert 'private-source-token' not in page.content()
                page.locator('[data-assessment-event] a').first.click()
                expect(page.locator('#job-1')).to_be_in_viewport()
                page.locator('[data-technical-details] > summary').click()
                expect(page.locator('[data-technical-details]')).to_have_attribute('open', '')
            for size in ['100%','200%']:
                page.evaluate('(s)=>document.documentElement.style.fontSize=s',size)
                overflow = page.evaluate("""() => ({width:document.documentElement.scrollWidth, viewport:innerWidth, elements:[...document.querySelectorAll('body *')].filter(e => !e.closest('.table-scroll') && (e.getBoundingClientRect().right > innerWidth + .01 || e.scrollWidth > e.clientWidth + 1)).map(e => ({tag:e.tagName,cls:e.className,text:e.textContent.slice(0,60),width:e.getBoundingClientRect().width,scroll:e.scrollWidth})).slice(-5)})""")
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (path,size,overflow)
            page.evaluate('document.documentElement.style.fontSize="100%"')
        page.goto(origin+'/jobs/1')
        expect(page.locator('[data-assessment-recovery]')).to_contain_text('Cooling down')
        expect(page.get_by_role('button',name='Retry evaluation')).to_be_visible()
        # An invalid optional field retains the core assessment and has a
        # visible notice in both native and enhanced navigation.
        from anthropic_fakes import content, replace_content, reply
        def optional_failure(request):
            response=reply(request)
            body=content(response)
            body['bonus']={'value':'maybe','reason':'private-optional-body'}
            return replace_content(response,body)
        with Store(db) as store,fake_client(optional_failure) as client:
            settings=store.settings(owner);settings.filtering_notes='Fresh synthetic component context'
            store.save_settings(owner,settings)
            _,component_run,progress,results=perform(store,Vault(key),owner,client)
            assert progress['recovery_attempts']==0 and not results[0]['pending']
        for path in ['/jobs/1','/runs/'+component_run['id']]:
            page.goto(origin+path)
            expect(page.locator('[data-assessment-components]').first).to_contain_text('Unavailable details: bonus details')
            assert 'private-optional-body' not in page.content()
            for size in ['100%','200%']:
                page.evaluate('(s)=>document.documentElement.style.fontSize=s',size)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.evaluate('document.documentElement.style.fontSize="100%"')
        page.close()


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER')!='1',reason='Explicit offline browser check')
@pytest.mark.parametrize('width,javascript',[(320,False),(1440,True)])
def test_credential_guidance_and_failed_run_notice(browser_factory, browser_artifacts, platform,width,javascript):
    from playwright.sync_api import expect
    db,key,alice,_=platform
    output=browser_artifacts;output.mkdir(exist_ok=True)
    with Store(db) as store:
        setup(store,key,alice)
        identity,_,_=fail_run(store,key,alice,status=401)
    with dashboard_server(platform) as origin:
        browser=browser_factory("chromium")
        page=browser.new_page(viewport={'width':width,'height':1000},java_script_enabled=javascript)
        page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        with page.expect_event('load'):page.get_by_role('button',name='Sign in',exact=True).click()
        page.goto(origin+'/overview')
        notice=page.locator('section[aria-labelledby="run-failure-heading"]')
        expect(notice).to_contain_text('did not accept your API key')
        expect(notice.get_by_role('link',name='Review run',exact=False)).to_have_attribute('href','/runs/'+identity)
        assert notice.evaluate("e=>getComputedStyle(e).borderInlineStartColor") == 'rgb(255, 77, 90)'
        for size in ['100%','200%']:
            page.evaluate('(s)=>document.documentElement.style.fontSize=s',size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.screenshot(path=str(output/f'overview-{width}.png'),full_page=True)
        page.goto(origin+'/connections?section=keys')
        expect(page.get_by_text('Key not accepted',exact=True)).to_be_visible()
        link=page.get_by_role('link',name='separate Claude API key',exact=True)
        expect(link).to_have_attribute('href','https://platform.claude.com/settings/keys')
        expect(page.get_by_text('monthly spend limit',exact=False)).to_be_visible()
        for size in ['100%','200%']:
            page.evaluate('(s)=>document.documentElement.style.fontSize=s',size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.screenshot(path=str(output/f'connections-{width}.png'),full_page=True)
        page.goto(origin+'/runs/'+identity)
        expect(page.locator('[data-live=run-summary] .run-error')).to_contain_text('Anthropic did not accept your API key.')
        expect(page.locator('[data-live=run-summary] .tag').first).to_have_text('Stopped early')
        assert 'failure_code:' not in page.locator('main').inner_text()
