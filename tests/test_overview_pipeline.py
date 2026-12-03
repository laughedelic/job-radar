"""Overview readiness describes the owner configuration, independent of worker health."""
import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from job_radar.platform import scheduling
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.storage.repository import now
from job_radar.web.app import create_app
from job_radar.web.setup import configuration_checklist
from test_dashboard import empty_platform, platform, sign_in
from test_scheduling_and_unsubscribe import ready


def pipeline_panel(html):
    return re.search(r'<section[^>]*data-pipeline-summary[^>]*>(.*?)</section>', html, re.S)[1]


def budget_panel(html):
    return re.search(r'<section[^>]*data-budget-summary>(.*?)</section>', html, re.S)[1]


def test_online_worker_does_not_imply_owner_setup_or_provider_readiness(empty_platform):
    db, key, alice, bob = empty_platform
    with Store(db) as store:
        with store.db:
            store.db.execute("INSERT INTO worker_state VALUES (1,?)", (time.time(),))
        store.save_secret(bob, 'anthropic', 'bob-private-key', Vault(key))
        scheduling.save(store, bob, True, 1)
        before = store.settings(alice).model_dump_json()
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        for _ in range(2):
            page = client.get('/overview')
            panel = pipeline_panel(page.text)
            budget = budget_panel(page.text)
            assert '<h2 id="pipeline-heading">Pipeline</h2>' in panel
            assert '<h3>Latest runs</h3>' in panel and 'No runs yet.' in panel
            assert 'Pipeline &amp; budget' not in page.text
            assert 'data-pipeline-state="setup"' in panel and 'tone-notice' in panel
            assert '6 settings left.' in panel and 'Finish setup' in panel
            assert 'href="#overview-configuration-heading"' in panel
            assert '<h2 id="budget-heading">Budget</h2>' in budget
            assert 'This month <strong>$0.000</strong> / $20.00' in budget
            assert 'href="/budget"' in budget and 'href="/runs?view=usage"' in budget
            assert client.get('/connections?section=schedule', follow_redirects=False).headers['location'] == '/schedule'
            assert client.get('/connections?section=queue', follow_redirects=False).headers['location'] == '/evaluation'
            assert client.get('/connections?section=ai', follow_redirects=False).headers['location'] == '/evaluation?section=ai'
            budget_page = client.get('/budget').text
            assert '<h1>Budget.</h1>' in budget_page and 'This month <strong>$0.000</strong> / $20.00' in budget_page
            assert '<h1>Schedule.</h1>' in client.get('/schedule').text
            assert '<h1>Collection.</h1>' in client.get('/evaluation').text
            assert '<h1>AI evaluation.</h1>' in client.get('/evaluation?section=ai').text
            assert '<h1>Connectors.</h1>' in client.get('/connections').text
            assert 'Worker online' not in page.text and 'Worker offline' not in page.text
            assert 'bob-private-key' not in page.text
            assert 'Run pipeline' not in page.text
        assert 'Worker online' in client.get('/admin?view=operations').text
        sign_in(client, 'bob@example.test')
        assert client.get('/admin?view=operations').status_code == 403
    with Store(db) as store:
        assert store.settings(alice).model_dump_json() == before
        assert not scheduling.get(store, alice)['mode_selected']
        for table in ('app_runs', 'usage_ledger', 'deliveries', 'email_deliveries', 'connection_checks'):
            assert not store.db.execute('SELECT 1 FROM ' + table).fetchone()


@pytest.mark.parametrize('scenario,state,label', [
    ('manual', 'manual', 'Manual runs only'),
    ('automatic', 'automatic', 'Every 2 hours'),
    ('paused', 'paused', 'Automatic runs paused'),
    ('first', 'first', 'First run pending'),
    ('running', 'running', 'Run in progress'),
    ('failure', 'attention', 'Needs attention'),
    ('waiting', 'waiting', 'Automatic runs waiting'),
    ('incomplete', 'setup', 'Setup incomplete'),
    ('incomplete_paused', 'setup', 'Setup incomplete'),
])
def test_pipeline_states_follow_saved_choice_holds_and_owner_runs(platform, scenario, state, label):
    db, key, alice, bob = platform
    run_id = None
    with Store(db) as store:
        settings = ready(store, alice)
        scheduling.save(store, alice, scenario != 'manual', 2, unit='hours', start_when_ready=scenario == 'first')
        if scenario in ('paused', 'incomplete_paused'):
            with store.db:
                store.db.execute('UPDATE pipeline_schedules SET admin_paused=1,next_run_at=NULL WHERE user_id=?', (alice,))
        if scenario.startswith('incomplete'):
            settings.run_budget = 0
            settings.summaries = True
            store.save_settings(alice, settings)
        if scenario in ('running', 'failure'):
            run_id = store.enqueue(alice, 'pipeline')
            if scenario == 'failure':
                with store.db:
                    store.db.execute("UPDATE app_runs SET status='failed',ended_at=?,progress_json=? WHERE id=?", (now(), json.dumps({'failure_code': 'anthropic_invalid'}), run_id))
        if scenario == 'waiting':
            with store.db:
                store.db.execute("UPDATE pipeline_schedules SET blocked_reason='settings' WHERE user_id=?", (alice,))
        # Another owner's active run must not change this account's status or links.
        other = store.enqueue(bob, 'evaluate')
        before = dict(store.db.execute('SELECT * FROM pipeline_schedules WHERE user_id=?', (alice,)).fetchone())
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        page = client.get('/overview')
        panel = pipeline_panel(page.text)
        assert f'data-pipeline-state="{state}"' in panel and label in panel
        assert 'Worker ' not in panel and other not in panel
        if state in ('manual', 'automatic', 'paused', 'first', 'running'):
            assert 'tone-neutral' in panel and 'tone-positive' not in panel
        if state == 'attention':
            assert 'tone-negative' in panel and f'href="/runs/{run_id}"' in panel
        if state == 'running':
            assert f'href="/runs/{run_id}"' in panel
        if state == 'automatic':
            assert 'Next run ' in panel
        if scenario == 'incomplete':
            assert 'Automatic · waiting for setup.' in panel
        if scenario == 'incomplete_paused':
            assert 'Automatic runs paused by administrator.' in panel
            assert 'Automatic · waiting for setup.' not in panel
    with Store(db) as store:
        assert dict(store.db.execute('SELECT * FROM pipeline_schedules WHERE user_id=?', (alice,)).fetchone()) == before


def test_saved_key_is_not_claimed_checked_until_its_current_revision_has_a_valid_check(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        store.save_secret(alice, 'anthropic', 'synthetic-key', Vault(key))
        settings = store.settings(alice)
        def key_state():
            checklist = configuration_checklist(store, alice, settings)
            return next(row['state'] for group in checklist['groups'] for row in group['rows'] if row['id'] == 'anthropic')
        assert key_state() == 'Saved · not verified'
        revision = store.secret_status(alice)['anthropic']
        with store.db:
            store.db.execute("INSERT INTO connection_checks VALUES (?,'anthropic',?,'valid',?)", (alice, revision, now()))
        assert key_state() == 'Checked'
        with store.db:
            store.db.execute("UPDATE user_secrets SET updated_at='new-key-revision' WHERE user_id=? AND kind='anthropic'", (alice,))
        assert key_state() == 'Saved · not verified'
