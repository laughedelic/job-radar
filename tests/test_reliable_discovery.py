"""Offline resilience, durable retry gates, coverage and private preset CRUD."""
from settings_helpers import saved_searches
import gzip
import json
import signal
import time
from datetime import UTC,datetime,timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.api.client import APIError,FreehireClient,retry_after
from job_radar.platform import account_deletion,attempts,discovery,search_presets
from job_radar.platform.deadlines import http_deadline
from job_radar.platform.evaluation import screening_key,evaluation_key
from job_radar.platform.models import Settings
from job_radar.platform.queue import plan_queue
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.inbox import inbox
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform,sign_in,fake_text
from test_workspace_completion import search_form


def prepare(store,key,user):
    settings=store.settings(user).model_copy(update={'screening':'llm','summaries':True})
    store.save_settings(user,settings)
    store.save_secret(user,'openrouter','synthetic-only',Vault(key))
    return settings


def evaluate(store,key,user,handler,*,confirm=False):
    ident=store.enqueue(user,'evaluate',1 if confirm else None,retry_ai=confirm)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        status=execute_run(store,Vault(key),store.claim(),client=client)
    return ident,status


def test_uncertain_failure_survives_restart_bulk_single_and_owner_boundary(platform):
    db,key,alice,bob=platform
    calls=[]
    def timeout(request):
        calls.append(1)
        raise httpx.ReadTimeout('synthetic')
    with Store(db) as store:
        settings=prepare(store,key,alice)
        evaluate(store,key,alice,timeout)
        held=store.spending(alice)
        assert held>0 and len(calls)==1
    with Store(db) as store:
        assert plan_queue(store,alice,settings).items[0].queue['deferred']=='billing_uncertain'
        assert not plan_queue(store,alice,settings,target_job_id=1).selected
        evaluate(store,key,alice,timeout)
        assert len(calls)==1 and store.spending(alice)==held
        assert plan_queue(store,bob,settings).selected
        ident,status=evaluate(store,key,alice,fake_text,confirm=True)
        assert status=='complete' and store.spending(alice)>held
        assert store.db.execute('SELECT count(*) FROM ai_attempts').fetchone()[0]==2
        assert store.db.execute('SELECT count(*) FROM usage_ledger WHERE charged_usd IS NULL').fetchone()[0]==1
        assert not inbox(store,alice)[0]['pending']
        assert store.db.execute('SELECT retry_ai FROM app_runs WHERE id=?',(ident,)).fetchone()[0]==1


def test_known_charge_cooldown_attempt_cap_and_new_semantics(platform):
    db,key,alice,bob=platform
    calls=[]
    def malformed(request):
        calls.append(1)
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"findings":"invalid"}'}}],
            'usage':{'cost':.001,'prompt_tokens':1,'completion_tokens':1}})
    with Store(db) as store:
        settings=prepare(store,key,alice)
        for i in range(2):
            evaluate(store,key,alice,malformed)
            blocked=plan_queue(store,alice,settings).items[0].queue['deferred']
            assert blocked==('attempt_limit' if i==1 else 'retry_cooldown')
            if i<1:
                evaluate(store,key,alice,malformed)
                assert len(calls)==2
                with store.db:store.db.execute("UPDATE ai_attempts SET created_at=?",((datetime.now(UTC)-timedelta(days=2)).isoformat(),))
        assert len(calls)==3
        # Actual material posting changes also create a distinct stage key.
        with store.db:store.db.execute("UPDATE jobs SET content_hash='different-content' WHERE id=1")
        assert plan_queue(store,alice,settings).selected
        with pytest.raises(ValueError):store.enqueue(bob,'pipeline',retry_ai=True)


def test_run_deadline_interrupts_slow_trickle_and_retains_reservation(platform,monkeypatch):
    import job_radar.platform.deadlines as deadlines
    db,key,alice,bob=platform
    monkeypatch.setattr(deadlines,'RUN_SECONDS',.06)
    wall_clock=time.monotonic
    # Queue/database setup must not consume the tiny simulated run allowance.
    # HTTP still uses the real SIGALRM timer to interrupt the response stream.
    monkeypatch.setattr(time,'monotonic',lambda:100.0)
    closed=[]
    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            while True:
                time.sleep(.01)
                yield b' '
        def close(self):closed.append(True)
    with Store(db) as store:
        prepare(store,key,alice)
        started=wall_clock()
        _,status=evaluate(store,key,alice,lambda _:httpx.Response(200,stream=Trickle()))
        assert status=='partial' and wall_clock()-started<1
        assert closed and store.spending(alice)>0
        assert store.db.execute('SELECT status FROM usage_ledger').fetchone()[0]=='uncertain'
        assert not plan_queue(store,alice,store.settings(alice)).selected


@pytest.mark.parametrize('header',['inf','NaN','1e309','-inf'])
def test_nonfinite_retry_after(header):
    assert retry_after(header) is None
    assert retry_after('999999999999999999999999')==30


def test_source_stream_limits_encoding_redirect_and_wall_clock(payload,monkeypatch):
    import job_radar.api.client as api
    class Stream(httpx.SyncByteStream):
        closed=False
        def __init__(self,chunks):self.chunks=chunks
        def __iter__(self):yield from self.chunks
        def close(self):self.closed=True
    for headers,chunks,code in [({},[b'x'*(2*1024*1024+1)],'too_large'),
        ({'Content-Encoding':'gzip'},[gzip.compress(b'x'*(3*1024*1024))],'too_large'),
        ({'Content-Encoding':'gzip'},[b'invalid'],'response_encoding')]:
        stream=Stream(chunks)
        with FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,headers=headers,stream=stream)),interval=0) as client:
            with pytest.raises(APIError,match=code):client.page({'limit':1,'offset':0})
        assert stream.closed
    with FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(302,headers={'location':'https://attacker.test'}))) as client:
        with pytest.raises(APIError,match='HTTP 302'):client.page({'limit':1,'offset':0})
        assert client.requests==1
    previous=signal.getsignal(signal.SIGALRM)
    with pytest.raises(httpx.ReadTimeout):
        with http_deadline(.02):time.sleep(.2)
    assert signal.getsignal(signal.SIGALRM)==previous and signal.getitimer(signal.ITIMER_REAL)==(0,0)


@pytest.mark.parametrize('cap',[1,2,5])
def test_backfill_progress_newest_refresh_wrap_rename_and_isolation(platform,payload,cap):
    db,key,alice,bob=platform
    settings=Settings(searches=[discovery.DiscoverySearch(name='Private',query='engineer')],collection_limit=cap)
    offsets=[]
    def page(request):
        limit,offset=int(request.url.params['limit']),int(request.url.params['offset'])
        offsets.append(offset)
        return httpx.Response(200,json={'data':[payload|{'public_slug':f'vacancy-{i}'} for i in range(offset,min(offset+limit,7))],
            'meta':{'total':7,'limit':limit,'offset':offset}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        for i in range(18):
            settings.searches[0].name=f'Renamed {i}'
            results=discovery.collect(store,client,settings,alice,lambda:False)
            assert sum(r['retrieved'] for r in results)<=cap
            assert results[0]['coverage'][0]['cap_reached']
        assert store.db.execute('SELECT count(*) FROM user_discoveries WHERE user_id=?',(alice,)).fetchone()[0]==8
        assert store.db.execute('SELECT count(*) FROM searches WHERE owner_id=?',(alice,)).fetchone()[0]==1
        assert store.db.execute('SELECT count(*) FROM discovery_cursors WHERE user_id=?',(alice,)).fetchone()[0]==1
        assert 0 in offsets and max(offsets)>0
        before=len(offsets)
        discovery.collect(store,client,settings,bob,lambda:False)
        assert offsets[before]==0
        after=len(offsets)
        settings.searches[0].enabled=False
        assert discovery.collect(store,client,settings,alice,lambda:False)==[]
        assert len(offsets)==after and after>before


def test_backfill_checkpoint_rollback_and_shared_outage_stop(platform,payload,monkeypatch):
    db,key,alice,bob=platform
    settings=Settings(searches=discovery.preset('backend'),collection_limit=2)
    def page(request):
        return httpx.Response(200,json={'data':[payload],'meta':{'total':5,'limit':1,'offset':int(request.url.params['offset'])}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        original=store.upsert
        def fail(*_):raise RuntimeError('synthetic page transaction failure')
        monkeypatch.setattr(store,'upsert',fail)
        assert discovery.collect(store,client,settings,alice,lambda:False)[0]['status']=='failed'
        assert not store.db.execute('SELECT 1 FROM discovery_cursors').fetchone()
        assert store.db.execute('SELECT count(*) FROM user_discoveries').fetchone()[0]==2
        assert not store.db.execute('SELECT 1 FROM job_classifications').fetchone()
        monkeypatch.setattr(store,'upsert',original)
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(401)),interval=0) as client:
        result=discovery.collect(store,client,settings,alice,lambda:False)
        assert len(result)==1 and client.requests==1


def test_private_preset_crud_apply_update_stale_and_no_side_effects(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        response=client.post('/searches',data=search_form(csrf,action='save_preset',preset_name='Private <plan>'))
        assert response.status_code==200 and 'Private &lt;plan&gt;' in response.text
        with Store(db) as store:
            item=search_presets.listing(store,alice)[0]
            assert store.settings(alice).searches == saved_searches()
            assert not search_presets.listing(store,bob)
            version=search_presets.plan_version(store.settings(alice))
        url='/searches/presets/'+item['id']
        form={'csrf':csrf,'revision':str(item['revision']),'plan_version':version}
        assert client.post(url,data=form|{'action':'apply'},headers={'origin':'https://evil.test'}).status_code==403
        assert client.post(url,data=form|{'action':'apply'}).status_code==200
        assert client.post(url,data=form|{'action':'apply'}).status_code==409  # Active plan changed.
        assert client.post(url,data=form|{'action':'duplicate'}).status_code==200
        assert client.post(url,data=form|{'action':'rename','name':'Renamed'}).status_code==200
        assert client.post(url,data=form|{'action':'delete'}).status_code==409
        with Store(db) as store:
            item=next(p for p in search_presets.listing(store,alice) if p['id']==item['id'])
            frozen=store.settings(alice).model_dump_json()
        update=search_form(csrf,action='update_preset',preset_target=item['id']+':'+str(item['revision']),**{'0_query':'new query'})
        assert client.post('/searches',data=update).status_code==200
        assert client.post('/searches',data=update).status_code==400
        with Store(db) as store:
            assert store.settings(alice).model_dump_json()==frozen
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
            item=next(p for p in search_presets.listing(store,alice) if p['id']==item['id'])
        csrf_b=sign_in(client,'bob@example.test')
        assert 'Renamed' not in client.get('/searches').text
        for action in ['apply','duplicate','rename','delete']:
            assert client.post(url,data={'csrf':csrf_b,'revision':item['revision'],'action':action,'name':'Stolen'}).status_code==404
        csrf=sign_in(client)
        assert client.post(url,data={'csrf':csrf,'revision':item['revision'],'action':'delete'}).status_code==200
        with Store(db) as store:assert store.settings(alice).model_dump_json()==frozen


def test_preset_limit_names_and_erasure_with_attempts_and_legacy_collection(platform,payload):
    db,key,alice,bob=platform
    with Store(db) as store:
        with store.db:
            for i in range(50):search_presets.insert(store,bob,f'Plan {i}',discovery.preset('custom'))
        with pytest.raises(ValueError):search_presets.insert(store,bob,'Too many',discovery.preset('custom'))
        for name in ['','\n','a'*81]:
            with pytest.raises(ValueError):search_presets.valid_name(name)
        settings=prepare(store,key,bob)
        evaluate(store,key,bob,lambda _:httpx.Response(503))
        run=store.db.execute('SELECT id FROM app_runs WHERE user_id=?',(bob,)).fetchone()[0]
        with store.db:
            store.db.execute('INSERT INTO discovery_cursors VALUES (?,?,?,?,?)',(bob,'test-key',1,0,datetime.now(UTC).isoformat()))
            store.db.execute("INSERT INTO ingestion_runs(id,batch_id,search_id,config_json,started_at,status,app_run_id) VALUES ('legacy-owner','x','S01','{}','now','complete',?)",(run,))
        account_deletion.request(store,bob)
        assert account_deletion.purge_one(store)
        assert store.db.execute('SELECT count(*) FROM users').fetchone()[0]==1
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()
        assert store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]==1


def test_source_slow_trickle_deadline_and_expired_wait(monkeypatch):
    import job_radar.api.client as api
    monkeypatch.setattr(api,'SOURCE_REQUEST_SECONDS',.03)
    closed=[]
    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            while True:
                time.sleep(.005)
                yield b' '
        def close(self):closed.append(True)
    with FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,stream=Trickle())),interval=0,retries=0) as client:
        start=time.monotonic()
        with pytest.raises(APIError,match='transport_error'):client.page({'limit':1,'offset':0})
        assert time.monotonic()-start<1 and closed
    with FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(429,headers={'Retry-After':'20'})),interval=0,deadline=time.monotonic()+.02) as client:
        with pytest.raises(APIError,match='deadline'):client.page({'limit':1,'offset':0})
        assert client.requests==1


def test_reservation_attempt_atomic_single_use_and_budget_preserved(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        settings=prepare(store,key,alice)
        run=store.enqueue(alice,'evaluate',1,retry_ai=True)
        job=dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        attempt=(1,'text',evaluation_key(job,settings))
        first=store.reserve(alice,run,'openrouter:synthetic',.001,settings,attempt=attempt)
        assert first
        with pytest.raises(attempts.RetryBlocked):store.reserve(alice,run,'openrouter:synthetic',.001,settings,attempt=attempt)
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0]==1
        assert store.db.execute('SELECT count(*) FROM ai_attempts').fetchone()[0]==1



def test_legacy_synonym_budget_rotates_and_collection_details_are_private(platform,payload):
    from job_radar.ingestion.pipeline import ingest
    from job_radar.config import load_searches,Profile
    db,key,alice,bob=platform
    queries=[]
    def page(request):
        queries.append(request.url.params['q'])
        return httpx.Response(200,json={'data':[payload],'meta':{'total':1,'limit':1,'offset':0}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        config=load_searches('config/searches.yaml')
        config.searches=config.searches[:1]
        config.searches[0].queries=['one','two','three']
        config.max_records_per_search=1
        run_id=store.enqueue(alice,'collect')
        for _ in range(3):
            assert ingest(store,client,config,Profile(),cursor_owner=alice,app_run_id=run_id)[0]['status']=='complete'
        assert queries==['one','two','three']
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        page=client.get('/runs/'+run_id)
        assert 'Discovery coverage' in page.text and 'Backend' in page.text
        sign_in(client,'bob@example.test')
        assert client.get('/runs/'+run_id).status_code==404


@pytest.mark.parametrize('delay',['30','600'])
def test_source_long_cooldown_stops_without_sleep_or_early_retry(delay):
    waits=[]
    with FreehireClient(transport=httpx.MockTransport(lambda _:httpx.Response(429,headers={'Retry-After':delay})),interval=0,sleep=waits.append) as client:
        with pytest.raises(APIError,match='retry_later'):client.page({'limit':1,'offset':0})
        assert client.requests==1 and waits==[]


def test_quota_redistribution_rewards_useful_queries_skips_low_yield_and_displays_usefulness(platform, payload):
    from job_radar.ingestion.normalize import normalize
    from job_radar.models import WireJob
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.storage.repository import now

    db, key, alice, bob = platform
    strong = discovery.DiscoverySearch(name='Strong Backend', query='backend')
    noisy = discovery.DiscoverySearch(name='Noisy Broad', query='broad')
    dry = discovery.DiscoverySearch(name='Dry Niche', query='niche')

    with Store(db) as store:
        settings = store.settings(alice).model_copy(update={
            'searches': [strong, noisy, dry], 'collection_limit': 4, 'max_jobs': 30, 'redistribute_collection_quota': True,
        })
        store.save_settings(alice, settings)
        expanded = {s.name: discovery.segment_id(alice, s) for s in discovery.effective_searches(settings)}
        # Seed historical evaluations for Strong (5 match, 1 mismatch -> 83% useful) and Noisy (1 match, 9 mismatch -> 10% useful, low yield).
        for label, sid, count, match_count in [
            ('strong', expanded['Strong Backend'], 6, 5),
            ('noisy', expanded['Noisy Broad'], 10, 1),
        ]:
            seg = discovery.PersonalSegment(id=sid, name=label, search=strong if label == 'strong' else noisy)
            with store.transaction():
                store.search(seg)
                store.db.execute('UPDATE searches SET owner_id=? WHERE id=?', (alice, sid))
            for i in range(count):
                row_data = normalize(WireJob.model_validate(payload | {'public_slug': f'hist-{label}-{i}'}), payload | {'public_slug': f'hist-{label}-{i}'})
                with store.transaction():
                    jid, _ = store.upsert(row_data, sid)
                    store.db.execute('INSERT OR IGNORE INTO user_discoveries VALUES (?,?,?)', (alice, jid, now()))
                job_row = dict(store.db.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone())
                loc_val = 'met' if i < match_count else 'unmet'
                assessment = Assessment(
                    findings=[
                        Finding(criterion_id='location', value=loc_val, confidence=0.95, evidence=['p1'], reason='Location check.'),
                        Finding(criterion_id='engineering_role', value='met', confidence=0.95, evidence=['p1'], reason='Role check.'),
                        Finding(criterion_id='language_fit', value='not_applicable', confidence=0.95, evidence=['p1'], reason='Language check.'),
                        Finding(criterion_id='technical_fit', value=8.5, confidence=0.9, evidence=['p1'], reason='Stack check.'),
                    ],
                    position_summary='Historical evaluated job.',
                    stage='complete',
                )
                save_evaluation(store, alice, job_row, evaluation_key(job_row, settings), assessment, settings)

        def page(request):
            q = request.url.params['q']
            limit, offset = int(request.url.params['limit']), int(request.url.params['offset'])
            total = 25 if q in ('backend', 'broad') else 1
            items = [payload | {'public_slug': f'live-{q}-{i}'} for i in range(offset, min(offset + limit, total))]
            return httpx.Response(200, json={'data': items, 'meta': {'total': total, 'limit': limit, 'offset': offset}})

        run_id = store.enqueue(alice, 'collect')
        with FreehireClient(transport=httpx.MockTransport(page), interval=0) as client:
            results = discovery.collect(store, client, settings, alice, lambda: False, run_id=run_id)
        by_sid = {r['search']: r for r in results}
        strong_res = by_sid[expanded['Strong Backend']]
        noisy_res = by_sid[expanded['Noisy Broad']]
        dry_res = by_sid[expanded['Dry Niche']]
        assert dry_res['retrieved'] == 1
        assert noisy_res['retrieved'] == 4
        assert noisy_res['coverage'][0].get('redistribution_skipped') == 'low_yield'
        assert strong_res['retrieved'] == 7
        assert strong_res['coverage'][0]['base_retrieved'] == 4
        assert strong_res['coverage'][0]['redistributed_retrieved'] == 3

        # Disabling redistribution enforces strict base collection_limit per query.
        settings_off = settings.model_copy(update={'redistribute_collection_quota': False})
        with FreehireClient(transport=httpx.MockTransport(page), interval=0) as client:
            results_off = discovery.collect(store, client, settings_off, alice, lambda: False)
        assert all(r['retrieved'] <= 4 for r in results_off)

        # Bob's usefulness map stays isolated from Alice's evaluations.
        assert discovery.segment_usefulness(store, bob, settings) == {}

    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        searches_html = web.get('/searches').text
        assert '83% useful' in searches_html
        assert '10% useful · low yield' in searches_html
        assert '5 matches · 0 review · 1 mismatch' in searches_html
        run_html = web.get(f'/runs/{run_id}').text
        assert '4 base + 3 redistributed' in run_html
        assert 'skipped bonus quota (low historical yield)' in run_html
        assert '83% useful' in run_html
        assert '10% useful · low yield' in run_html



def test_collection_sweep_reads_the_whole_source_window_once_without_ai(platform,payload):
    db,key,alice,bob=platform
    settings=Settings(searches=[discovery.DiscoverySearch(name='Private',query='engineer')],collection_limit=3,
                      queue_max_age_days=60,source_window_days=365)
    requests=[]
    def page(request):
        requests.append(dict(request.url.params))
        limit,offset=int(request.url.params['limit']),int(request.url.params['offset'])
        return httpx.Response(200,json={'data':[payload|{'public_slug':f'sweep-{i}'} for i in range(offset,min(offset+limit,1150))],
            'meta':{'total':1150,'limit':limit,'offset':offset}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        routine=discovery.collect(store,client,settings,alice,lambda:False)
        assert sum(r['retrieved'] for r in routine)==3
        assert {r['open_within_days'] for r in requests}=={'365'}  # the source window, not the age limit
        requests.clear()
        swept=discovery.collect(store,client,settings.model_copy(update={'collection_sweep':True}),alice,lambda:False)
        assert sum(r['retrieved'] for r in swept)==1150  # past any routine limit, to the end of the list
        assert [r['offset'] for r in requests]==[str(n) for n in range(0,1150,20)] and {r['limit'] for r in requests}=={'20'}
        assert store.db.execute("SELECT count(*) FROM user_discoveries d JOIN jobs j ON j.id=d.job_id WHERE d.user_id=? AND j.public_slug LIKE 'sweep-%'",(alice,)).fetchone()[0]==1150
        assert discovery.source_window(Settings(queue_max_age_days=45))==45


def test_collection_sweep_is_a_collect_only_run_and_never_saved_on_the_account(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        with pytest.raises(ValueError):
            store.enqueue(alice,'pipeline',sweep=True)
        run=store.enqueue(alice,'collect',sweep=True)
        frozen=Settings.model_validate_json(store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run,)).fetchone()[0])
        assert frozen.collection_sweep and not store.settings(alice).collection_sweep


@pytest.mark.parametrize('sweep',[False,True])
def test_collection_sweep_bypasses_the_shared_source_cache(platform,monkeypatch,sweep):
    db,key,alice,bob=platform
    from job_radar.platform import run_execution
    seen=[]
    class Source:
        def __init__(self,**kwargs):seen.append(kwargs['use_cache'])
        def __enter__(self):return self
        def __exit__(self,*exc):return False
    monkeypatch.setattr(run_execution,'FreehireClient',Source)
    monkeypatch.setattr(discovery,'collect',lambda *args,**kwargs:[])
    with Store(db) as store:
        store.enqueue(alice,'collect',sweep=sweep)
        execute_run(store,Vault(key),store.claim())
    assert seen==[not sweep]  # a sweep re-reads deep pages fresh instead of reusing cached ones



def test_collection_sweep_keeps_the_routine_cursor_and_resumes_after_an_interruption(platform,payload):
    db,key,alice,bob=platform
    settings=Settings(searches=[discovery.DiscoverySearch(name='Private',query='engineer')],collection_limit=3)
    offsets=[]
    def page(request):
        limit,offset=int(request.url.params['limit']),int(request.url.params['offset'])
        offsets.append(offset)
        return httpx.Response(200,json={'data':[payload|{'public_slug':f'resume-{i}'} for i in range(offset,min(offset+limit,200))],
            'meta':{'total':200,'limit':limit,'offset':offset}})
    sweep=settings.model_copy(update={'collection_sweep':True})
    cursors=lambda store:dict(store.db.execute('SELECT query_key,next_offset FROM discovery_cursors WHERE user_id=?',(alice,)).fetchall())
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        discovery.collect(store,client,settings,alice,lambda:False)
        routine=cursors(store)
        assert len(routine)==1
        # A sweep cut short during its third page keeps its own progress and leaves the routine cursor alone.
        offsets.clear()
        results=discovery.collect(store,client,sweep,alice,lambda:len(offsets)>=3)
        assert results[0]['status']=='cancelled' and offsets==[0,20,40]
        progress={k:v for k,v in cursors(store).items() if k.startswith('sweep:')}
        assert list(progress.values())==[40] and {k:v for k,v in cursors(store).items() if not k.startswith('sweep:')}==routine
        offsets.clear()
        discovery.collect(store,client,sweep,alice,lambda:False)
        assert offsets[0]==40 and offsets[-1]==180  # resumes after the last saved page
        assert cursors(store)==routine  # a finished sweep clears its progress


def test_interrupted_multi_query_sweep_skips_finished_queries_until_the_sweep_completes(platform,payload):
    db,key,alice,bob=platform
    settings=Settings(searches=[discovery.DiscoverySearch(name='First',query='first'),discovery.DiscoverySearch(name='Second',query='second')],
                      collection_limit=3,collection_sweep=True)
    seen=[]
    def page(request):
        query,limit,offset=request.url.params['q'],int(request.url.params['limit']),int(request.url.params['offset'])
        seen.append((query,offset))
        return httpx.Response(200,json={'data':[payload|{'public_slug':f'{query}-{i}'} for i in range(offset,min(offset+limit,60))],
            'meta':{'total':60,'limit':limit,'offset':offset}})
    sweep_rows=lambda store:store.db.execute("SELECT count(*) FROM discovery_cursors WHERE user_id=? AND query_key LIKE 'sweep:%'",(alice,)).fetchone()[0]
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        # The run deadline arrives during the second query, after the first finished.
        discovery.collect(store,client,settings,alice,lambda:len(seen)>=5)
        assert [q for q,_ in seen]==['first']*3+['second']*2 and sweep_rows(store)==2
        seen.clear()
        discovery.collect(store,client,settings,alice,lambda:False)
        assert seen==[('second',20),('second',40)]  # the finished first query is not read again
        assert sweep_rows(store)==0  # a completed sweep clears its progress; the next one starts afresh
        seen.clear()
        discovery.collect(store,client,settings,alice,lambda:False)
        assert [o for q,o in seen if q=='first']==[0,20,40]


def test_sweep_reads_every_legacy_query_alternative_to_the_end(platform,payload):
    db,key,alice,bob=platform
    from job_radar.config import Profile,Search,SearchConfig
    from job_radar.ingestion.pipeline import ingest
    config=SearchConfig(searches=[Search(id='S01',name='Legacy',geography='eu_remote',seniority='senior',category=['backend'],
                                         queries=['first','second'],max_records=60)])  # a 30-posting share each
    seen=[]
    def page(request):
        query,limit,offset=request.url.params['q'],int(request.url.params['limit']),int(request.url.params['offset'])
        seen.append(query)
        return httpx.Response(200,json={'data':[payload|{'public_slug':f'{query}-{i}'} for i in range(offset,min(offset+limit,70))],
            'meta':{'total':70,'limit':limit,'offset':offset}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(page),interval=0) as client:
        results=ingest(store,client,config,Profile(),owner_id=alice,cursor_owner=alice,classify_jobs=False,sweep=True)
        assert results[0]['retrieved']==140 and seen.count('first')==seen.count('second')==4
        assert store.db.execute("SELECT count(*) FROM discovery_cursors WHERE user_id=? AND query_key LIKE 'sweep:%'",(alice,)).fetchone()[0]==0
