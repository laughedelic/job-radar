"""Run explanations remain accurate, actionable, private and read-only."""
import json
from datetime import UTC, datetime, timedelta
from html import escape

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import run_alerts, run_information
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.platform.telegram import digest_messages
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from test_failure_isolation import prepare, perform, malformed
from anthropic_fakes import client as fake_client, reply


def test_budget_stop_overrides_earlier_assessment_failure_everywhere(platform, payload):
    db, key, owner, _ = platform
    with Store(db) as store:
        prepare(store, Vault(key), owner, payload)
        def provider(request):
            settings = store.settings(owner)
            settings.run_budget = 0
            store.save_settings(owner, settings)
            return malformed(request, 'schema')
        with fake_client(provider) as client:
            _, run, progress, _ = perform(store, Vault(key), owner, client)
        assert progress['failure_code'] == 'budget_reached'
        assert not run_alerts.should_email(progress['failure_code'])
        # Older snapshots may still carry the earlier posting failure code.
        progress['failure_code'] = 'assessment_error'
        with store.transaction():
            store.db.execute('UPDATE app_runs SET progress_json=? WHERE id=?', (json.dumps(progress), run['id']))
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        overview = web.get('/overview')
        assert overview.context['failure_alert']['message'] == run_alerts.message('budget_reached')
        assert overview.context['failure_alert']['action']['href'] == '/budget'
        assert 'budget reached' in web.get('/runs/'+run['id']).text
    messages = digest_messages([], url='https://example.test/runs/'+run['id'], status='partial',
                              progress=progress, mode='pipeline', created_at=run['created_at'])
    assert escape(run_alerts.message('budget_reached')) in messages[0]['text']


def test_historical_run_uses_current_retry_state_without_rewriting_snapshot(platform, payload):
    db, key, owner, other = platform
    with Store(db) as store, fake_client(lambda r: malformed(r, 'schema')) as client:
        prepare(store, Vault(key), owner, payload, count=1)
        _, first, _, _ = perform(store, Vault(key), owner, client)
        with store.transaction():
            store.db.execute('UPDATE ai_attempts SET created_at=?', ((datetime.now(UTC)-timedelta(hours=2)).isoformat(),))
        perform(store, Vault(key), owner, client)
        original = store.run_results(owner, first['id'])
        assert original[0]['queue']['recovery']['label'] == 'Cooling down'
        charge_count = store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0]
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        page = web.get('/runs/'+first['id'])
        assert page.context['assessment_events'][0]['current']['label'] == 'Needs attention'
        assert 'Current status:' in page.text and 'Automatic attempts exhausted' in page.text
        assert 'Eligible after' not in page.text
        sign_in(web, 'bob@example.test')
        assert web.get('/runs/'+first['id']).status_code == 404
    with Store(db) as store:
        assert store.run_results(owner, first['id']) == original
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == charge_count
        assert store.run_results(other, first['id']) == []


def test_issue_summary_links_to_failed_posting_beyond_first_page(platform, payload):
    db, key, owner, _ = platform
    calls = []
    def provider(request):
        calls.append(request)
        return malformed(request, 'refusal') if len(calls) == 1 else reply(request)
    with Store(db) as store, fake_client(provider) as client:
        prepare(store, Vault(key), owner, payload, count=25)
        _, run, _, results = perform(store, Vault(key), owner, client)
        failed = next(j for j in results if j.get('error'))
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        page = web.get('/runs/'+run['id'])
        assert not any(j.get('error') for j in page.context['results'])
        assert '24 assessed successfully' in page.text and '1 failed assessment in this run' in page.text
        assert f'/runs/{run["id"]}?job={failed["id"]}#job-{failed["id"]}' in page.text
        target = web.get(f'/runs/{run["id"]}?job={failed["id"]}')
        assert target.context['page'] == 2 and target.context['results'][0]['id'] == failed['id']
        event = page.context['assessment_events'][0]
        assert 'declined' in event['cause'] and 'does not qualify' in event['recovery']
        assert page.text.index('data-assessment-issues') < page.text.index('data-technical-details')
        assert '<details class="panel spacing-top" data-technical-details>' in page.text


@pytest.mark.parametrize('limit, expected', [('count', 'recovery_limit'), ('cost', 'recovery_budget'), ('share', 'recovery_budget')])
def test_skipped_recovery_has_durable_user_facing_reason(platform, payload, monkeypatch, limit, expected):
    from job_radar.platform import attempts
    setting, value = {'count': ('MAX_RUN_RECOVERIES', 0), 'cost': ('MAX_RECOVERY_USD', .00001),
                      'share': ('RECOVERY_BUDGET_SHARE', .00001)}[limit]
    monkeypatch.setattr(attempts, setting, value)
    db, key, owner, _ = platform
    with Store(db) as store, fake_client(lambda r: malformed(r, 'schema')) as client:
        prepare(store, Vault(key), owner, payload, count=1)
        _, run, progress, results = perform(store, Vault(key), owner, client)
        assert progress['recovery_attempts'] == 0 and results[0]['queue']['recovery_status'] == expected
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        assert run_information.RECOVERY_MESSAGES[expected] in web.get('/runs/'+run['id']).text


def test_discovery_failures_show_safe_reason_without_raw_exception(platform):
    db, key, owner, _ = platform
    secret = 'PRIVATE-TOKEN https://private.example/?secret=123'
    with Store(db) as store:
        run_id = store.enqueue(owner, 'collect')
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='partial',error='Some vacancy searches failed.' WHERE id=?", (run_id,))
            store.db.execute('''INSERT INTO ingestion_runs(id,batch_id,search_id,config_json,started_at,status,app_run_id,errors)
                VALUES ('explanation-test','batch','S01',?,'now','failed',?,?)''',
                (json.dumps({'search': {'name': 'Backend search'}}), run_id,
                 json.dumps(['http_error: '+secret+' (HTTP 429)', secret])))
    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        page = web.get('/runs/'+run_id)
        assert 'rate-limited this search' in page.text and 'Wait before collecting again' in page.text
        assert 'This search could not finish' in page.text
        assert secret not in page.text and 'PRIVATE-TOKEN' not in page.text
        assert 'Review saved searches' in page.text


@pytest.mark.parametrize('raw, status, expected', [
    ('not json PRIVATE', 'failed', 'This search could not finish'),
    ('["transport_error: PRIVATE"]', 'failed', 'could not be reached'),
    ('["http_error: PRIVATE (HTTP 403)"]', 'failed', 'denied access'),
    ('["http_error: PRIVATE (HTTP 503)"]', 'failed', 'temporarily unavailable'),
    ('["schema_error: PRIVATE"]', 'failed', 'unusable vacancy data'),
    ('[]', 'complete', None),
])
def test_discovery_error_mapping_does_not_echo_raw_strings(raw, status, expected):
    messages = run_information.discovery_errors(raw, status)
    assert 'PRIVATE' not in ' '.join(messages)
    assert expected in ' '.join(messages) if expected else not messages


@pytest.mark.parametrize('job, expected', [
    (None, 'Outside current search scope'),
    ({'review_stopped': True}, 'Review stopped by your decision'),
    ({'pending': False}, 'Assessment completed since this run'),
    ({'pending': True, 'queue': {'deferred': 'source_closed'}}, 'Source reports this vacancy closed'),
    ({'pending': True, 'queue': {'deferred': None}, 'retry_state': {'label': 'Awaiting retry'}}, 'Awaiting retry'),
])
def test_current_guidance_honors_completion_decisions_and_source_state(job, expected):
    assert run_information.current_status(job)['label'] == expected


def test_historical_recovery_evidence_and_interrupted_wait_are_not_misreported():
    job = {'id': 1, 'title': 'Engineer', 'queue': {}}
    requests = [{'diagnostic': {'job_id': 1, 'code': 'answer_json', 'parse_error': 'trailing_data'}},
                {'diagnostic': {'job_id': 1, 'code': 'accepted', 'recovery_of': 1}}]
    event = run_information.assessment_events([job], requests)[0]
    assert 'extra text' in event['cause'] and event['recovery'] == run_information.RECOVERY_MESSAGES['succeeded']
    failed = job | {'error': 'Assessment failed', 'queue': {'recovery_status': 'waiting'}}
    assert run_information.assessment_events([failed], [])[0]['recovery'] == run_information.RECOVERY_MESSAGES['stopped']
    assert run_information.assessment_events([failed], [], active=True)[0]['recovery'] == run_information.RECOVERY_MESSAGES['waiting']
