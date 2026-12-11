import json
import os
import time
import httpx
from job_radar.platform.models import fingerprint
from job_radar.platform.job_states import AUTOMATICALLY_DEFERRED_STATES
from job_radar.platform import shared_telegram
from job_radar.platform.telegram import digest_messages, run_url
from job_radar.storage.repository import now
from job_radar.platform.inbox import inbox
from job_radar.platform.results import run_snapshot


def select_notifications(store,user_id,settings,channel="telegram"):
    table = {"telegram":"notified_jobs","email":"email_notified_jobs"}[channel]
    selected = []
    for job in sorted(inbox(store, user_id, settings), key=lambda j: j["ranking"]["match"] or -1, reverse=True):
        rank = job["ranking"]
        if job["queue"]["deferred"] not in (None, "outside_destinations") or job["state"] in AUTOMATICALLY_DEFERRED_STATES or job["pending"] or job["stale"] or rank["match"] is None or rank["match"] < settings.notification_min:
            continue
        if rank["status"] == "excluded" or rank["status"] == "review" and not settings.notify_review:
            continue
        previous = store.db.execute(f"SELECT signature,match FROM {table} WHERE user_id=? AND job_id=?"+(' AND signature=?' if channel=='email' else ''),
                                    (user_id,job['id'],job['content_hash']) if channel=='email' else (user_id,job['id'])).fetchone()
        if previous and previous["signature"] == job["content_hash"] and rank["match"] < (previous["match"] or 0) + 1:
            continue
        if channel=='email':
            reserved=store.db.execute("""SELECT 1 FROM email_deliveries d,json_each(d.payload_json,'$.jobs') j
                WHERE d.user_id=? AND d.status IN ('queued','sending','uncertain')
                AND json_extract(j.value,'$.id')=? AND json_extract(j.value,'$.signature')=?
                AND ?<json_extract(j.value,'$.match')+1 LIMIT 1""",
                (user_id,job['id'],job['content_hash'],rank['match'])).fetchone()
            if reserved:continue
        selected.append(run_snapshot(job, job["assessment"], rank))
        if len(selected) >= settings.notification_limit:
            break
    return selected


def notify(store, vault, user_id, run_id, settings, progress, status, client=None):
    existing = store.db.execute("SELECT * FROM deliveries WHERE user_id=? AND run_id=? ORDER BY id LIMIT 1", (user_id, run_id)).fetchone()
    if existing:
        return dict(existing)  # Never regenerate a partially sent digest or replay it implicitly.
    selected = select_notifications(store,user_id,settings)
    from job_radar.platform.run_alerts import failure_code
    scheduled = bool(store.db.execute("SELECT 1 FROM pipeline_schedules WHERE user_id=? AND last_run_id=?", (user_id, run_id)).fetchone())
    if scheduled and not selected and not failure_code(progress):
        return None
    run = store.db.execute("SELECT mode,created_at FROM app_runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone()
    if not run:
        raise ValueError("Run not found")
    url = run_url(os.getenv("JOB_RADAR_PUBLIC_ORIGIN") or "http://localhost:8805", run_id)
    messages = digest_messages(selected, url=url, status=status, progress=progress, mode=run["mode"], created_at=run["created_at"])
    payload = {"messages": messages, "jobs": selected, "chat_id": settings.telegram_chat, "sent_count": 0, "message_ids": []}
    signature = fingerprint({"run": run_id, "jobs": selected})
    with store.transaction():
        for job in selected:
            store.save_run_result(user_id, run_id, job["id"], job, replace=False)
        store.db.execute("INSERT OR IGNORE INTO deliveries (user_id,run_id,fingerprint,payload_json,created_at,updated_at) VALUES (?,?,?,?,?,?)", (user_id, run_id, signature, json.dumps(payload), now(), now()))
    delivery = store.db.execute("SELECT * FROM deliveries WHERE user_id=? AND fingerprint=?", (user_id, signature)).fetchone()
    if delivery["status"] == "queued":
        send_delivery(store, vault, dict(delivery), client, active_run_id=run_id)
    return dict(store.db.execute("SELECT * FROM deliveries WHERE user_id=? AND id=?", (user_id, delivery["id"])).fetchone())


def send_delivery(store, vault, delivery, client=None, active_run_id=None):
    user_id = delivery["user_id"]
    with store.transaction():
        claim = store.db.execute("UPDATE deliveries SET status='sending',updated_at=? WHERE id=? AND user_id=? AND status='queued'", (now(), delivery["id"], user_id))
        if not claim.rowcount:
            return
        delivery = dict(store.db.execute("SELECT * FROM deliveries WHERE id=? AND user_id=?", (delivery["id"], user_id)).fetchone())
    try:
        with store.transaction():
            bot_info = shared_telegram.resolve_bot(store, vault, user_id)
        payload = json.loads(delivery["payload_json"])
        if not isinstance(payload, dict) or "chat_id" not in payload:
            raise ValueError
    except (ValueError, TypeError):
        with store.transaction():
            store.db.execute("UPDATE deliveries SET status='failed',updated_at=? WHERE id=? AND user_id=?", (now(), delivery["id"], user_id))
        return
    token = bot_info["token"] if bot_info else None
    token_revision = bot_info["revision"] if bot_info else None
    bot_mode = bot_info["mode"] if bot_info else "custom"
    if not token or not payload["chat_id"]:
        with store.transaction():
            store.db.execute("UPDATE deliveries SET status='failed',updated_at=? WHERE id=?", (now(), delivery["id"]))
        return
    if bot_mode == "managed" and not shared_telegram.is_private_chat_id(payload["chat_id"]):
        payload["failure_code"] = "telegram_forbidden"
        with store.transaction():
            store.db.execute("UPDATE deliveries SET status='failed',payload_json=?,updated_at=? WHERE id=? AND user_id=?", (json.dumps(payload), now(), delivery["id"], user_id))
        return
    from job_radar.platform.security import is_safe_secret_value
    if not is_safe_secret_value("telegram", token):
        payload["failure_code"] = "telegram_invalid"
        with store.transaction():
            store.db.execute("UPDATE deliveries SET status='failed',payload_json=?,updated_at=? WHERE id=? AND user_id=?", (json.dumps(payload), now(), delivery["id"], user_id))
        return
    owned = client is None
    client = client or httpx.Client(timeout=20, follow_redirects=False, trust_env=False)
    state, message_id = "sent", delivery.get("message_id")
    try:
        messages = payload.get("messages") or [{"text": payload["text"], "jobs": payload["jobs"]}]
        index = payload.get("sent_count", 0)
        page_retries = 0
        while index < len(messages):
            if active_run_id:
                active = store.db.execute("SELECT r.status,u.active FROM app_runs r JOIN users u ON u.id=r.user_id WHERE r.id=? AND r.user_id=?", (active_run_id, user_id)).fetchone()
                if not active or not active["active"] or active["status"] in {"cancel_requested", "cancelled", "interrupted"}:
                    state = "queued"
                    break
            message = messages[index]
            body = {"chat_id": payload["chat_id"], "text": message["text"], "link_preview_options": {"is_disabled": True}}
            body.update({k: message[k] for k in ("parse_mode", "reply_markup") if k in message})
            from job_radar.platform.telegram_transport import post
            status_code, data = post(client, f"https://api.telegram.org/bot{token}/sendMessage", body)
            if not isinstance(data, dict):
                raise ValueError
            if status_code != 200 or not data.get("ok"):
                error_code = data.get("error_code", 0)
                if status_code == 429 or error_code == 429:
                    params = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
                    retry_after = params.get("retry_after", 1)
                    if type(retry_after) in {int, float} and 0 < retry_after <= 5 and page_retries < 2:
                        page_retries += 1
                        time.sleep(retry_after)
                        continue
                    payload["failure_code"] = "telegram_rate_limited"
                    state = "failed"
                    break
                state = "uncertain" if status_code >= 500 or error_code >= 500 else "failed"
                if status_code == 401 or error_code == 401:
                    payload['failure_code'] = 'telegram_invalid'
                    if bot_mode == "managed":
                        shared_telegram.mark_check_status(store, token_revision, "invalid")
                        from job_radar.platform import telemetry
                        telemetry.emit("worker", "telegram.shared_bot_invalid", level="warning", db_path=getattr(store, "path", None), store=store, code="401")
                    else:
                        with store.transaction():
                            if store.secret_status(user_id).get('telegram') == token_revision:
                                store.db.execute("INSERT INTO connection_checks VALUES (?,?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET secret_updated_at=excluded.secret_updated_at,status=excluded.status,checked_at=excluded.checked_at", (user_id,'telegram',token_revision,'invalid',now()))
                elif status_code == 403 or error_code == 403:
                    payload['failure_code'] = 'telegram_forbidden'
                break
            received = data["result"]["message_id"]
            if type(received) is not int or received <= 0:
                raise ValueError
            message_id = str(received)
            page_retries = 0
            index += 1
            payload["sent_count"] = index
            payload.setdefault("message_ids", []).append(message_id)
            with store.transaction():
                store.db.execute("UPDATE deliveries SET payload_json=?,message_id=?,updated_at=? WHERE id=? AND user_id=?", (json.dumps(payload), message_id, now(), delivery["id"], user_id))
                store.db.execute("INSERT INTO worker_state VALUES (1,?) ON CONFLICT(id) DO UPDATE SET heartbeat=excluded.heartbeat", (time.time(),))
                for job in message["jobs"]:
                    store.db.execute("INSERT INTO notified_jobs VALUES (?,?,?,?,?) ON CONFLICT(user_id,job_id) DO UPDATE SET signature=excluded.signature,match=excluded.match,updated_at=excluded.updated_at", (user_id, job["id"], job["signature"], job["match"], now()))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
        state = "uncertain"
    finally:
        if owned:
            client.close()
    with store.transaction():
        store.db.execute("UPDATE deliveries SET status=?,message_id=?,payload_json=?,updated_at=? WHERE id=? AND user_id=?", (state, message_id, json.dumps(payload), now(), delivery["id"], user_id))
