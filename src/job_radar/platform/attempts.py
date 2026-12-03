"""Durable stage-specific retry policy; acknowledgements never erase bills."""
import time
import json
from datetime import datetime

COOLDOWN_SECONDS = 24 * 60 * 60
MAX_AUTOMATIC_ATTEMPTS = 3
OUTPUT_COOLDOWN_SECONDS = 60 * 60
MAX_RUN_RECOVERIES = 3
# Claude reservations are conservative (full output allowance at list price),
# so one Sonnet recovery reserves roughly $0.15 before settling far lower.
MAX_RECOVERY_USD = .50
RECOVERY_BUDGET_SHARE = .20


class RetryBlocked(Exception):
    pass


def recoverable(diagnostic):
    return diagnostic.get('scope') == 'text' and (
        diagnostic.get('code') in {'answer_json', 'schema', 'empty_content'} or
        diagnostic.get('code') == 'finish' and diagnostic.get('finish') == 'max_tokens')


def recovery_reason(store, user_id, job_id, stage, key, run_id, parent):
    """Called again inside the reservation transaction; no in-memory bypass."""
    rows = store.db.execute('''SELECT a.ledger_id,l.run_id,l.charged_usd,l.diagnostics_json
        FROM ai_attempts a JOIN usage_ledger l ON l.id=a.ledger_id AND l.user_id=a.user_id
        WHERE a.user_id=? AND a.job_id=? AND a.stage=? AND a.semantic_key=?''', (user_id, job_id, stage, key)).fetchall()
    same_run = [r for r in rows if r['run_id'] == run_id]
    original = next((r for r in same_run if r['ledger_id'] == parent), None)
    if stage != 'text' or len(same_run) != 1 or not original:
        return 'attempt_limit'
    if any(r['charged_usd'] is None for r in rows):
        return 'billing_uncertain'
    if len(rows) >= MAX_AUTOMATIC_ATTEMPTS:
        return 'attempt_limit'
    diagnostic = json.loads(original['diagnostics_json'])
    if diagnostic.get('recovery_of') or not recoverable(diagnostic):
        return 'recovery_unavailable'
    return None


def reason(store, user_id, job_id, stage, key, *, run_id=None, at=None, inputs=None, recovery_of=None):
    if inputs is not None and inputs.owner != user_id:
        raise ValueError('Workspace owner mismatch')
    if recovery_of is not None:
        return recovery_reason(store, user_id, job_id, stage, key, run_id, recovery_of)
    if run_id:
        if store.db.execute("""SELECT 1 FROM ai_attempts a JOIN usage_ledger l ON l.id=a.ledger_id
            WHERE a.user_id=? AND a.job_id=? AND a.stage=? AND a.semantic_key=? AND l.run_id=?""",(user_id,job_id,stage,key,run_id)).fetchone():
            return 'attempt_limit'
        run = store.db.execute('SELECT retry_ai,target_job_id FROM app_runs WHERE id=? AND user_id=?', (run_id,user_id)).fetchone()
        if run and run['retry_ai'] and run['target_job_id']==job_id:
            return None
    rows = inputs.attempts.get((job_id, stage, key), []) if inputs is not None else store.db.execute('''SELECT a.created_at,l.charged_usd,l.diagnostics_json FROM ai_attempts a
        JOIN usage_ledger l ON l.id=a.ledger_id AND l.user_id=a.user_id
        WHERE a.user_id=? AND a.job_id=? AND a.stage=? AND a.semantic_key=? ORDER BY a.ledger_id DESC''',
        (user_id,job_id,stage,key)).fetchall()
    if not rows:
        return None
    if any(r['charged_usd'] is None for r in rows):return 'billing_uncertain'
    if len(rows)>=MAX_AUTOMATIC_ATTEMPTS:return 'attempt_limit'
    latest=datetime.fromisoformat(rows[0]['created_at'].replace('Z','+00:00')).timestamp()
    cooldown = OUTPUT_COOLDOWN_SECONDS if recoverable(json.loads(rows[0]['diagnostics_json'])) else COOLDOWN_SECONDS
    if (time.time() if at is None else at) < latest+cooldown:return 'retry_cooldown'
    return None


def pending_state(store, user_id, job, settings, *, inputs, final_key, screen_key=None):
    """Read-only recovery guidance, refreshed even for prepared Inbox reads."""
    if inputs.owner != user_id:
        raise ValueError('Workspace owner mismatch')
    blocked = pending_reason(store, user_id, job, settings, inputs=inputs, final_key=final_key, screen_key=screen_key)
    stages = [('text', final_key)]
    if settings.screening == 'jev' and (job['id'], screen_key) not in inputs.cached:
        stages.insert(0, ('jev', screen_key))
    rows = next((inputs.attempts[(job['id'], stage, key)] for stage, key in stages if inputs.attempts.get((job['id'], stage, key))), [])
    retry_at = None
    if blocked == 'retry_cooldown' and rows:
        seconds = OUTPUT_COOLDOWN_SECONDS if recoverable(json.loads(rows[0]['diagnostics_json'])) else COOLDOWN_SECONDS
        from datetime import UTC
        retry_at = datetime.fromtimestamp(datetime.fromisoformat(rows[0]['created_at']).timestamp() + seconds, UTC).isoformat()
    label = {'billing_uncertain': 'Billing unconfirmed', 'attempt_limit': 'Needs attention', 'retry_cooldown': 'Cooling down'}.get(blocked, 'Awaiting retry' if rows else 'Awaiting assessment')
    return {'reason': blocked, 'label': label, 'next_retry_at': retry_at, 'attempts': len(rows)}


def pending_reason(store, user_id, job, settings, *, run_id=None, at=None, inputs=None, final_key=None, screen_key=None):
    from job_radar.platform.evaluation import evaluation_key, screening_key
    stages=[]
    if settings.screening=='jev':
        key=screen_key if screen_key is not None else screening_key(job,settings)
        cached=(job['id'],key) in inputs.cached if inputs is not None else store.db.execute('SELECT 1 FROM evaluations WHERE user_id=? AND job_id=? AND evaluation_key=?',(user_id,job['id'],key)).fetchone()
        if not cached:stages.append(('jev',key))
    if settings.screening=='llm' or settings.summaries:
        stages.append(('text',final_key if final_key is not None else evaluation_key(job,settings)))
    for stage,key in stages:
        blocked=reason(store,user_id,job['id'],stage,key,run_id=run_id,at=at,inputs=inputs)
        if blocked:return blocked
    return None
