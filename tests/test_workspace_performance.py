"""Live invalidation, private batch reads and event-loop responsiveness (offline)."""
import asyncio
import json
import threading
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import attempts, sessions
from job_radar.platform.evaluation import evaluation_key, screening_key, key_builder
from job_radar.platform.models import Settings, fingerprint
from job_radar.platform.inbox import inbox
from job_radar.platform.store import Store
from job_radar.platform.telegram import http_url
from job_radar.platform.workspace import Baselines, Inputs
from job_radar.storage.repository import Repository
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in


def test_initialized_database_opens_without_waiting_for_an_unrelated_writer(tmp_path):
    path = tmp_path / 'ready.db'
    with Repository(path) as repo, repo.db:
        repo.db.execute('CREATE TABLE marker(value INTEGER)')
        repo.db.execute('INSERT INTO marker VALUES(1)')
    entered, release = threading.Event(), threading.Event()
    def writer():
        with Repository(path) as repo, repo.db:
            repo.db.execute('BEGIN IMMEDIATE')
            repo.db.execute('UPDATE marker SET value=2')
            entered.set(); release.wait(2)
    thread = threading.Thread(target=writer); thread.start()
    assert entered.wait(2)
    try:
        with Repository(path) as reader:
            assert reader.db.execute('SELECT value FROM marker').fetchone()[0] == 1
            assert not reader.db.in_transaction
    finally:
        release.set(); thread.join()




def test_baselines_are_owner_scoped_bounded_copied_and_invalidated(platform, monkeypatch):
    import job_radar.platform.workspace as workspace
    db, _, alice, bob = platform
    original = workspace.rule_assessment; calls = []
    def measured(job, settings):
        calls.append(job['id']); return original(job, settings)
    monkeypatch.setattr(workspace, 'rule_assessment', measured)
    with Store(db) as store:
        job = dict(store.db.execute('SELECT * FROM jobs').fetchone()); settings = store.settings(alice)
        cache = Baselines(max_entries=2)
        a = cache.bind(alice, settings); b = cache.bind(bob, settings)
        expected = a(job).model_dump(); changed = a(job)
        changed.findings.clear()
        assert a(job).model_dump() == expected and len(calls) == 1
        assert b(job).model_dump() == expected and len(calls) == 2
        weighted = settings.model_copy(deep=True); weighted.criteria[2].weight = 12
        cache.bind(alice, weighted)(job); assert len(calls) == 2
        relocated = job | {'raw_payload': json.dumps({'enrichment':{'relocation':'required'}})}
        result = a(relocated)
        assert next(f.value for f in result.findings if f.criterion_id=='location') == 'unknown'
        assert len(calls) == 2  # Retired relocation metadata is not a dashboard input.
        a(job | {'work_mode':'onsite'})
        assert len(calls) == 3
        a(job | {'description':'Materially changed scope.', 'content_hash':'new-material-hash'})
        assert len(calls) == 4 and len(cache.entries) <= 2 and cache.size <= cache.max_bytes
        tiny = Baselines(max_bytes=1)
        tiny.bind(alice,settings)(job)
        assert not tiny.entries and tiny.size == 0


def test_slow_cache_miss_does_not_lock_out_another_owners_warm_read(platform,monkeypatch):
    import job_radar.platform.workspace as workspace
    db,_,alice,bob=platform
    with Store(db) as store:
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone());settings=store.settings(alice)
    cache=Baselines(); warm=cache.bind(alice,settings); expected=warm(job)
    cold=cache.bind(bob,settings); original=workspace.rule_assessment
    entered,release=threading.Event(),threading.Event()
    def blocked(job,settings):
        entered.set();release.wait(2);return original(job,settings)
    monkeypatch.setattr(workspace,'rule_assessment',blocked)
    with ThreadPoolExecutor(2) as pool:
        slow=pool.submit(cold,job)
        try:
            assert entered.wait(1)
            assert pool.submit(warm,job).result(timeout=.5)==expected
        finally:release.set()
        assert slow.result(timeout=1)==expected


@pytest.mark.parametrize('mode',['rules','jev','llm'])
def test_prepared_keys_preserve_exact_existing_paid_cache_identity(row, mode):
    settings = Settings(screening=mode, target_roles='Platform ownership — nuanced alternatives.')
    assert key_builder(settings)(row) == evaluation_key(row,settings)
    assert key_builder(settings,screening=True)(row) == screening_key(row,settings)


def test_compact_reads_reuse_only_fallback_and_refresh_annotations_and_filters(platform):
    db, _, alice, bob = platform
    with Store(db) as store:
        cache = Baselines()
        full = inbox(store,alice)
        compact = inbox(store,alice,baselines=cache,full=False)
        assert [{k:v for k,v in j.items() if k not in {'description','raw_payload'}} for j in full] == compact
        with store.db:
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,overrides_json,updated_at) VALUES(?,1,'want_to_apply','{\"technical_fit\":8}','now')",(alice,))
        changed = inbox(store,alice,baselines=cache,full=False)[0]
        assert changed['state']=='want_to_apply' and changed['effective_overrides']['technical_fit']==8
        assert inbox(store,bob,baselines=cache,full=False)[0]['state']=='new'
        assert inbox(store,alice,baselines=cache,target_job_id=999)==[]


def test_batched_retry_barrier_matches_live_billing_checks(platform):
    from test_reliable_discovery import prepare, evaluate
    db,key,alice,_=platform
    with Store(db) as store:
        prepare(store,key,alice)
        evaluate(store,key,alice,lambda _:httpx.Response(503))
        settings=store.settings(alice)
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        expected=attempts.pending_reason(store,alice,job,settings)
        assert expected=='billing_uncertain'
        assert attempts.pending_reason(store,alice,job,settings,inputs=Inputs(store,alice))==expected


def test_reused_view_refreshes_in_place_results_and_evidence_expiry(platform, monkeypatch):
    import job_radar.platform.workspace as workspace
    from job_radar.platform.evaluation import rule_assessment
    from job_radar.platform.results import save_evaluation
    db,_,alice,_=platform
    with Store(db) as store:
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone()); settings=store.settings(alice)
        assessment=rule_assessment(job,settings); assessment.stage='complete'; assessment.summary='First result.'
        save_evaluation(store,alice,job,evaluation_key(job,settings),assessment)
        cache=Baselines(); first=inbox(store,alice,baselines=cache,full=False)
        # A hit must return independent objects; unchanged row IDs/timestamps
        # must not conceal an in-place correction to an assessment.
        first[0]['assessment']['summary']='Local mutation.'
        assert inbox(store,alice,baselines=cache,full=False)[0]['assessment']['summary']=='First result.'
        with store.db:
            store.db.execute("UPDATE evaluations SET result_json=json_set(result_json,'$.summary','Corrected result.') WHERE user_id=?",(alice,))
        assert inbox(store,alice,baselines=cache,full=False)[0]['assessment']['summary']=='Corrected result.'


def test_reused_view_rechecks_clock_age_and_live_billing(platform,monkeypatch):
    import job_radar.platform.queue as queue
    db,_,alice,_=platform
    clock=datetime.now(UTC)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock
    monkeypatch.setattr(queue,'datetime',Clock)
    with Store(db) as store:
        settings=store.settings(alice); settings.screening='llm'; store.save_settings(alice,settings)
        with store.db:
            store.db.execute('UPDATE jobs SET posted_at=?,first_seen_at=?',((clock-timedelta(days=settings.queue_max_age_days)).isoformat(),clock.isoformat()))
        cache=Baselines(); assert not inbox(store,alice,baselines=cache,full=False)[0]['queue']['deferred']
        clock+=timedelta(days=1)
        assert inbox(store,alice,baselines=cache,full=False)[0]['queue']['deferred']=='age_limit'
        clock-=timedelta(days=1)
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        run=store.enqueue(alice,'evaluate')
        ledger=store.reserve(alice,run,'anthropic',.01,settings,attempt=(job['id'],'text',evaluation_key(job,settings)))
        assert inbox(store,alice,baselines=cache,full=False)[0]['retry_reason']=='billing_uncertain'
        store.settle(ledger,.005,1,1)
        monkeypatch.setattr(attempts.time,'time',lambda:clock.timestamp())
        assert inbox(store,alice,baselines=cache,full=False)[0]['retry_reason']=='retry_cooldown'
        monkeypatch.setattr(attempts.time,'time',lambda:clock.timestamp()+attempts.COOLDOWN_SECONDS+1)
        assert inbox(store,alice,baselines=cache,full=False)[0]['retry_reason'] is None


def test_read_snapshot_preserves_caller_transaction_and_cache_erasure(platform):
    db,_,alice,_=platform
    with Store(db) as store:
        cache=Baselines()
        store.db.execute("UPDATE jobs SET title='Uncommitted title'")
        assert inbox(store,alice,baselines=cache,full=False)[0]['title']=='Uncommitted title'
        assert store.db.in_transaction
        store.db.rollback()
        assert inbox(store,alice,baselines=cache,full=False)[0]['title']!='Uncommitted title'
        assert not store.db.in_transaction and cache.size>0
        cache.clear_owner(alice)
        assert not cache.entries and cache.size==0




def test_batched_queue_estimate_keeps_worker_decisions_and_prices(platform):
    from job_radar.platform.queue import plan_queue
    from job_radar.platform.run_execution import estimate_work
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import rule_assessment
    db,_,alice,bob=platform
    with Store(db) as store:
        settings=store.settings(alice); settings.screening='jev'
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        save_evaluation(store,alice,job,screening_key(job,settings),rule_assessment(job,settings))
        at=datetime.now(UTC)
        live=plan_queue(store,alice,settings,at=at)
        batch=plan_queue(store,alice,settings,at=at,inputs=Inputs(store,alice),baselines=Baselines())
        assert asdict(live)==asdict(batch)
        assert estimate_work(store,alice,settings)==estimate_work(store,alice,settings,baselines=Baselines())
        with pytest.raises(ValueError,match='owner mismatch'):
            plan_queue(store,bob,settings,inputs=Inputs(store,alice))


def test_enhanced_inbox_uses_canonical_url_without_redirect_and_keeps_native_fallback(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/navigation/context',data={'csrf':csrf,'destination':'/?view=review&sort=newest'}).status_code==200
        headers={'X-Job-Radar-Navigation':'1','X-Job-Radar-Prefetch':'1'}
        page=client.get('/',headers=headers,follow_redirects=False)
        assert page.status_code==200 and page.headers['X-Job-Radar-URL']=='/?view=review&sort=newest'
        assert page.headers['Cache-Control']=='no-store'
        native=client.get('/',follow_redirects=False)
        assert native.status_code==303 and native.headers['location']=='/?view=review&sort=newest'


def test_slow_workspace_read_does_not_block_unrelated_authenticated_reads(platform, monkeypatch):
    import job_radar.platform.workspace as workspace
    db,key,alice,_=platform
    app=create_app(db,key)
    with Store(db) as store: token=sessions.issue(store,alice)
    entered,release=threading.Event(),threading.Event(); original=workspace.rule_assessment
    def blocked(job,settings):
        entered.set(); release.wait(2); return original(job,settings)
    monkeypatch.setattr(workspace,'rule_assessment',blocked)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://testserver',cookies={'jr_session':token}) as client:
            slow=asyncio.create_task(client.get('/overview',headers={'X-Job-Radar-Prefetch':'1'}))
            try:
                assert await asyncio.to_thread(entered.wait,1)
                fast=await asyncio.wait_for(client.get('/criteria'),1)
                assert fast.status_code==200 and not slow.done()
            finally: release.set()
            assert (await slow).status_code==200
    asyncio.run(scenario())


@pytest.mark.parametrize('char',[chr(i) for i in range(33)]+['\u0085','\u00a0','\u1680','\u2000','\u2028','\u2029','\u202f','\u205f','\u3000'])
def test_url_guard_still_rejects_controls_and_unicode_whitespace(char):
    assert http_url('https://example.com/'+char+'path') is None
