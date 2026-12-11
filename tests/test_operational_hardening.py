"""Regression tests for operational alerting, pruning, query hygiene, and idle lock reduction."""
from datetime import UTC, datetime
import json
import sqlite3
import time

from job_radar.platform import bot, diagnostics, history, mail, maintenance, queue, rate_limits, telemetry
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.platform.workspace import Inputs


def _make_store(tmp_path):
    db_path = tmp_path / "ops.sqlite3"
    key_path = tmp_path / "master.key"
    store = Store(db_path)
    vault = Vault(key_path)
    return db_path, key_path, store, vault


def test_sqlite_contention_detects_non_persisted_jsonl_errors(tmp_path):
    db_path, _, store, _ = _make_store(tmp_path)
    with store:
        for i in range(5):
            telemetry.emit(
                "worker",
                "sqlite.error",
                level="error",
                db_path=db_path,
                exc=sqlite3.OperationalError("database is locked"),
                meta={"attempt": i},
                persist=False,
            )
        # No SQLite rows exist, yet detect_alerts reads JSONL logs and fires sqlite_contention.
        assert store.db.execute("SELECT count(*) FROM system_events WHERE event='sqlite.error'").fetchone()[0] == 0
        firing = diagnostics.evaluate_health(store)
        assert "sqlite_contention" in firing
        assert firing["sqlite_contention"]["meta"]["count"] >= 5


def test_alert_email_transient_failure_retries_and_preserves_daily_digest(tmp_path, monkeypatch):
    _, _, store, _ = _make_store(tmp_path)
    monkeypatch.setenv("ADMIN_ALERT_EMAIL", "ops@example.com")
    monkeypatch.setenv("ADMIN_HEALTH_DIGEST_UTC_HOUR", "7")
    mail_config = mail.Config("smtp.example.com", 587, "user", "pass", "noreply@example.com", "https://jobs.example.com")
    t0 = datetime(2026, 12, 2, 7, 5, tzinfo=UTC).timestamp()

    attempts = {"count": 0, "fail": True}

    def flaky_send(_config, _row):
        attempts["count"] += 1
        if attempts["fail"]:
            return "retry", "connection_failed"
        return "sent", None

    with store:
        with store.transaction():
            store.db.execute(
                "INSERT INTO system_events (created_at,ts,service,level,event,request_id,route,status_code,exc_type,location,meta_json) "
                "VALUES (?,?, 'web', 'error', 'http.5xx', 'req1', '/overview', 500, 'RuntimeError', 'web/app.py:1', '{}')",
                (datetime.fromtimestamp(t0 - 10, UTC).isoformat(), t0 - 10),
            )
        diagnostics.evaluate_health(store, now_ts=t0)
        # First attempt fails transiently.
        assert diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0)
        row = store.db.execute("SELECT email_status, last_notified_at FROM admin_alerts WHERE fingerprint='web_5xx:/overview:RuntimeError'").fetchone()
        assert row["email_status"] == "failed" and row["last_notified_at"] == 0

        # Within 5-minute backoff it does not immediately re-arm.
        diagnostics.evaluate_health(store, now_ts=t0 + 60)
        assert store.db.execute("SELECT email_status FROM admin_alerts WHERE fingerprint='web_5xx:/overview:RuntimeError'").fetchone()[0] == "failed"

        # After 5 minutes it re-arms and delivers once SMTP recovers.
        attempts["fail"] = False
        diagnostics.evaluate_health(store, now_ts=t0 + 310)
        assert store.db.execute("SELECT email_status FROM admin_alerts WHERE fingerprint='web_5xx:/overview:RuntimeError'").fetchone()[0] == "pending"
        assert diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0 + 310)
        row = store.db.execute("SELECT email_status, last_notified_at FROM admin_alerts WHERE fingerprint='web_5xx:/overview:RuntimeError'").fetchone()
        assert row["email_status"] == "sent" and row["last_notified_at"] > 0

        # Daily digest failed attempt retries after backoff and succeeds once SMTP is healthy.
        attempts["fail"] = True
        assert diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0 + 320)
        attempts["fail"] = False
        assert not diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0 + 400)
        assert diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0 + 630)
        assert not diagnostics.process_alert_email(store, mail_config, send_mail=flaky_send, now_ts=t0 + 950)


def test_runs_queue_stuck_and_auth_mail_degraded_false_positive_guards(tmp_path):
    _, _, store, _ = _make_store(tmp_path)
    t0 = 1_800_000_000.0
    old_iso = datetime.fromtimestamp(t0 - 1200, UTC).isoformat()
    recent_iso = datetime.fromtimestamp(t0 - 60, UTC).isoformat()

    with store:
        u1 = store.create_user("u1@example.com", "UserOnePass1234!", False)
        u2 = store.create_user("u2@example.com", "UserTwoPass1234!", False)

        # 1. Cooldown-deferred queued run (not_before in the future or recently passed) is NOT stuck.
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,not_before,progress_json) "
                "VALUES ('deferred-1',?,'pipeline','queued','{}',?,?,'{}')",
                (u1, old_iso, t0 - 60),
            )
        assert "runs_queue_stuck" not in diagnostics.detect_alerts(store.db, now_ts=t0)

        # Once > 15m past not_before, runs_queue_stuck fires.
        with store.transaction():
            store.db.execute("UPDATE app_runs SET not_before=? WHERE id='deferred-1'", (t0 - 950,))
        assert "runs_queue_stuck" in diagnostics.detect_alerts(store.db, now_ts=t0)

        # 2. Single-user smtp_rejected typo does NOT fire auth_mail_degraded.
        with store.transaction():
            store.db.execute(
                "INSERT INTO approval_emails (user_id,recipient,status,error_code,created_at,updated_at) "
                "VALUES (?,'bad@invalid.test','failed','smtp_rejected',?,?)",
                (u1, recent_iso, recent_iso),
            )
        assert "auth_mail_degraded" not in diagnostics.detect_alerts(store.db, now_ts=t0)

        # Second distinct user smtp_rejected DOES fire auth_mail_degraded.
        with store.transaction():
            store.db.execute(
                "INSERT INTO approval_emails (user_id,recipient,status,error_code,created_at,updated_at) "
                "VALUES (?,'bad2@invalid.test','failed','smtp_rejected',?,?)",
                (u2, recent_iso, recent_iso),
            )
        assert "auth_mail_degraded" in diagnostics.detect_alerts(store.db, now_ts=t0)

        # 3. Queued auth mail > 5m is suppressed while draining.
        with store.transaction():
            store.db.execute("DELETE FROM approval_emails")
            store.db.execute(
                "INSERT INTO approval_emails (user_id,recipient,status,created_at,updated_at) "
                "VALUES (?,'ok@example.com','queued',?,?)",
                (u1, old_iso, old_iso),
            )
        maintenance.begin_drain(store, reason="test")
        assert "auth_mail_degraded" not in diagnostics.detect_alerts(store.db, now_ts=t0)
        maintenance.end_drain(store)
        assert "auth_mail_degraded" in diagnostics.detect_alerts(store.db, now_ts=t0)

        # 4. Systemic anthropic_rate and stale web heartbeat are detected.
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,progress_json) VALUES "
                "('or1',?,'evaluate','partial','{}',?,?), ('or2',?,'evaluate','partial','{}',?,?)",
                (u1, recent_iso, json.dumps({"failure_code": "anthropic_rate"}), u2, recent_iso, json.dumps({"failure_code": "anthropic_rate"})),
            )
            store.db.execute(
                "INSERT INTO service_heartbeats (service,status,heartbeat,meta_json) VALUES ('web','ok',?,'{}')",
                (t0 - 300,),
            )
        firing = diagnostics.detect_alerts(store.db, now_ts=t0)
        assert "systemic_anthropic_rate" in firing
        assert "web_heartbeat_stale" in firing


def test_pruning_cleans_resolved_alerts_orphaned_devices_and_old_ingestion_pages(tmp_path):
    _, _, store, _ = _make_store(tmp_path)
    now_ts = time.time()
    old_iso = datetime.fromtimestamp(now_ts - 45 * 86400, UTC).isoformat()
    fresh_iso = datetime.fromtimestamp(now_ts - 60, UTC).isoformat()

    with store:
        uid = store.create_user("u@example.com", "UserPass12345!", False)
        with store.transaction():
            # Old resolved alert + active alert.
            store.db.execute(
                "INSERT INTO admin_alerts (fingerprint,severity,status,title,summary,first_seen_at,last_seen_at,last_notified_at,resolved_at,occurrences,email_status,email_kind,meta_json) "
                "VALUES ('old_res','warning','resolved','Old','Old',?,?,0,?,1,'sent','resolved','{}'),"
                "('active_one','warning','firing','Act','Act',?,?,0,NULL,1,'sent','firing','{}')",
                (old_iso, old_iso, old_iso, fresh_iso, fresh_iso),
            )
            # Expired orphaned session_device + active session_device.
            store.db.execute(
                "INSERT INTO session_devices (id,user_id,created_at,last_seen_at,authenticated_at,absolute_expires_at,idle_seconds,trusted,label) "
                "VALUES ('dev-expired',?,?,?,?,?,?,0,'Old'),('dev-live',?,?,?,?,?,?,0,'Live')",
                (uid, now_ts - 10000, now_ts - 10000, now_ts - 10000, now_ts - 100, 3600, uid, now_ts, now_ts, now_ts, now_ts + 86400, 3600),
            )
            # Old + fresh ingestion_pages.
            store.db.execute("INSERT INTO searches (id,name,geography,config_json,updated_at,owner_id) VALUES ('s1','S','DE','{}',?,?)", (old_iso, uid))
            store.db.execute(
                "INSERT INTO ingestion_runs (id,batch_id,search_id,config_json,started_at,status) VALUES ('ir1','b1','s1','{}',?,'complete')",
                (old_iso,),
            )
            store.db.execute(
                "INSERT INTO ingestion_pages (run_id,params_json,meta_json,record_count,fetched_at) VALUES ('ir1','{}','{}',10,?),('ir1','{}','{}',5,?)",
                (old_iso, fresh_iso),
            )

        telemetry.prune_events(store, now_ts=now_ts)
        rate_limits.prune(store, now_ts=now_ts)

        alert_fps = {r[0] for r in store.db.execute("SELECT fingerprint FROM admin_alerts")}
        assert alert_fps == {"active_one"}
        dev_ids = {r[0] for r in store.db.execute("SELECT id FROM session_devices")}
        assert dev_ids == {"dev-live"}
        assert store.db.execute("SELECT count(*) FROM ingestion_pages").fetchone()[0] == 1


def test_query_projections_and_idle_bot_sync_hygiene(tmp_path):
    _, _, store, _ = _make_store(tmp_path)
    with store:
        uid = store.create_user("u@example.com", "UserPass12345!", False)
        now_iso = datetime.now(UTC).isoformat()
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,progress_json) "
                "VALUES ('run-1',?,'evaluate','complete',?,?,'{}')",
                (uid, '{"secret_blob":"huge-cv-ciphertext"}', now_iso),
            )
            store.db.execute(
                "INSERT INTO jobs (source,public_slug,title,company,description,countries,regions,raw_payload,content_hash,first_seen_at,last_seen_at,last_updated_at) "
                "VALUES ('freehire','ext-1','Engineer','Acme','Desc','[]','[]','{\"huge\":true}','h1',?,?,?)",
                (now_iso, now_iso, now_iso),
            )
            job_id = store.db.execute("SELECT last_insert_rowid()").fetchone()[0]
            store.db.execute("INSERT INTO user_jobs (user_id,job_id,state,updated_at) VALUES (?,?,'new',?)", (uid, job_id, now_iso))

        browsed = history.browse(store, uid, "runs", {"view": "runs", "status": "", "mode": "", "after": "", "before": ""})
        assert len(browsed["rows"]) == 1
        assert "settings_json" not in browsed["rows"][0]

        rows = queue.load_queue_rows(store, uid)
        assert len(rows) == 1
        assert "raw_payload" not in rows[0]

        scoped_inputs = Inputs(store, uid, target_job_id=job_id)
        assert scoped_inputs.owner == uid

        # Idle bot.synchronize with 0 accounts must not open a write transaction.
        before_changes = store.db.total_changes
        bot.synchronize(store, [], time.time())
        assert store.db.total_changes == before_changes
