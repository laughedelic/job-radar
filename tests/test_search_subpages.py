"""Search paths stay private/read-only; native review preserves drafts and revisions."""
import html
import re

import pytest

from fastapi.testclient import TestClient

from job_radar.platform import discovery, search_presets
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.navigation import destination
from test_dashboard import empty_platform, sign_in


def fields(page):
    """The browser's successful hidden controls, including repeated query filters."""
    values = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', page):
        value = html.unescape(value)
        if name in values:
            values[name] = ([values[name]] if isinstance(values[name], str) else values[name]) + [value]
        else:
            values[name] = value
    return values


def test_subpages_have_one_task_and_never_initialize_or_start_work(empty_platform):
    db, key, alice, bob = empty_platform
    with Store(db) as store:
        original = store.settings(alice).model_dump_json()
    with TestClient(create_app(db, key)) as web:
        for path in ('/searches/presets', '/searches/from-profile', '/searches/advanced'):
            assert web.get(path, follow_redirects=False).status_code == 303
            assert destination(path) == path
        sign_in(web)
        home = web.get('/searches').text
        assert 'Quick start' in home and 'Tailored for you' in home and 'Recommended' in home
        assert home.index('id="search-customization"') < home.index('id="search-starters"')
        assert 'name="intent"' not in home and 'data-search-plan' not in home
        assert 'name="starter"' not in home and 'notice-info' in home
        presets = web.get('/searches/presets').text
        assert len(re.findall(r'name="starter"', presets)) == 10
        assert 'name="intent"' not in presets and 'data-search-plan' not in presets
        profile = web.get('/searches/from-profile#search-customization').text
        assert 'name="intent"' in profile and 'setup-optional' in profile
        assert 'data-search-plan' not in profile and 'name="starter"' not in profile
        advanced = web.get('/searches/advanced').text
        assert 'data-search-plan' in advanced and 'name="intent"' not in advanced
        assert 'name="starter"' not in advanced
        for invalid in ('/searches/from-profile?suggestion=bad', '/searches/presets?choose=1',
                        '/searches?choose=2', '/searches/advanced?other=1'):
            assert destination(invalid) == '/'
    with Store(db) as store:
        assert store.settings(alice).model_dump_json() == original
        assert not store.search_initialized(alice) and not store.search_initialized(bob)
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_native_manual_review_edit_and_use_preserve_filters_and_owner(empty_platform):
    db, key, alice, bob = empty_platform
    with Store(db) as store:
        version = search_presets.plan_version(store.settings(alice))
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        draft = {'csrf': csrf, 'plan_version': version, 'action': 'review', 'count': '2',
                 '0_name': '<Private & role>', '0_query': 'backend OR platform',
                 '0_enabled_present': '1', '0_enabled': 'on', '0_fields': 'title,description',
                 '0_seniority': ['junior', 'senior'], '0_employment_types': ['full_time', 'contract'],
                 '0_categories': 'backend, devops', '1_name': 'Paused alternative',
                 '1_query': 'frontend', '1_enabled_present': '1', '1_include_unspecified': 'on'}
        assert web.post('/searches', data=draft | {'csrf': 'wrong'}).status_code == 403
        assert web.post('/searches', data=draft, headers={'origin': 'https://other.test'}).status_code == 403
        review = web.post('/searches', data=draft)
        assert review.status_code == 200 and 'data-search-view="review"' in review.text
        assert '&lt;Private &amp; role&gt;' in review.text and '<Private & role>' not in review.text
        posted = fields(review.text)
        with Store(db) as store:
            assert not store.search_initialized(alice) and not store.settings(alice).searches
        editor = web.post('/searches', data=posted | {'action': 'edit_review'})
        assert 'data-search-view="advanced"' in editor.text
        assert 'value="backend OR platform"' in editor.text
        assert 'name="0_include_unspecified" checked' not in editor.text
        used = web.post('/searches', data=posted | {'action': 'save'})
        assert used.status_code == 200 and '>Active</span>' in used.text
        assert 'data-search-source="manual"' in used.text and '>Manual</span>' in used.text
        assert 'search-methods' in used.text and 'Tailored for you' in used.text
        assert 'Remove search' in used.text
    with Store(db) as store:
        saved = store.settings(alice).searches
        assert saved[0].seniority == ['junior', 'senior']
        assert saved[0].employment_types == store.settings(alice).search_preferences.employment_types
        assert saved[0].categories == ['backend', 'devops']
        assert not saved[0].include_unspecified
        assert not saved[1].enabled and saved[1].include_unspecified
        assert store.search_initialized(alice) and not store.search_initialized(bob)
        assert not store.settings(bob).searches
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()


def test_manual_review_cannot_rebase_or_apply_over_a_newer_plan(empty_platform):
    db, key, alice, _ = empty_platform
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        with Store(db) as store:
            version = search_presets.plan_version(store.settings(alice))
        draft = {'csrf': csrf, 'plan_version': version, 'action': 'review', 'count': '1',
                 '0_name': 'Old draft', '0_query': 'backend'}
        review = web.post('/searches', data=draft)
        posted = fields(review.text)
        with Store(db) as store:
            updated = store.settings(alice)
            updated.searches = discovery.preset('design')
            store.save_settings(alice, updated)
        stale = web.post('/searches', data=draft)
        assert stale.status_code == 400 and 'Active searches changed' in stale.text
        assert fields(stale.text)['plan_version'] == version
        assert web.post('/searches', data=posted | {'action': 'save'}).status_code == 400
    with Store(db) as store:
        assert store.settings(alice).searches == discovery.preset('design')
        assert not store.search_initialized(alice)


def test_collection_limit_is_unified_in_collection_and_queue_and_saves_only_owner(empty_platform):
    db, key, alice, bob = empty_platform
    with Store(db) as store:
        original=store.settings(alice).model_dump()
        other=store.settings(bob).model_dump_json()
    with TestClient(create_app(db,key)) as web:
        assert web.post('/searches/collection',data={'collection_limit':'20'},follow_redirects=False).status_code==303
        csrf=sign_in(web)
        assert 'name="collection_limit"' not in web.get('/connections?section=ai').text
        assert 'name="max_jobs"' not in web.get('/connections?section=ai').text
        assert 'name="collection_limit"' not in web.get('/searches').text
        advanced=web.get('/searches/advanced').text
        assert 'href="/evaluation#evaluation-queue"' in advanced
        assert 'name="collection_limit"' not in advanced
        queue_page=web.get('/connections?section=queue').text
        assert 'Base postings fetched per query' in queue_page
        assert 'Jobs evaluated per run' in queue_page
        assert 'Redistribute unused fetch quota to stronger queries' in queue_page
        assert 'name="location_prefilter" checked' in queue_page
        assert 'name="collection_limit" min="1" max="100" step="1" required value="10"' in queue_page
        data={'csrf':csrf,'collection_options_present':'1','max_jobs':'45','collection_limit':'24','queue_backlog_percent':'20','run_budget':'99'}
        assert web.post('/connections/queue',data=data|{'csrf':'wrong'}).status_code==403
        assert web.post('/connections/queue',data=data,headers={'origin':'https://other.test'}).status_code==403
        with Store(db) as store:
            assert store.settings(alice).model_dump()==original
        saved=web.post('/connections/queue',data=data,follow_redirects=False)
        assert saved.status_code==303 and saved.headers['location']=='/evaluation?section=collection&saved=1'
        with Store(db) as store:
            assert store.settings(alice).model_dump()==original|{'max_jobs':45,'collection_limit':24,'redistribute_collection_quota':False,'location_prefilter':False}
        assert web.post('/connections/queue',data=data|{'location_prefilter':'on'}).status_code==200
        with Store(db) as store:
            assert store.settings(alice).location_prefilter is True and store.settings(alice).redistribute_collection_quota is False
        # The existing AI form no longer sends collection_limit/max_jobs and must retain them.
        assert web.post('/connections/ai',data={'csrf':csrf}).status_code==200
    with Store(db) as store:
        assert store.settings(alice).collection_limit==24
        assert store.settings(alice).max_jobs==45
        assert store.settings(alice).redistribute_collection_quota is False
        assert store.settings(alice).location_prefilter is True
        assert store.settings(bob).model_dump_json()==other
        assert not store.search_initialized(alice)
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.parametrize('value',['0','101','1.5',''])
def test_invalid_collection_limit_redisplays_without_saving(empty_platform,value):
    db,key,alice,_=empty_platform
    with TestClient(create_app(db,key)) as web:
        csrf=sign_in(web)
        response=web.post('/searches/collection',data={'csrf':csrf,'collection_previous':'10','collection_limit':value})
        assert response.status_code==400
        assert 'Enter a whole number from 1 to 100.' in response.text
        assert 'data-search-view="advanced"' in response.text
    with Store(db) as store:
        assert store.settings(alice).collection_limit==10
        assert not store.search_initialized(alice)


def test_collection_limit_rejects_a_stale_form_and_preserves_other_edits(empty_platform):
    db,key,alice,_=empty_platform
    with TestClient(create_app(db,key)) as web:
        csrf=sign_in(web)
        with Store(db) as store:
            current=store.settings(alice)
            current.collection_limit=15
            current.target_roles='A newer saved role'
            store.save_settings(alice,current)
        response=web.post('/searches/collection',data={'csrf':csrf,'collection_previous':'10','collection_limit':'20'})
        assert response.status_code==409 and 'The fetch limit changed to 15.' in response.text
        response=web.post('/searches/collection',data={'csrf':csrf,'collection_previous':'15','collection_limit':'20'})
        assert response.status_code==200
    with Store(db) as store:
        assert store.settings(alice).collection_limit==20
        assert store.settings(alice).target_roles=='A newer saved role'


def test_search_origin_provenance_and_safe_remove_search(empty_platform):
    from job_radar.platform import search_presets
    db, key, alice, _ = empty_platform
    with Store(db) as store, store.transaction():
        store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,1,'fixture')", (alice,))
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        # Apply starter preset and verify provenance pill and label.
        preview = web.post('/searches', data={'csrf': csrf, 'action': 'starter', 'starter': ['backend']})
        assert preview.status_code == 200
        posted = fields(preview.text)
        used = web.post('/searches', data=posted | {'action': 'use_starters'})
        assert used.status_code == 200
        assert 'data-search-source="starter"' in used.text and '>Starter preset</span>' in used.text
        assert 'Backend engineering' in used.text
        assert 'Change presets' in used.text and 'Remove search' in used.text

        # Save a private preset and apply it -> provenance becomes Saved preset.
        with Store(db) as store, store.transaction():
            preset_id = search_presets.insert(store, alice, 'My custom backend preset', store.settings(alice).searches)
            version = search_presets.plan_version(store.settings(alice))
        applied = web.post(f'/searches/presets/{preset_id}', data={'csrf': csrf, 'revision': '1', 'action': 'apply', 'plan_version': version})
        assert applied.status_code == 200
        home = web.get('/searches').text
        assert 'data-search-source="preset"' in home and '>Saved preset</span>' in home
        assert 'My custom backend preset' in home

        # Remove search rejects missing CSRF and stale plan_version, then clears safely.
        assert web.post('/searches/clear', data={'plan_version': version}).status_code == 403
        assert web.post('/searches/clear', data={'csrf': csrf, 'plan_version': 'stale'}).status_code == 409
        with Store(db) as store:
            current_version = search_presets.plan_version(store.settings(alice))
        cleared = web.post('/searches/clear', data={'csrf': csrf, 'plan_version': current_version})
        assert cleared.status_code == 200
        assert 'No search selected' in cleared.text and 'data-search-source=' not in cleared.text
    with Store(db) as store:
        assert not store.search_initialized(alice)
        assert store.search_source(alice) == {'kind': None, 'label': ''}
        assert store.settings(alice).searches == []
        # Discovered jobs and private presets remain untouched.
        assert store.db.execute('SELECT count(*) FROM user_discoveries WHERE user_id=?', (alice,)).fetchone()[0] == 1
        assert len(search_presets.listing(store, alice)) == 1

