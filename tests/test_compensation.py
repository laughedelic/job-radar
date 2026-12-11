import json

import pytest
from fastapi.testclient import TestClient

from job_radar.platform.compensation import base_target
from job_radar.platform.evaluation import Evaluator, context, rule_assessment, validated
from job_radar.platform.models import Assessment, BenefitFlag, Finding, Settings, score
from job_radar.platform.security import Vault
from job_radar.platform.inbox import inbox
from job_radar.platform.results import record_result, save_evaluation
from job_radar.platform.store import Store
from job_radar.storage.repository import now
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from anthropic_fakes import SCREENING_MODEL, TEXT_MODEL, client as fake_client, message, prompt


@pytest.mark.parametrize('lower,upper,expected', [
    (100000, 140000, 10), (140000, 170000, 10), (100000, 120000, 10),
    (120000, 120000, 10), (100000, 119999, 0), (None, 140000, 10),
    (None, 110000, 0), (140000, None, 10), (120000, None, 10),
    (100000, None, None), (None, None, None), (140000, 100000, None),
    (-1, 140000, None), (100000, float('inf'), None), (True, 140000, None),
])
def test_target_compares_the_reachable_upper_bound_not_the_minimum(lower, upper, expected):
    pay = dict(salary_min=lower, salary_max=upper, salary_kind='base', salary_currency='EUR', salary_period='year')
    assert base_target(pay, 120000, 'EUR')['value'] == expected


@pytest.mark.parametrize('change', [dict(salary_kind='total'), dict(salary_kind='unspecified'), dict(salary_currency='XYZ'), dict(salary_period='month')])
def test_bonus_equity_or_incomparable_pay_cannot_fill_the_base_salary_gap(change):
    pay = dict(salary_min=100000, salary_max=140000, salary_kind='base', salary_currency='EUR', salary_period='year') | change
    assert base_target(pay, 120000, 'EUR')['value'] is None


@pytest.mark.parametrize('source_currency,lower,upper,target_currency,target,expected', [
    ('GBP', 100000, 140000, 'EUR', 100000, 10),
    ('GBP', 60000, 80000, 'EUR', 100000, 0),
    ('USD', 100000, 140000, 'EUR', 120000, 10),
    ('USD', 90000, 110000, 'EUR', 120000, 0),
    ('CHF', 110000, 130000, 'EUR', 120000, 10),
    ('EUR', 100000, 120000, 'GBP', 95000, 10),
    ('GBP', 100000, None, 'EUR', 100000, 10),
    ('GBP', 70000, None, 'EUR', 100000, None),
])
def test_supported_foreign_currencies_convert_approximately(source_currency, lower, upper, target_currency, target, expected):
    pay = dict(salary_min=lower, salary_max=upper, salary_kind='base', salary_currency=source_currency, salary_period='year')
    result = base_target(pay, target, target_currency)
    assert result['value'] == expected
    if expected is not None:
        assert 'Approximately' in result['reason']
        assert source_currency in result['reason'] and target_currency in result['reason']


def test_rule_and_ai_results_use_the_same_target_rule_and_zero_disables_it(row):
    settings = Settings(salary_min=120000)
    job = row | dict(salary_min=100000, salary_max=140000, salary_kind='base', salary_currency='EUR', salary_period='year')
    baseline = rule_assessment(job, settings)
    ai = validated(Assessment(findings=[Finding(criterion_id='compensation_fit', value=2, confidence=.9, evidence=['p1'])]), settings, context(job, settings)['passages'])
    for result in [baseline, ai]:
        finding = next(f for f in result.findings if f.criterion_id == 'compensation_fit')
        assert finding.value == 10 and finding.evidence[0].startswith(('p0', '[p0]'))
    assert baseline.bonus.value == baseline.equity.value == 'unknown'
    settings.salary_min = 0
    assert 'compensation_fit' not in [c['id'] for c in score(ai.model_dump(), settings)['components']]
    assert any(c['id'] == 'compensation_fit' for c in score(ai.model_dump(), settings, {'compensation_fit': 7})['components'])


@pytest.mark.parametrize('text,expected', [
    ('Annual base salary: EUR 100,000–140,000 plus bonus and equity.', 10),
    ('Base salary: 100.000–140.000 EUR per year.', 10),
    ('Jährliches Grundgehalt: 100.000–140.000 EUR.', 10),
    ('Annual base salary: EUR 80–100k.', 0),
    ('Annual base salary: EUR 130000.', 10),
    ('Annual base salary: EUR 100000.', 0),
    ('Annual base salary: USD 100000–140000.', 10),
    ('Annual base salary: £100,000–£140,000.', 10),
    ('Annual base salary: £60,000–£80,000.', 0),
    ('Annual base salary: CHF 110,000–130,000.', 10),
    ('Annual total compensation: EUR 100000–140000.', None),
    ('Salary: EUR 100000–140000 per year.', None),
    ('Base salary: EUR 10000 per month.', None),
    ('Annual base salary: EUR 10000 per month.', None),
    ('Annual base salary: EUR 100000–140000 for B2B contractors.', None),
    ('Annual base salary: EUR 100000 (up to EUR 140000).', None),
    ('Annual base salary: EUR 100000 or more.', None),
    ('Minimum annual base salary: EUR 100000.', None),
    ('Annual base salary: EUR 100000–USD 140000.', None),
    ('Not an annual base salary: EUR 140000.', None),
    ('Annual base salary: EUR 100000. Annual base salary: EUR 140000.', None),
])
def test_real_ingested_posting_pay_is_cited_and_ambiguous_pay_stays_unknown(payload, repo, text, expected):
    from job_radar.models import WireJob
    from job_radar.ingestion.normalize import normalize
    payload['description'] = '<p>' + text + '</p>'
    row = normalize(WireJob.model_validate(payload), payload)
    ident, _ = repo.upsert(row, 'S01')
    job = dict(repo.db.execute('SELECT * FROM jobs WHERE id=?', (ident,)).fetchone())
    assert job['salary_kind'] != 'base'
    settings = Settings(salary_min=120000)
    passages = context(job, settings)['passages']
    ai = validated(Assessment(), settings, passages)
    for result in (rule_assessment(job, settings), ai):
        finding = next(f for f in result.findings if f.criterion_id == 'compensation_fit')
        assert finding.value == expected
        if expected is not None:
            assert finding.evidence and finding.evidence[0].startswith(('p1', '[p1]'))


def test_pay_claim_crossing_passage_boundaries_cites_both_parts(row):
    settings = Settings(salary_min=120000)
    job = row | {'description': 'x '*590+'Annual base salary: EUR 100000–140000 per year.'}
    result = validated(Assessment(), settings, context(job, settings)['passages'])
    finding = next(f for f in result.findings if f.criterion_id == 'compensation_fit')
    assert finding.value == 10
    assert [e[:4] for e in finding.evidence] == ['[p1]', '[p2]']


@pytest.mark.parametrize('refs,expected', [([], 'unknown'), (['p0'], 'unknown'), (['c1'], 'unknown'), (['p999'], 'unknown'), (['p1'], 'yes')])
def test_benefit_flags_need_direct_posting_evidence(row, refs, expected):
    settings = Settings()
    job = row | {'description': 'Annual cash bonus and employee RSUs are offered, subject to eligibility.'}
    state = context(job, settings)
    state['passages']['c1'] = 'Company-wide stock awards, not an offer for this vacancy.'
    result = validated(Assessment(bonus=BenefitFlag(value='yes', confidence=.9, evidence=refs), equity=BenefitFlag(value='yes', confidence=.8, evidence=refs)), settings, state['passages'])
    assert result.bonus.value == result.equity.value == expected
    if expected == 'yes':
        assert result.bonus.evidence[0].startswith('[p1] Annual cash bonus')
    else:
        assert result.bonus.confidence == result.equity.confidence == 0


def test_absence_and_legacy_assessments_are_unknown_and_flags_do_not_affect_match(row):
    settings = Settings()
    absent = Assessment.model_validate({'findings': [], 'summary': 'Historical summary'})
    assert absent.bonus.value == absent.equity.value == 'unknown'
    rank = score(absent.model_dump(), settings)
    absent.bonus = BenefitFlag(value='yes', confidence=.9, evidence=['p1'])
    absent.equity = BenefitFlag(value='no', confidence=.9, evidence=['p1'])
    assert score(absent.model_dump(), settings) == rank
    result = validated(absent, settings, {'p1': 'No employee equity awards are offered.'})
    assert result.equity.value == 'no'


@pytest.mark.parametrize('stage', ['jev', 'text'])
def test_both_ai_stages_extract_separate_flags_without_extra_requests(platform, stage):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        store.save_secret(alice, 'anthropic', 'synthetic-test-key', vault)
        run = store.enqueue(alice, 'evaluate')
        job = dict(store.db.execute('SELECT * FROM jobs').fetchone()) | {'description': 'An annual cash bonus is offered. No employee equity awards are offered.'}
        settings = store.settings(alice)
        state = context(job, settings)
        assert 'salary_max' not in state['candidate']
        calls = []
        def transport(request):
            payload = json.loads(request.content); calls.append(payload)
            if stage == 'jev':
                answers = {}
                for cid, question in prompt(request)['questions'].items():
                    if cid.endswith('__evidence'):
                        answer = dict(choice='p1', confidence=.9)
                    elif cid.startswith('__benefit_'):
                        answer = dict(choice='yes' if cid.endswith('bonus') else 'no', confidence=.9)
                    elif question['type'] == 'score':
                        answer = dict(score=1.5, confidence=.9)
                    else:
                        answer = dict(choice='met' if 'met' in question['criteria'] else 'o0', confidence=.9)
                    answers[cid] = answer
                body = {'answers': answers}
            else:
                properties = payload['output_config']['format']['schema']['properties']
                assert 'bonus' in properties and 'equity' in properties
                result = Assessment(findings=[Finding(criterion_id=c.id, value='unknown' if c.kind=='requirement' else None)
                    for c in settings.active_criteria()], bonus=BenefitFlag(value='yes', confidence=.9, evidence=['p1']), equity=BenefitFlag(value='no', confidence=.9, evidence=['p1']))
                body = result.model_dump_json()
            return message(body, model=SCREENING_MODEL if stage == 'jev' else TEXT_MODEL, input_tokens=100, output_tokens=50)
        with fake_client(transport) as client:
            evaluator = Evaluator(store, vault, alice, run, settings, client)
            result = evaluator.jev(state) if stage == 'jev' else evaluator.text(state)
        assert len(calls) == 1
        assert result.bonus.value == 'yes' and result.equity.value == 'no'
        assert all(flag.evidence[0].startswith('[p1]') for flag in [result.bonus, result.equity])
        assert store.db.execute('SELECT count(*) FROM usage_ledger').fetchone()[0] == 1


def test_single_target_ui_accepts_a_high_target_without_retired_maximum(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        page = client.get('/preferences/compensation')
        assert 'Minimum base salary target' in page.text
        assert 'name="salary_max"' not in page.text
        response = client.post('/preferences/compensation', data={'csrf': csrf, 'background': 'Backend engineer', 'country': 'DE', 'currency': 'EUR', 'salary_min': '200000'})
        assert response.status_code == 200
        with Store(db) as store:
            settings = store.settings(alice)
            assert settings.salary_min == 200000
            assert 'salary_max' not in settings.model_dump() and 'salary_max' not in settings.evaluation_config()
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()




def test_benefits_render_in_current_views_saved_runs_history_export_and_telegram(platform):
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.telegram import digest_messages
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        with store.db:
            store.db.execute('UPDATE jobs SET description=? WHERE id=1', ('Employment in Germany. Annual cash bonus. No employee equity awards. <script>untrusted</script>',))
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        result = Assessment(summary='Own backend systems.', findings=[Finding(criterion_id=c.id, value='met' if c.kind == 'requirement' else 8 if c.kind == 'rating' else None, confidence=.9, evidence=['p1']) for c in settings.criteria],
            bonus=BenefitFlag(value='yes', confidence=.9, evidence=['p1']), equity=BenefitFlag(value='no', confidence=.9, evidence=['p1']))
        result = validated(result, settings, context(job, settings)['passages'])
        save_evaluation(store, alice, job, evaluation_key(job, settings), result, settings)
        evaluation = store.latest_evaluation(alice, 1)['id']
        run = store.enqueue(alice, 'evaluate')
        record_result(store, alice, run, job, result, settings)
        with store.db:
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?", (run,))
        snapshot = store.run_results(alice, run)[0]
        messages = digest_messages([snapshot], url='https://jobs.example.test/runs/'+run, status='complete', progress={}, mode='evaluate', created_at=now())
        assert 'Bonuses' in messages[0]['text'] and 'Equity' not in messages[0]['text']
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        for path in ['/', '/jobs/1', '/runs/'+run, f'/jobs/1/evaluations/{evaluation}/view']:
            response = client.get(path)
            assert response.status_code == 200, path
            assert '<span class="tag tone-positive">Bonuses</span>' in response.text or 'Bonuses' in response.text
            if path in ['/', '/runs/'+run]:
                assert '<span class="tag tone-positive">Bonuses</span>' in response.text
                assert 'Equity' not in response.text and 'Bonuses: Unknown' not in response.text and 'Equity: Unknown' not in response.text
            else:
                assert 'Bonuses' in response.text and 'Equity' in response.text
            assert '<script>untrusted</script>' not in response.text
        data = client.get('/export').json()[0]
        assert data['assessment']['bonus']['value'] == 'yes'
        assert data['assessment']['equity']['value'] == 'no'
        sign_in(client, 'bob@example.test')
        assert client.get('/export').json()[0]['assessment']['bonus']['value'] == 'unknown'
        assert client.get('/runs/'+run).status_code == 404


@pytest.mark.parametrize('kind', ['requirement', 'label'])
def test_incomparable_pay_stays_unknown_when_the_builtin_criterion_type_is_customized(row, kind):
    from job_radar.platform.models import Criterion
    criterion = Criterion(id='compensation_fit', name='Pay', kind=kind, instructions='Verify the disclosed annual base salary.', options=['fits', 'below'] if kind == 'label' else [])
    settings = Settings(criteria=[criterion], auto_reject=True)
    job = row | dict(salary_min=100000, salary_max=140000, salary_kind='total', salary_period='year', salary_currency='EUR')
    result = validated(Assessment(findings=[Finding(criterion_id='compensation_fit', value='unmet' if kind == 'requirement' else 'fits', confidence=1, evidence=['p1'])]), settings, context(job, settings)['passages'])
    assert result.findings[0].value is None
    assert score(result.model_dump(), settings)['status'] != 'excluded'
