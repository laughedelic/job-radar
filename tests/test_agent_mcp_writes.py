"""MCP write tools reuse the dashboard's guarded mutations and never spend AI credit implicitly."""
import pytest

from job_radar.agent_mcp import tools
from job_radar.platform.job_states import DECIDED_JOB_MESSAGE
from job_radar.platform.security import digest
from job_radar.platform.store import Store
from test_agent_mcp import ALICE, BOB, call, exchange, workspace  # noqa: F401  (fixture)
from test_dashboard import platform  # noqa: F401  (fixture)


def ok(db, email, name, arguments):
    result = call(db, email, name, arguments, allow_writes=True)
    assert not result.get('isError'), result
    return result['structuredContent']


def error(db, email, name, arguments):
    result = call(db, email, name, arguments, allow_writes=True)
    assert result['isError'] is True, result
    return result['content'][0]['text']


def decision(db, owner, job_id=1):
    with Store(db) as store:
        row = store.db.execute('SELECT state FROM user_jobs WHERE user_id=? AND job_id=?', (owner, job_id)).fetchone()
    return row[0] if row else 'new'


def test_write_tools_are_blocked_by_default_without_allow_writes(workspace):  # noqa: F811
    db, alice, *_ = workspace
    [resp_decision, resp_run] = exchange(
        db, ALICE,
        {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
         'params': {'name': 'set_decision', 'arguments': {'job_id': 1, 'decision': 'ignore', 'expected': 'want_to_apply'}}},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
         'params': {'name': 'start_run', 'arguments': {'mode': 'collect'}}},
        initialize=True,
    )
    assert resp_decision['error']['code'] == -32602
    assert resp_run['error']['code'] == -32602
    with pytest.raises(tools.ToolError, match='--allow-writes'):
        tools.call(db, ALICE, 'set_decision', {'job_id': 1, 'decision': 'ignore', 'expected': 'want_to_apply'})
    assert decision(db, alice) == 'want_to_apply'
    with Store(db) as store:
        assert store.db.execute('SELECT count(*) FROM app_runs WHERE user_id=?', (alice,)).fetchone()[0] == 0


def test_decisions_check_expected_state_scope_and_sync_tracking(workspace):  # noqa: F811
    db, alice, bob, hidden_id, *_ = workspace
    assert 'changed in another tab' in error(db, ALICE, 'set_decision', {'job_id': 1, 'decision': 'ignore', 'expected': 'new'})
    assert decision(db, alice) == 'want_to_apply'
    changed = ok(db, ALICE, 'set_decision', {'job_id': 1, 'decision': 'ignore', 'expected': 'want_to_apply'})
    assert changed == {'job_id': 1, 'decision': 'ignore', 'previous': 'want_to_apply', 'application': None}
    assert decision(db, alice) == 'ignore' and decision(db, bob) == 'new'
    applied = ok(db, ALICE, 'set_decision', {'job_id': 1, 'decision': 'applied', 'expected': 'ignore'})
    assert applied['application']['tracked'] == 1 and applied['application']['stage'] == 'applied'
    assert 'Senior Backend Engineer' in [a['title'] for a in ok(db, ALICE, 'list_applications', {})['items']]
    assert 'requires application_revision' in error(db, ALICE, 'set_decision', {'job_id': 1, 'decision': 'new', 'expected': 'applied'})
    assert 'changed in another tab' in error(db, ALICE, 'set_decision', {
        'job_id': 1, 'decision': 'new', 'expected': 'applied', 'application_revision': applied['application']['revision'] + 1,
    })
    back = ok(db, ALICE, 'set_decision', {
        'job_id': 1, 'decision': 'new', 'expected': 'applied', 'application_revision': applied['application']['revision'],
    })
    assert back['application']['tracked'] == 0  # Untracking keeps the history, as in the dashboard.
    assert error(db, ALICE, 'set_decision', {'job_id': hidden_id, 'decision': 'ignore', 'expected': 'new'}) == 'Vacancy not found'
    assert error(db, ALICE, 'set_decision', {'job_id': 10**30, 'decision': 'ignore', 'expected': 'new'}) == 'Argument job_id is out of range.'
    assert decision(db, alice, hidden_id) == 'new' and decision(db, bob, hidden_id) == 'new'


def test_notes_append_safely_and_replace_only_with_current_hash(workspace):  # noqa: F811
    db, alice, bob, hidden_id, own_application, bob_application = workspace
    appended = ok(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': '  Ask about on-call.  '})
    assert appended['text'] == 'Alice position note\n\nAsk about on-call.'
    assert appended['notes_hash'] == digest(appended['text'])
    assert error(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': 'x', 'mode': 'replace'}).startswith('Replacing a note requires expected_hash')
    stale = digest('Alice position note')
    assert 'changed in another tab' in error(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': 'Lost', 'mode': 'replace', 'expected_hash': stale})
    detail = ok(db, ALICE, 'get_position', {'job_id': 1})
    assert detail['position_note'] == appended['text'] and detail['position_note_hash'] == appended['notes_hash']
    replaced = ok(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': 'Rewritten', 'mode': 'replace', 'expected_hash': detail['position_note_hash']})
    assert replaced['text'] == 'Rewritten'
    with Store(db) as store:
        versions = store.db.execute("SELECT count(*) FROM note_versions WHERE user_id=? AND scope='position'", (alice,)).fetchone()[0]
        bob_note = store.db.execute('SELECT notes FROM user_jobs WHERE user_id=? AND job_id=1', (bob,)).fetchone()[0]
    assert versions >= 2 and bob_note == 'Bob position note'

    company = ok(db, ALICE, 'save_note', {'target': 'company', 'job_id': 1, 'text': 'Glassdoor mixed.'})
    assert company['text'] == 'Alice company note\n\nGlassdoor mixed.'
    assert ok(db, BOB, 'get_position', {'job_id': 1})['company_note'] == 'Bob company note'
    assert error(db, ALICE, 'save_note', {'target': 'company', 'job_id': 1, 'text': '   '}) == 'Enter a note to append.'

    application = ok(db, ALICE, 'save_note', {'target': 'application', 'application_id': own_application, 'text': 'Recruiter: Dana'})
    assert application['text'] == 'Recruiter: Dana'
    record = ok(db, ALICE, 'get_application', {'application_id': own_application})
    assert record['application_note'] == 'Recruiter: Dana' and record['application_note_hash'] == digest('Recruiter: Dana')
    assert error(db, ALICE, 'save_note', {'target': 'application', 'application_id': bob_application, 'text': 'x'}) == 'Application not found.'
    assert error(db, ALICE, 'save_note', {'target': 'position', 'job_id': hidden_id, 'text': 'x'}) == 'Position not found.'
    assert error(db, ALICE, 'save_note', {'target': 'application', 'text': 'x'}) == 'Missing argument: application_id'
    assert error(db, ALICE, 'save_note', {'target': 'application', 'application_id': own_application, 'job_id': 1, 'text': 'x'}) == 'Argument job_id is not valid when target is application.'
    assert error(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'application_id': own_application, 'text': 'x'}) == 'Argument application_id is not valid when target is position.'
    assert 'changed in another tab' in error(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': 'Extra', 'mode': 'append', 'expected_hash': stale})
    assert 'within 6,000 characters' in error(db, ALICE, 'save_note', {'target': 'position', 'job_id': 1, 'text': 'x' * 6001, 'mode': 'replace', 'expected_hash': replaced['notes_hash']})


def test_external_applications_are_recorded_once_and_updated_by_revision(workspace):  # noqa: F811
    db, alice, bob, hidden_id, own_application, bob_application = workspace
    created = ok(db, ALICE, 'record_application', {'title': 'Platform Lead', 'company': 'Nimbus', 'url': 'https://nimbus.example/jobs/7', 'applied_on': '2026-11-30'})
    assert created['created'] is True and created['application']['stage'] == 'applied'
    application_id, revision = created['application']['id'], created['application']['revision']
    repeat = ok(db, ALICE, 'record_application', {'title': 'Platform Lead', 'company': 'Nimbus', 'url': 'https://nimbus.example/jobs/7'})
    assert repeat['created'] is False and repeat['application']['id'] == application_id
    assert error(db, ALICE, 'record_application', {'title': 'Future', 'company': 'Later', 'applied_on': '2999-01-01'}) == 'Application events cannot be in the future.'
    assert error(db, ALICE, 'record_application', {'title': 'Two\nlines', 'company': 'X'}) == 'Use a single line for the position and company.'

    assert 'changed in another tab' in error(db, ALICE, 'update_application', {'application_id': application_id, 'revision': revision + 5, 'action': 'advance', 'stage': 'screening'})
    advanced = ok(db, ALICE, 'update_application', {'application_id': application_id, 'revision': revision, 'action': 'advance', 'stage': 'screening'})
    assert advanced['stage'] == 'screening' and advanced['revision'] == revision + 1
    followup = ok(db, ALICE, 'update_application', {'application_id': application_id, 'revision': advanced['revision'], 'action': 'followup', 'next_action': 'Send portfolio', 'follow_up_on': '2999-01-01'})
    assert followup['next_action'] == 'Send portfolio'
    closed = ok(db, ALICE, 'update_application', {'application_id': application_id, 'revision': followup['revision'], 'action': 'close', 'stage': 'screening', 'outcome': 'rejected', 'reason': 'Position filled'})
    assert closed['outcome'] == 'rejected' and closed['closure_reason'] == 'Position filled'
    assert ok(db, ALICE, 'list_applications', {'status': 'closed'})['total'] == 1
    reopened = ok(db, ALICE, 'update_application', {'application_id': application_id, 'revision': closed['revision'], 'action': 'reopen'})
    assert reopened['outcome'] is None
    events = ok(db, ALICE, 'get_application', {'application_id': application_id})['events']
    assert [e['action'] for e in events][:4] == ['reopen', 'close', 'followup', 'progress']
    assert error(db, ALICE, 'update_application', {'application_id': bob_application, 'revision': 1, 'action': 'reopen'}) == 'Application not found.'
    assert ok(db, BOB, 'list_applications', {})['total'] == 1


def test_runs_need_confirmation_and_respect_admission_rules(workspace):  # noqa: F811
    db, alice, bob, hidden_id, *_ = workspace

    def runs(owner):
        with Store(db) as store:
            return [tuple(r) for r in store.db.execute('SELECT mode,target_job_id,status FROM app_runs WHERE user_id=?', (owner,))]

    assert 'confirm_ai_spend true' in error(db, ALICE, 'start_run', {'mode': 'pipeline'})
    assert 'confirm_ai_spend true' in error(db, ALICE, 'start_run', {'mode': 'evaluate', 'confirm_ai_spend': False})
    assert error(db, ALICE, 'start_run', {'mode': 'collect', 'job_id': 1}) == 'job_id is only valid with mode evaluate.'
    assert error(db, ALICE, 'start_run', {'mode': 'evaluate', 'job_id': 1, 'confirm_ai_spend': True}) == DECIDED_JOB_MESSAGE
    assert error(db, ALICE, 'start_run', {'mode': 'evaluate', 'job_id': hidden_id, 'confirm_ai_spend': True}) == 'Position not found.'
    assert runs(alice) == []
    queued = ok(db, ALICE, 'start_run', {'mode': 'collect'})
    assert queued['status'] == 'queued' and queued['mode'] == 'collect' and queued['run_budget_usd'] == 2
    assert runs(alice) == [('collect', None, 'queued')]
    assert error(db, ALICE, 'start_run', {'mode': 'pipeline', 'confirm_ai_spend': True}) == 'A run is already active; check get_usage for its progress.'
    assert ok(db, ALICE, 'get_usage', {})['recent_runs'][0]['id'] == queued['run_id']
    assert ok(db, BOB, 'start_run', {'mode': 'evaluate', 'job_id': 1, 'confirm_ai_spend': True})['job_id'] == 1
    assert runs(bob) == [('evaluate', 1, 'queued')]
    with Store(db) as store:
        store.db.execute('UPDATE workspace_state SET setup_complete=0 WHERE user_id=?', (alice,))
        store.db.execute("UPDATE app_runs SET status='complete' WHERE user_id=?", (alice,))
        store.db.commit()
    assert error(db, ALICE, 'start_run', {'mode': 'collect'}) == 'Finish setup on Overview before starting runs.'
