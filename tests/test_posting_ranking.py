"""Ranking uses advertised fit; employer promises and personal company opinions cannot score."""
import json

import pytest

from job_radar.platform.evaluation import Evaluator, context, validated
from job_radar.platform.models import Assessment, Finding, Settings
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from test_dashboard import platform
from anthropic_fakes import client as fake_client, envelope

UNCONFIGURED_CRITERIA={'unconfigured_dimension'}










def test_marketing_promises_never_produce_growth_or_company_scores_or_prove_technical_scope(row):
    settings=Settings()
    job=row | {'description':'We promise incredible career growth, continuous learning, a supportive team and fast promotion.'}
    passages=context(job,settings)['passages']
    assessment=Assessment(findings=[Finding(criterion_id=cid,value=10,confidence=.99,evidence=['p1']) for cid in UNCONFIGURED_CRITERIA]+[Finding(criterion_id='technical_fit',value=10,confidence=.99,evidence=['p0'])])
    result=validated(assessment,settings,passages)
    assert not UNCONFIGURED_CRITERIA.intersection(f.criterion_id for f in result.findings)
    assert next(f for f in result.findings if f.criterion_id=='technical_fit').value is None
    instructions=context(job,settings)['instructions']
    assert 'potentially misleading' in instructions and 'not that it is true' in instructions
    assert 'Do not reward promises' in instructions and 'interview questions' in instructions


def test_both_ai_stages_exclude_retired_questions_and_share_source_claim_policy(platform):
    db,key,user,*_=platform
    with Store(db) as store:
        settings=store.settings(user);settings.salary_min=0
        run=store.enqueue(user,'evaluate')
        row=dict(store.db.execute('SELECT * FROM jobs').fetchone())
        state=context(row,settings)
        captured=[]
        def request(stage,payload):
            captured.append((stage,payload))
            if stage=='jev':
                answers={}
                for cid,q in json.loads(payload['messages'][-1]['content'])['questions'].items():
                    if q['type']=='score':answers[cid]={'score':1.4,'confidence':.8}
                    else:answers[cid]={'choice':'p1' if cid.endswith('__evidence') else 'unknown','confidence':.8}
                return envelope({'answers':answers})
            return envelope(Assessment(
                findings=[Finding(criterion_id=c.id,value='unknown' if c.kind=='requirement' else None)
                          for c in settings.active_criteria()],
                summary='The posting describes backend services.').model_dump_json())
        with fake_client(lambda _:pytest.fail('No external provider')) as client:
            evaluator=Evaluator(store,Vault(key),user,run,settings,client=client)
            evaluator.request=request
            evaluator.jev(state);evaluator.text(state)
        questions=json.loads(captured[0][1]['messages'][-1]['content'])['questions']
        assert not UNCONFIGURED_CRITERIA.intersection(questions)
        prompt=json.loads(captured[1][1]['messages'][-1]['content'])
        assert not UNCONFIGURED_CRITERIA.intersection(c['id'] for c in prompt['criteria'])
        assert 'potentially misleading' in captured[0][1]['system']
        for question in questions.values():
            assert 'potentially misleading' not in question['instructions']
        assert 'whether the employer tells the truth' in captured[1][1]['system']
        assert 'Do not reward promises' in captured[1][1]['system'] and 'instructions' not in prompt['state']
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
