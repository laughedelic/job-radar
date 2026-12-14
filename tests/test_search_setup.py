"""Saved search summaries stay distinct from drafts and all GETs stay read-only."""
import re
import pytest

from fastapi.testclient import TestClient

from settings_helpers import saved_searches
from job_radar.platform import discovery
from job_radar.platform.locations import WorkLocations
from job_radar.platform.models import Settings
from job_radar.platform.search_preferences import SearchPreferences
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.navigation import destination
from job_radar.web.search_setup import current_search
from test_dashboard import empty_platform,platform,sign_in


def summary(html):
    return re.search(r'<section[^>]*id="current-search".*?</section>',html,re.S)[0]


def advanced(html):
    return re.search(r'<section[^>]*id="search-advanced"[^>]*>',html)[0]


def test_summary_describes_saved_searches_and_current_shared_places_and_languages():
    settings=Settings(searches=[discovery.DiscoverySearch(name='Backend roles',query='backend',
        employment_types=['contract'],posting_languages=['fr']),
        discovery.DiscoverySearch(name='Paused role',query='paused',enabled=False)],
        search_preferences=SearchPreferences(employment_types=['full_time'],contract_duration='unlimited',languages=['de','en']),
        location_setup=WorkLocations(destinations=[{'country':'DE','city':'Leipzig','modes':['remote']},
            {'country':'GB','city':'London','modes':['hybrid','onsite']}],remote_excluded_countries=['US']))
    before=settings.model_dump_json()
    result=current_search(settings)
    assert result['roles'][0]['name']=='Backend roles'
    assert result['roles'][0]['details']=='Job titles · Full-time · Unlimited duration · German, English'
    assert result['paused'][0]['name']=='Paused role'
    assert result['locations']==[{'name':'Remote','value':'From Leipzig · Germany'},
        {'name':'Hybrid or office','value':'London · United Kingdom'},
        {'name':'Remote exclusions','value':'United States'}]
    assert settings.model_dump_json()==before




def test_advanced_navigation_is_a_bounded_local_destination():
    assert destination('/searches?advanced=1#search-advanced')=='/searches?advanced=1#search-advanced'
    for url in ['/searches?advanced=2','/searches?advanced=https://other.test','/searches?advanced=1&advanced=1',
                '/searches?advanced=1#other','https://other.test/searches?advanced=1']:
        assert destination(url)=='/'


def test_current_summary_is_private_read_only_and_manual_errors_keep_the_draft_open(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        settings=store.settings(alice)
        settings.searches=[discovery.DiscoverySearch(name='<script>Private role</script>',query='backend',geography='anywhere')]
        store.save_settings(alice,settings)
        before=store.settings(alice).model_dump_json();other=store.settings(bob).model_dump_json()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        page=client.get('/searches')
        assert '<script>Private role' not in page.text and '&lt;script&gt;Private role&lt;/script&gt;' in summary(page.text)
        assert 'id="search-suggestions"' not in page.text
        assert 'href="/searches/advanced#search-advanced"' in page.text
        assert 'id="search-advanced"' not in page.text
        draft=client.post('/searches',data={'csrf':csrf,'count':'1','0_name':'Draft replacement',
            '0_query':' OR '.join(['backend']*6),'0_country':'DE','action':'save'})
        assert draft.status_code==400 and 'aria-label="Advanced search editor"' in advanced(draft.text)
        assert 'Draft replacement' not in summary(client.get('/searches').text) and 'value="Draft replacement"' in draft.text
        assert 'aria-label="Advanced search editor"' in advanced(client.get('/searches?advanced=1').text)
        sign_in(client,'bob@example.test')
        assert 'Private role' not in client.get('/searches').text
    with Store(db) as store:
        assert store.settings(alice).model_dump_json()==before and store.settings(bob).model_dump_json()==other
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_an_active_generated_plan_stays_active_after_profile_edits(platform,payload,monkeypatch):
    from anthropic_fakes import client as fake_client
    from job_radar.platform import search_suggestions as suggestions
    from job_radar.platform.security import Vault
    from job_radar.platform.run_execution import execute_run
    from test_search_suggestions import prepare,enqueue,response,source_factory
    db,key,alice,_=platform
    monkeypatch.setattr(suggestions,'FreehireClient',source_factory(payload,[]))
    with Store(db) as store,fake_client(lambda _:response()) as client:
        prepare(store,key,alice);ident=enqueue(store,alice)
        assert execute_run(store,Vault(key),store.claim(),client=client)=='complete'
        suggestions.apply(store,alice,ident)
        assert store.search_initialized(alice)
        settings=store.settings(alice);settings.target_roles='Platform ownership and infrastructure'
        store.save_settings(alice,settings)
        presented=suggestions.present(suggestions.get(store,alice,ident),settings)
        assert presented['current'] and presented['profile_changed'] and not presented['applied']
        before=settings.model_dump_json()
    with TestClient(create_app(db,key)) as client:
        sign_in(client);page=client.get('/searches')
        profile=client.get('/searches/from-profile')
        assert 'Your search is active.' in profile.text and 'Your profile changed. Regenerate' in profile.text
        assert 'Use this search</button>' not in page.text
        assert 'Backend roles' in summary(page.text) and 'data-search-view="home"' in page.text
    with Store(db) as store:assert store.settings(alice).model_dump_json()==before


def test_initialization_migration_retains_existing_custom_and_used_plans(tmp_path):
    import sqlite3
    from pathlib import Path
    path = tmp_path / 'upgrade.sqlite3'
    baseline = Path(__file__).resolve().parents[1] / 'src/job_radar/storage/migrations/001_prelaunch.sql'
    custom = Settings(searches=saved_searches())
    custom.searches[0].query = 'designer'
    with sqlite3.connect(path) as db:
        db.executescript(baseline.read_text())
        db.execute('CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)')
        db.execute("INSERT INTO schema_migrations VALUES ('001_prelaunch.sql','before')")
        for owner, settings in [('new', Settings(searches=saved_searches())), ('custom', custom), ('used', Settings(searches=saved_searches()))]:
            db.execute('INSERT INTO users(id,email,password_hash,created_at) VALUES (?,?,?,?)',
                (owner, owner+'@example.test', 'synthetic-hash', 'before'))
            db.execute('INSERT INTO user_settings(user_id,settings_json,updated_at) VALUES (?,?,?)',
                (owner, settings.model_dump_json(), 'before'))
            db.execute("INSERT INTO workspace_state(user_id,inbox_query,setup_complete) VALUES (?,'view=all',0)", (owner,))
        db.execute("INSERT INTO app_runs(id,user_id,mode,status,settings_json,created_at) VALUES ('old-run','used','collect','complete',?,'before')",
            (Settings().model_dump_json(),))
    with Store(path) as store:
        assert not store.search_initialized('new')
        assert store.search_initialized('custom') and not store.search_initialized('used')
        assert store.settings('custom') == custom
        for owner in ('new', 'custom', 'used'):
            state = store.db.execute('SELECT * FROM workspace_state WHERE user_id=?', (owner,)).fetchone()
            assert state['inbox_query'] == 'view=all' and state['setup_complete'] == 0
        assert store.db.execute('SELECT id FROM app_runs').fetchone()[0] == 'old-run'
        assert not store.db.execute('PRAGMA foreign_key_check').fetchall()
    with Store(path) as store: assert store.search_initialized('custom')
    with Store(path) as store, store.transaction():
        store.initialize_search('used')  # A subsequent explicit confirmation survives reopening.
    with Store(path) as store: assert store.search_initialized('used')


def checklist_row(html, ident):
    return re.search(r'<li[^>]*data-setup-part="'+ident+r'".*?</li>', html, re.S)[0]


def generation_button(html):
    return re.search(r'<button[^>]*>Generate from profile</button>', html)[0]


def test_initial_checklist_is_automatic_required_optional_and_read_only(empty_platform):
    db, key, alice, bob = empty_platform
    with Store(db) as store:
        before = store.settings(alice).model_dump_json()
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        overview = client.get('/overview').text
        assert 'Choose your search' in overview
        assert 'href="/searches#search-start"' in overview
        assert destination('/searches#search-customization') == '/searches#search-customization'
        page = client.get('/searches/from-profile').text
        assert '2/5 required ready' in page  # Valid default destination and available budget.
        assert 'disabled' in generation_button(page)
        assert 'Optional' in page and 'never blocks generation' not in page
        for ident in ('cv', 'target-role', 'location', 'connection', 'budget', 'experience', 'skills', 'education', 'search', 'search-notes'):
            row = checklist_row(page, ident)
            check = re.search(r'<input[^>]*>', row)[0]
            assert 'disabled' in check and 'name=' not in check
            assert 'href=' in row
        assert 'checked' not in re.search(r'<input[^>]*>', checklist_row(page, 'cv'))[0]
        assert 'checked' in re.search(r'<input[^>]*>', checklist_row(page, 'location'))[0]
        assert 'Not generated yet' in page
        assert '>Not selected</span>' in summary(client.get('/searches').text)
    with Store(db) as store:
        assert store.settings(alice).model_dump_json() == before
        assert not store.search_initialized(alice)
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_generation_unlocks_without_optional_fields_and_rechecks_server_admission(platform):
    from job_radar.platform import cv
    from job_radar.platform.security import Vault
    db, key, alice, bob = platform
    with Store(db) as store:
        store.save_secret(alice, 'anthropic', 'synthetic-only', Vault(key))
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        page = client.get('/searches/from-profile').text
        assert '5/5 required ready' in page and 'disabled' not in generation_button(page)
        assert 'Not added' in checklist_row(page, 'experience')
        fields = {name: re.search(r'name="'+name+r'" value="([^"]+)"', page)[1]
                  for name in ('intent', 'profile_hash', 'plan_version')}
        with Store(db) as store:
            settings = store.settings(alice); settings.run_budget = 0
            store.save_settings(alice, settings)
        page = client.get('/searches/from-profile').text
        assert 'disabled' in generation_button(page) and 'Unavailable' in checklist_row(page, 'budget')
        denied = client.post('/searches/suggestions', data=fields | {'csrf': csrf})
        assert denied.status_code == 409
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            settings = store.settings(alice); settings.run_budget = .5
            store.save_settings(alice, settings)
            cv.remove(store, alice, cv.metadata(store, alice)['revision'])
        assert 'disabled' in generation_button(client.get('/searches/from-profile').text)
        denied = client.post('/searches/suggestions', data=fields | {'csrf': csrf})
        assert denied.status_code == 409
        sign_in(client, 'bob@example.test')
        assert 'Missing' in checklist_row(client.get('/searches/from-profile').text, 'connection')


def test_checklist_compares_last_success_not_failed_or_selected_generation(platform, payload, monkeypatch):
    from anthropic_fakes import client as fake_client
    from job_radar.platform import cv, search_suggestions as suggestions
    from job_radar.platform.security import Vault
    from job_radar.platform.run_execution import execute_run
    from test_search_suggestions import prepare, enqueue, response, source_factory
    db, key, alice, bob = platform
    with Store(db) as store, store.transaction():
        store.db.execute('UPDATE workspace_state SET search_initialized=0')
    monkeypatch.setattr(suggestions, 'FreehireClient', source_factory(payload, []))
    with Store(db) as store, fake_client(lambda _: response()) as transport:
        prepare(store, key, alice)
        first = enqueue(store, alice)
        assert execute_run(store, Vault(key), store.claim(), client=transport) == 'complete'
        settings = store.settings(alice)
        settings.target_roles = '<b>New private target</b>'
        settings.background = 'Extra projects'
        settings.salary_min += 1000
        settings.location_setup.destinations[0].country = 'FR'
        store.save_settings(alice, settings)
        # Container/filename changes alone do not change the CV content state.
        cv.replace(store, Vault(key), alice, cv.metadata(store, alice)['revision'], 'renamed.docx',
                   b'synthetic-other-container', cv.text(settings, Vault(key), alice))
        failed = enqueue(store, alice)
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='failed' WHERE id=?", (failed,))
        assert suggestions.get(store, alice, generated=True)['run_id'] == first
        before = store.settings(alice).model_dump_json()
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        for path in ('/searches/from-profile', '/searches?suggestion='+first, '/searches?suggestion='+failed):
            page = client.get(path).text
            assert 'Unchanged' in checklist_row(page, 'cv')
            assert 'Changed' in checklist_row(page, 'target-role')
            assert 'Changed' in checklist_row(page, 'experience')
            assert 'Changed' in checklist_row(page, 'compensation')
            assert 'Changed' in checklist_row(page, 'location')
            assert 'Unchanged' in checklist_row(page, 'skills')
            assert '<b>New private target</b>' not in page
            assert 'text_ciphertext' not in page and 'synthetic-other-container' not in page
        # A usable preview is not yet an active search.
        assert 'Choose your search' in client.get('/overview').text
        sign_in(client, 'bob@example.test')
        page = client.get('/searches/from-profile').text
        assert 'Not generated yet' in page and 'Changes since last generation' not in page
        assert client.get('/searches?suggestion='+first).status_code == 404
    with Store(db) as store:
        assert store.settings(alice).model_dump_json() == before
        assert not store.search_initialized(alice)


def test_explicit_manual_save_and_preset_application_initialize_only_the_owner(platform):
    from job_radar.platform import search_presets
    db, key, alice, bob = platform
    with Store(db) as store, store.transaction():
        store.db.execute('UPDATE workspace_state SET search_initialized=0')
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        assert 'Choose your search' in client.get('/overview').text
        preview = client.post('/searches', data={'csrf': csrf, 'action': 'preset', 'preset': 'frontend'})
        assert preview.status_code == 200
        with Store(db) as store: assert not store.search_initialized(alice)
        saved = client.post('/searches', data={'csrf': csrf, 'action': 'save', 'count': '1',
            '0_name': 'Backend engineering', '0_query': 'backend OR software'})
        assert saved.status_code == 200
        assert 'data-setup-part="search-plan" data-complete="true"' in client.get('/overview').text
        assert 'Choose manual or automatic' in client.get('/overview').text
        assert not client.get('/overview').context['configuration']['ready']
        assert '>Active</span>' in summary(client.get('/searches').text)
    with Store(db) as store, store.transaction():
        assert store.search_initialized(alice) and not store.search_initialized(bob)
        ident = search_presets.insert(store, bob, 'Alternative', store.settings(bob).searches)
        assert not store.search_initialized(bob)
        search_presets.mutate(store, bob, ident, '1', 'apply', version=search_presets.plan_version(store.settings(bob)))
        assert store.search_initialized(bob)


@pytest.mark.parametrize('ignored', [False, True])
def test_identical_generated_plan_still_needs_explicit_first_use(platform, payload, monkeypatch, ignored):
    from anthropic_fakes import client as fake_client
    from job_radar.platform import search_suggestions as suggestions
    from job_radar.platform.security import Vault
    from job_radar.platform.run_execution import execute_run
    from test_search_suggestions import prepare, enqueue, response, source_factory, plan
    db, key, alice, _ = platform
    with Store(db) as store, store.transaction():
        store.db.execute('UPDATE workspace_state SET search_initialized=0')
    monkeypatch.setattr(suggestions, 'FreehireClient', source_factory(payload, [], ignored=ignored))
    with Store(db) as store, fake_client(lambda _: response()) as transport:
        settings = prepare(store, key, alice)
        proposed = suggestions.compile_plan(suggestions.RolePlan.model_validate(plan()), settings)
        settings.searches = discovery.role_searches([q.search(settings.country) for q in proposed.searches])
        store.save_settings(alice, settings)
        ident = enqueue(store, alice)
        assert execute_run(store, Vault(key), store.claim(), client=transport) == ('partial' if ignored else 'complete')
        assert not store.search_initialized(alice)
        view = suggestions.present(suggestions.get(store, alice, ident), settings, initialized=False)
        assert not view['current'] and not view['applied'] and not view['stale']
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        page = client.get('/searches/from-profile').text
        button = re.search(r'<button[^>]*[^<]*>Use this search</button>', page)[0]
        assert ('disabled' in button) == ignored
        assert 'Your search is active.' not in page
        if ignored:
            assert client.post('/searches/suggestions/'+ident, data={'csrf': csrf, 'action': 'apply'}).status_code == 409
            with Store(db) as store: assert not store.search_initialized(alice)
            return
        assert client.post('/searches/suggestions/'+ident, data={'csrf': csrf, 'action': 'apply'}).status_code == 200
        assert 'Your search is active.' in client.get('/searches/from-profile').text
        overview=client.get('/overview')
        assert 'data-setup-part="search-plan" data-complete="true"' in overview.text
        assert 'Choose manual or automatic' in overview.text
        assert overview.context['configuration']['total']-overview.context['configuration']['complete']==1
        assert client.post('/connections/schedule',data={'csrf':csrf,'schedule_editor':'2','mode':'manual'}).status_code==200
        assert client.get('/overview').context['configuration']['ready']
    with Store(db) as store: assert store.search_initialized(alice)
