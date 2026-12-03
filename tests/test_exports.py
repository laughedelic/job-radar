"""Complete private downloads without exporting frozen settings or credentials."""
import json

import pytest
from fastapi.testclient import TestClient

from job_radar.platform import notes
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.navigation import destination
from test_dashboard import platform, sign_in
from test_workspace_completion import seed_history


@pytest.mark.parametrize('path', ['/exports', '/exports/jobs', '/exports/notes', '/exports/executions'])
def test_export_routes_require_current_authentication(platform, path):
    with TestClient(create_app(*platform[:2])) as client:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['cache-control'] == 'no-store'
        csrf = sign_in(client)
        assert client.get(path).status_code == 200
        client.post('/logout', data={'csrf': csrf})
        assert client.get(path, follow_redirects=False).status_code == 303


def test_export_menu_and_downloads_keep_navigation_and_owner_scope(platform):
    db, key, alice, bob = platform
    with Store(db) as store:
        notes.save(store, alice, 1, 'Owner company note')
        notes.save(store, bob, 1, 'Other company note')
        with store.db:
            orphan = store.db.execute("INSERT INTO companies(source_name,updated_at) VALUES ('Standalone company','today')").lastrowid
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,notes,updated_at) VALUES (?,1,?,'today')", (alice, 'Owner position note'))
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,notes,updated_at) VALUES (?,1,?,'today')", (bob, 'Other position note'))
        notes.save(store, alice, orphan, 'Standalone note')
        own_runs = seed_history(store, alice, 65)
        other_runs = seed_history(store, bob, 2)
        store.save_secret(alice, 'anthropic', 'synthetic-key-not-for-export', Vault(key))
        with store.db:
            store.db.execute("UPDATE app_runs SET settings_json=?,progress_json=?,error='Safe run failure' WHERE id=?", (
                json.dumps({'cv_context': {'text_ciphertext': 'private-snapshot-sentinel'}}),
                json.dumps({'collected': 4, 'evaluated': 3, 'pending': 1}), own_runs[-1]))
            store.db.execute("UPDATE usage_ledger SET charged_usd=0.04 WHERE run_id=?", (own_runs[-1],))
        original = store.settings(alice).model_dump_json()
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        page = client.get('/exports')
        assert page.headers['content-type'].startswith('text/html')
        assert 'data-navigation-group="settings" open' in page.text
        assert 'href="/exports" class="selected" aria-current=page' in page.text
        assert 'window-bar' not in page.text and 'Export workspace' not in page.text
        assert destination('/exports') == '/exports'
        for path in ('/exports/jobs', '/exports/notes', '/exports/executions'):
            assert destination(path, '') == ''  # Downloads never enter private HTML navigation.
        assert client.post('/navigation/context', data={'csrf': csrf, 'destination': '/exports'}).status_code == 200
        assert client.post('/navigation/context', data={'csrf': csrf, 'destination': '/exports/jobs'}).status_code == 400
        jobs = client.get('/exports/jobs?user_id='+bob)
        assert jobs.json()[0]['title'] == 'Senior Backend Engineer'
        assert jobs.json()[0]['description']
        assert 'notes' not in jobs.json()[0]
        assert 'company_notes' not in jobs.json()[0]
        assert 'Owner position note' in client.get('/export').text  # Historical combined format still works.
        exported_notes = client.get('/exports/notes?user_id='+bob)
        data = exported_notes.json()
        assert {n['text'] for n in data['company_notes']} == {'Owner company note', 'Standalone note'}
        assert [n['text'] for n in data['position_notes']] == ['Owner position note']
        runs = client.get('/exports/executions?user_id='+bob)
        assert len(runs.json()) == 65
        assert {r['id'] for r in runs.json()} == set(own_runs)
        assert not any(ident in runs.text for ident in other_runs)
        latest = runs.json()[0]
        assert latest['progress'] == {'collected': 4, 'evaluated': 3, 'pending': 1}
        assert latest['reported_usd'] == .04 and latest['held_usd'] == 0
        assert runs.json()[1]['reported_usd'] == 0 and runs.json()[1]['held_usd'] == .1
        for response, name in [(jobs, 'jobs'), (exported_notes, 'notes'), (runs, 'executions')]:
            assert response.headers['cache-control'] == 'no-store'
            assert response.headers['content-type'].startswith('application/json')
            assert response.headers['content-disposition'] == f'attachment; filename="job-radar-{name}.json"'
            assert 'Other company note' not in response.text and 'Other position note' not in response.text
            for forbidden in ('settings_json', 'text_ciphertext', 'private-snapshot-sentinel', 'synthetic-key-not-for-export'):
                assert forbidden not in response.text
        sign_in(client, 'bob@example.test')
        assert 'Owner company note' not in client.get('/exports/notes').text
        assert len(client.get('/exports/executions').json()) == 2
    with Store(db) as store:
        assert store.settings(alice).model_dump_json() == original
        assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0] == 67
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 67


def test_empty_downloads_are_valid_and_standalone_notes_are_not_lost(platform):
    db, key, alice, _ = platform
    with Store(db) as store, store.db:
        store.db.execute('DELETE FROM user_discoveries WHERE user_id=?', (alice,))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        assert client.get('/exports/jobs').json() == []
        assert client.get('/exports/executions').json() == []
        assert client.get('/exports/notes').json() == {'company_notes': [], 'position_notes': [], 'application_notes': [], 'manual_position_notes': [], 'manual_company_notes': []}


def test_admin_export_cannot_select_other_owners_jobs_or_private_history(platform):
    from job_radar.platform import applications
    db, key, alice, bob = platform
    with Store(db) as store:
        seed = dict(store.db.execute('SELECT * FROM jobs LIMIT 1').fetchone())
        seed.pop('id')
        seed['public_slug'] = 'only-bob-discovered-this'
        seed['title'] = 'Other owner exclusive vacancy'
        private_job, _ = store.upsert(seed, 'S01')
        with store.db:
            store.db.execute("INSERT INTO user_discoveries VALUES (?,?,'fixture')", (bob, private_job))
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,notes,overrides_json,updated_at) VALUES (?,?,'applied','Other owner exclusive position note','{}','today')", (bob, private_job))
        applications.sync_state(store, bob, private_job, 'applied')
        with store.db:
            store.db.execute("UPDATE application_events SET note='Other owner exclusive timeline' WHERE user_id=?", (bob,))
        own_run = seed_history(store, alice, 1)[0]
        foreign_run = seed_history(store, bob, 1)[0]
        # Defend against inconsistent cross-owner attribution as well as valid rows.
        with store.db:
            store.db.execute("INSERT INTO usage_ledger(user_id,run_id,provider,reserved_usd,created_at) VALUES (?,?,'private-poison',99,'today')", (bob, own_run))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)  # Alice is administrator; export still has no target-owner capability.
        for endpoint in ('/export', '/exports/jobs', '/exports/notes', '/exports/executions'):
            response = client.get(endpoint, params={'user_id': bob, 'owner_id': bob, 'job_id': private_job,
                'run_id': foreign_run, 'kind': 'user_secrets', 'q': "' OR 1=1 --"})
            assert response.status_code == 200
            for private in ('only-bob-discovered-this', 'Other owner exclusive vacancy',
                            'Other owner exclusive position note', 'Other owner exclusive timeline', foreign_run, 'private-poison'):
                assert private not in response.text
        assert client.get('/exports/executions').json()[0]['held_usd'] == .1
        assert client.get('/exports/jobs/'+str(private_job)).status_code == 404
        assert client.get('/exports/executions/'+foreign_run).status_code == 404
        sign_in(client, 'bob@example.test')
        own = client.get('/exports/jobs').json()
        assert any(j['public_slug'] == 'only-bob-discovered-this' for j in own)
        assert 'Other owner exclusive timeline' in json.dumps(own)


def test_per_run_debug_export_is_owner_scoped_and_omits_secrets(platform):
    db, key, alice, bob = platform
    with Store(db) as store:
        own_run = seed_history(store, alice, 1)[0]
        foreign_run = seed_history(store, bob, 1)[0]
        with store.db:
            store.db.execute("INSERT INTO usage_ledger(user_id,run_id,provider,reserved_usd,created_at) VALUES (?,?,'foreign-provider',99,'today')", (bob, own_run))
    with TestClient(create_app(db, key)) as client:
        assert client.get(f'/runs/{own_run}/export', follow_redirects=False).status_code == 303
        sign_in(client)
        detail = client.get(f'/runs/{own_run}')
        assert detail.status_code == 200
        assert f'href="/runs/{own_run}/export"' in detail.text and 'Download run JSON' in detail.text
        exported = client.get(f'/runs/{own_run}/export')
        assert exported.status_code == 200
        assert f'attachment; filename="job-radar-run-{own_run[:12]}.json"' == exported.headers['content-disposition']
        body = exported.json()
        assert body['run']['id'] == own_run
        assert 'settings_json' not in body['run']
        assert 'foreign-provider' not in exported.text
        assert set(body) == {'run', 'collection', 'provider_diagnostics', 'usage', 'results', 'deliveries'}
        assert len(body['usage']) == 1 and body['run']['held_usd'] == .1
        assert client.get(f'/runs/{foreign_run}/export').status_code == 404

