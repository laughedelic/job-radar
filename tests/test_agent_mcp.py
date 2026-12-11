"""Read-only, owner-scoped MCP stdio server over the dashboard's domain readers."""
import io
import json
import os
import sqlite3
import threading

import pytest

from job_radar.agent_mcp import server, tools
from job_radar.cli import main
from job_radar.ingestion.normalize import normalize
from job_radar.models import WireJob
from job_radar.platform import applications, notes
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.platform.workspace import Baselines
from test_dashboard import platform  # noqa: F401  (fixture)

ALICE, BOB = 'alice@example.test', 'bob@example.test'
INIT_REQUEST = {
    'jsonrpc': '2.0', 'id': 'init', 'method': 'initialize',
    'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}},
}
INITIALIZED_NOTIFICATION = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}


def exchange(db, email, *steps, initialize=False, baselines=None, allow_writes=False):
    """Drive `server.run()` over real OS pipes, reading each response before closing stdin.

    Each step is a dict (JSON-RPC request or notification) or raw bytes (e.g. malformed input).
    Requests (dicts with `'id'`) expect one response line; notifications/raw bytes expect none.
    """
    c2s_r, c2s_w = os.pipe()
    s2c_r, s2c_w = os.pipe()
    reader = os.fdopen(c2s_r, 'rb')
    writer = os.fdopen(s2c_w, 'wb')
    client_in = os.fdopen(c2s_w, 'wb')
    client_out = os.fdopen(s2c_r, 'rb')
    errors = []

    def target():
        try:
            server.run(db, email, reader, writer, baselines=baselines, allow_writes=allow_writes)
        except BaseException as exc:
            errors.append(exc)
        finally:
            reader.close()
            writer.close()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    responses = []
    try:
        if initialize:
            client_in.write(json.dumps(INIT_REQUEST).encode() + b'\n')
            client_in.flush()
            init_line = client_out.readline()
            assert init_line, f'Server exited during initialize: {errors}'
            client_in.write(json.dumps(INITIALIZED_NOTIFICATION).encode() + b'\n')
            client_in.flush()
        for step in steps:
            if isinstance(step, (bytes, bytearray)):
                client_in.write(step)
                client_in.flush()
                continue
            client_in.write(json.dumps(step).encode() + b'\n')
            client_in.flush()
            if 'id' in step:
                line = client_out.readline()
                assert line, f'Server exited before replying to {step!r}: {errors}'
                responses.append(json.loads(line))
    finally:
        client_in.close()
        thread.join(timeout=5)
        client_out.close()
    if errors:
        raise errors[0]
    assert not thread.is_alive(), 'MCP server thread did not exit on stdin EOF'
    return responses


def call(db, email, name, arguments=None, *, baselines=None, allow_writes=False):
    message = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name}}
    if arguments is not None:
        message['params']['arguments'] = arguments
    [response] = exchange(db, email, message, initialize=True, baselines=baselines, allow_writes=allow_writes)
    return response['result']


@pytest.fixture
def workspace(platform, payload):  # noqa: F811
    db, key, alice, bob = platform
    other = dict(payload, public_slug='bob-only-role', title='Bob Only Role', company='Hidden Co',
                 url='https://example.com/jobs/bob-only')
    with Store(db) as store:
        hidden_id, _ = store.upsert(normalize(WireJob.model_validate(other), other), 'S01')
        store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,?,'fixture')", (bob, hidden_id))
        store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,notes,updated_at) VALUES (?,1,'want_to_apply','Alice position note','today')", (alice,))
        store.db.execute("INSERT INTO user_jobs(user_id,job_id,notes,updated_at) VALUES (?,1,'Bob position note','today')", (bob,))
        store.db.commit()
        notes.save(store, alice, 1, 'Alice company note')
        notes.save(store, bob, 1, 'Bob company note')
        record, _ = applications.create_manual(store, alice, {'title': 'External Staff Role', 'company': 'Orbit', 'stage': 'screening', 'note': 'Referral'})
        bob_record, _ = applications.create_manual(store, bob, {'title': 'Bob External', 'company': 'Elsewhere'})
        store.save_secret(alice, 'anthropic', 'synthetic-secret-not-for-mcp', Vault(key))
    return db, alice, bob, hidden_id, record['id'], bob_record['id']


def test_initialize_negotiates_version_and_lists_read_only_tools(workspace):
    db = workspace[0]
    init, listed, pong = exchange(
        db, ALICE,
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}},
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        {'jsonrpc': '2.0', 'id': 'p', 'method': 'ping'},
    )
    assert init['result']['protocolVersion'] == '2025-06-18'
    assert init['result']['capabilities']['tools'] == {'listChanged': False}
    assert init['result']['serverInfo']['name'] == 'job-radar'
    assert 'Read-only access' in init['result']['instructions']
    assert 'third-party' in init['result']['instructions']
    readonly_names = [tool['name'] for tool in listed['result']['tools']]
    assert readonly_names == ['list_positions', 'get_position', 'list_applications', 'get_application', 'list_notes', 'get_usage']
    assert all(tool['annotations']['readOnlyHint'] and not tool['annotations']['openWorldHint'] for tool in listed['result']['tools'])
    assert pong == {'jsonrpc': '2.0', 'id': 'p', 'result': {}}

    init_w, listed_w = exchange(
        db, ALICE,
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}},
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        allow_writes=True,
    )
    assert 'Write tools use the dashboard' in init_w['result']['instructions']
    names = [tool['name'] for tool in listed_w['result']['tools']]
    assert names == ['list_positions', 'get_position', 'list_applications', 'get_application', 'list_notes', 'get_usage',
                     'set_decision', 'save_note', 'record_application', 'update_application', 'start_run']
    hints = {tool['name']: tool['annotations'] for tool in listed_w['result']['tools']}
    assert {name for name, hint in hints.items() if hint['readOnlyHint']} == set(names[:6])
    assert {name for name, hint in hints.items() if hint['openWorldHint']} == {'start_run'}
    assert {name for name, hint in hints.items() if hint['destructiveHint']} == {'save_note'}
    [unknown] = exchange(db, ALICE, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '1999-01-01', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}})
    assert unknown['result']['protocolVersion'] != '1999-01-01'


def test_protocol_errors_are_handled_and_never_crash(workspace):
    db = workspace[0]
    responses = exchange(
        db, ALICE,
        {'jsonrpc': '2.0', 'id': 1, 'method': 'resources/list'},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'drop_everything'}},
        b'not json\n',
        b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":["list_positions"]}\n',
        {'jsonrpc': '2.0', 'id': 5, 'method': 'ping'},
        initialize=True,
    )
    by_id = {r['id']: r for r in responses if 'id' in r}
    assert by_id[1]['error']['code'] == -32601
    assert by_id[3]['error']['code'] == -32602
    assert by_id[5] == {'jsonrpc': '2.0', 'id': 5, 'result': {}}


def test_positions_are_owner_scoped_and_explain_triage(workspace):
    db, alice, bob, hidden_id, *_ = workspace
    listed = call(db, ALICE, 'list_positions', {'view': 'all'})
    assert not listed.get('isError')
    data = listed['structuredContent']
    assert json.loads(listed['content'][0]['text']) == data
    assert data['total'] == 1 and data['items'][0]['job_id'] == 1
    assert data['items'][0]['state'] == {'code': 'want_to_apply', 'label': 'Want to apply'}
    assert 'third-party' in data['note']
    assert call(db, ALICE, 'list_positions', {'view': 'want_to_apply'})['structuredContent']['total'] == 1
    assert call(db, ALICE, 'list_positions', {'view': 'ignore'})['structuredContent']['total'] == 0
    assert call(db, ALICE, 'list_positions', {'view': 'all', 'query': 'acme'})['structuredContent']['total'] == 1
    assert call(db, ALICE, 'list_positions', {'view': 'all', 'query': 'nothing-like-this'})['structuredContent']['total'] == 0
    bob_view = call(db, BOB, 'list_positions', {'view': 'all'})['structuredContent']
    assert {item['job_id'] for item in bob_view['items']} == {1, hidden_id}

    detail = call(db, ALICE, 'get_position', {'job_id': 1})['structuredContent']
    assert detail['title'] == 'Senior Backend Engineer' and detail['description']
    assert detail['position_note'] == 'Alice position note'
    assert detail['company_note'] == 'Alice company note'
    assert detail['decision'] == 'want_to_apply'
    assert {c['id'] for c in detail['criteria']} and all({'value', 'evidence', 'overridden'} <= set(c) for c in detail['criteria'])
    hidden = call(db, ALICE, 'get_position', {'job_id': hidden_id})
    assert hidden['isError'] is True and hidden['content'] == [{'type': 'text', 'text': 'Position not found.'}]
    assert call(db, ALICE, 'get_position', {'job_id': 10**6})['isError'] is True


def test_tracking_notes_and_usage_stay_private(workspace):
    db, alice, bob, hidden_id, own_application, bob_application = workspace
    tracked = call(db, ALICE, 'list_applications')['structuredContent']
    assert [item['title'] for item in tracked['items']] == ['External Staff Role']
    assert tracked['items'][0]['stage'] == 'screening'
    assert call(db, ALICE, 'list_applications', {'status': 'closed'})['structuredContent']['total'] == 0
    application = call(db, ALICE, 'get_application', {'application_id': own_application})['structuredContent']
    assert application['company'] == 'Orbit' and application['events'][0]['note'] == 'Referral'
    assert call(db, ALICE, 'get_application', {'application_id': bob_application})['isError'] is True

    # Untracked applications stay hidden from get_application, matching list_applications and /tracking/{id}.
    with Store(db) as store:
        store.db.execute('UPDATE applications SET tracked=0 WHERE id=?', (own_application,))
        store.db.commit()
    untracked = call(db, ALICE, 'get_application', {'application_id': own_application})
    assert untracked['isError'] is True and untracked['content'][0]['text'] == 'Application not found.'
    with Store(db) as store:
        store.db.execute('UPDATE applications SET tracked=1 WHERE id=?', (own_application,))
        store.db.commit()

    own_notes = call(db, ALICE, 'list_notes')['structuredContent']
    assert [n['text'] for n in own_notes['company_notes']] == ['Alice company note']
    assert [n['text'] for n in own_notes['position_notes']] == ['Alice position note']
    assert call(db, ALICE, 'list_notes', {'query': 'zzz'})['structuredContent']['company_notes'] == []

    usage = call(db, ALICE, 'get_usage')['structuredContent']
    assert usage['spent_this_month_usd'] == 0 and usage['recent_runs'] == []
    everything = json.dumps([call(db, ALICE, name)['structuredContent'] for name in ('list_positions', 'list_applications', 'list_notes', 'get_usage')]
                            + [call(db, ALICE, 'get_position', {'job_id': 1})['structuredContent']])
    for private in ('synthetic-secret-not-for-mcp', 'Built Python services', 'Bob company note', 'Bob position note', 'Bob External', 'Hidden Co'):
        assert private not in everything


@pytest.mark.parametrize(('arguments', 'message'), [
    ({'view': 'everything'}, 'Argument view must be one of'),
    ({'limit': 0}, 'Argument limit is out of range.'),
    ({'limit': True}, 'Argument limit must be a integer.'),
    ({'query': 'x' * 201}, 'Argument query is too long.'),
    ({'user_id': 'bob'}, 'Unknown argument: user_id'),
])
def test_tool_arguments_are_validated(workspace, arguments, message):
    result = call(workspace[0], ALICE, 'list_positions', arguments)
    assert result['isError'] is True and result['content'][0]['text'].startswith(message)
    assert call(workspace[0], ALICE, 'get_position', {})['content'][0]['text'] == 'Missing argument: job_id'
    assert call(workspace[0], ALICE, 'get_position', {'job_id': 10**30})['content'][0]['text'] == 'Argument job_id is out of range.'
    assert call(workspace[0], ALICE, 'get_application', {'application_id': 10**30})['content'][0]['text'] == 'Argument application_id is out of range.'
    with pytest.raises(tools.ToolError, match='Argument min_match must be a number.'):
        tools.validate(tools.TOOLS['list_positions'][2]['inputSchema'], {'min_match': float('nan')})
    with pytest.raises(tools.ToolError, match='Arguments must be an object.'):
        tools.validate(tools.TOOLS['list_positions'][2]['inputSchema'], 'list')


def test_snapshot_is_truly_readonly_and_inactive_accounts_are_refused(workspace, tmp_path):
    db, alice, *_ = workspace
    with tools.read_snapshot(db, ALICE) as (store, owner):
        assert owner == alice
        with pytest.raises(sqlite3.OperationalError):
            store.db.execute("UPDATE user_jobs SET notes='changed' WHERE user_id=?", (alice,))

    # Unmigrated database must fail closed without creating schema_migrations or mutating the file.
    unmigrated = tmp_path / 'unmigrated.sqlite3'
    with sqlite3.connect(unmigrated) as raw:
        raw.execute('CREATE TABLE legacy (id INTEGER)')
    with pytest.raises(ValueError, match='Run migrations before opening read-only'):
        with tools.read_snapshot(unmigrated, ALICE):
            pass
    with sqlite3.connect(unmigrated) as raw:
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {'legacy'}

    # Missing database must never be created.
    missing = tmp_path / 'does-not-exist.sqlite3'
    with pytest.raises(FileNotFoundError):
        server.run(missing, ALICE)
    assert not missing.exists()

    # Read-only DB file permissions (0o444) can still be read without chmod/WAL writes.
    readonly_copy = tmp_path / 'readonly.sqlite3'
    with sqlite3.connect(db) as src, sqlite3.connect(readonly_copy) as dst:
        src.backup(dst)
    os.chmod(readonly_copy, 0o444)
    try:
        listed = call(readonly_copy, ALICE, 'list_positions', {'view': 'all'})['structuredContent']
        assert listed['total'] == 1
    finally:
        os.chmod(readonly_copy, 0o600)

    with Store(db) as store:
        store.db.execute("UPDATE users SET approval_status='disabled' WHERE id=?", (alice,))
        store.db.commit()
    with pytest.raises(tools.ToolError):
        server.run(db, ALICE)
    with pytest.raises(tools.ToolError):
        server.run(db, 'nobody@example.test')


def test_list_positions_uses_bounded_baselines_cache(workspace):
    db = workspace[0]
    cache = Baselines(max_entries=64, max_bytes=1024 * 1024)
    assert len(cache.entries) == 0
    first = call(db, ALICE, 'list_positions', {'view': 'all'}, baselines=cache)['structuredContent']
    assert first['total'] == 1
    assert len(cache.entries) > 0
    second = call(db, ALICE, 'list_positions', {'view': 'want_to_apply'}, baselines=cache)['structuredContent']
    assert second['total'] == 1


def test_get_usage_respects_sql_limit_and_reports_run_costs(workspace):
    db, alice, *_ = workspace
    with Store(db) as store:
        settings_json = store.settings(alice).model_dump_json()
        store.db.execute(
            "INSERT INTO app_runs(id,user_id,mode,status,settings_json,created_at,progress_json) VALUES "
            "('run-old',?,'evaluate','complete',?,'2026-11-01T00:00:00+00:00','{}'),"
            "('run-new',?,'pipeline','complete',?,'2026-12-01T00:00:00+00:00','{}')",
            (alice, settings_json, alice, settings_json),
        )
        store.db.execute(
            "INSERT INTO usage_ledger(user_id,run_id,provider,status,reserved_usd,charged_usd,created_at) VALUES "
            "(?,'run-old','openrouter','settled',0.02,0.01,'2026-11-01T00:01:00+00:00'),"
            "(?,'run-new','openrouter','settled',0.05,0.03,'2026-12-01T00:01:00+00:00'),"
            "(?,'run-new','openrouter','reserved',0.04,NULL,'2026-12-01T00:02:00+00:00')",
            (alice, alice, alice),
        )
        store.db.commit()
    usage = call(db, ALICE, 'get_usage', {'limit': 1})['structuredContent']
    assert [r['id'] for r in usage['recent_runs']] == ['run-new']
    assert usage['recent_runs'][0]['reported_usd'] == pytest.approx(0.03)
    assert usage['recent_runs'][0]['held_usd'] == pytest.approx(0.04)


def test_unexpected_tool_exception_is_sanitized(workspace, monkeypatch):
    db = workspace[0]

    def explode(*args, **kwargs):
        raise RuntimeError('secret-db-path:/private/data/master.key')

    monkeypatch.setattr(tools, 'call', explode)
    result = call(db, ALICE, 'get_usage')
    assert result['isError'] is True
    assert result['content'] == [{'type': 'text', 'text': 'Tool failed; see server logs.'}]
    assert 'master.key' not in json.dumps(result)


def test_cli_serves_stdio_and_reports_unknown_accounts(workspace, monkeypatch, capsys):
    db = str(workspace[0])

    def run_cli_list(extra_args=()):
        c2s_r, c2s_w = os.pipe()
        s2c_r, s2c_w = os.pipe()
        stdin_buf = os.fdopen(c2s_r, 'rb')
        stdout_buf = os.fdopen(s2c_w, 'wb')
        client_in = os.fdopen(c2s_w, 'wb')
        client_out = os.fdopen(s2c_r, 'rb')
        monkeypatch.setattr('sys.stdin', io.TextIOWrapper(stdin_buf, encoding='utf-8'))
        monkeypatch.setattr('sys.stdout', io.TextIOWrapper(stdout_buf, encoding='utf-8'))
        result = []

        def target():
            try:
                result.append(main(['--db', db, 'mcp', '--user', ALICE, *extra_args]))
            finally:
                stdin_buf.close()
                stdout_buf.close()

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        try:
            client_in.write(json.dumps(INIT_REQUEST).encode() + b'\n')
            client_in.flush()
            assert json.loads(client_out.readline())['result']['serverInfo']['name'] == 'job-radar'
            client_in.write(json.dumps(INITIALIZED_NOTIFICATION).encode() + b'\n')
            client_in.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}).encode() + b'\n')
            client_in.flush()
            listed = json.loads(client_out.readline())
        finally:
            client_in.close()
            thread.join(timeout=5)
            client_out.close()
        assert result == [0]
        return [tool['name'] for tool in listed['result']['tools']]

    default_tools = run_cli_list()
    assert default_tools == ['list_positions', 'get_position', 'list_applications', 'get_application', 'list_notes', 'get_usage']
    write_tools = run_cli_list(('--allow-writes',))
    assert len(write_tools) == 11 and 'set_decision' in write_tools and 'start_run' in write_tools
    monkeypatch.undo()
    assert main(['--db', db, 'mcp', '--user', 'nobody@example.test']) == 1
    assert 'Account not found or not active.' in capsys.readouterr().err


def test_completed_assessments_drive_triage_views_brief_and_evidence(workspace):
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import save_evaluation
    db, alice, bob, *_ = workspace
    with Store(db) as store:
        settings = store.settings(bob)
        settings.criteria = [c for c in settings.criteria if c.id in {'technical_fit', 'location'}]
        store.save_settings(bob, settings)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        assessment = Assessment(
            findings=[Finding(criterion_id='technical_fit', value=8.0, confidence=.9, evidence=['Design and build distributed systems'], reason='Strong backend overlap.'),
                      Finding(criterion_id='location', value='unknown', confidence=.4, reason='Remote country not stated.')],
            position_summary='Backend role on distributed systems.', fit_summary='Matches your platform work.',
            questions=['Which countries can you hire from?'], provider='openrouter', model='test')
        save_evaluation(store, bob, job, evaluation_key(job, settings), assessment, settings)
    review = call(db, BOB, 'list_positions', {'view': 'review'})['structuredContent']
    assert [item['job_id'] for item in review['items']] == [1]
    card = review['items'][0]
    assert card['ai_result'] == 'Needs human review' and card['match'] == 8.0
    assert card['position_summary'] == 'Backend role on distributed systems.'
    assert card['triage_reasons'] == [{'label': 'Location fit', 'detail': 'Remote country not stated.'}]
    assert call(db, BOB, 'list_positions', {'view': 'match'})['structuredContent']['total'] == 0
    assert call(db, BOB, 'list_positions', {'view': 'review', 'min_match': 9})['structuredContent']['total'] == 0
    detail = call(db, BOB, 'get_position', {'job_id': 1})['structuredContent']
    assert detail['brief']['fit_summary'] == 'Matches your platform work.'
    assert detail['brief']['questions'] == ['Which countries can you hire from?']
    assert 'product_caution' not in detail['brief']
    technical = next(c for c in detail['criteria'] if c['id'] == 'technical_fit')
    assert technical == {'id': 'technical_fit', 'name': 'Technical fit', 'kind': 'rating', 'value': 8.0, 'model_value': 8.0,
                         'overridden': False, 'confidence': .9, 'reason': 'Strong backend overlap.',
                         'evidence': ['Design and build distributed systems']}
    assert detail['ranking']['status'] == 'review' and detail['ranking']['unknown'] == ['Location fit']
    with Store(db) as store:
        store.db.execute("INSERT INTO user_jobs(user_id,job_id,overrides_json,updated_at) VALUES (?,1,?,'today') ON CONFLICT(user_id,job_id) DO UPDATE SET overrides_json=excluded.overrides_json",
                         (bob, json.dumps({'location': 'met'})))
        store.db.commit()
    matched = call(db, BOB, 'list_positions', {'view': 'match'})['structuredContent']
    assert matched['total'] == 1 and matched['items'][0]['ai_result'] == 'AI match' and matched['items'][0]['triage_reasons'] == []
    location = next(c for c in call(db, BOB, 'get_position', {'job_id': 1})['structuredContent']['criteria'] if c['id'] == 'location')
    assert location['value'] == 'met' and location['model_value'] == 'unknown' and location['overridden'] is True
