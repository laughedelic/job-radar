"""Offline credential classification, failure delivery and rolling email suppression."""
import asyncio
import json
import time

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import connections, email_digests, mail, run_alerts
from job_radar.platform.notifications import notify
from job_radar.platform.run_execution import execute_run
from job_radar.platform.security import Vault, PASSWORDS, password_hash, password_matches
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from test_email_digests import config
from anthropic_fakes import client as fake_client, error, kind, message, reply


SECRET = 'synthetic-private-anthropic-token'
ERROR_TYPES = {400: 'invalid_request_error', 401: 'authentication_error', 402: 'billing_error', 403: 'permission_error',
               404: 'not_found_error', 429: 'rate_limit_error', 500: 'api_error', 529: 'overloaded_error'}


def setup(store, key, owner, *, email=True, telegram=True):
    settings = store.settings(owner)
    settings.screening = 'llm'
    settings.run_budget = 1
    settings.email_enabled, settings.telegram_enabled = email, telegram
    settings.telegram_chat = '123456'
    store.save_settings(owner, settings)
    store.save_secret(owner, 'anthropic', SECRET, Vault(key))
    store.save_secret(owner, 'telegram', 'synthetic-bot-token', Vault(key))
    with store.transaction():
        store.db.execute("UPDATE users SET email_verified_at='verified' WHERE id=?", (owner,))
    return settings


def fail_run(store, key, owner, *, status=402, error_type=None, error_code=None, headers=None, mode='evaluate', telegram_status=200):
    # A new profile revision represents fresh authorized work, keeping the
    # persistent retry barrier for the previous failed context intact.
    settings = store.settings(owner)
    count = store.db.execute('SELECT count(*) FROM app_runs WHERE user_id=?',(owner,)).fetchone()[0]
    settings.filtering_notes = f'Synthetic review context revision {count}'
    store.save_settings(owner, settings)
    identity = store.enqueue(owner, mode)
    ai_calls, telegram_calls = [], []
    def ai(request):
        ai_calls.append(request)
        return error(status, error_type or ERROR_TYPES.get(status, 'api_error'), error_code=error_code, headers=headers, text=SECRET)
    def telegram(request):
        telegram_calls.append(json.loads(request.content))
        return httpx.Response(telegram_status, json={'ok': telegram_status==200, 'result': {'message_id': len(telegram_calls)+1}})
    with fake_client(ai) as client, httpx.Client(transport=httpx.MockTransport(telegram)) as bot:
        run = store.claim()
        result = execute_run(store, Vault(key), run, client=client, telegram_client=bot)
        assert result in {'partial', 'failed'}
        return identity, ai_calls, telegram_calls


@pytest.mark.parametrize('status,error_code,expected,emails,expected_calls', [
    (401, None, 'anthropic_invalid', True, 1),
    (402, None, 'anthropic_credit', True, 1),
    (403, None, 'anthropic_forbidden', True, 1),
    (429, 'enforced_spend_limit_reached', 'anthropic_limit', True, 1),
    (529, None, 'anthropic_overloaded', False, 1),
    (500, None, 'provider_error', True, 1),
])
def test_paid_failures_are_actionable_private_and_do_not_repeat_requests(platform, monkeypatch, status, error_code, expected, emails, expected_calls):
    from job_radar.platform import evaluation
    monkeypatch.setattr(evaluation, 'sleep', lambda _: None)
    db, key, alice, bob = platform
    with Store(db) as store:
        setup(store, key, alice)
        identity, calls, telegram = fail_run(store, key, alice, status=status, error_code=error_code)
        assert len(calls) == expected_calls and len(telegram) == 1
        row = store.db.execute('SELECT * FROM app_runs WHERE id=?', (identity,)).fetchone()
        assert json.loads(row['progress_json'])['failure_code'] == expected
        assert run_alerts.message(expected) in row['error']
        text = telegram[0]['text']
        assert run_alerts.message(expected) in text and SECRET not in text
        outbox_row = store.db.execute('SELECT * FROM email_deliveries').fetchone()
        if emails:
            outbox = dict(outbox_row)
            assert outbox['failure_code'] == expected and outbox['user_id'] == alice
            assert not json.loads(outbox['payload_json'])['jobs']
            assert SECRET not in outbox['payload_json'] and SECRET not in row['error']
        else:
            assert outbox_row is None
        assert not store.db.execute('SELECT 1 FROM email_deliveries WHERE user_id=?', (bob,)).fetchone()
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1
        # Re-entering notification presentation never replays a sent run event.
        settings=store.settings(alice)
        with httpx.Client(transport=httpx.MockTransport(lambda _:pytest.fail('Duplicate Telegram'))) as bot:
            notify(store, Vault(key), alice, identity, settings, json.loads(row['progress_json']), row['status'], bot)
        with store.transaction():
            email_digests.enqueue(store, alice, identity, settings, json.loads(row['progress_json']), row['status'])
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0] == (1 if emails else 0)


def test_rolling_email_cap_survives_restarts_uncertainty_and_new_cases(platform, config, monkeypatch):
    db,key,alice,bob=platform
    base=time.time()
    with Store(db) as store:
        setup(store,key,alice)
        first,_,telegram=fail_run(store,key,alice)
        assert len(telegram)==1
        second,_,telegram=fail_run(store,key,alice,status=401)
        assert len(telegram)==1
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0]==1
        assert email_digests.process_one(store,config,lambda *_:('uncertain','acceptance_unknown'))
    with Store(db) as store:
        email_digests.recover(store)
        row=dict(store.db.execute('SELECT * FROM email_deliveries').fetchone())
        attempted=row['alert_attempted_at']
        assert attempted>=base
        with pytest.raises(ValueError,match='once every seven days'):
            email_digests.retry(store,alice,row['id'],'uncertain',True)
        monkeypatch.setattr(email_digests.time,'time',lambda:attempted+email_digests.FAILURE_INTERVAL-1)
        fail_run(store,key,alice)
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0]==1
        assert not email_digests.process_one(store,config,lambda *_:pytest.fail('Uncertain replay'))
        monkeypatch.setattr(email_digests.time,'time',lambda:attempted+email_digests.FAILURE_INTERVAL)
        last,_,_=fail_run(store,key,alice,status=401)
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0]==2
        # The cap is per owner, independent of cause, credential replacement and recipient.
        setup(store,key,bob,telegram=False)
        fail_run(store,key,bob)
        assert store.db.execute('SELECT count(*) FROM email_deliveries WHERE user_id=?',(bob,)).fetchone()[0]==1


@pytest.mark.parametrize('change', ['off','optout','disabled','unverified','address'])
def test_failure_outbox_rechecks_consent_and_admission(platform, config, change):
    db,key,alice,_=platform
    with Store(db) as store:
        setup(store,key,alice)
        fail_run(store,key,alice)
        with store.transaction():
            if change=='off':
                settings=store.settings(alice);settings.email_enabled=False;store.save_settings(alice,settings)
            elif change=='optout':store.db.execute("INSERT INTO email_opt_outs VALUES (?,'alice@example.test','now')",(alice,))
            elif change=='disabled':store.db.execute('UPDATE users SET active=0 WHERE id=?',(alice,))
            elif change=='unverified':store.db.execute('UPDATE users SET email_verified_at=NULL WHERE id=?',(alice,))
            else:store.db.execute("UPDATE users SET email='changed@example.test' WHERE id=?",(alice,))
        assert email_digests.process_one(store,config,lambda *_:pytest.fail('Ineligible send'))
        assert store.db.execute('SELECT status FROM email_deliveries').fetchone()[0]=='cancelled'


def test_telegram_rejection_still_produces_email_and_owner_only_web_notice(platform, config):
    db,key,alice,bob=platform
    with Store(db) as store:
        setup(store,key,alice)
        identity,_,telegram=fail_run(store,key,alice,telegram_status=401)
        assert len(telegram)==1
        assert store.db.execute('SELECT status FROM deliveries').fetchone()[0]=='failed'
        sent=[]
        assert email_digests.process_one(store,config,lambda _,row:sent.append(row) or ('sent',None))
        subject,plain,html=email_digests.content(sent[0]['payload'],config.origin,'https://jobs.example.test/unsubscribe')
        assert 'attention' in subject and 'cannot fund' in plain and '/connections?section=keys' in html
        assert 'unsubscribe' in html.lower()
        assert SECRET not in plain+html
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        overview=client.get('/overview')
        assert overview.status_code==200 and 'Your last run needs attention' in overview.text
        assert identity in overview.text and 'cannot fund' in overview.text
        keys=client.get('/connections').text
        assert 'Insufficient credit' in keys and 'separate Claude API key' in keys
        assert 'monthly spend limit' in keys and 'set the workspace limit in the Claude Console too' in keys
        sign_in(client,'bob@example.test')
        assert identity not in client.get('/overview').text
        assert 'Your last run needs attention' not in client.get('/overview').text
        # Starting a newer active run or cancelling/completing a newer run clears the stale Overview alert.
        sign_in(client)
        with Store(db) as store:
            active_id = store.enqueue(alice, 'evaluate')
        assert 'Your last run needs attention' not in client.get('/overview').text
        with Store(db) as store, store.transaction():
            store.db.execute("UPDATE app_runs SET status='cancelled',ended_at='2099-01-01T00:00:00Z' WHERE id=?", (active_id,))
        assert 'Your last run needs attention' not in client.get('/overview').text


@pytest.mark.parametrize('response,expected', [
    (lambda: httpx2.Response(200,json={'data':[],'has_more':False,'first_id':None,'last_id':None}),'valid'),
    (lambda: error(401,'authentication_error',text=SECRET),'invalid'),
    (lambda: error(402,'billing_error',text=SECRET),'insufficient_funds'),
    (lambda: error(403,'permission_error',text=SECRET),'blocked'),
    (lambda: error(429,'rate_limit_error',error_code='enforced_spend_limit_reached',text=SECRET),'budget_exhausted'),
    (lambda: error(429,'rate_limit_error',text=SECRET),'unavailable'),
    (lambda: error(500,'api_error',text=SECRET),'unavailable'),
    (lambda: httpx2.Response(200,content=b'not json'),'unavailable'),
])
def test_metadata_checks_reveal_only_fixed_status_without_generation(response,expected):
    calls=[]
    def transport(request):
        calls.append(request)
        assert request.method=='GET' and request.url.path=='/v1/models'
        return response()
    result=asyncio.run(connections.check('anthropic',SECRET,httpx2.MockTransport(transport)))
    assert result=={'status':expected} and len(calls)==1


def test_key_replacement_during_request_cannot_poison_new_key_status(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        setup(store,key,alice,email=False,telegram=False)
        original=store.secret_status(alice)['anthropic']
        store.save_secret(alice,'anthropic','new-synthetic-key',Vault(key))
        connections.record_failure(store,alice,original,'anthropic_invalid')
        assert not store.db.execute('SELECT 1 FROM connection_checks').fetchone()


def test_salt_is_random_and_vault_is_authenticated_and_owner_bound(tmp_path):
    first,second=password_hash('long-synthetic-password'),password_hash('long-synthetic-password')
    assert first.startswith('$argon2id$') and first!=second and PASSWORDS.salt_len==16
    assert password_matches(first,'long-synthetic-password')
    vault=Vault(tmp_path/'key')
    ciphertext=vault.encrypt('alice','anthropic',SECRET)
    assert SECRET not in ciphertext and vault.decrypt('alice','anthropic',ciphertext)==SECRET
    for owner,kind in [('bob','anthropic'),('alice','telegram')]:
        with pytest.raises(ValueError):vault.decrypt(owner,kind,ciphertext)


def test_pipeline_failure_each_run_but_failure_email_only_weekly(platform, monkeypatch):
    from job_radar.platform import discovery
    db,key,alice,_=platform
    monkeypatch.setattr(discovery,'collect',lambda *args,**kwargs:[])
    with Store(db) as store:
        setup(store,key,alice)
        for _ in range(3):
            identity,calls,telegram=fail_run(store,key,alice,mode='pipeline')
            assert len(calls)==len(telegram)==1
            assert telegram[0]['reply_markup']['inline_keyboard'][0][0]['url'].endswith('/overview')
        assert store.db.execute('SELECT count(*) FROM deliveries').fetchone()[0]==3
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0]==1


def test_expected_application_budget_stop_does_not_create_failure_email(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        settings=setup(store,key,alice,telegram=False)
        settings.run_budget=0;store.save_settings(alice,settings)
        identity,_,_=fail_run(store,key,alice)
        run=store.db.execute('SELECT progress_json FROM app_runs WHERE id=?',(identity,)).fetchone()
        assert json.loads(run[0])['failure_code'] == 'budget_reached'
        assert not store.db.execute('SELECT 1 FROM email_deliveries').fetchone()


def test_cancelled_owner_has_no_failure_alert(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        setup(store,key,alice)
        identity=store.enqueue(alice,'evaluate');run=store.claim()
        with store.transaction():store.db.execute("UPDATE app_runs SET status='cancel_requested' WHERE id=?",(identity,))
        assert execute_run(store,Vault(key),run)=='cancelled'
        assert not store.db.execute('SELECT 1 FROM email_deliveries').fetchone()
        assert not store.db.execute('SELECT 1 FROM deliveries').fetchone()


@pytest.mark.parametrize('status,expected',[(401,'telegram_invalid'),(403,'telegram_forbidden')])
def test_telegram_token_or_chat_failure_is_actionable_without_matches(platform,status,expected):
    db,key,alice,_=platform
    with Store(db) as store:
        setup(store,key,alice)
        identity=store.enqueue(alice,'notify')
        with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(status,json={'ok':False,'error_code':status}))) as bot:
            assert execute_run(store,Vault(key),store.claim(),telegram_client=bot)=='partial'
        row=store.db.execute('SELECT error,progress_json FROM app_runs WHERE id=?',(identity,)).fetchone()
        assert json.loads(row['progress_json'])['failure_code']==expected
        assert run_alerts.message(expected) in row['error']
        outbox=store.db.execute('SELECT failure_code,payload_json FROM email_deliveries').fetchone()
        assert outbox['failure_code']==expected and not json.loads(outbox['payload_json'])['jobs']
        saved=store.db.execute("SELECT status FROM connection_checks WHERE user_id=? AND kind='telegram'",(alice,)).fetchone()
        assert (saved[0] if saved else None)==('invalid' if status==401 else None)


def test_forward_migration_keeps_existing_mail_and_does_not_enqueue_alerts(platform):
    db,key,alice,_=platform
    payload='{"legacy":"synthetic historical payload"}'
    with Store(db) as store:
        identity=store.enqueue(alice,'evaluate')
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(identity,))
            store.db.execute("INSERT INTO email_deliveries (id,user_id,run_id,recipient,payload_json,status,created_at,updated_at) VALUES ('historical',?,?, 'alice@example.test',?,'sent','before','before')",(alice,identity,payload))
            store.db.execute('DROP INDEX email_failure_window')
            store.db.execute('ALTER TABLE email_deliveries DROP COLUMN failure_code')
            store.db.execute('ALTER TABLE email_deliveries DROP COLUMN alert_attempted_at')
            store.db.execute("DELETE FROM schema_migrations WHERE version='004_run_failure_alerts.sql'")
    with Store(db) as store:
        row=store.db.execute('SELECT * FROM email_deliveries').fetchone()
        assert row['payload_json']==payload and row['status']=='sent'
        assert row['failure_code'] is None and row['alert_attempted_at'] is None
        assert store.db.execute('SELECT count(*) FROM email_deliveries').fetchone()[0]==1
        assert not store.settings(alice).email_enabled


@pytest.mark.parametrize('status,expected', [(401, 'anthropic_invalid'), (402, 'anthropic_credit'), (403, 'anthropic_forbidden')])
def test_default_jev_stage_failures_trigger_alerts_without_retry(platform, status, expected):
    db, key, alice, bob = platform
    with Store(db) as store:
        settings = setup(store, key, alice)
        settings.screening = 'jev'
        store.save_settings(alice, settings)
        identity, calls, telegram = fail_run(store, key, alice, status=status)
        assert len(calls) == 1 and kind(calls[0]) == 'screening'
        assert len(telegram) == 1 and run_alerts.message(expected) in telegram[0]['text']
        row = store.db.execute('SELECT * FROM app_runs WHERE id=?', (identity,)).fetchone()
        assert json.loads(row['progress_json'])['failure_code'] == expected
        outbox = dict(store.db.execute('SELECT * FROM email_deliveries').fetchone())
        assert outbox['failure_code'] == expected and outbox['user_id'] == alice
        assert SECRET not in outbox['payload_json'] and SECRET not in telegram[0]['text']
        assert not store.db.execute('SELECT 1 FROM email_deliveries WHERE user_id=?', (bob,)).fetchone()


def test_short_rate_limit_retries_once_and_recovers_without_failure_email(platform, monkeypatch):
    from job_radar.platform import evaluation
    waits = []
    monkeypatch.setattr(evaluation, 'sleep', waits.append)
    db, key, alice, _ = platform
    with Store(db) as store:
        setup(store, key, alice, telegram=False)
        store.enqueue(alice, 'evaluate')
        calls = []
        def ai(request):
            calls.append(request)
            if len(calls) == 1:
                return error(429, 'rate_limit_error', headers={'Retry-After': '4'}, text=SECRET)
            return reply(request)
        with fake_client(ai) as client:
            status = execute_run(store, Vault(key), store.claim(), client=client)
        assert status == 'complete' and len(calls) == 2 and waits == [4]
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1
        assert store.db.execute('SELECT charged_usd FROM usage_ledger').fetchone()[0] == pytest.approx(.0002)
        assert not store.db.execute("SELECT 1 FROM connection_checks WHERE user_id=? AND kind='anthropic'", (alice,)).fetchone()
        outbox = store.db.execute('SELECT failure_code FROM email_deliveries WHERE user_id=?', (alice,)).fetchall()
        assert all(row['failure_code'] is None for row in outbox)


def test_spend_limit_never_retries_and_records_safe_diagnostics(platform, monkeypatch):
    from job_radar.platform import evaluation
    monkeypatch.setattr(evaluation, 'sleep', lambda _: pytest.fail('A spend limit is not a transient rate limit'))
    db, key, alice, _ = platform
    with Store(db) as store:
        setup(store, key, alice, telegram=False)
        identity, calls, _ = fail_run(store, key, alice, status=429, error_code='enforced_spend_limit_reached', headers={'Retry-After': '7'})
        assert len(calls) == 1
        diag = json.loads(store.db.execute('SELECT diagnostics_json FROM usage_ledger WHERE run_id=?', (identity,)).fetchone()[0])
        assert diag['http_status'] == 429 and diag['error_type'] == 'rate_limit_error'
        assert diag['error_code'] == 'enforced_spend_limit_reached' and diag['retry_after_seconds'] == 7
        assert store.db.execute("SELECT status FROM connection_checks WHERE user_id=? AND kind='anthropic'", (alice,)).fetchone()[0] == 'budget_exhausted'
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        detail = client.get('/runs/' + identity).text
        assert 'Rate limit' in detail and 'Workspace spend limit reached' in detail and SECRET not in detail


def test_unknown_error_metadata_maps_safely_and_does_not_poison_key(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        setup(store, key, alice, telegram=False)
        identity, calls, _ = fail_run(store, key, alice, status=418, error_type=SECRET, error_code=SECRET)
        assert len(calls) == 1
        row = store.db.execute('SELECT progress_json, error FROM app_runs WHERE id=?', (identity,)).fetchone()
        assert json.loads(row['progress_json'])['failure_code'] == 'provider_error'
        assert SECRET not in row['error']
        diag_raw = store.db.execute('SELECT diagnostics_json FROM usage_ledger WHERE run_id=?', (identity,)).fetchone()[0]
        assert SECRET not in diag_raw
        diag = json.loads(diag_raw)
        assert diag['error_type'] == 'other' and diag['error_code'] == 'other'
        assert not store.db.execute("SELECT 1 FROM connection_checks WHERE user_id=? AND kind='anthropic'", (alice,)).fetchone()


def test_overview_failure_alert_can_be_dismissed_per_run_and_reappears_on_newer_failure(platform):
    db, key, alice, bob = platform
    with Store(db) as store:
        setup(store, key, alice, telegram=False)
        first_run, _, _ = fail_run(store, key, alice)
    with TestClient(create_app(db, key)) as client:
        # Bob cannot dismiss Alice's run alert.
        bob_csrf = sign_in(client, 'bob@example.test')
        assert client.post('/overview/dismiss-alert', data={'csrf': bob_csrf, 'run_id': first_run}).status_code == 404
        # Alice sees the banner with a Dismiss button, dismisses it, and it stays gone.
        csrf = sign_in(client)
        overview = client.get('/overview')
        assert 'Your last run needs attention' in overview.text
        assert '/overview/dismiss-alert' in overview.text and 'Dismiss' in overview.text
        dismiss = client.post('/overview/dismiss-alert', data={'csrf': csrf, 'run_id': first_run}, follow_redirects=False)
        assert dismiss.status_code == 303 and dismiss.headers['location'] == '/overview'
        assert 'Your last run needs attention' not in client.get('/overview').text
        # Run history remains intact.
        assert first_run in client.get('/runs').text
    # A newer failed run re-triggers the Overview alert.
    with Store(db) as store:
        from job_radar.platform import discovery, scheduling
        s = store.settings(alice)
        s.target_roles = 'Backend engineer'
        s.searches = discovery.preset('custom', 'DE')
        store.save_settings(alice, s)
        with store.transaction():
            store.initialize_search(alice, source='manual', label='')
            store.db.execute("INSERT INTO workspace_state(user_id,setup_complete) VALUES (?,1) ON CONFLICT(user_id) DO UPDATE SET setup_complete=1", (alice,))
            store.db.execute("DELETE FROM connection_checks WHERE user_id=?", (alice,))
        scheduling.save(store, alice, False, 1)
        second_run, _, _ = fail_run(store, key, alice, status=529)
        assert second_run != first_run
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        overview = client.get('/overview')
        assert 'Your last run needs attention' in overview.text and second_run in overview.text
        # Pipeline card links "Needs attention" directly to latest failed run and omits duplicate "Review run →" action.
        import re
        pipeline_card = re.search(r'data-pipeline-summary.*?</section>', overview.text, re.S)[0]
        assert f'href="/runs/{second_run}">Needs attention</a>' in pipeline_card
        assert 'Review run' not in pipeline_card
        # Budget card shows percentage in header (green <75%, orange 75-89%, red >=90%).
        assert 'data-budget-percent>0%</span>' in overview.text
        # Runs table has separate Queued and Started columns and plain-aligned run links.
        runs_html = client.get('/runs?view=runs').text
        assert '<th>Queued</th><th>Started</th><th>Run</th>' in runs_html
        assert 'class="run-task-link"' in runs_html
    # Test Budget percentage colors at 75% (orange/review) and 92% (red/negative), plus Running + disabled Run pipeline button.
    with Store(db) as store, store.transaction():
        s = store.settings(alice)
        s.monthly_budget = 10.0
        store.save_settings(alice, s)
        month = time.strftime('%Y-%m', time.gmtime())
        store.db.execute("INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,charged_usd,status,created_at) VALUES (?,?,?,0,7.5,'complete',?)", (alice, second_run, 'anthropic:test', f'{month}-15T10:00:00Z'))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        html75 = client.get('/overview').text
        assert 'class="tag tone-review" data-budget-percent>75%</span>' in html75
    with Store(db) as store, store.transaction():
        month = time.strftime('%Y-%m', time.gmtime())
        store.db.execute("INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,charged_usd,status,created_at) VALUES (?,?,?,0,1.7,'complete',?)", (alice, second_run, 'anthropic:test', f'{month}-16T10:00:00Z'))
        active_id = store.enqueue(alice, 'pipeline')
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        html92 = client.get('/overview').text
        assert 'class="tag tone-negative" data-budget-percent>92%</span>' in html92
        assert 'data-overview-running>Queued</span>' in html92
        assert f'href="/runs/{active_id}">View run' in html92
        assert '>Cancel run</button>' in html92
        assert 'Run pipeline' not in html92
    with Store(db) as store, store.transaction():
        store.db.execute("UPDATE app_runs SET status='running' WHERE id=?", (active_id,))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        html_running = client.get('/overview').text
        assert 'data-overview-running>Running</span>' in html_running
        assert '>Cancel run</button>' in html_running
        assert 'Run pipeline' not in html_running
    with Store(db) as store, store.transaction():
        store.db.execute("UPDATE app_runs SET status='cancel_requested' WHERE id=?", (active_id,))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        html_cancelling = client.get('/overview').text
        assert 'class="overview-run-status tone-notice" data-overview-running>Cancelling…</span>' in html_cancelling
        assert f'href="/runs/{active_id}">View run' in html_cancelling
        assert 'Cancel run' not in html_cancelling
        assert 'Run pipeline' not in html_cancelling


def test_failure_email_and_alert_actions_use_current_connector_routes():
    from job_radar.platform import email_digests, run_alerts
    assert run_alerts.action('anthropic_invalid') == {'href': '/connections?section=keys', 'label': 'Connectors'}
    assert run_alerts.action('telegram_invalid') == {'href': '/connections?section=notifications#telegram-custom', 'label': 'Notifications'}
    base = {
        'run_id': '00000000-0000-0000-0000-000000000001',
        'status': 'partial',
        'created_at': '2026-12-02T08:00:00+00:00',
        'progress': {},
        'jobs': [],
    }
    _, tg_plain, tg_html = email_digests.content(base | {'failure_code': 'telegram_invalid'}, 'https://jobs.example.test')
    assert 'https://jobs.example.test/connections?section=notifications#telegram-custom' in tg_plain
    assert 'Review Notifications →' in tg_html
    _, cv_plain, cv_html = email_digests.content(base | {'failure_code': 'cv_error'}, 'https://jobs.example.test')
    assert 'https://jobs.example.test/preferences/cv' in cv_plain
    assert 'Review Your CV →' in cv_html
    assert 'Review Connections' not in tg_html and 'Review Connections' not in cv_html
