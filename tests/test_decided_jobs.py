"""A saved application decision stops review without erasing prior evidence or costs."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import notifications, applications
from job_radar.platform.evaluation import evaluation_key, rule_assessment
from job_radar.platform.job_states import DECIDED_JOB_MESSAGE
from job_radar.platform.queue import plan_queue
from job_radar.platform.results import save_evaluation
from job_radar.platform.run_execution import execute_run
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from anthropic_fakes import client as fake_client, kind, reply


@pytest.mark.parametrize('decision',['want_to_apply','ignore','applied'])
@pytest.mark.parametrize('retry',[False,True])
def test_decided_job_hides_actions_and_rejects_old_target_forms_for_its_owner(platform,retry,decision):
    db,key,alice,bob=platform
    with Store(db) as store:
        settings=store.settings(alice)
        job=dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        cache_key=evaluation_key(job,settings)
        save_evaluation(store,alice,job,cache_key,rule_assessment(job,settings),settings)
        original=store.db.execute('SELECT result_json FROM evaluations WHERE user_id=?',(alice,)).fetchone()[0]
    with TestClient(create_app(db,key)) as web:
        csrf=sign_in(web)
        # Already-evaluated jobs hide the redundant Evaluate button; stale/pending jobs show it.
        evaluated_page=web.get('/jobs/1').text
        assert 'Evaluate this job' not in evaluated_page
        assert 'Mark applied' not in evaluated_page and 'href="#position-notes"' not in evaluated_page and 'href="#company-notes"' not in evaluated_page
        with Store(db) as store:
            updated=store.settings(alice); updated.filtering_notes='Trigger stale check'; store.save_settings(alice,updated)
        stale_page=web.get('/jobs/1').text
        assert 'Evaluate with current settings' in stale_page and 'Evaluated with old settings' in stale_page
        assert web.post('/jobs/1/state',data={'csrf':csrf,'state':decision,'expected':'new','return_to':'/matches'}).status_code==200
        page=web.get('/jobs/1').text
        assert 'Evaluate this job' not in page and 'Evaluate with current settings' not in page and 'Retry evaluation' not in page and 'Evaluation pending' not in page and 'Evaluated with old settings' not in page
        assert 'Original posting' in page and 'Position notes' in page
        assert 'Pending AI' not in web.get('/matches').text
        data={'csrf':csrf,'mode':'evaluate','job_id':'1'}
        if retry:data['retry_ai']='on'
        rejected=web.post('/runs',data=data)
        assert rejected.status_code==400 and DECIDED_JOB_MESSAGE in rejected.text
        csrf=sign_in(web,'bob@example.test')
        assert 'Evaluate this job' in web.get('/jobs/1').text
        assert web.post('/runs',data={'csrf':csrf,'mode':'evaluate','job_id':'1'}).status_code==200
    with Store(db) as store:
        assert not store.db.execute('SELECT 1 FROM app_runs WHERE user_id=?',(alice,)).fetchone()
        assert store.db.execute('SELECT result_json FROM evaluations WHERE user_id=?',(alice,)).fetchone()[0]==original
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        assert not notifications.select_notifications(store,alice,settings,'email')


@pytest.mark.parametrize('decision',['want_to_apply','ignore','applied'])
@pytest.mark.parametrize('targeted',[False,True])
def test_decision_after_enqueue_skips_all_provider_work(platform,targeted,decision):
    db,key,alice,_=platform
    with Store(db) as store:
        options=store.settings(alice)
        options.screening='llm'
        store.save_settings(alice,options)
        vault=Vault(key)
        store.save_secret(alice,'anthropic','fake-anthropic-only-key',vault)
        run_id=store.enqueue(alice,'evaluate',1 if targeted else None)
        with store.transaction():
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,1,?,'now')",(alice,decision))
        calls=[]
        with fake_client(lambda request:calls.append(request) or reply(request)) as client:
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
        assert not calls and not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        assert not store.db.execute('SELECT 1 FROM evaluations').fetchone()
        assert store.run_results(alice,run_id)[0]['queue']['deferred']==decision


@pytest.mark.parametrize('decision',['want_to_apply','ignore','applied'])
def test_decision_during_screening_stops_paid_brief_and_retains_screening_charge(platform,decision):
    db,key,alice,_=platform
    with Store(db) as store:
        options=store.settings(alice)
        options.screening='jev'
        options.summaries=True
        store.save_settings(alice,options)
        vault=Vault(key)
        store.save_secret(alice,'anthropic','fake-anthropic-only-key',vault)
        run_id=store.enqueue(alice,'evaluate')
        calls=[]
        def respond(request):
            calls.append(kind(request))
            with store.transaction():
                store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,1,?,'now')",(alice,decision))
            return reply(request)
        with fake_client(respond) as client:
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
        assert calls==['screening']
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0]==1
        assert store.db.execute('SELECT charged_usd FROM usage_ledger').fetchone()[0]>0
        result=store.run_results(alice,run_id)[0]
        assert result['assessment']['stage']=='screened' and result['queue']['deferred']==decision
        progress=json.loads(store.db.execute('SELECT progress_json FROM app_runs WHERE id=?',(run_id,)).fetchone()[0])
        assert progress['pending']==progress['evaluated']==0 and progress['deferred']==1


def test_new_job_with_manual_feedback_still_evaluates(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        options=store.settings(alice)
        options.screening='llm'
        store.save_settings(alice,options)
        vault=Vault(key)
        store.save_secret(alice,'anthropic','fake-anthropic-only-key',vault)
        with store.transaction():
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,overrides_json,updated_at) VALUES (?,1,'new',?,'now')",(alice,json.dumps({'technical_fit':7})))
        run_id=store.enqueue(alice,'evaluate')
        with fake_client(reply) as client:
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
        assert store.run_results(alice,run_id)[0]['pending'] is False
        assert json.loads(store.db.execute('SELECT overrides_json FROM user_jobs WHERE user_id=?',(alice,)).fetchone()[0])=={'technical_fit':7}


@pytest.mark.parametrize('decision',['want_to_apply','ignore','applied'])
def test_decision_at_paid_reservation_stops_transport_without_a_failure(platform,monkeypatch,decision):
    db,key,alice,_=platform
    with Store(db) as store:
        options=store.settings(alice)
        options.screening='llm'
        store.save_settings(alice,options)
        vault=Vault(key)
        store.save_secret(alice,'anthropic','fake-anthropic-only-key',vault)
        run_id=store.enqueue(alice,'evaluate')
        reserve=store.reserve
        def decide_then_reserve(*args,**kwargs):
            with store.transaction():
                store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,1,?,'now')",(alice,decision))
            return reserve(*args,**kwargs)
        monkeypatch.setattr(store,'reserve',decide_then_reserve)
        calls=[]
        with fake_client(lambda request:calls.append(request) or reply(request)) as client:
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
        assert not calls
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        assert not store.db.execute('SELECT 1 FROM ai_attempts').fetchone()
        progress=json.loads(store.db.execute('SELECT progress_json FROM app_runs WHERE id=?',(run_id,)).fetchone()[0])
        assert progress['failed']==progress['pending']==0 and progress['deferred']==1


@pytest.mark.parametrize('stage,outcome',[
    ('applied',None),('screening',None),('interviewing',None),('offer',None),
    ('interviewing','rejected'),('applied','ghosted'),('screening','withdrawn'),
    ('offer','offer_accepted'),('offer','offer_declined')])
def test_every_tracking_stage_and_outcome_blocks_review_even_without_an_applied_status(platform,stage,outcome):
    db,key,alice,bob=platform
    with Store(db) as store:
        with store.transaction():
            applications.sync_state(store,alice,1,'applied')
            store.db.execute('UPDATE applications SET stage=?,outcome=? WHERE user_id=?',(stage,outcome,alice))
        options=store.settings(alice)
        assert not plan_queue(store,alice,options).selected
        assert not plan_queue(store,alice,options,1).selected
        with pytest.raises(ValueError,match='excluded from evaluation'):
            store.enqueue(alice,'evaluate',1,retry_ai=True)
        assert len(plan_queue(store,bob,store.settings(bob),1).selected)==1
    with TestClient(create_app(db,key)) as web:
        sign_in(web)
        page=web.get('/jobs/1').text
        assert 'Evaluate this job' not in page and 'Retry evaluation' not in page
    with Store(db) as store:
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.parametrize('decision',['want_to_apply','ignore','applied'])
def test_profile_and_posting_changes_do_not_restart_review_for_a_decided_job(platform,decision):
    db,key,alice,_=platform
    with Store(db) as store:
        options=store.settings(alice)
        options.screening='llm'
        store.save_settings(alice,options)
        vault=Vault(key)
        store.save_secret(alice,'anthropic','fake-anthropic-only-key',vault)
        calls=[]
        with fake_client(lambda request:calls.append(request) or reply(request)) as client:
            store.enqueue(alice,'evaluate')
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
            original=store.db.execute('SELECT result_json FROM evaluations WHERE user_id=?',(alice,)).fetchone()[0]
            with store.transaction():
                store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,1,?,'now')",(alice,decision))
                options.target_roles='A different target role'
                store.save_settings(alice,options)
                store.db.execute("UPDATE jobs SET description=description||' Updated responsibilities.',content_hash='updated-posting' WHERE id=1")
            assert not plan_queue(store,alice,store.settings(alice)).selected
            store.enqueue(alice,'evaluate')
            assert execute_run(store,vault,store.claim(),client=client)=='complete'
        assert len(calls)==1
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0]==1
        assert store.db.execute('SELECT result_json FROM evaluations WHERE user_id=?',(alice,)).fetchone()[0]==original
