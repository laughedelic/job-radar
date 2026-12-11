"""Known-only Match, exact stock upgrades and isolated optional requirements."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from job_radar.platform.evaluation import (Evaluator, context, evaluation_key, screening_key,
    screening_config, key_builder, validated, EVALUATOR_VERSION, SCREENING_VERSION)
from job_radar.platform.models import Assessment, Criterion, Finding, Settings, fingerprint, score
from job_radar.platform.store import Store
from job_radar.platform.security import Vault
from job_radar.filtering.classifier import VERSION
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from anthropic_fakes import envelope


def rating(cid, weight):
    return Criterion(id=cid, name=cid, kind='rating', weight=weight, instructions='Compare explicitly supplied evidence.')


@pytest.mark.parametrize('unknown',[None, 'unknown', '', True, -1, 11, float('nan'), float('inf')])
def test_unknown_rating_never_changes_known_score_or_blocks_match(unknown):
    settings=Settings(criteria=[rating('known',4), rating('missing',96)],)
    result={'findings':[{'criterion_id':'known','value':8}, {'criterion_id':'missing','value':unknown}]}
    rank=score(result,settings)
    assert rank['match']==8 and rank['status']=='match' and rank['coverage']==.04
    assert [c['id'] for c in rank['components']]==['known']


def test_zero_is_real_evidence_zero_weights_are_dormant_and_requirements_still_review():
    settings=Settings(criteria=[rating('known',4),rating('missing',2),rating('disabled',0)],equity_expected=True,equity_weight=0)
    result={'findings':[{'criterion_id':'known','value':0},{'criterion_id':'disabled','value':10}]}
    rank=score(result,settings)
    assert rank['match']==0 and rank['status']=='match' and len(rank['components'])==1
    assert score({'findings':[]},settings)['match'] is None
    settings.criteria.append(Criterion(id='requirement',name='Must have',kind='requirement',instructions='Check a stated mandatory requirement.'))
    rank=score(result,settings)
    assert rank['match']==0 and rank['status']=='review' and rank['unknown']==['Must have']
    assert score(result,settings,{'missing':10})['match']==3.3


def test_new_defaults_and_known_only_formula():
    settings=Settings(equity_expected=True,salary_min=105000)
    criteria={c.id:c for c in settings.criteria}
    assert {c.id:c.weight for c in settings.criteria if c.kind=='rating'}=={'technical_fit':4,'compensation_fit':2}
    assert 'product_interest' not in criteria
    assert criteria['compensation_fit'].name=='Salary target fit'
    assert not criteria['education_fit'].enabled and criteria['language_fit'].enabled
    assert criteria['specialization'].name=='Type of work' and 'frontend' in criteria['specialization'].options
    assert 'healthcare' in criteria['product_category'].options
    values={'findings':[{'criterion_id':'technical_fit','value':8},{'criterion_id':'compensation_fit','value':10},{'criterion_id':'product_interest','value':2}]}
    assert score(values,settings)['match']==8.7  # (4*8+2*10)/6; retired product_interest ignored, equity unknown.
    assert [c['id'] for c in score(values,settings)['components']]==['technical_fit','compensation_fit']






@pytest.mark.parametrize('cid',['education_fit','language_fit'])
def test_optional_checks_have_neutral_absence_but_unknown_stated_qualifications(row,cid):
    settings=Settings(auto_reject=True)
    criterion=next(c for c in settings.criteria if c.id==cid);criterion.enabled=True
    settings.criteria=[rating('known',4),criterion]
    passages=context(row,settings)['passages']
    def finding(value,refs=['p1']):
        return validated(Assessment(findings=[Finding(criterion_id=cid,value=value,confidence=.99,evidence=refs),Finding(criterion_id='known',value=8,confidence=.9,evidence=['p1'])]),settings,passages)
    neutral=finding('not_applicable');rank=score(neutral.model_dump(),settings)
    assert rank['status']=='match' and rank['match']==8 and not rank['unknown']
    assert score(finding('unknown').model_dump(),settings)['status']=='review'
    assert score(finding('not_applicable',['p0']).model_dump(),settings)['status']=='review'
    if cid=='language_fit':
        rank=score(finding('unmet').model_dump(),settings)
        assert rank['status']=='review' and not rank['unmet']
    criterion.instructions='My own must-have rubric, never neutral.'
    assert score(finding('not_applicable').model_dump(),settings)['status']=='review'


@pytest.mark.parametrize('stage',['jev','text'])
def test_both_provider_contracts_support_optional_checks_without_live_calls(platform,row,stage):
    db,key,alice,_=platform
    settings=Settings();settings.criteria=[c for c in settings.criteria if c.id=='language_fit']
    captured={}
    with Store(db) as store:
        evaluator=Evaluator(store,Vault(key),alice,'mock-only',settings)
        def request(kind,payload):
            captured.update(payload)
            if kind=='jev':return envelope({'answers':{'language_fit':{'choice':'not_applicable','confidence':.9},'language_fit__evidence':{'choice':'p1','confidence':.9}}})
            return envelope({'findings':[{'criterion_id':'language_fit','value':'not_applicable','confidence':.9,'evidence':['p1']}]})
        evaluator.request=request
        state=context(row,settings)
        try:result=getattr(evaluator,stage)(state)
        finally:evaluator.close()
        assert result.findings[0].value=='not_applicable'
        assert 'Language requirements check' in state['instructions']
        assert 'mark the enabled Hiring eligibility (location) requirement unknown' not in state['instructions']
        if stage=='jev':assert 'not_applicable' in json.loads(captured['messages'][-1]['content'])['questions']['language_fit']['criteria']
        else:assert 'not_applicable is also allowed' in captured['system']
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_weights_page_has_no_coverage_gate_and_ignores_stale_threshold_posts(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as web:
        csrf=sign_in(web)
        page=web.get('/weights')
        assert 'name="minimum_coverage"' not in page.text and 'Unknown details are excluded' in page.text
        with Store(db) as store:
            before=store.settings(alice);other=store.settings(bob).model_dump_json()
        assert web.post('/weights',data={'csrf':csrf,'weight_technical_fit':'5','minimum_coverage':'1','user_id':bob}).status_code==200
        with Store(db) as store:
            current=store.settings(alice)
            assert next(c for c in current.criteria if c.id=='technical_fit').weight==5
            assert store.settings(bob).model_dump_json()==other
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()




def test_evaluator_truncation_cannot_establish_absence_of_a_requirement(row):
    settings=Settings();settings.criteria=[c for c in settings.criteria if c.id=='language_fit']
    passages=context(row|{'description':'A'*50000},settings)['passages']
    result=validated(Assessment(findings=[Finding(criterion_id='language_fit',value='not_applicable',confidence=.99,evidence=['p1'])]),settings,passages)
    assert result.findings[0].value=='unknown'
