"""Read-only answer to "may this installation sleep now, and when must it wake?"

Hosts that scale to zero (the Cloudflare container) ask before they stop the
application. Work the worker would act on now keeps it awake; work that is only
scheduled for later becomes the next wake-up time. Short-lived queues that only
exist while someone is using the dashboard (sign-in mail, approvals) are left
to the host's idle window instead of being listed here.
"""
import sqlite3
import time

# Mirrors scheduling.tick(): only these schedules can ever start a run.
_SCHEDULABLE = 'enabled=1 AND mode_selected=1 AND admin_paused=0 AND first_run_pending=0 AND next_run_at IS NOT NULL'


def activity(db_path: str, now_ts: float | None = None) -> dict:
    now_ts = time.time() if now_ts is None else now_ts
    # A plain connection (not mode=ro) so a missing -shm never fails the check;
    # query_only still refuses every write.
    db = sqlite3.connect(db_path, timeout=10)
    try:
        db.execute('PRAGMA query_only=1')

        def value(sql, *args):
            return db.execute(sql, args).fetchone()[0]

        mail_ready = value("SELECT count(*) FROM mail_state WHERE status='ready'") > 0
        reasons = []
        if value("""SELECT count(*) FROM app_runs WHERE status IN ('running','cancel_requested')
                    OR (status='queued' AND not_before<=?)""", now_ts):
            reasons.append('runs')
        if value(f'SELECT count(*) FROM pipeline_schedules WHERE {_SCHEDULABLE} AND MAX(next_run_at,retry_after)<=?', now_ts):
            reasons.append('schedules')
        if value("SELECT count(*) FROM email_deliveries WHERE status='sending'") or (mail_ready and value(
                "SELECT count(*) FROM email_deliveries WHERE status='queued' AND next_attempt_at<=?", now_ts)):
            reasons.append('email')
        upcoming = [
            value("SELECT MIN(not_before) FROM app_runs WHERE status='queued' AND not_before>?", now_ts),
            value(f'SELECT MIN(MAX(next_run_at,retry_after)) FROM pipeline_schedules WHERE {_SCHEDULABLE} AND MAX(next_run_at,retry_after)>?', now_ts),
        ]
        if mail_ready:
            upcoming.append(value("SELECT MIN(next_attempt_at) FROM email_deliveries WHERE status='queued' AND next_attempt_at>?", now_ts))
        next_due = min((float(v) for v in upcoming if v is not None), default=None)
        return {'busy': bool(reasons), 'reasons': reasons, 'next_due': next_due}
    finally:
        db.close()
