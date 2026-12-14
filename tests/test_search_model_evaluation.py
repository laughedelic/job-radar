"""The live evaluation helper must reserve costs, avoid retries and default offline."""
import importlib.util
import json
from pathlib import Path

import pytest

from anthropic_fakes import client as fake_client, error, message

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pilot():
    spec = importlib.util.spec_from_file_location('search_model_pilot', ROOT/'scripts/evaluate_search_models.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_case():
    return json.loads((ROOT/'tests/fixtures/search-model-profiles.json').read_text())[0]


def test_pilot_defaults_to_offline_without_reading_credentials_or_network(pilot, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError('Offline preflight accessed a credential or network')
    monkeypatch.setattr(pilot, 'dotenv_values', forbidden)
    monkeypatch.setattr(pilot, 'execute_pilot', forbidden)
    monkeypatch.setattr('sys.argv', ['evaluate_search_models.py'])
    pilot.main()
    assert 'offline_preflight' in capsys.readouterr().out


def test_pilot_uses_both_configs_and_retains_accounted_cost_without_changing_app_default(pilot, tmp_path):
    calls = []
    answer = {'summary': 'Backend and platform roles.', 'roles': [
        {'name': 'Backend', 'purpose': 'Backend titles.', 'terms': ['backend engineer', 'backend developer'], 'categories': []},
        {'name': 'Platform', 'purpose': 'Platform titles.', 'terms': ['platform engineer', 'site reliability engineer'], 'categories': []}]}
    def provider(request):
        calls.append(json.loads(request.content))
        return message(answer, model=calls[-1]['model'], ident='msgsynthetic1', input_tokens=100, output_tokens=100)
    output = tmp_path/'report.json'
    with fake_client(provider) as client:
        report = pilot.execute_pilot([fixture_case()], output, .5, 'synthetic-private-key', client=client, directory=tmp_path/'data')
    assert len(calls) == 2
    assert [call['model'] for call in calls] == list(pilot.MODELS)
    assert all(call['output_config']['effort'] == 'medium' for call in calls)
    assert calls[0]['messages'] == calls[1]['messages'] and calls[0]['system'] == calls[1]['system']
    assert calls[0]['output_config'] == calls[1]['output_config']
    assert all(row['status']=='accepted' and row['ledger_status']=='complete' for row in report['records'])
    # 100 input and 100 output tokens at Sonnet 5.5 and Opus 5.5 list prices.
    assert sum(row['charged_usd'] for row in report['records']) == pytest.approx(.0012 + .0024)
    assert all(summary['accepted']==1 for summary in report['summary'].values())
    assert 'synthetic-private-key' not in output.read_text()
    assert pilot.search_suggestions.MODEL == 'claude-opus-5-5'


def test_systemic_failure_stops_pilot_without_retry_and_retains_reservation(pilot, tmp_path):
    calls = []
    def provider(request):
        calls.append(request)
        return error(503, 'api_error', text='Untrusted body')
    output = tmp_path/'report.json'
    with fake_client(provider) as client:
        report = pilot.execute_pilot([fixture_case()], output, .5, 'synthetic-key', client=client, directory=tmp_path/'data')
    assert len(calls) == 1 and report['stop_reason'] == 'systemic_failure_no_retry'
    record = report['records'][0]
    assert record['charged_usd'] is None and record['reserved_usd'] > 0 and record['ledger_status'] == 'uncertain'
    assert report['summary'][record['model']]['held_or_uncertain_usd'] == record['reserved_usd']
    assert 'Untrusted body' not in output.read_text()


def test_budget_prevents_any_provider_call(pilot, tmp_path):
    def forbidden(request):
        raise AssertionError('Budget exhausted before the first request')
    with fake_client(forbidden) as client:
        report = pilot.execute_pilot([fixture_case()], tmp_path/'report.json', .001, 'synthetic-key',
            client=client, directory=tmp_path/'data')
    assert report['stop_reason'] == 'budget_reservation_limit' and report['records'] == []


def test_invalid_role_terms_keep_cost_and_provider_reference_for_diagnosis(pilot, tmp_path):
    answer = {'summary':'Design roles.', 'roles':[{'name':'Design','purpose':'Design titles.',
        'terms':['UX/UI Designer'],'categories':[]}]}
    def provider(request):
        return message(answer, model=json.loads(request.content)['model'], ident='msgsynthetic2', input_tokens=100, output_tokens=100)
    output = tmp_path/'report.json'
    with fake_client(provider) as client:
        report = pilot.execute_pilot([fixture_case()], output, .5, 'synthetic-key', client=client, directory=tmp_path/'data')
    assert all(row['status']=='invalid_plan' for row in report['records'])
    assert all(row['response_id']=='msgsynthetic2' and row['charged_usd'] > 0 for row in report['records'])
    assert all(row['ledger_status']=='complete' and row['validation_errors'] for row in report['records'])
    assert json.loads(output.read_text())['in_flight'] is None
