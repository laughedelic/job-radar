"""Recommendation quality contracts: role duration, shared employment types, language mismatches, anti-interest precision and reasoning routing."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.api.client import FreehireClient
from job_radar.platform import discovery, search_preferences as prefs
from job_radar.platform.assessment_contract import assessment_schema
from job_radar.platform.evaluation import (
    Evaluator, MAX_OUTPUT, context, evaluation_key, screening_key, validated,
)
from job_radar.platform.models import (
    Assessment, BenefitFlag, Criterion, EMPLOYMENT_INSTRUCTIONS, Finding,
    LEGACY_LANGUAGE_INSTRUCTIONS, LEGACY_LOCATION_INSTRUCTIONS, LEGACY_PRODUCT_CATEGORY_OPTIONS,
    LANGUAGE_INSTRUCTIONS, PRODUCT_CATEGORY_OPTIONS, PRODUCT_CAUTION_THRESHOLD,
    SIMPLE_LOCATION_INSTRUCTIONS, Settings, dormant_criterion, neutral_requirement, score,
)
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.opportunities import triage_reasons
from job_radar.web.setup import collection_preferences_detail
from test_dashboard import platform, sign_in
from test_discovery_preferences import options_form
from anthropic_fakes import client as fake_client, envelope


def test_shared_employment_types_override_all_active_searches_and_collection(platform, payload):
    db, key, alice, _ = platform
    settings = Settings(
        searches=[
            discovery.DiscoverySearch(name='Backend', query='backend', employment_types=['contract']),
            discovery.DiscoverySearch(name='Platform', query='platform', employment_types=[]),
        ],
        search_preferences=prefs.SearchPreferences(employment_types=['full_time'], languages=['en']),
        collection_limit=1,
    )
    effective = discovery.effective_searches(settings)
    assert all(s.employment_types == ['full_time'] and s.posting_languages == ['en'] for s in effective)
    # Stored searches remain unmutated.
    assert settings.searches[0].employment_types == ['contract']
    calls = []

    def source(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={'data': [payload], 'meta': {'total': 1, 'limit': 1, 'offset': 0}})

    with Store(db) as store, FreehireClient(transport=httpx.MockTransport(source), interval=0, use_environment_token=False) as client:
        discovery.collect(store, client, settings, alice, lambda: False)
    assert len(calls) == 2
    assert all(c['employment_type'] == 'full_time' and c['posting_language'] == 'en' for c in calls)


def test_role_duration_preference_ui_persistence_validation_and_checklists(platform):
    db, key, alice, bob = platform
    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        page = web.get('/preferences/search').text
        assert 'name="contract_duration"' in page
        assert 'Unlimited duration (permanent)' in page
        assert 'Limited duration (fixed-term / contract)' in page

        bad = web.post('/preferences/search', data=options_form(csrf, contract_duration='forever'))
        assert bad.status_code == 400
        with Store(db) as store:
            assert store.settings(alice).search_preferences.contract_duration == 'any'

        ok = web.post('/preferences/search', data=options_form(csrf, employment_types=['full_time'], contract_duration='unlimited'))
        assert ok.status_code == 200
        with Store(db) as store:
            saved = store.settings(alice)
            assert saved.search_preferences.contract_duration == 'unlimited'
            assert saved.search_preferences.employment_types == ['full_time']
            assert store.settings(bob).search_preferences.contract_duration == 'any'
            assert 'Unlimited duration' in collection_preferences_detail(saved)

        overview = web.get('/overview').text
        assert 'Unlimited duration' in overview


def test_employment_fit_is_dormant_until_configured_and_mismatches_limited_contracts(row):
    default_settings = Settings()
    emp = next(c for c in default_settings.criteria if c.id == 'employment_fit')
    assert emp.enabled and dormant_criterion(emp, default_settings)
    assert 'employment_fit' not in {c.id for c in default_settings.active_criteria()}
    assert 'employment_fit' not in assessment_schema(default_settings, context(row, default_settings)['passages'])['properties']['findings']['properties']

    # Enabling contract_duration='unlimited' activates employment_fit and updates keys.
    base_keys = (evaluation_key(row, default_settings), screening_key(row, default_settings))
    restricted = Settings(search_preferences=prefs.SearchPreferences(employment_types=['full_time'], contract_duration='unlimited'))
    emp_active = next(c for c in restricted.criteria if c.id == 'employment_fit')
    assert not dormant_criterion(emp_active, restricted)
    assert neutral_requirement(emp_active, restricted)
    assert 'employment_fit' in {c.id for c in restricted.active_criteria()}
    state = context(row, restricted)
    assert state['candidate']['work_preferences_structured']['contract_duration'] == 'unlimited'
    assert 'employment_fit' in assessment_schema(restricted, state['passages'])['properties']['findings']['properties']
    assert 'not_applicable' in assessment_schema(restricted, state['passages'])['properties']['findings']['properties']['employment_fit']['properties']['value']['enum']
    assert (evaluation_key(row, restricted), screening_key(row, restricted)) != base_keys

    # Verified unmet on 1-year contract -> excluded (AI mismatch).
    def make_findings(emp_value, emp_reason=''):
        return [
            Finding(criterion_id='location', value='met', confidence=0.95, evidence=['p1']),
            Finding(criterion_id='engineering_role', value='met', confidence=0.95, evidence=['p1']),
            Finding(criterion_id='language_fit', value='not_applicable', confidence=0.95, evidence=['p1']),
            Finding(criterion_id='employment_fit', value=emp_value, confidence=0.95, evidence=['p1'], reason=emp_reason),
            Finding(criterion_id='technical_fit', value=8, confidence=0.9, evidence=['p1']),
        ]

    checked = validated(Assessment(findings=make_findings('unmet', 'Advertised as a 1-year fixed-term contract.'), provider='jev+anthropic', stage='complete'), restricted, state['passages'])
    rank = score(checked.model_dump(), restricted)
    assert rank['status'] == 'excluded' and rank['unmet'] == ['Employment & duration fit']
    reasons = triage_reasons({'state': 'new', 'pending': False, 'ranking': rank, 'assessment': checked.model_dump()}, restricted)
    assert reasons == [{'label': 'Employment & duration fit', 'detail': 'Advertised as a 1-year fixed-term contract.'}]

    # Silent permanent posting -> not_applicable -> match (no review noise).
    checked_na = validated(Assessment(findings=make_findings('not_applicable'), provider='jev+anthropic', stage='complete'), restricted, state['passages'])
    assert score(checked_na.model_dump(), restricted)['status'] == 'match'

    # Truncated posting cannot use not_applicable.
    truncated_passages = context(row | {'description': 'Backend role...'}, restricted)['passages']
    checked_trunc = validated(Assessment(findings=make_findings('not_applicable'), provider='jev+anthropic', stage='complete'), restricted, truncated_passages)
    assert next(f for f in checked_trunc.findings if f.criterion_id == 'employment_fit').value == 'unknown'


def test_language_fit_mismatches_unlisted_mandatory_languages_when_working_languages_selected(row):
    def make_lang_findings():
        return [
            Finding(criterion_id='location', value='met', confidence=0.95, evidence=['p1']),
            Finding(criterion_id='engineering_role', value='met', confidence=0.95, evidence=['p1']),
            Finding(criterion_id='language_fit', value='unmet', confidence=0.95, evidence=['p1'], reason='Mandatory Chinese is outside working languages.'),
            Finding(criterion_id='technical_fit', value=8, confidence=0.9, evidence=['p1']),
        ]

    # Closed-world when user explicitly selected working languages.
    with_langs = Settings(search_preferences=prefs.SearchPreferences(languages=['en', 'de']))
    passages = context(row, with_langs)['passages']
    checked = validated(Assessment(findings=make_lang_findings(), provider='jev+anthropic', stage='complete'), with_langs, passages)
    lang = next(f for f in checked.findings if f.criterion_id == 'language_fit')
    assert lang.value == 'unmet'
    rank = score(checked.model_dump(), with_langs)
    assert rank['status'] == 'excluded' and rank['unmet'] == ['Language requirements']

    # Open-world fallback remains when working_languages is empty (CV-only mode).
    without_langs = Settings(search_preferences=prefs.SearchPreferences(languages=[]))
    checked_open = validated(Assessment(findings=make_lang_findings(), provider='jev+anthropic', stage='complete'), without_langs, context(row, without_langs)['passages'])
    lang_open = next(f for f in checked_open.findings if f.criterion_id == 'language_fit')
    assert lang_open.value == 'unknown'
    assert score(checked_open.model_dump(), without_langs)['status'] == 'review'


def test_product_caution_requires_confidence_threshold_and_explicit_non_expansion(row):
    settings = Settings(
        salary_min=0,
        product_anti_interests='old-school banks',
        criteria=[Criterion(id='technical_fit', name='Technical fit', kind='rating', instructions='Compare explicit technical scope.')],
    )
    state = context(row, settings)
    assert 'NEVER broaden a narrow sub-sector' in state['instructions']
    assert 'crypto / web3' in PRODUCT_CATEGORY_OPTIONS

    low_conf = validated(
        Assessment(
            findings=[Finding(criterion_id='technical_fit', value=8, confidence=0.9, evidence=['p1'])],
            product_caution=BenefitFlag(value='yes', confidence=PRODUCT_CAUTION_THRESHOLD - 0.1, evidence=['p1'], reason='Vague financial overlap.'),
        ),
        settings,
        state['passages'],
    )
    low_rank = score(low_conf.model_dump(), settings)
    assert low_rank['status'] == 'match' and not low_rank.get('cautions')

    high_conf = validated(
        Assessment(
            findings=[Finding(criterion_id='technical_fit', value=8, confidence=0.9, evidence=['p1'])],
            product_caution=BenefitFlag(value='yes', confidence=PRODUCT_CAUTION_THRESHOLD, evidence=['p1'], reason='Traditional retail bank core ledger.'),
        ),
        settings,
        state['passages'],
    )
    high_rank = score(high_conf.model_dump(), settings)
    assert high_rank['status'] == 'review' and high_rank.get('cautions') == ['Product overlaps your anti-interests']


def test_legacy_untouched_criteria_upgrade_transparently_while_preserving_custom_edits():
    legacy_payload = Settings().model_dump()
    legacy_payload['criteria'] = [
        c for c in legacy_payload['criteria'] if c['id'] != 'employment_fit'
    ]
    for c in legacy_payload['criteria']:
        if c['id'] == 'location':
            c['instructions'] = LEGACY_LOCATION_INSTRUCTIONS
        elif c['id'] == 'language_fit':
            c['instructions'] = LEGACY_LANGUAGE_INSTRUCTIONS
        elif c['id'] == 'product_category':
            c['options'] = list(LEGACY_PRODUCT_CATEGORY_OPTIONS)
    upgraded = Settings.model_validate(legacy_payload)
    by_id = {c.id: c for c in upgraded.criteria}
    assert by_id['location'].instructions == SIMPLE_LOCATION_INSTRUCTIONS
    assert by_id['language_fit'].instructions == LANGUAGE_INSTRUCTIONS
    assert by_id['product_category'].options == PRODUCT_CATEGORY_OPTIONS
    assert by_id['employment_fit'].instructions == EMPLOYMENT_INSTRUCTIONS

    # Custom edits are never overwritten.
    custom_payload = Settings().model_dump()
    for c in custom_payload['criteria']:
        if c['id'] == 'location':
            c['instructions'] = 'My custom location rubric.'
    custom = Settings.model_validate(custom_payload)
    assert next(c for c in custom.criteria if c.id == 'location').instructions == 'My custom location rubric.'


def test_ai_effort_parameter_and_cache_separation(row):
    default_low = Settings()
    high = Settings(ai_effort='high')
    assert default_low.ai_effort == 'low'
    assert 'ai_effort' not in default_low.evaluation_config()
    assert high.evaluation_config()['ai_effort'] == 'high'
    with pytest.raises(ValueError):
        Settings(ai_effort='none')  # Claude effort has no "off" level.
    # Screening cache is shared; final evaluation key separates effort levels.
    assert screening_key(row, high) == screening_key(row, default_low)
    assert evaluation_key(row, high) != evaluation_key(row, default_low)

    captured = {}
    minimal = Settings(
        criteria=[Criterion(id='technical_fit', name='Technical fit', kind='rating', instructions='Compare explicit technical scope.')],
    )
    with fake_client(lambda _: pytest.fail('No network')) as client:
        evaluator = Evaluator(None, None, 'owner', 'run', minimal, client=client)

        def fake_request(stage, payload):
            captured[stage] = payload
            return envelope({
                'findings': {'technical_fit': {'value': 8, 'confidence': 0.9, 'evidence': ['p1'], 'reason': 'Strong fit.'}},
                'position_summary': 'Backend engineer.', 'fit_summary': 'Good match.',
                'concerns': [], 'questions': [],
                'bonus': {'value': 'unknown', 'confidence': 0, 'evidence': [], 'reason': 'Unstated.'},
                'equity': {'value': 'unknown', 'confidence': 0, 'evidence': [], 'reason': 'Unstated.'},
            })

        evaluator.request = fake_request
        evaluator.text(context(row, minimal))
    assert captured['text']['output_config']['effort'] == 'low'
    assert captured['text']['max_tokens'] == MAX_OUTPUT
