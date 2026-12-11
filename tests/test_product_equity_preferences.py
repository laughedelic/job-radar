"""Soft product review, evidence-backed equity scoring and private section controls."""
import json

import pytest
from fastapi.testclient import TestClient

from job_radar.platform.evaluation import Evaluator, context, evaluation_key, screening_key, validated
from job_radar.platform.models import Assessment, BenefitFlag, Criterion, Finding, Settings, score
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.inbox import inbox
from job_radar.platform.results import record_result, save_evaluation
from job_radar.platform.store import Store
from job_radar.platform import email_digests, search_presets
from job_radar.platform.telegram import digest_messages
from job_radar.storage.repository import now
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from anthropic_fakes import SCREENING_MODEL, client as fake_client, envelope, is_screening, message


def settings_for_test(**updates):
    return Settings(salary_min=0, criteria=[Criterion(id='technical_fit',name='Technical fit',kind='rating',instructions='Compare explicit technical responsibilities.')], **updates)


def assessment(**updates):
    return Assessment(findings=[Finding(criterion_id='technical_fit',value=8,confidence=.9,evidence=['p1'])], **updates)


@pytest.mark.parametrize('value,confidence,refs,expected', [('yes',.9,['p1'],9), ('no',.9,['p1'],4), ('unknown',0,[],8), ('yes',0,['p1'],8), ('yes',.9,[],8)])
def test_equity_preference_uses_supported_availability_and_preserves_unknowns(value,confidence,refs,expected):
    settings=settings_for_test(equity_expected=True)
    result=assessment(equity=BenefitFlag(value=value,confidence=confidence,evidence=refs)).model_dump()
    rank=score(result,settings)
    assert rank['match']==expected
    assert rank['coverage']==(1 if expected in {9,4} else .5)
    assert rank['status']=='match' and not rank['unmet']
    assert rank['provisional']==(expected==8)
    settings.equity_expected=False
    assert score(result,settings)['match']==8
    settings.equity_expected=True;settings.equity_weight=0
    assert score(result,settings)['match']==8 and score(result,settings)['coverage']==1
    settings.equity_weight=3
    if expected in {9,4}:assert score(result,settings)['match']==(9.5 if value=='yes' else 2)


def test_equity_is_local_scoring_and_does_not_invalidate_paid_cache_or_frozen_runs(platform):
    db,key,alice,_=platform
    settings=settings_for_test()
    with Store(db) as store:
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        result=assessment(equity=BenefitFlag(value='yes',confidence=.9,evidence=['[p1] Employee stock options.']))
        settings.cv_context=store.settings(alice).cv_context
        settings.target_roles=store.settings(alice).target_roles
        store.save_settings(alice,settings)
        old_key=evaluation_key(job,settings);old_screen=screening_key(job,settings)
        save_evaluation(store,alice,job,old_key,result,settings)
        run=store.enqueue(alice,'evaluate');record_result(store,alice,run,job,result,settings)
        with store.db:store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(run,))
        frozen=store.db.execute('SELECT snapshot_json FROM run_results WHERE run_id=?',(run,)).fetchone()[0]
        before=inbox(store,alice)[0]
        settings.equity_expected=True;settings.equity_weight=3
        settings.cv_context=store.settings(alice).cv_context
        settings.target_roles=store.settings(alice).target_roles
        store.save_settings(alice,settings)
        after=inbox(store,alice)[0]
        assert evaluation_key(job,settings)==old_key and screening_key(job,settings)==old_screen
        assert not after['stale'] and before['ranking']['match']==8 and after['ranking']['match']==9.5
        assert store.db.execute('SELECT snapshot_json FROM run_results WHERE run_id=?',(run,)).fetchone()[0]==frozen
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.parametrize('value,confidence,refs,review', [('yes',.8,['p1'],True), ('no',.8,['p1'],False), ('unknown',0,[],False), ('yes',.8,['p0'],False), ('yes',.8,['absent'],False), ('yes',0,['p1'],False)])
def test_anti_interest_is_cited_review_signal_never_an_exclusion(value,confidence,refs,review):
    settings=settings_for_test(product_anti_interests='Advertising technology',auto_reject=True)
    raw=assessment(product_caution=BenefitFlag(value=value,confidence=confidence,evidence=refs))
    result=validated(raw,settings,{'p0':'{"company":"Adtech Ltd"}', 'p1':'Build advertising auction software.'})
    rank=score(result.model_dump(),settings)
    assert rank['match']==8 and not rank['unmet']
    assert rank['status']==('review' if review else 'match')
    assert bool(rank.get('cautions'))==review
    settings.product_anti_interests=''
    assert score(result.model_dump(),settings)['status']=='match'


def test_anti_only_profile_gets_review_without_enabling_positive_interest_or_changing_other_users(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store:
            other=store.settings(bob).model_dump_json()
            before=store.settings(alice);job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
            old=evaluation_key(job,before)
        page=client.post('/preferences/products',data={'csrf':csrf,'product_interests':'','product_anti_interests':'<script>adtech</script>', 'run_budget':'99', 'user_id':bob})
        assert page.status_code==200 and '&lt;script&gt;adtech&lt;/script&gt;' in page.text
        with Store(db) as store:
            settings=store.settings(alice)
            assert not settings.product_interests and settings.product_anti_interests=='<script>adtech</script>'
            assert evaluation_key(job,settings)!=old
            assert settings.run_budget==before.run_budget and store.settings(bob).model_dump_json()==other
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        bad=client.post('/preferences/products',data={'csrf':csrf,'product_anti_interests':'Preserved draft ' + ('x'*3001)})
        assert bad.status_code==400 and 'Preserved draft' in bad.text


def test_equity_checkbox_can_be_cleared_preserves_omitted_values_and_weight_is_bounded(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/preferences/compensation',data={'csrf':csrf,'equity_expected':'on','equity_expected_present':'1'}).status_code==200
        assert 'Weight for Equity availability' in client.get('/weights').text
        with Store(db) as store: assert store.settings(alice).equity_expected and not store.settings(bob).equity_expected
        assert client.post('/weights',data={'csrf':csrf,'equity_weight':'4'}).status_code==200
        response=client.post('/weights',data={'csrf':csrf,'equity_weight':'101'})
        assert response.status_code==400 and 'value="101"' in response.text
        response=client.post('/preferences/compensation',data={'csrf':csrf,'salary_min':'-1','equity_expected_present':'1'})
        assert response.status_code==400 and 'name="equity_expected" checked' not in response.text
        with Store(db) as store: assert store.settings(alice).equity_expected and store.settings(alice).equity_weight==4
        assert client.post('/preferences/compensation',data={'csrf':csrf,'salary_min':'100000'}).status_code==200
        with Store(db) as store: assert store.settings(alice).equity_expected
        assert client.post('/preferences/compensation',data={'csrf':csrf,'equity_expected_present':'1'}).status_code==200
        assert 'Weight for Equity availability' not in client.get('/weights').text
        with Store(db) as store: assert not store.settings(alice).equity_expected and store.settings(alice).equity_weight==4
        assert client.post('/preferences/compensation',data={'csrf':csrf,'equity_expected':'unexpected'}).status_code==400


@pytest.mark.parametrize('stage',['jev','text'])
def test_product_anti_interest_reaches_both_stages_with_optional_cited_caution(platform,stage):
    db,key,alice,_=platform
    settings=settings_for_test(product_anti_interests='Advertising technology')
    captured={}
    def request(kind,payload):
        captured[kind]=payload
        if kind=='jev':
            return envelope({'answers':{'technical_fit':{'score':1.6,'confidence':.9},'technical_fit__evidence':{'choice':'p1','confidence':.9},
                '__product_caution':{'choice':'yes','confidence':.9},'__product_caution__evidence':{'choice':'p1','confidence':.9}}})
        return envelope(assessment(product_caution=BenefitFlag(value='yes',confidence=.9,evidence=['p1'],reason='The posting describes advertising software.')).model_dump_json())
    with Store(db) as store,fake_client(lambda request:pytest.fail('No external requests')) as client:
        run=store.enqueue(alice,'evaluate')
        evaluator=Evaluator(store,Vault(key),alice,run,settings,client);evaluator.request=request
        job=dict(store.db.execute('SELECT * FROM jobs').fetchone())|{'description':'Build advertising software.'}
        result=getattr(evaluator,stage)(context(job,settings))
        payload=captured[stage]
        state=json.loads(payload['messages'][-1]['content'])['state']
        assert state['candidate']['product_anti_interests']=='Advertising technology'
        assert 'never an unmet requirement' in payload['system']
        assert result.product_caution.value=='yes' and result.product_caution.evidence[0].startswith('[p1]')
        assert score(result.model_dump(),settings)['status']=='review'
        settings.product_anti_interests=''
        captured.clear();getattr(evaluator,stage)(context(job,settings))
        if stage=='jev':assert '__product_caution' not in json.loads(captured[stage]['messages'][-1]['content'])['questions']
        else:assert 'product_caution' not in captured[stage]['output_config']['format']['schema']['properties']
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_product_review_does_not_skip_the_brief_and_is_visible_in_all_result_channels(platform):
    db,key,alice,_=platform
    settings=settings_for_test(product_anti_interests='Adtech',screening='jev',summaries=True,auto_reject=True)
    calls=[]
    def respond(request):
        if is_screening(request):
            calls.append('jev')
            return message({'answers':{'technical_fit':{'score':1.6,'confidence':.9},'technical_fit__evidence':{'choice':'p1','confidence':.9},
                '__product_caution':{'choice':'yes','confidence':.9},'__product_caution__evidence':{'choice':'p1','confidence':.9}}},
                model=SCREENING_MODEL,input_tokens=100,output_tokens=50)
        calls.append('text')
        result=assessment(summary='The posting describes advertising auction software.',product_caution=BenefitFlag(value='yes',confidence=.9,evidence=['p1'],reason='Advertising auctions overlap your anti-interests.'))
        return message(result.model_dump_json(),input_tokens=100,output_tokens=50)
    with Store(db) as store,fake_client(respond) as client:
        with store.db:store.db.execute('UPDATE jobs SET description=?',('Build advertising auction software.',))
        settings.cv_context=store.settings(alice).cv_context
        settings.target_roles=store.settings(alice).target_roles
        store.save_settings(alice,settings);store.save_secret(alice,'anthropic','synthetic-only',Vault(key))
        run=store.enqueue(alice,'evaluate');claimed=store.claim()
        assert execute_run(store,Vault(key),claimed,client=client)=='complete'
        assert calls==['jev','text']
        snapshot=store.run_results(alice,run)[0]
        assert snapshot['ranking']['status']=='review' and snapshot['match']==8
        messages=digest_messages([snapshot],url='https://jobs.example.test/runs/'+run,status='complete',progress={},mode='evaluate',created_at=now())
        assert 'Product overlaps your anti-interests' in messages[0]['text']
        subject,plain,html=email_digests.content({'jobs':[snapshot],'run_id':run,'created_at':now(),'status':'complete'},'https://jobs.example.test')
        assert 'Product overlaps your anti-interests' in plain and 'Product overlaps your anti-interests' in html
        evaluation=store.latest_evaluation(alice,1)['id']
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        assert 'Product review' in client.get('/?view=review').text
        for path in ['/jobs/1','/runs/'+run,'/jobs/1/evaluations/'+str(evaluation)+'/view']:
            assert 'Product overlaps your anti-interests' in client.get(path).text


def test_search_setup_is_one_active_plan_and_applying_presets_replaces_it(platform):
    from job_radar.platform import discovery
    db,key,alice,_=platform
    with Store(db) as store:
        first=discovery.preset('backend');second=discovery.preset('frontend')
        with store.db:
            one=search_presets.insert(store,alice,'One',first);two=search_presets.insert(store,alice,'Two',second)
            search_presets.mutate(store,alice,one,1,'apply',version=search_presets.plan_version(store.settings(alice)))
            search_presets.mutate(store,alice,two,1,'apply',version=search_presets.plan_version(store.settings(alice)))
        assert store.settings(alice).searches==second and len(search_presets.listing(store,alice))==2
        store.enqueue(alice,'collect')
        with pytest.raises(ValueError,match='active run'):store.enqueue(alice,'evaluate')
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        page=client.get('/searches').text
        assert '<h1>Search setup.</h1>' in page
        assert 'data-search-plan' not in page
        page=client.get('/searches/advanced').text
        assert page.count('data-search-plan')==1
        assert 'Query 1' in page and 'Query 2' not in page
