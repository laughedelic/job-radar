"""Provider contracts, private diagnostics, missing data and bounded failures."""
import json

import httpx2
import pytest
from fastapi.testclient import TestClient

from job_radar.platform.provider_protocol import Diagnostic, ObjectJSONError, object_json
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from anthropic_fakes import client as fake_client, content, error, kind, message, replace_content, screening_answers
from test_dashboard import platform, sign_in
from test_companies import prepare as prepare_companies
from test_dashboard import fake_text
from job_radar.platform.run_execution import execute_run

# 1000 input and 700 output tokens on Claude Sonnet 5.5.
COST = .009


def prepare(platform):
    return prepare_companies(platform, screening='llm')


def assessment_response(request):
    return replace_content(fake_text(request), content(fake_text(request)),
                           id='msg_01SyntheticReference', usage={'input_tokens': 1000, 'output_tokens': 700})


def run_assessment(store,vault,user,company,transport):
    run_id=store.enqueue(user,'evaluate')
    with fake_client(transport) as client:
        status=execute_run(store,vault,store.claim(),client=client)
    return status,run_id


@pytest.mark.parametrize('content', ['{}', ' \ufeff{}', '```json\n{}\n```', '```\n{}\n```', '```json\n{}```', '{"a":"line1\nline2"}'])
def test_complete_json_objects_and_standalone_fences(content):
    # A BOM is allowed at the beginning, not hidden inside a JSON document.
    if content.startswith(' '):
        with pytest.raises(ValueError): object_json(content)
    elif 'line1' in content:
        assert object_json(content) == {'a': 'line1\nline2'}
    else:
        assert object_json(content) == {}


@pytest.mark.parametrize('content,reason', [
    ('', 'json_syntax'),
    ('null', 'non_object'),
    ('[]', 'non_object'),
    ('{} trailing prose', 'trailing_data'),
    ('{}{}', 'trailing_data'),
    ('prefix {}', 'json_syntax'),
    ('{"score":1,"score":9}', 'duplicate_key'),
    ('{"x":{"a":1,"a":2}}', 'duplicate_key'),
    ('{"x":NaN}', 'non_finite'),
    ('{"x":Infinity}', 'non_finite'),
    ('{"x":1e999}', 'non_finite'),
    ('```json\n{}\n```\nOther text', 'json_syntax'),
    ('{"x":' + '[' * 2000 + '0' + ']' * 2000 + '}', 'nesting'),
])
def test_no_fragment_salvage_duplicate_key_repair_or_nonfinite_json(content, reason):
    with pytest.raises(ObjectJSONError) as exc:
        object_json(content)
    assert exc.value.reason == reason


def test_valid_assessment_survives_a_harmless_json_fence(platform):
    db, vault, alice, bob, company = prepare(platform)
    calls = []
    def transport(request):
        calls.append(request)
        response = assessment_response(request)
        return replace_content(response, '```json\n' + json.dumps(content(response)) + '\n```')
    with Store(db) as store:
        status, run_id = run_assessment(store, vault, alice, company, transport)
        assert status == 'complete' and len(calls) == 1
        assert store.spending(alice) == pytest.approx(COST)
        assert all(r['diagnostic']['code'] == 'accepted' for r in store.provider_diagnostics(alice, run_id))


@pytest.mark.parametrize('fault,expected', [('empty','empty_content'),('json','answer_json'),
    ('duplicate','answer_json'),('schema','schema'),('max_tokens','finish'),('tools','finish'),
    ('refusal','refusal')])
def test_answer_failures_are_diagnosed_privately_with_at_most_one_recovery(platform, fault, expected):
    db, vault, alice, bob, company = prepare(platform)
    calls=[]
    def transport(request):
        calls.append(request)
        response=assessment_response(request)
        answer={'empty':'','json':'fake-anthropic-only-key is not JSON','duplicate':'{"summary":"first","summary":"second"}',
                'schema':'{"unexpected_secret_key":"fake-anthropic-only-key"}'}.get(fault, content(response))
        stop={'max_tokens':'max_tokens','tools':'tool_use','refusal':'refusal'}.get(fault,'end_turn')
        return replace_content(response, answer, stop_reason=stop)
    with Store(db) as store:
        status,run_id=run_assessment(store,vault,alice,company,transport)
        expected_calls = 1 if fault in {'tools', 'refusal'} else 2
        assert status=='partial' and len(calls)==expected_calls
        diagnostics=store.provider_diagnostics(alice,run_id)
        assert diagnostics[-1]['diagnostic']['code']==expected
        if fault=='duplicate':
            assert diagnostics[-1]['diagnostic']['parse_error']=='duplicate_key'
        if fault=='json':
            assert diagnostics[-1]['diagnostic']['parse_error']=='json_syntax'
        assert diagnostics[0]['diagnostic']['response_id']=='msg_01SyntheticReference'
        assert store.spending(alice)==pytest.approx(COST*expected_calls)
        assert 'fake-anthropic-only-key' not in json.dumps(diagnostics)
        assert 'unexpected_secret_key' not in json.dumps(diagnostics)
        assert not store.db.execute('SELECT 1 FROM evaluations').fetchone()


@pytest.mark.parametrize('failure', ['timeout','network','html','duplicate_json','envelope','rate_limit','auth','redirect','server','overloaded'])
def test_transport_and_envelope_failures_keep_bills_and_stop_after_one_request(platform,failure):
    db,vault,alice,bob,company=prepare(platform)
    calls=[]
    def transport(request):
        calls.append(request)
        if failure=='timeout': raise httpx2.ReadTimeout('fake-anthropic-only-key',request=request)
        if failure=='network': raise httpx2.ConnectError('fake-anthropic-only-key',request=request)
        if failure=='html': return httpx2.Response(200,content=b'<html>fake-anthropic-only-key</html>')
        if failure=='duplicate_json': return httpx2.Response(200,content=b'{"content":[],"content":[]}')
        if failure=='envelope': return httpx2.Response(200,json={'id':'msg_x','usage':{'input_tokens':10,'output_tokens':5}})
        if failure=='redirect': return httpx2.Response(307,headers={'Location':'https://unrelated.example.com/steal'})
        status, kind_ = {'rate_limit':(429,'rate_limit_error'),'auth':(401,'authentication_error'),
                         'server':(500,'api_error'),'overloaded':(529,'overloaded_error')}[failure]
        return error(status, kind_, headers={'Retry-After':'17'})
    with Store(db) as store, fake_client(transport) as client:
        run_id=store.enqueue(alice,'evaluate')
        assert execute_run(store,vault,store.claim(),client=client)=='partial'
        assert len(calls)==1
        row=store.db.execute('SELECT * FROM usage_ledger WHERE run_id=?',(run_id,)).fetchone()
        diagnostic=json.loads(row['diagnostics_json'])
        expected={'timeout':'timeout','network':'network','html':'envelope','duplicate_json':'envelope',
                  'envelope':'envelope','rate_limit':'http_error','auth':'http_error','redirect':'http_error',
                  'server':'http_error','overloaded':'http_error'}[failure]
        assert diagnostic['code']==expected
        if failure in {'rate_limit','auth','redirect','overloaded'}:
            # Rejected before generation: not billed, so the reservation is released.
            assert row['charged_usd']==0 and row['status']=='rejected'
        elif failure=='envelope':
            # Reported usage settles the bill even though the answer is unusable.
            assert row['charged_usd']==pytest.approx(.00007) and store.spending(alice)==pytest.approx(.00007)
        else:
            assert row['charged_usd'] is None and row['status'] in {'uncertain','usage_unknown'}
            assert store.spending(alice)==row['reserved_usd']
        assert 'fake-anthropic-only-key' not in row['diagnostics_json']
        if failure=='rate_limit': assert diagnostic['retry_after_seconds']==17
        if failure=='auth': assert diagnostic['error_type']=='authentication_error'


def test_diagnostics_are_private_and_helpful_on_the_owned_run_page(platform):
    db,vault,alice,bob,company=prepare(platform)
    def transport(request):
        return replace_content(assessment_response(request), 'fake-anthropic-only-key', id='msg_01abcdef012')
    with Store(db) as store:
        _,run_id=run_assessment(store,vault,alice,company,transport)
        ledger=store.db.execute('SELECT id,diagnostics_json FROM usage_ledger WHERE run_id=?',(run_id,)).fetchone()
        assert store.provider_diagnostics(bob,run_id)==[]
        store.provider_diagnostic(bob,run_id,ledger['id'],{'scope':'text','code':'accepted'})
        assert store.db.execute('SELECT diagnostics_json FROM usage_ledger WHERE id=?',(ledger['id'],)).fetchone()[0]==ledger['diagnostics_json']
    with TestClient(create_app(db,platform[1])) as client:
        csrf=sign_in(client)
        page=client.get('/runs/'+run_id)
        assert page.status_code==200
        assert all(x in page.text for x in ('Connection details','Answer was not a JSON object','msg_01abcdef012','0.009000'))
        assert 'fake-anthropic-only-key' not in page.text
        client.post('/logout',data={'csrf':csrf})
        sign_in(client,'bob@example.test')
        assert client.get('/runs/'+run_id).status_code==404


def test_diagnostic_schema_rejects_untrusted_strings_and_fields():
    for fields in [dict(code='fake-anthropic-only-key'),dict(scope='fake-anthropic-only-key'),
                   dict(response_id='https://example.com/secret'),dict(response_id='gen-123-openrouter'),dict(error_type='fake-anthropic-only-key'),dict(raw_body='secret'),
                   dict(issues=[{'source':'indeed','code':'secret'}])]:
        with pytest.raises(ValueError): Diagnostic.model_validate({'scope':'text','code':'received'}|fields)




def test_response_metadata_keeps_only_fixed_enums_and_counts():
    from types import SimpleNamespace
    from job_radar.platform.anthropic_api import metadata
    data=SimpleNamespace(id='msg_01ABCdef012',model='claude-unknown-secret',stop_reason='fake-secret',
                         content=[SimpleNamespace(type='text',text='secret'),SimpleNamespace(type='thinking',thinking='hidden')])
    result=metadata(data)
    assert result=={'response_id':'msg_01ABCdef012','finish':'unknown','content_chars':6,'actual_model':'other'}
    assert 'secret' not in json.dumps(result)


def test_schema_diagnostics_include_known_fields_without_echoing_unknown_keys(platform):
    db,vault,alice,bob,company=prepare(platform)
    def transport(request):
        response=assessment_response(request)
        result=content(response)
        result['findings']='fake-anthropic-only-key'
        result['fake-anthropic-only-key']='private text'
        return replace_content(response, result)
    with Store(db) as store:
        _,run_id=run_assessment(store,vault,alice,company,transport)
        diagnostic=store.provider_diagnostics(alice,run_id)[-1]['diagnostic']
        assert diagnostic['code']=='schema' and diagnostic['schema_fields']==['findings']
        assert 'fake-anthropic-only-key' not in json.dumps(diagnostic)


def test_invalid_utf8_body_is_not_replaced_and_accepted_as_evidence(platform):
    db,vault,alice,bob,company=prepare(platform)
    with Store(db) as store:
        status,run_id=run_assessment(store,vault,alice,company,lambda req:httpx2.Response(200,content=b'{"content":"\xff"}'))
        assert status=='partial'
        assert store.db.execute('SELECT charged_usd FROM usage_ledger WHERE run_id=?',(run_id,)).fetchone()[0] is None
        assert not store.db.execute('SELECT 1 FROM evaluations').fetchone()


@pytest.mark.parametrize('header', [b'\xb2',b'-1',b'1.5',b'nonsense',b'9'*500])
def test_optional_bad_retry_metadata_is_ignored(platform,header):
    db,vault,alice,bob,company=prepare(platform)
    calls=[]
    def transport(request):
        calls.append(request)
        return error(429,'rate_limit_error',headers=[(b'Retry-After',header)])
    with Store(db) as store:
        status,run_id=run_assessment(store,vault,alice,company,transport)
        assert status=='partial' and len(calls)==1 and store.spending(alice)==0
        diag=store.provider_diagnostics(alice,run_id)[0]['diagnostic']
        assert diag['code']=='http_error' and diag['retry_after_seconds'] is None


def test_retry_date_and_delay_are_bounded_metadata_only():
    from datetime import UTC,datetime,timedelta
    from email.utils import format_datetime
    from job_radar.platform.provider_protocol import retry_delay
    assert retry_delay('9999999999')==86400
    assert 55<=retry_delay(format_datetime(datetime.now(UTC)+timedelta(seconds=60)))<=60
    assert retry_delay('²') is None


def test_unknown_http_status_keeps_the_reservation(platform):
    db,vault,alice,bob,company=prepare(platform)
    with Store(db) as store:
        status,run_id=run_assessment(store,vault,alice,company,lambda req:httpx2.Response(599,json={'type':'error'}))
        row=store.db.execute('SELECT * FROM usage_ledger WHERE run_id=?',(run_id,)).fetchone()
        assert status=='partial' and row['status']=='uncertain' and store.spending(alice)==row['reserved_usd']
        assert store.provider_diagnostics(alice,run_id)[0]['diagnostic']['http_status']==599


@pytest.mark.parametrize('fault,expected', [('html','envelope'),('empty_answers','schema'),('refusal','refusal')])
def test_default_screening_diagnostics_and_bounds(platform, fault, expected):
    db, vault, alice, _, company = prepare_companies(platform, screening='jev')
    calls = []
    def transport(request):
        calls.append(kind(request))
        if fault == 'html':
            return httpx2.Response(200, content=b'<html>fake-anthropic-only-key</html>')
        if fault == 'refusal':
            return message('', model='claude-haiku-5-5', stop_reason='refusal')
        return message({'answers': {}}, model='claude-haiku-5-5', ident='msg_jev123456')
    with Store(db) as store:
        status, run_id = run_assessment(store, vault, alice, company, transport)
        assert status == 'partial' and calls == ['screening']
        diag = store.provider_diagnostics(alice, run_id)[-1]['diagnostic']
        assert diag['scope'] == 'jev' and diag['code'] == expected
        assert 'fake-anthropic-only-key' not in json.dumps(diag)
