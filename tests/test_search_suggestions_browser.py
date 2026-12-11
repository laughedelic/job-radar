"""Offline mobile/native and enhanced suggestion preview, editing and application."""
from browser_helpers import submit_native, reveal_navigation
import os
import re

import httpx
import pytest

from job_radar.platform import search_suggestions as suggestions
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform import discovery
from job_radar.platform.store import Store
from test_browser import dashboard_server
from test_dashboard import PASSWORD, empty_platform, platform
from test_cv_profiles import parser
from test_search_suggestions import prepare, response, source_factory
from anthropic_fakes import client as fake_client


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_advanced_collection_limit_saves_independently(browser_factory, browser_artifacts, empty_platform, width, engine, javascript):
    from playwright.sync_api import expect
    db,key,alice,bob=empty_platform
    with dashboard_server(empty_platform) as origin:
        context=browser_factory(engine).new_context(viewport={'width':width,'height':1000},java_script_enabled=javascript)
        context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page=context.new_page()
        errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password',exact=True).fill(PASSWORD)
        submit_native(page,page.get_by_role('button',name='Sign in',exact=True))
        page.goto(origin+'/budget')
        expect(page.locator('[name="collection_limit"]')).to_have_count(0)
        expect(page.locator('[name="max_jobs"]')).to_have_count(0)
        page.goto(origin+'/searches/advanced')
        expect(page.locator('#collection-limit a[href="/evaluation#evaluation-queue"]')).to_be_visible()
        page.goto(origin+'/evaluation')
        field=page.get_by_label('Base postings fetched per query',exact=True)
        expect(field).to_have_value('10')
        expect(page.get_by_label('Redistribute unused fetch quota to stronger queries',exact=True)).to_be_checked()
        expect(page.get_by_label('Skip postings tagged only for places outside your destinations',exact=True)).to_be_checked()
        for size in ('100%','200%'):
            page.evaluate('value=>document.documentElement.style.fontSize=value',size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),(width,size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        field.fill('25')
        submit_native(page,page.get_by_role('button',name='Save collection & queue',exact=True))
        expect(page.get_by_text('Changes saved.',exact=True)).to_be_visible()
        expect(field).to_have_value('25')
        page.locator('#evaluation-queue').screenshot(path=str(browser_artifacts/f'collection-{width}.png'))
        assert not errors
    with Store(db) as store:
        assert store.settings(alice).collection_limit==25
        assert store.settings(bob).collection_limit==10
        assert not store.search_initialized(alice) and not store.settings(alice).searches
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_explicit_starter_choice_preview_and_activation(browser_factory, browser_artifacts, empty_platform, width, engine, javascript):
    from playwright.sync_api import expect
    db, key, alice, bob = empty_platform
    captures = browser_artifacts; captures.mkdir(exist_ok=True)
    with dashboard_server(empty_platform) as origin:
        browser = browser_factory(engine)
        context = browser.new_context(viewport={'width': width, 'height': 1000}, java_script_enabled=javascript)
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page = context.new_page()
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button', name='Sign in', exact=True))
        page.goto(origin+'/overview')
        page.locator('[data-setup-part="search-plan"] a').click()
        expect(page.locator('#current-search')).to_contain_text('Not selected')
        expect(page.locator('#current-search')).not_to_contain_text('Backend engineering')
        page.get_by_role('link',name='Browse presets',exact=False).click()
        starters = page.locator('#search-starters input[type=checkbox]')
        expect(starters).to_have_count(10)
        assert starters.evaluate_all('items=>items.every(i=>!i.checked)')
        for size in ('100%', '200%'):
            page.evaluate('value=>document.documentElement.style.fontSize=value', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.locator('#search-starters').screenshot(path=str(captures/f'choices-{width}.png'))
        page.locator('#search-starters').get_by_role('checkbox', name='Backend engineering', exact=False).check()
        page.locator('#search-starters').get_by_role('checkbox', name='Design & research', exact=False).check()
        page.get_by_role('button', name='Preview selected presets', exact=True).click()
        expect(page.get_by_role('heading', name='Preview your search')).to_be_visible()
        expect(page.locator('.search-starter-preview')).to_contain_text('Nothing changes until you use this search')
        with Store(db) as store:
            assert not store.search_initialized(alice) and store.settings(alice).searches == []
        page.locator('.search-starter-preview').screenshot(path=str(captures/f'preview-{width}.png'))
        page.get_by_role('button', name='Adjust in Advanced', exact=True).click()
        expect(page.locator('[data-search-view=advanced]')).to_be_visible()
        expect(page.locator('input[name="count"]')).to_have_value('2')
        with Store(db) as store: assert not store.search_initialized(alice)
        page.goto(origin+'/searches/presets')
        assert page.locator('#search-starters input:checked').count() == 0
        page.locator('#search-starters').get_by_role('checkbox', name='Backend engineering', exact=False).check()
        page.locator('#search-starters').get_by_role('checkbox', name='Design & research', exact=False).check()
        page.get_by_role('button', name='Preview selected presets', exact=True).click()
        page.locator('.search-starter-preview').get_by_role('button', name='Use this search', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        expect(page.locator('#current-search [data-search-source="starter"]')).to_have_text('Starter preset')
        expect(page.locator('#current-search .tag').get_by_text('Active', exact=True)).to_be_visible()
        with Store(db) as store:
            assert store.search_initialized(alice) and not store.search_initialized(bob)
            assert len(store.settings(alice).searches) == 2
            assert not store.settings(bob).searches
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,engine,javascript', [(320, 'chromium', False), (375, 'webkit', True), (1440, 'chromium', True)])
def test_suggestion_generate_preview_edit_and_apply(browser_factory, browser_artifacts, platform, payload, monkeypatch, width, engine, javascript):
    from playwright.sync_api import expect
    db, key, alice, _ = platform
    with Store(db) as store: prepare(store, key, alice)
    monkeypatch.setattr(suggestions, 'FreehireClient', source_factory(payload, []))
    import job_radar.web.location_routes as routes
    original_async=httpx.AsyncClient
    monkeypatch.setattr(routes.httpx,'AsyncClient',lambda **kw:original_async(transport=httpx.MockTransport(lambda request:httpx.Response(200,json={'data':[{'value':'Berlin','country':'de'}] if request.url.params.get('q','').lower().startswith('ber') else []})),**kw))
    captures = browser_artifacts; captures.mkdir(exist_ok=True)
    with dashboard_server(platform) as origin:
        browser = browser_factory(engine)
        context = browser.new_context(viewport={'width': width, 'height': 900}, java_script_enabled=javascript)
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page = context.new_page(); errors = []; page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button', name='Sign in', exact=True))
        expect(page.locator('.sidebar')).to_be_visible()
        page.goto(origin+'/preferences/location')
        page.get_by_label('Country',exact=True).fill('Germany')
        page.locator('[data-base-location]').get_by_label('City (optional)',exact=True).fill('Leipzig')
        first=page.locator('[data-destination-row]').first
        first.get_by_label('Destination country',exact=True).fill('Germany')
        first.get_by_label('City (optional)',exact=True).fill('Leipzig')
        first.get_by_label('Remote from here',exact=True).check()
        first.get_by_label('Hybrid',exact=True).uncheck()
        first.get_by_label('Office',exact=True).uncheck()
        page.get_by_role('button',name='Add destination',exact=True).click()
        expect(page.locator('[data-destination-row]')).to_have_count(2)
        second=page.locator('[data-destination-row]').nth(1)
        second.get_by_label('Destination country',exact=True).fill('Germany')
        if javascript:
            city=second.get_by_label('City (optional)',exact=True)
            city.fill('Ber')
            expect(second.get_by_role('option',name='Berlin · Germany',exact=True)).to_be_visible()
            city.press('ArrowDown');city.press('Enter')
        else:second.get_by_label('City (optional)',exact=True).fill('Berlin')
        second.get_by_label('Hybrid',exact=True).check();second.get_by_label('Office',exact=True).check()
        page.get_by_role('button',name='Add destination',exact=True).click()
        third=page.locator('[data-destination-row]').nth(2)
        third.get_by_label('Destination country',exact=True).fill('Netherlands')
        third.get_by_label('Hybrid',exact=True).check();third.get_by_label('Office',exact=True).check()
        for country in ('France','United States'):
            picker=page.get_by_label('Exclude a country (optional)',exact=True)
            picker.fill(country)
            if javascript:
                picker.press('ArrowDown');picker.press('Enter')
            else:page.get_by_role('button',name='Add excluded country',exact=True).click()
        expect(page.locator('[data-country-chips] input:checked')).to_have_count(2)
        if javascript:
            removed=page.get_by_label('Remove France from excluded countries',exact=True)
            removed.focus();removed.press('Space')
            expect(page.locator('[data-country-chips] input:checked')).to_have_count(1)
            picker=page.get_by_label('Exclude a country (optional)',exact=True)
            picker.fill('France');picker.press('Enter')
            expect(page.locator('[data-country-chips] input:checked')).to_have_count(2)
            page.get_by_role('button',name='Add destination',exact=True).click()
            fourth=page.locator('[data-destination-row]').last
            country=fourth.get_by_label('Destination country',exact=True)
            country.fill('')
            options=fourth.locator('[data-location-picker="country"] [role="listbox"]')
            expect(options.get_by_role('option')).to_have_count(8)
            expect(options.get_by_role('option').first).to_have_text('Afghanistan')
            assert options.evaluate('e=>getComputedStyle(e).backgroundColor')=='rgb(17, 17, 17)'
            assert options.bounding_box()['height']<=400
            country.press('ArrowUp')
            expect(options.get_by_role('option').last).to_have_attribute('aria-selected','true')
            country.press('Escape');expect(options).to_be_hidden()
            country.fill('France');fourth.get_by_role('option',name='France',exact=True).click()
            fourth.get_by_label('City (optional)',exact=True).fill('Paris')
            fourth.get_by_label('Hybrid',exact=True).check()
            expect(page.locator('[data-location-summary]')).to_contain_text('Paris')
            fourth.get_by_role('button',name='Remove destination',exact=True).click()
            expect(page.locator('[data-destination-row]')).to_have_count(3)
            expect(page.locator('[data-location-summary]')).not_to_contain_text('Paris')
            page.locator('.sidebar nav a[href="/overview"]').click()
            dialog=page.locator('#unsaved-dialog')
            expect(dialog).to_be_visible()
            dialog.get_by_role('button',name='Stay',exact=True).click()
            expect(dialog).to_be_hidden()
            expect(page).to_have_url(origin+'/preferences/location')
        # Native destination/exclusion actions replace the same URL. Wait for
        # that document's stylesheet before measuring enlarged-text layout.
        page.wait_for_load_state('load')
        for size in ['100%', '200%']:
            page.evaluate('v=>document.documentElement.style.fontSize=v', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), ('locations', width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        assert not page.get_by_text('Relocate here',exact=True).count()
        assert not page.get_by_role('heading',name='Visa sponsorship',exact=True).count()
        page.get_by_role('button', name='Save preferences', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        page.locator('main').screenshot(path=str(captures/f'locations-{width}.png'))
        page.goto(origin+'/preferences/search')
        page.get_by_label('Full-time', exact=True).check()
        picker=page.locator('[data-language-picker]')
        picker.locator('summary').click()
        if javascript:
            picker.get_by_role('searchbox', name='Find a language').fill('engl')
        picker.get_by_label('English', exact=True).check()
        if javascript:
            picker.get_by_role('searchbox', name='Find a language').fill('germ')
        picker.get_by_label('German', exact=True).check()
        if javascript:
            expect(picker.locator('[data-language-summary]')).to_have_text('English, German')
            picker.get_by_role('searchbox', name='Find a language').fill('not-a-language')
            expect(picker.get_by_text('No languages found.', exact=True)).to_be_visible()
            picker.get_by_role('searchbox', name='Find a language').press('Enter')
            expect(page).to_have_url(origin+'/preferences/search')
            picker.get_by_role('searchbox', name='Find a language').press('Escape')
            expect(picker.locator('summary')).to_be_focused()
            expect(picker.locator('details')).not_to_have_attribute('open','')
            picker.locator('summary').press('Space')
            picker.get_by_role('searchbox', name='Find a language').fill('')
        assert not page.get_by_label('Fellowship', exact=True).count()
        page.locator('main').screenshot(path=str(captures/f'languages-{width}.png'))
        page.get_by_label('Search breadth', exact=True).select_option('exploratory')
        page.get_by_label('Search notes (optional)', exact=True).fill('Include infrastructure titles.')
        for size in ['100%', '200%']:
            page.evaluate('v=>document.documentElement.style.fontSize=v', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), ('search', width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.get_by_role('button', name='Save preferences', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
            active_queries=store.settings(alice).searches
        reveal_navigation(page,'/searches').click()
        expect(page).to_have_url(origin+'/searches')
        page.get_by_role('link',name='Generate from profile',exact=False).click()
        page.locator('main').screenshot(path=str(captures/f'setup-{width}.png'))
        page.get_by_role('button', name=re.compile('Generate from profile|Regenerate from profile'), exact=True).click()
        expect(page.get_by_text('Waiting for worker', exact=True)).to_be_visible()
        with Store(db) as store, fake_client(lambda _: response()) as client:
            assert execute_run(store, Vault(key), store.claim(), client=client) == 'complete'
            assert store.settings(alice).searches==active_queries
        if not javascript: page.reload()
        expect(page.get_by_role('button', name='Use this search', exact=True)).to_be_visible(timeout=12000)
        expect(page.get_by_text('12+ source positions', exact=False).first).to_be_visible()
        expect(page.get_by_text('1 distinct position across the samples.', exact=False)).to_be_visible()
        assert page.get_by_text('seen in earlier samples', exact=False).count()==2
        for size in ['100%', '200%']:
            page.evaluate('v=>document.documentElement.style.fontSize=v', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.locator('#search-suggestions').screenshot(path=str(captures/f'preview-{width}.png'))
        expect(page.locator('[data-search-view=profile]')).to_be_visible()
        expect(page.locator('form[data-search-plan]')).to_be_hidden()
        page.get_by_role('link',name='Generated API details',exact=False).click()
        page.get_by_text('Search plan JSON', exact=True).click()
        expect(page.locator('#suggestion-json')).to_contain_text('backend engineer')
        if javascript:
            page.get_by_role('button', name='Copy JSON', exact=True).click()
            expect(page.locator('[data-copy-target="suggestion-json"]')).to_have_text(re.compile('Copied|Text selected'))
        if width == 375:
            page.goto(origin+'/searches/from-profile')
            page.once('dialog', lambda dialog: dialog.accept())
            page.get_by_role('button', name='Use this search', exact=True).click()
            expect(page.get_by_text('Changes saved', exact=False)).to_be_visible()
            expect(page.get_by_role('button', name='Use this search', exact=True)).to_have_count(0)
            page.goto(origin+'/searches/from-profile')
            expect(page.get_by_text('Your search is active.', exact=True)).to_be_visible()
            page.goto(origin+'/searches')
            expect(page.locator('#current-search .current-search-roles > li')).to_have_count(2)
            expect(page.locator('[data-search-view=home]')).to_be_visible()
            page.locator('main').screenshot(path=str(captures/f'active-{width}.png'))
        else:
            page.get_by_role('button', name='Edit generated queries', exact=True).click()
            expect(page.get_by_text('Preview — review this draft before using it.', exact=True)).to_be_visible()
            page.get_by_label('Query', exact=True).first.fill('backend OR platform')
            page.get_by_role('button', name='Review search', exact=True).click()
            page.once('dialog', lambda dialog: dialog.accept())
            page.get_by_role('button',name='Use this search',exact=True).click()
            expect(page.get_by_text('Changes saved', exact=False)).to_be_visible()
        with Store(db) as store:
            settings=store.settings(alice)
            assert len(settings.searches) == 2
            assert all(s.geography=='anywhere' and not s.work_mode for s in settings.searches)
            effective=discovery.effective_searches(settings)
            assert len(effective)==4 and effective[1].cities==['Berlin'] and effective[0].work_mode==['remote']
            assert settings.search_preferences.languages==['de','en']
            assert all(s.posting_languages==['de','en'] and s.employment_types==['full_time'] for s in effective)
            assert settings.search_notes=='Include infrastructure titles.'
            assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1
            assert not store.db.execute('SELECT 1 FROM deliveries').fetchone()
        assert not errors

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Explicit offline browser check')
@pytest.mark.parametrize('width,javascript', [(320, False), (1440, True)])
def test_initial_search_checklist_links_completion_and_read_only_states(browser_factory, browser_artifacts, empty_platform, parser, width, javascript):
    from playwright.sync_api import expect
    from test_cv_profiles import docx_bytes
    db, key, alice, _ = empty_platform
    captures = browser_artifacts; captures.mkdir(exist_ok=True)
    with dashboard_server(empty_platform) as origin:
        browser = browser_factory("chromium")
        context = browser.new_context(viewport={'width': width, 'height': 1000}, java_script_enabled=javascript)
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
        page = context.new_page(); errors = []; page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(origin+'/login')
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill(PASSWORD)
        submit_native(page, page.get_by_role('button', name='Sign in', exact=True))
        page.goto(origin+'/overview')
        expect(page.get_by_role('heading', name='Finish setting up Job Radar')).to_be_visible()
        page.locator('.overview-configuration').screenshot(path=str(captures/f'overview-{width}.png'))
        page.locator('[data-setup-part="search-plan"] a').click()
        expect(page).to_have_url(origin+'/searches#search-start')
        page.get_by_role('link',name='Generate from profile',exact=False).click()
        expect(page.get_by_text('2/5 required ready', exact=True)).to_be_visible()
        button = page.get_by_role('button', name='Generate from profile', exact=True)
        expect(button).to_be_disabled()
        checks = page.locator('#search-customization input[type=checkbox]')
        assert checks.count() == 16 and checks.evaluate_all('items=>items.every(i=>i.disabled && !i.name)')
        page.locator('[data-setup-part="target-role"] a').click()
        page.get_by_label('Roles & work you want', exact=True).fill('Backend and platform engineering')
        page.get_by_role('button', name='Save profile', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        page.goto(origin+'/searches/from-profile#search-customization')
        expect(page.locator('[data-setup-part="target-role"] input')).to_be_checked()
        page.locator('[data-setup-part="cv"] a').click()
        page.locator('[name=cv_file]').set_input_files({'name': 'profile.docx', 'mimeType': 'application/octet-stream', 'buffer': docx_bytes()})
        if not javascript: page.get_by_role('button', name='Upload CV', exact=True).click()
        expect(page.get_by_text('profile.docx', exact=True)).to_be_visible()
        page.goto(origin+'/searches/from-profile#search-customization')
        expect(page.get_by_text('4/5 required ready', exact=True)).to_be_visible()
        expect(button).to_be_disabled()
        page.locator('[data-setup-part="connection"] a').click()
        card = page.locator('.connection-card').filter(has=page.get_by_role('heading', name='Anthropic', exact=True))
        card.get_by_label('API key', exact=True).fill('synthetic-credential-only')
        card.get_by_role('button', name='Save securely', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        page.goto(origin+'/searches/from-profile#search-customization')
        expect(page.get_by_text('5/5 required ready', exact=True)).to_be_visible()
        expect(button).to_be_enabled()
        expect(page.locator('[data-setup-part="experience"] input')).not_to_be_checked()
        expect(page.get_by_text('Optional items can stay empty.', exact=False)).to_be_visible()
        page.locator('.setup-optional > summary').click()
        page.locator('[data-setup-part="posting-age"] a').click()
        expect(page).to_have_url(origin+'/preferences/search#posting-age')
        page.get_by_label('Posting age limit, days', exact=True).fill('90')
        page.get_by_label('Fresh posting window, days', exact=True).fill('7')
        for size in ('100%', '200%'):
            page.evaluate('v=>document.documentElement.style.fontSize=v', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), ('age preferences', width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.get_by_role('button', name='Save preferences', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        expect(page.get_by_label('Posting age limit, days', exact=True)).to_have_value('90')
        page.locator('main').screenshot(path=str(captures/f'age-preferences-{width}.png'))
        page.goto(origin+'/searches/from-profile#search-customization')
        expect(page.locator('[data-setup-part="posting-age"] input')).to_be_checked()
        expect(page.locator('[data-setup-part="posting-age"]')).to_contain_text('90 days old')
        expect(page.locator('[data-search-view=profile]')).to_be_visible()
        page.locator('.setup-matching > summary').click()
        expect(page.locator('[data-setup-part="compensation"] a')).to_be_visible()
        for size in ('100%', '200%'):
            page.evaluate('v=>document.documentElement.style.fontSize=v', size)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width, size)
        page.evaluate('document.documentElement.style.fontSize="100%"')
        page.locator('.setup-matching > summary').click()
        page.locator('#search-suggestions').screenshot(path=str(captures/f'ready-{width}.png'))
        with Store(db) as store:
            assert store.settings(alice).queue_max_age_days == 90 and store.settings(alice).queue_fresh_days == 7
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
            assert not store.search_initialized(alice)
        assert not errors
