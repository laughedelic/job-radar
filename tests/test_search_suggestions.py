"""Offline contracts for paid drafts, read-only samples and explicit application."""
from settings_helpers import saved_searches
import json
import re
import secrets

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.api.client import FreehireClient
from job_radar.platform import account_deletion, search_presets, search_suggestions as suggestions
from job_radar.platform.models import Settings
from job_radar.platform.evaluation import MAX_OUTPUT, evaluation_key, screening_key
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.navigation import destination
from test_dashboard import platform, sign_in
from anthropic_fakes import client as fake_client, error, message
import httpx2

# Claude Opus 5.5 list prices: 500 input and 300 output tokens.
COST = .008


def plan():
    return {'summary': 'Backend work and adjacent platform roles.', 'roles': [
        {'name': 'Backend roles', 'purpose': 'Cover backend title variations.',
         'terms': ['backend engineer', 'backend developer'], 'categories': []},
        {'name': 'Platform roles', 'purpose': 'Find adjacent infrastructure ownership.',
         'terms': ['platform engineer', 'SRE'], 'categories': []}]}


def prepare(store, key, uid):
    settings = Settings.model_validate(store.settings(uid).model_dump() | dict(target_roles='Backend and platform roles', product_anti_interests='Gambling',
        product_interests='Developer tools', salary_min=120000, equity_expected=True, run_budget=.5, monthly_budget=5))
    store.save_settings(uid, settings)
    store.save_secret(uid, 'anthropic', 'synthetic-anthropic-credential', Vault(key))
    return settings


def enqueue(store, uid, token=None):
    settings = store.settings(uid)
    return suggestions.enqueue(store, uid, token or secrets.token_urlsafe(24),
        suggestions.profile_hash(settings), search_presets.plan_version(settings))


def response(value=None):
    return message(value or plan(), model=suggestions.MODEL, input_tokens=500, output_tokens=300)


def source_factory(payload, calls, *, total=12, ignored=False, error=False, invalid=False):
    def handler(request):
        calls.append(request)
        if error:
            return httpx.Response(503)
        records = [payload | {'title': '<b>Backend role</b>', 'url': 'javascript:alert(1)'}] if total else []
        if invalid:records.append(payload | {'title': None})
        return httpx.Response(200, json={'data': records,
            'meta': {'total': total, 'total_is_lower_bound': True, 'limit': int(request.url.params['limit']),
                     'offset': 0, 'ignored_params': ['category'] if ignored else []}})
    def factory(**kwargs):
        kwargs.update(interval=0, retries=0)
        return FreehireClient(transport=httpx.MockTransport(handler), **kwargs)
    return factory


def test_manual_draft_one_call_read_only_preview_and_explicit_apply(platform, payload, monkeypatch):
    db, key, alice, bob = platform
    ai, source = [], []
    def model(request):
        ai.append(request)
        value = json.loads(request.content)
        assert value['model'] == suggestions.MODEL and value['output_config']['effort'] == 'medium'
        assert value['max_tokens'] == suggestions.SEARCH_MAX_OUTPUT
        # Opus refusals fall back server-side; no tools or custom thinking settings.
        assert value['fallbacks'] == 'default' and not {'thinking', 'tools'} & value.keys()
        assert 'synthetic-anthropic-credential' not in request.content.decode()
        context = json.loads(value['messages'][0]['content'])
        assert set(context['profile']) == set(suggestions.PROFILE_FIELDS)|{'cv_experience'}
        assert not {'salary_min', 'product_interests', 'product_anti_interests', 'equity_expected'} & set(context['profile'])
        return response()
    monkeypatch.setattr(suggestions, 'FreehireClient', source_factory(payload, source))
    with Store(db) as store:
        settings = prepare(store, key, alice)
        settings = settings.model_copy(update={'ai_model': 'claude-haiku-5-5'})
        store.save_settings(alice, settings)
        before = store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]
        token = secrets.token_urlsafe(24)
        ident = enqueue(store, alice, token)
        frozen = Settings.model_validate_json(suggestions.get(store, alice, ident)['settings_json'])
        assert frozen.search_generation_model == suggestions.MODEL
        assert frozen.ai_model == settings.ai_model
        assert enqueue(store, alice, token) == ident
        with fake_client(model) as client:
            assert execute_run(store, Vault(key), store.claim(), client=client) == 'complete'
        assert enqueue(store, alice, token) == ident  # Lost POST response after completion.
        assert len(ai) == 1 and len(source) == 2
        assert all(r.url.path == '/api/v1/agent/jobs/search' and r.url.params['limit'] == '3' for r in source)
        assert all('seniority' not in r.url.params and 'salary_min' not in r.url.params for r in source)
        assert store.db.execute('SELECT count(*) FROM jobs').fetchone()[0] == before
        assert store.db.execute('SELECT count(*) FROM user_discoveries').fetchone()[0]==2
        assert store.settings(alice) == settings
        assert not store.db.execute('SELECT 1 FROM deliveries').fetchone()
        assert not store.db.execute('SELECT 1 FROM email_deliveries').fetchone()
        assert store.spending(alice) == pytest.approx(COST)
        row = suggestions.get(store, alice, ident)
        view = suggestions.present(row, settings)
        assert view['previews'][0]['total'] == 12 and view['previews'][0]['lower_bound']
        assert not view['previews'][0]['samples'][0]['url']
        assert 'Authorization' not in view['queries'][0]['request']
        assert view['queries'][0]['request'].startswith('GET '+suggestions.ENDPOINT)
        assert suggestions.get(store, bob, ident) is None
        with pytest.raises(LookupError): suggestions.apply(store, bob, ident)
        suggestions.apply(store, alice, ident)
        applied = store.settings(alice)
        suggestions.apply(store, alice, ident)
        assert suggestions.present(suggestions.get(store, alice, ident), applied)['applied']
        assert len(applied.searches) == 2 and applied.searches[0].query == '"backend engineer" OR "backend developer"'
        assert applied.product_anti_interests == settings.product_anti_interests and applied.equity_expected
        assert applied.ai_model == settings.ai_model
        assert applied.search_generation_model is None
        assert all(s.seniority == [] and s.include_unspecified for s in applied.searches)
        assert store.settings(bob).searches == saved_searches()
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()


def test_generation_schema_examples_and_multilingual_compilation():
    settings = Settings(search_generation_model=suggestions.MODEL)
    request = suggestions.payload(settings)
    schema = request['output_config']['format']['schema']
    role = schema['$defs']['RoleQuery']
    term = role['properties']['terms']['items']
    assert term == {'type': 'string'}
    assert '"pattern"' not in json.dumps(schema) and '"minLength"' not in json.dumps(schema)
    assert set(role['properties']['categories']['items']['enum']) == suggestions.CATEGORIES
    for example in suggestions.EXAMPLES:
        draft = suggestions.compile_plan(example['output'], settings)
        assert all(query.search(settings.country).fields == 'title' for query in draft.searches)
        assert json.dumps(example, ensure_ascii=False) in request['system']
    multilingual = plan()
    multilingual['roles'][0]['terms'] = ['Développeur backend', '软件工程师', 'C++ developer', '.NET Entwickler']
    draft = suggestions.compile_plan(multilingual, settings)
    assert '"Développeur backend" OR 软件工程师 OR "C++ developer" OR ".NET Entwickler"' == draft.searches[0].search('DE').query
    # Harmless formatting quirks normalize cleanly while operators and invalid categories stay rejected.
    messy = {
        'summary': '  Platform and backend roles.  ',
        'roles': [
            {'name': '  Platform  Engineering ', 'purpose': ' Core platform roles. ',
             'terms': ['UX/UI Designer', 'Site Reliability Engineer (SRE)', 'Research and Development Engineer', 'sre'],
             'categories': ['backend', 'backend']},
            {'name': 'Duplicate role', 'purpose': 'Same terms.',
             'terms': ['UX Designer', 'UI Designer', 'Site Reliability Engineer', 'SRE', 'Research and Development Engineer'],
             'categories': ['backend']},
        ],
    }
    normalized = suggestions.compile_plan(messy, settings)
    assert len(normalized.searches) == 1
    assert normalized.searches[0].terms == ['UX Designer', 'UI Designer', 'Site Reliability Engineer', 'SRE', 'Research and Development Engineer']
    assert normalized.searches[0].categories == ['backend']
    assert not {'tools', 'plugins', 'web_search_options'} & request.keys()
    with pytest.raises(ValueError):
        Settings(search_generation_model='claude-haiku-5-5')  # Not a reviewed search route.


def test_search_route_preserves_vacancy_keys_and_snapshots_without_a_search_model():
    original = Settings()
    frozen = original.model_copy(update={'search_generation_model': suggestions.MODEL})
    job = {'content_hash': 'synthetic-hash'}
    assert evaluation_key(job, original) == evaluation_key(job, frozen)
    assert screening_key(job, original) == screening_key(job, frozen)
    old_json = original.model_dump(exclude={'search_generation_model'})
    historical = Settings.model_validate_json(json.dumps(old_json))
    old_request = suggestions.payload(historical)
    assert old_request['model'] == suggestions.MODEL
    assert old_request['output_config']['effort'] == 'medium'


def test_search_reservation_uses_search_prices_before_any_paid_request(platform):
    db, key, alice, _ = platform
    def never(_):
        raise AssertionError('The run allowance cannot cover the Opus reservation')
    with Store(db) as store, fake_client(never) as client:
        settings = prepare(store, key, alice).model_copy(update={'run_budget': .01})
        store.save_settings(alice, settings)
        ident = enqueue(store, alice)
        assert suggestions.execute(store, Vault(key), store.claim(), client=client) == 'failed'
        assert not store.db.execute('SELECT 1 FROM usage_ledger WHERE run_id=?', (ident,)).fetchone()
        assert not suggestions.get(store, alice, ident)['result_json']


@pytest.mark.parametrize('change', ['profile', 'searches'])
def test_stale_draft_does_not_replace_newer_profile_or_plan(platform, payload, change):
    db, key, alice, _ = platform
    with Store(db) as store, fake_client(lambda _: response()) as client:
        settings = prepare(store, key, alice)
        ident = enqueue(store, alice)
        assert suggestions.execute(store, Vault(key), store.claim(), client=client,
            source_factory=source_factory(payload, [])) == 'complete'
        changed = Settings.model_validate(settings.model_dump() | ({'target_roles': 'Frontend work'} if change == 'profile' else
            {'searches': [{'name': 'My new search', 'query': 'designer'}]}))
        store.save_settings(alice, changed)
        assert suggestions.present(suggestions.get(store, alice, ident), changed)['stale']
        with pytest.raises(ValueError, match='changed'): suggestions.apply(store, alice, ident)
        assert store.settings(alice) == changed


@pytest.mark.parametrize('failure', ['empty', 'http', 'ignored'])
def test_empty_or_unavailable_sources_preserve_valid_draft(platform, payload, failure):
    db, key, alice, _ = platform
    with Store(db) as store, fake_client(lambda _: response()) as client:
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        status = suggestions.execute(store, Vault(key), store.claim(), client=client,
            source_factory=source_factory(payload, [], total=0 if failure == 'empty' else 1,
                ignored=failure == 'ignored', error=failure == 'http'))
        assert status == ('complete' if failure == 'empty' else 'partial')
        view = suggestions.present(suggestions.get(store, alice, ident), store.settings(alice))
        assert view['draft'] and len(view['previews']) == 2
        assert view['previews'][0]['status'] == ('ready' if failure == 'empty' else 'unavailable')
        assert store.settings(alice).searches == saved_searches() and store.spending(alice) == pytest.approx(COST)
        if failure == 'ignored':
            with pytest.raises(ValueError, match='rejected'): suggestions.apply(store, alice, ident)


def test_invalid_sample_records_preserve_valid_examples_with_visible_warning(platform, payload):
    db, key, alice, _ = platform
    with Store(db) as store, fake_client(lambda _: response()) as client:
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        assert suggestions.execute(store, Vault(key), store.claim(), client=client,
            source_factory=source_factory(payload, [], invalid=True)) == 'partial'
        view = suggestions.present(suggestions.get(store, alice, ident), store.settings(alice))
        assert view['previews'][0]['rejected_count'] == 1 and len(view['previews'][0]['samples']) == 1
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        page = web.get('/searches?suggestion='+ident).text
        assert '1 invalid source record skipped in this sample.' in page
        assert 'Backend role' in page


@pytest.mark.parametrize('failure', ['invalid_category', 'operator', 'blank_name', 'timeout', 'credit', 'truncated'])
def test_invalid_model_response_or_uncertain_charge_never_retried(platform, failure):
    db, key, alice, _ = platform
    calls = []
    def model(request):
        calls.append(1)
        if failure == 'timeout': raise httpx2.ReadTimeout('synthetic')
        if failure == 'credit': return error(402, 'billing_error', text='private body')
        draft = plan()
        if failure == 'invalid_category': draft['roles'][0]['categories'] = ['invented']
        if failure == 'operator': draft['roles'][0]['terms'] = ['title:engineer']
        if failure == 'blank_name': draft['roles'][0]['name'] = '   '
        if failure == 'truncated':
            return message('{}', model=suggestions.MODEL, stop_reason='max_tokens', input_tokens=500, output_tokens=16000)
        return response(draft)
    def no_source(**kwargs): raise AssertionError('Source must not be called')
    with Store(db) as store, fake_client(model) as client:
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        assert suggestions.execute(store, Vault(key), store.claim(), client=client, source_factory=no_source) == 'failed'
        row = suggestions.get(store, alice, ident)
        assert row['result_json'] is None and 'private body' not in row['error']
        if failure == 'truncated':
            assert 'output limit' in row['error']
            diag = json.loads(store.db.execute('SELECT diagnostics_json FROM usage_ledger WHERE run_id=?', (ident,)).fetchone()[0])
            assert diag['code'] == 'finish'
        if failure == 'invalid_category':
            diag = json.loads(store.db.execute('SELECT diagnostics_json FROM usage_ledger WHERE run_id=?', (ident,)).fetchone()[0])
            assert diag['code'] == 'schema' and 'categories' in diag['schema_fields']
        # A rejected request is not billed; ambiguous or answered ones keep a charge.
        assert len(calls) == 1 and (store.spending(alice) == 0 if failure == 'credit' else store.spending(alice) > 0)
        assert store.settings(alice).searches == saved_searches()
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1


def test_admission_budget_cancellation_and_stale_queue(platform):
    db, key, alice, bob = platform
    def never(_): raise AssertionError('No paid request allowed')
    with Store(db) as store, fake_client(never) as client:
        with pytest.raises(ValueError, match='Anthropic API key'): enqueue(store, alice)
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        with pytest.raises(ValueError, match='active run'): enqueue(store, alice)
        run = store.claim()
        with store.db: store.db.execute("UPDATE app_runs SET status='cancel_requested' WHERE id=?", (ident,))
        assert suggestions.execute(store, Vault(key), run, client=client) == 'cancelled'
        ident = enqueue(store, alice)
        store.save_settings(alice, Settings.model_validate(store.settings(alice).model_dump() | {'run_budget': 0}))
        assert suggestions.execute(store, Vault(key), store.claim(), client=client) == 'failed'
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        store.save_settings(alice, Settings.model_validate(store.settings(alice).model_dump() | {'target_roles': 'Other roles'}))
        assert suggestions.execute(store, Vault(key), store.claim(), client=client) == 'failed'
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        with store.db: store.db.execute("UPDATE users SET active=0,approval_status='disabled' WHERE id=?", (alice,))
        with pytest.raises(ValueError, match='inactive'): enqueue(store, alice)


def test_revocation_during_paid_request_preserves_charge_and_cancels(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        def model(_):
            with store.db: store.db.execute("UPDATE users SET active=0,approval_status='disabled' WHERE id=?", (alice,))
            return response()
        with fake_client(model) as client:
            assert suggestions.execute(store, Vault(key), store.claim(), client=client) == 'cancelled'
        assert store.spending(alice) == pytest.approx(COST) and not suggestions.get(store, alice, ident)['result_json']


def test_web_flow_csrf_owner_isolation_edit_and_apply(platform, payload, monkeypatch):
    db, key, alice, bob = platform
    monkeypatch.setattr(suggestions, 'FreehireClient', source_factory(payload, []))
    with Store(db) as store: prepare(store, key, alice)
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        page = web.get('/searches/from-profile')
        def hidden(name): return re.search(r'name="'+name+r'" value="([^"]+)"', page.text)[1]
        fields = {'csrf': csrf, 'intent': hidden('intent'), 'profile_hash': hidden('profile_hash'), 'plan_version': hidden('plan_version')}
        assert web.post('/searches/suggestions', data=fields | {'csrf': 'wrong'}).status_code == 403
        assert web.post('/searches/suggestions', data=fields, headers={'origin': 'https://other.test'}).status_code == 403
        generated = web.post('/searches/suggestions', data=fields)
        assert generated.status_code == 200 and 'Waiting for worker' in generated.text
        with Store(db) as store, fake_client(lambda _: response()) as client:
            ident = store.claim()['id']
            assert execute_run(store, Vault(key), dict(store.db.execute('SELECT * FROM app_runs WHERE id=?', (ident,)).fetchone()), client=client) == 'complete'
        page = web.get('/searches?suggestion='+ident)
        assert 'Use this search' in page.text and '&lt;b&gt;Backend role&lt;/b&gt;' in page.text
        assert 'href="javascript:' not in page.text and '12+' in page.text
        assert web.get('/runs/'+ident, follow_redirects=False).headers['location'] == '/searches?suggestion='+ident
        edited = web.post('/searches/suggestions/'+ident, data={'csrf': csrf, 'action': 'edit'})
        assert 'Preview — review this draft' in edited.text and 'backend engineer' in edited.text
        with Store(db) as store: assert store.settings(alice).searches == saved_searches()
        applied = web.post('/searches/suggestions/'+ident, data={'csrf': csrf, 'action': 'apply'})
        assert applied.status_code == 200 and 'Changes saved' in applied.text
        sign_in(web, 'bob@example.test')
        assert web.get('/searches?suggestion='+ident).status_code == 404
        assert web.post('/searches/suggestions/'+ident, data={'csrf': sign_in(web, 'bob@example.test'), 'action': 'apply'}).status_code == 404


def test_account_erasure_includes_private_suggestions(platform):
    db, key, _, bob = platform
    with Store(db) as store:
        prepare(store, key, bob)
        enqueue(store, bob)
        account_deletion.request(store, bob)
        assert account_deletion.purge_one(store)
        assert not store.db.execute('SELECT 1 FROM search_suggestions WHERE user_id=?', (bob,)).fetchone()
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()


def test_restart_keeps_saved_draft_editable_without_replaying_generation(platform, payload):
    db, key, alice, _ = platform
    with Store(db) as store, fake_client(lambda _: response()) as client:
        prepare(store, key, alice)
        ident = enqueue(store, alice)
        suggestions.execute(store, Vault(key), store.claim(), client=client, source_factory=source_factory(payload, []))
        # Restart recovery can interrupt between saving a valid draft and its last preview.
        with store.db: store.db.execute("UPDATE app_runs SET status='interrupted' WHERE id=?", (ident,))
        with pytest.raises(ValueError, match='not ready'): suggestions.apply(store, alice, ident)
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        page = web.get('/searches?suggestion='+ident)
        assert 'Generated API details' in page.text and 'Use this search' in page.text
        assert 'Search plan JSON' in web.get('/searches/advanced?suggestion='+ident).text
        result = web.post('/searches/suggestions/'+ident, data={'csrf': csrf, 'action': 'edit'})
        assert result.status_code == 200 and 'Preview — review this draft' in result.text
    with Store(db) as store:
        assert store.settings(alice).searches == saved_searches()
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1


def test_suggestion_destinations_preserve_only_valid_local_draft_ids():
    ident = '77c702b2-8f92-4bb5-b45c-11eff1f31993'
    target = '/searches?suggestion='+ident+'#search-suggestions'
    assert destination(target) == target
    assert destination('/searches#search-suggestions') == '/searches#search-suggestions'
    assert destination('/searches?suggestion=https://other.test') == '/'
    assert destination('/searches?suggestion='+ident+'&other=1') == '/'
