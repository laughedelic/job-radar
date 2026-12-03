"""Read-only system health snapshots, anomaly detection and email-only admin alerting."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import time

from job_radar.platform import mail, maintenance, rate_limits, telemetry
from job_radar.platform.cv_contract import SOCKET as CV_PARSER_SOCKET
from job_radar.storage.repository import now

HEARTBEAT_STALE_SECONDS = 180
CRITICAL_REMINDER_SECONDS = 6 * 3600
WARNING_REMINDER_SECONDS = 24 * 3600
MAX_ALERTS_PER_HOUR = 4
MAX_ALERTS_PER_DAY = 12


def alert_email_status() -> tuple[str, str | None]:
    raw = os.getenv("ADMIN_ALERT_EMAIL", "").strip()
    if not raw:
        return "unconfigured", None
    try:
        return "ready", mail.mailbox(raw).addr_spec
    except ValueError:
        return "invalid", None


def digest_utc_hour() -> int | None:
    raw = os.getenv("ADMIN_HEALTH_DIGEST_UTC_HOUR", "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        return None
    hour = int(raw)
    return hour if 0 <= hour <= 23 else None


def parse_since(value: str | None, default: int = 86400) -> int:
    if not value:
        return default
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(value).lower())
    if not match:
        raise ValueError("Use a duration like 30m, 6h, 24h or 7d")
    amount = int(match.group(1))
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    seconds = amount * unit
    if not 60 <= seconds <= 90 * 86400:
        raise ValueError("Duration must be between 60s and 90d")
    return seconds


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Database not found: {resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _probe_cv_parser(socket_path: str = CV_PARSER_SOCKET, timeout: float = 1.0) -> bool | None:
    """Read-only Unix-socket ping for the sandboxed CV parser; None if socket dir is unmounted."""
    if not socket_path or not os.path.isdir(os.path.dirname(socket_path)):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(socket_path)
            conn.sendall(b"H" + struct.pack("!I", 0))
            header = bytearray()
            while len(header) < 4:
                chunk = conn.recv(4 - len(header))
                if not chunk:
                    return False
                header.extend(chunk)
            size = struct.unpack("!I", bytes(header))[0]
            if size <= 0 or size > 128:
                return False
            body = bytearray()
            while len(body) < size:
                chunk = conn.recv(size - len(body))
                if not chunk:
                    return False
                body.extend(chunk)
            return json.loads(body.decode("utf-8")) == {"ready": True}
    except (OSError, ValueError, struct.error):
        return False


def _cv_parser_service_status(heartbeats: dict[str, dict], socket_path: str = CV_PARSER_SOCKET) -> dict:
    fallback = heartbeats.get("cv_parser", {"status": "unknown", "age_seconds": None, "online": None, "meta": {}})
    probe = _probe_cv_parser(socket_path)
    if probe is True:
        return {"status": "online", "age_seconds": 0, "online": True, "meta": {"probe": "socket"}}
    if probe is False:
        return {"status": "offline", "age_seconds": fallback.get("age_seconds"), "online": False, "meta": {"probe": "socket"}}
    return fallback


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _iso_to_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _outbox_summary(db: sqlite3.Connection, table: str, stamp: float, *, time_col: str = "created_at", error_col: str | None = "error_code") -> dict:
    if not _table_exists(db, table):
        return {"queued": 0, "sending": 0, "failed": 0, "uncertain": 0, "oldest_queued_seconds": None, "error_codes": {}}
    counts = {"queued": 0, "sending": 0, "failed": 0, "uncertain": 0}
    for row in db.execute(f"SELECT status, count(*) AS c FROM {table} WHERE status IN ('queued','sending','failed','uncertain') GROUP BY status"):
        counts[row["status"]] = row["c"]
    oldest_row = db.execute(f"SELECT MIN({time_col}) AS oldest FROM {table} WHERE status='queued'").fetchone()
    oldest_val = oldest_row["oldest"] if oldest_row else None
    if isinstance(oldest_val, (int, float)):
        oldest_age = max(0, int(stamp - oldest_val))
    else:
        parsed = _iso_to_epoch(oldest_val)
        oldest_age = max(0, int(stamp - parsed)) if parsed is not None else None
    error_codes = {}
    if error_col:
        for row in db.execute(
            f"SELECT COALESCE({error_col}, 'unknown') AS code, count(*) AS c FROM {table} "
            "WHERE status IN ('failed','uncertain') GROUP BY 1 ORDER BY c DESC LIMIT 10"
        ):
            error_codes[row["code"]] = row["c"]
    return {**counts, "oldest_queued_seconds": oldest_age, "error_codes": error_codes}


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _logs_total_bytes(db_path: str | Path | None) -> int:
    directory = telemetry.logs_dir(db_path)
    if directory is None or not directory.exists():
        return 0
    total = 0
    try:
        for item in directory.iterdir():
            if item.is_file():
                total += _file_size(item)
    except OSError:
        pass
    return total


def snapshot(
    db_or_store,
    *,
    db_path: str | Path | None = None,
    since_seconds: int = 86400,
    trace_id: str | None = None,
    limit: int = 50,
    now_ts: float | None = None,
    vault=None,
) -> dict:
    """Build a bounded, privacy-safe operational health snapshot."""
    db = db_or_store.db if hasattr(db_or_store, "db") else db_or_store
    stamp = time.time() if now_ts is None else now_ts
    cutoff_ts = stamp - since_seconds
    cutoff_iso = datetime.fromtimestamp(cutoff_ts, UTC).isoformat()

    # 1. Service heartbeats
    worker_row = db.execute("SELECT heartbeat FROM worker_state WHERE id=1").fetchone() if _table_exists(db, "worker_state") else None
    worker_age = max(0, int(stamp - worker_row["heartbeat"])) if worker_row else None
    worker_online = worker_age is not None and worker_age < HEARTBEAT_STALE_SECONDS

    mail_row = db.execute("SELECT status, heartbeat FROM mail_state WHERE id=1").fetchone() if _table_exists(db, "mail_state") else None
    mail_age = max(0, int(stamp - mail_row["heartbeat"])) if mail_row else None
    mail_online = mail_age is not None and mail_age < HEARTBEAT_STALE_SECONDS
    alert_email_state, _ = alert_email_status()

    heartbeats: dict[str, dict] = {}
    if _table_exists(db, "service_heartbeats"):
        for row in db.execute("SELECT service, status, heartbeat, meta_json FROM service_heartbeats"):
            age = max(0, int(stamp - row["heartbeat"]))
            heartbeats[row["service"]] = {
                "status": row["status"],
                "age_seconds": age,
                "online": age < HEARTBEAT_STALE_SECONDS and row["status"] == "ok",
                "meta": json.loads(row["meta_json"]) if row["meta_json"] else {},
            }
    if alert_email_state == "unconfigured" and "admin_alerts" in heartbeats:
        alert_email_state = heartbeats["admin_alerts"]["status"]

    bot_enabled_count = db.execute("SELECT count(*) FROM telegram_command_accounts").fetchone()[0] if _table_exists(db, "telegram_command_accounts") else 0
    bot_errors = []
    if _table_exists(db, "telegram_bot_state"):
        for row in db.execute("SELECT error, last_poll FROM telegram_bot_state WHERE error IS NOT NULL"):
            bot_errors.append({
                "error": row["error"],
                "last_poll_age_seconds": max(0, int(stamp - row["last_poll"])) if row["last_poll"] else None,
            })

    services = {
        "web": heartbeats.get("web", {"status": "unknown", "age_seconds": None, "online": None, "meta": {}}),
        "worker": {"status": "online" if worker_online else "offline", "age_seconds": worker_age, "online": worker_online},
        "mail": {
            "status": (mail_row["status"] if mail_row and mail_online else "offline"),
            "configured_status": mail_row["status"] if mail_row else "unknown",
            "age_seconds": mail_age,
            "online": mail_online,
            "admin_alert_email": alert_email_state,
            "daily_digest_utc_hour": digest_utc_hour(),
        },
        "telegram_listener": {
            **(heartbeats.get("telegram_listener", {"status": "unknown", "age_seconds": None, "online": None, "meta": {}})),
            "enabled_accounts": bot_enabled_count,
            "bot_errors": bot_errors,
        },
        "cv_parser": _cv_parser_service_status(heartbeats),
    }

    # 2. Database & storage metadata
    schema_row = db.execute("SELECT MAX(version) FROM schema_migrations").fetchone() if _table_exists(db, "schema_migrations") else None
    del_rows = db.execute("SELECT requested_at FROM account_deletions ORDER BY requested_at ASC").fetchall() if _table_exists(db, "account_deletions") else []
    oldest_del_age = None
    if del_rows:
        parsed = _iso_to_epoch(del_rows[0]["requested_at"])
        oldest_del_age = max(0, int(stamp - parsed)) if parsed is not None else None
    db_file = Path(db_path).resolve() if db_path and str(db_path) != ":memory:" else None
    database = {
        "schema_version": schema_row[0] if schema_row else None,
        "file_bytes": _file_size(db_file) if db_file else None,
        "wal_bytes": _file_size(Path(str(db_file) + "-wal")) if db_file else None,
        "shm_bytes": _file_size(Path(str(db_file) + "-shm")) if db_file else None,
        "logs_bytes": _logs_total_bytes(db_path),
        "pending_account_deletions": len(del_rows),
        "oldest_deletion_seconds": oldest_del_age,
    }

    # 3. Runs & AI pipeline health
    active_counts = {"queued": 0, "running": 0, "cancel_requested": 0}
    oldest_queued_s = None
    oldest_running_s = None
    if _table_exists(db, "app_runs"):
        for row in db.execute("SELECT status, created_at, started_at FROM app_runs WHERE status IN ('queued','running','cancel_requested')"):
            active_counts[row["status"]] = active_counts.get(row["status"], 0) + 1
            if row["status"] == "queued":
                ts = _iso_to_epoch(row["created_at"])
                if ts is not None:
                    age = max(0, int(stamp - ts))
                    oldest_queued_s = age if oldest_queued_s is None else max(oldest_queued_s, age)
            elif row["status"] == "running":
                ts = _iso_to_epoch(row["started_at"] or row["created_at"])
                if ts is not None:
                    age = max(0, int(stamp - ts))
                    oldest_running_s = age if oldest_running_s is None else max(oldest_running_s, age)

    window_statuses = {"complete": 0, "partial": 0, "failed": 0, "interrupted": 0, "cancelled": 0}
    failure_codes: dict[str, dict[str, int]] = {}
    failure_users: dict[str, set[str]] = {}
    recent_failed: list[dict] = []
    if _table_exists(db, "app_runs"):
        for row in db.execute(
            "SELECT id, user_id, mode, status, progress_json, created_at, ended_at FROM app_runs WHERE created_at >= ? ORDER BY created_at DESC",
            (cutoff_iso,),
        ):
            st = row["status"]
            if st in window_statuses:
                window_statuses[st] += 1
            progress = {}
            try:
                progress = json.loads(row["progress_json"]) if row["progress_json"] else {}
            except json.JSONDecodeError:
                progress = {}
            fcode = progress.get("failure_code")
            if not fcode and st == "failed":
                fcode = "run_error"
            if fcode:
                entry = failure_codes.setdefault(fcode, {"runs": 0, "users": 0})
                entry["runs"] += 1
                failure_users.setdefault(fcode, set()).add(row["user_id"])
            if st in {"failed", "interrupted", "partial"} and len(recent_failed) < min(limit, 20):
                recent_failed.append({
                    "run_id": row["id"],
                    "user_hash": telemetry.user_hash(row["user_id"], vault=vault),
                    "mode": row["mode"],
                    "status": st,
                    "failure_code": fcode,
                    "stop_reason": progress.get("stop_reason"),
                    "created_at": row["created_at"],
                    "ended_at": row["ended_at"],
                })
        for fcode, users in failure_users.items():
            failure_codes[fcode]["users"] = len(users)

    unconfirmed_row = (
        db.execute(
            "SELECT count(*) AS c, COALESCE(SUM(reserved_usd),0) AS usd FROM usage_ledger WHERE charged_usd IS NULL AND created_at >= ?",
            (cutoff_iso,),
        ).fetchone()
        if _table_exists(db, "usage_ledger")
        else None
    )
    ingestion_err_row = (
        db.execute(
            "SELECT count(*) AS c FROM ingestion_runs WHERE status != 'complete' AND started_at >= ?",
            (cutoff_iso,),
        ).fetchone()
        if _table_exists(db, "ingestion_runs")
        else None
    )

    runs = {
        "active": active_counts,
        "oldest_queued_seconds": oldest_queued_s,
        "oldest_running_seconds": oldest_running_s,
        "window_statuses": window_statuses,
        "failure_codes": failure_codes,
        "unconfirmed_reservations": {
            "count": unconfirmed_row["c"] if unconfirmed_row else 0,
            "reserved_usd": round(float(unconfirmed_row["usd"]), 4) if unconfirmed_row else 0.0,
        },
        "ingestion_errors": ingestion_err_row["c"] if ingestion_err_row else 0,
        "recent_failed": recent_failed,
    }

    # 4. Outboxes (all 6 durable delivery tables)
    outboxes = {
        "email_verifications": _outbox_summary(db, "email_verifications", stamp, time_col="requested_at"),
        "password_resets": _outbox_summary(db, "password_resets", stamp, time_col="requested_at"),
        "approval_emails": _outbox_summary(db, "approval_emails", stamp),
        "email_deliveries": _outbox_summary(db, "email_deliveries", stamp),
        "telegram_deliveries": _outbox_summary(db, "deliveries", stamp, error_col=None),
        "telegram_command_updates": _outbox_summary(db, "telegram_command_updates", stamp, time_col="received_at", error_col=None),
    }

    # 5. System events & errors
    counts_by_level = {"info": 0, "warning": 0, "error": 0, "critical": 0}
    grouped_errors: list[dict] = []
    slow_routes: list[dict] = []
    recent_events: list[dict] = []
    if _table_exists(db, "system_events"):
        for row in db.execute("SELECT level, count(*) AS c FROM system_events WHERE ts >= ? GROUP BY level", (cutoff_ts,)):
            counts_by_level[row["level"]] = row["c"]
        group_map: dict[tuple, dict] = {}
        for row in db.execute(
            "SELECT created_at, service, level, event, code, request_id, run_id, user_hash, route, status_code, exc_type, location, meta_json "
            "FROM system_events WHERE ts >= ? AND level IN ('warning','error','critical') ORDER BY id DESC LIMIT 1000",
            (cutoff_ts,),
        ):
            key = (row["service"], row["event"], row["route"], row["exc_type"], row["location"], row["code"])
            item = group_map.get(key)
            if item is None:
                meta = {}
                try:
                    meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
                except json.JSONDecodeError:
                    meta = {}
                item = {
                    "service": row["service"],
                    "level": row["level"],
                    "event": row["event"],
                    "code": row["code"],
                    "route": row["route"],
                    "exc_type": row["exc_type"],
                    "location": row["location"],
                    "count": 0,
                    "users": set(),
                    "last_seen": row["created_at"],
                    "sample_request_id": row["request_id"],
                    "sample_run_id": row["run_id"],
                    "sample_traceback": meta.get("traceback"),
                }
                group_map[key] = item
            item["count"] += 1
            if row["user_hash"]:
                item["users"].add(row["user_hash"])
        grouped_errors = sorted(
            (
                {**{k: v for k, v in item.items() if k != "users"}, "distinct_users": len(item["users"])}
                for item in group_map.values()
            ),
            key=lambda x: (-x["count"], x["last_seen"]),
        )[:25]

        for row in db.execute(
            "SELECT route, count(*) AS c, MAX(duration_ms) AS max_ms, CAST(AVG(duration_ms) AS INTEGER) AS avg_ms "
            "FROM system_events WHERE ts >= ? AND event='http.slow' AND route IS NOT NULL "
            "GROUP BY route ORDER BY max_ms DESC LIMIT 15",
            (cutoff_ts,),
        ):
            slow_routes.append(dict(row))

        if trace_id:
            ev_rows = db.execute(
                "SELECT id, created_at, service, level, event, code, request_id, run_id, user_hash, route, status_code, duration_ms, exc_type, location, meta_json "
                "FROM system_events WHERE request_id=? OR run_id=? ORDER BY id ASC LIMIT ?",
                (trace_id, trace_id, limit),
            ).fetchall()
        else:
            ev_rows = db.execute(
                "SELECT id, created_at, service, level, event, code, request_id, run_id, user_hash, route, status_code, duration_ms, exc_type, location, meta_json "
                "FROM system_events WHERE ts >= ? ORDER BY id DESC LIMIT ?",
                (cutoff_ts, limit),
            ).fetchall()
        for row in ev_rows:
            entry = dict(row)
            try:
                entry["meta"] = json.loads(entry.pop("meta_json") or "{}")
            except json.JSONDecodeError:
                entry["meta"] = {}
            recent_events.append(entry)

    # 6. Active & recently resolved alerts
    active_alerts: list[dict] = []
    resolved_alerts: list[dict] = []
    if _table_exists(db, "admin_alerts"):
        for row in db.execute(
            "SELECT fingerprint, severity, status, title, summary, first_seen_at, last_seen_at, last_notified_at, resolved_at, occurrences, email_status, email_error_code "
            "FROM admin_alerts WHERE status='firing' ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, last_seen_at DESC"
        ):
            active_alerts.append(dict(row))
        for row in db.execute(
            "SELECT fingerprint, severity, status, title, summary, first_seen_at, last_seen_at, resolved_at, occurrences, email_status "
            "FROM admin_alerts WHERE status='resolved' AND resolved_at >= ? ORDER BY resolved_at DESC LIMIT 20",
            (cutoff_iso,),
        ):
            resolved_alerts.append(dict(row))

    # 7. Overall status derivation
    status = "healthy"
    issues: list[str] = []
    if not worker_online:
        status = "critical"
        issues.append("Worker heartbeat is offline/stale")
    if any(a["severity"] == "critical" for a in active_alerts):
        status = "critical"
    elif active_alerts or counts_by_level["error"] > 0 or counts_by_level["critical"] > 0:
        if status == "healthy":
            status = "degraded"
    if services["mail"]["configured_status"] == "invalid":
        status = "degraded" if status == "healthy" else status
        issues.append("SMTP configuration is invalid")
    for alert in active_alerts:
        issues.append(f"[{alert['severity'].upper()}] {alert['title']}: {alert['summary']}")

    logs = telemetry.read_jsonl_logs(
        db_path,
        since_ts=cutoff_ts,
        trace_id=trace_id,
        min_level="info" if trace_id else "warning",
        limit=limit,
    )

    return {
        "generated_at": datetime.fromtimestamp(stamp, UTC).isoformat(),
        "window_seconds": since_seconds,
        "trace_id": trace_id,
        "status": status,
        "issues": issues,
        "services": services,
        "maintenance": maintenance.status(db),
        "database": database,
        "runs": runs,
        "rate_limits": rate_limits.status_summary(db, now_ts=stamp),
        "outboxes": outboxes,
        "events": {
            "counts_by_level": counts_by_level,
            "grouped_errors": grouped_errors,
            "slow_routes": slow_routes,
            "recent": recent_events,
        },
        "alerts": {
            "active": active_alerts,
            "recently_resolved": resolved_alerts,
        },
        "logs": logs,
    }


WARNING_HOLD_SECONDS = 300
TELEGRAM_POLL_ERROR_THRESHOLD = 3
TELEGRAM_PERSISTENT_ERRORS = frozenset({"webhook_active", "polling_conflict"})


def detect_alerts(
    db: sqlite3.Connection,
    *,
    db_path: str | Path | None = None,
    now_ts: float | None = None,
) -> dict[str, dict]:
    """Compute currently firing application-level alerts from SQLite state and sanitized logs."""
    stamp = time.time() if now_ts is None else now_ts
    firing: dict[str, dict] = {}
    has_events = _table_exists(db, "system_events")

    # 1. Web unhandled 5xx in last 15m (grouped by route + exc_type)
    if has_events:
        for row in db.execute(
            "SELECT COALESCE(route, 'unknown') AS route, COALESCE(exc_type, 'Exception') AS exc_type, "
            "count(*) AS c, MAX(request_id) AS sample_req "
            "FROM system_events WHERE ts >= ? AND event='http.5xx' GROUP BY 1, 2",
            (stamp - 900,),
        ):
            fp = f"web_5xx:{row['route']}:{row['exc_type']}"
            firing[fp] = {
                "severity": "critical",
                "title": f"HTTP 500 on {row['route']}",
                "summary": f"{row['c']} unhandled {row['exc_type']} error(s) in the last 15m (sample request_id={row['sample_req'] or 'n/a'}).",
                "meta": {"route": row["route"], "exc_type": row["exc_type"], "count": row["c"], "sample_request_id": row["sample_req"]},
            }

        # 2. Worker unexpected run crashes in last 15m
        crash_row = db.execute(
            "SELECT count(*) AS c, MAX(run_id) AS sample_run, MAX(exc_type) AS exc_type "
            "FROM system_events WHERE ts >= ? AND event='run.unexpected_error'",
            (stamp - 900,),
        ).fetchone()
        if crash_row and crash_row["c"] >= 1:
            firing["worker_run_crash"] = {
                "severity": "critical",
                "title": "Unexpected worker run crash",
                "summary": f"{crash_row['c']} run(s) crashed unexpectedly ({crash_row['exc_type'] or 'Exception'}) in last 15m (sample run_id={crash_row['sample_run'] or 'n/a'}).",
                "meta": {"count": crash_row["c"], "sample_run_id": crash_row["sample_run"], "exc_type": crash_row["exc_type"]},
            }

        # 3. CV parser sandbox failures (>= 2 in 15m)
        cv_row = db.execute(
            "SELECT count(*) AS c FROM system_events WHERE ts >= ? AND event='cv.sandbox_error'",
            (stamp - 900,),
        ).fetchone()
        if cv_row and cv_row["c"] >= 2:
            firing["cv_parser_errors"] = {
                "severity": "warning",
                "title": "CV parser sandbox errors",
                "summary": f"{cv_row['c']} CV parser sandbox failure(s) in the last 15m.",
                "meta": {"count": cv_row["c"]},
            }

        # 4. SQLite lock/contention errors (>= 5 in 15m across SQLite telemetry and JSONL logs)
        sq_row = db.execute(
            "SELECT count(*) AS c FROM system_events WHERE ts >= ? AND event='sqlite.error'",
            (stamp - 900,),
        ).fetchone()
        sq_db_count = int(sq_row["c"] or 0) if sq_row else 0
        sq_jsonl_count = 0
        if db_path:
            jsonl_errors = telemetry.read_jsonl_logs(db_path, since_ts=stamp - 900, min_level="error", limit=50)
            sq_jsonl_count = sum(1 for item in jsonl_errors if item.get("event") == "sqlite.error")
        sq_count = max(sq_db_count, sq_jsonl_count)
        if sq_count >= 5:
            firing["sqlite_contention"] = {
                "severity": "warning",
                "title": "SQLite errors / lock contention",
                "summary": f"{sq_count} SQLite operational error(s) in the last 15m.",
                "meta": {"count": sq_count},
            }

        # 4b. Security / rate-limit abuse spike: alert on authenticated abuse (>= 15 from one account
        # or >= 25 across signed-in accounts in 15m) or distributed anonymous bursts (>= 3 distinct IPs
        # and >= 60 persisted blocks in 15m). Single-IP anonymous scanner bursts stay visible in health
        # telemetry without paging the admin on every drive-by probe.
        abuse_row = db.execute(
            """SELECT count(*) AS total,
                      SUM(CASE WHEN event='http.rate_limit' OR status_code=429 THEN 1 ELSE 0 END) AS rate_limited,
                      SUM(CASE WHEN user_hash IS NOT NULL THEN 1 ELSE 0 END) AS auth_blocked,
                      COUNT(DISTINCT user_hash) AS users,
                      COUNT(DISTINCT json_extract(meta_json, '$.ip_hash')) AS ips
               FROM system_events
               WHERE ts >= ? AND (event='http.rate_limit' OR (event='http.4xx' AND status_code IN (403, 413, 429)))""",
            (stamp - 900,),
        ).fetchone()
        top_user_row = db.execute(
            """SELECT user_hash, count(*) AS c
               FROM system_events
               WHERE ts >= ? AND user_hash IS NOT NULL
                 AND (event='http.rate_limit' OR (event='http.4xx' AND status_code IN (403, 413, 429)))
               GROUP BY user_hash ORDER BY c DESC LIMIT 1""",
            (stamp - 900,),
        ).fetchone()
        total_blocked = int(abuse_row["total"] or 0) if abuse_row else 0
        rate_limited_count = int(abuse_row["rate_limited"] or 0) if abuse_row else 0
        auth_blocked = int(abuse_row["auth_blocked"] or 0) if abuse_row else 0
        distinct_users = int(abuse_row["users"] or 0) if abuse_row else 0
        distinct_ips = int(abuse_row["ips"] or 0) if abuse_row else 0
        top_user_count = int(top_user_row["c"] or 0) if top_user_row else 0
        if top_user_count >= 15 or auth_blocked >= 25 or (distinct_ips >= 3 and total_blocked >= 60):
            detail = f"{rate_limited_count} rate-limited, {distinct_users} distinct account(s)"
            if distinct_ips:
                detail += f", {distinct_ips} distinct IP(s)"
            if top_user_count:
                detail += f", top account: {top_user_count}"
            firing["security_abuse_spike"] = {
                "severity": "warning",
                "title": "Abuse or rate-limit spike detected",
                "summary": f"{total_blocked} blocked request(s) (429/403/413) in the last 15m ({detail}).",
                "meta": {
                    "total_blocked": total_blocked,
                    "rate_limited": rate_limited_count,
                    "auth_blocked": auth_blocked,
                    "distinct_users": distinct_users,
                    "distinct_ips": distinct_ips,
                    "top_user_count": top_user_count,
                },
            }

    # 5. Auth/system email failures or stuck queued > 5m
    # Suppress stuck-queue checks while maintenance drain intentionally pauses mail_cycle,
    # and require >= 2 distinct accounts for smtp_rejected (single recipient typo).
    draining = maintenance.is_draining(db)
    auth_issues = []
    cutoff_1h_iso = datetime.fromtimestamp(stamp - 3600, UTC).isoformat()
    for table, time_col in (("email_verifications", "requested_at"), ("password_resets", "requested_at"), ("approval_emails", "created_at")):
        if not _table_exists(db, table):
            continue
        systemic_bad = db.execute(
            f"SELECT count(*) FROM {table} WHERE status IN ('failed','uncertain') AND updated_at >= ? "
            "AND (status='uncertain' OR COALESCE(error_code,'') != 'smtp_rejected')",
            (cutoff_1h_iso,),
        ).fetchone()[0]
        rejected_users = db.execute(
            f"SELECT count(DISTINCT user_id) FROM {table} WHERE status='failed' AND error_code='smtp_rejected' AND updated_at >= ?",
            (cutoff_1h_iso,),
        ).fetchone()[0]
        bad = systemic_bad + (rejected_users if rejected_users >= 2 else 0)
        stuck = 0
        if not draining:
            if time_col == "requested_at":
                stuck = db.execute(f"SELECT count(*) FROM {table} WHERE status='queued' AND {time_col} <= ?", (stamp - 300,)).fetchone()[0]
            else:
                stuck = db.execute(
                    f"SELECT count(*) FROM {table} WHERE status='queued' AND {time_col} <= ?",
                    (datetime.fromtimestamp(stamp - 300, UTC).isoformat(),),
                ).fetchone()[0]
        if bad or stuck:
            auth_issues.append(f"{table}: failed/uncertain={bad}, stuck_queued={stuck}")
    if auth_issues:
        firing["auth_mail_degraded"] = {
            "severity": "critical",
            "title": "Auth/system email delivery failing or stuck",
            "summary": "; ".join(auth_issues),
            "meta": {"queues": auth_issues},
        }

    # 6. Systemic upstream outage (>= 2 distinct users hitting collection_error, provider_error, or anthropic_rate in 30m)
    if _table_exists(db, "app_runs"):
        cutoff_30m = datetime.fromtimestamp(stamp - 1800, UTC).isoformat()
        per_code_users: dict[str, set[str]] = {}
        for row in db.execute("SELECT user_id, progress_json FROM app_runs WHERE created_at >= ?", (cutoff_30m,)):
            try:
                fcode = json.loads(row["progress_json"] or "{}").get("failure_code")
            except json.JSONDecodeError:
                fcode = None
            if fcode in {"collection_error", "provider_error", "anthropic_rate"}:
                per_code_users.setdefault(fcode, set()).add(row["user_id"])
        for fcode, users in per_code_users.items():
            if len(users) >= 2:
                firing[f"systemic_{fcode}"] = {
                    "severity": "warning",
                    "title": f"Systemic {fcode.replace('_', ' ')}",
                    "summary": f"{len(users)} distinct accounts hit {fcode} within the last 30m.",
                    "meta": {"failure_code": fcode, "distinct_users": len(users)},
                }

        # 7. Stuck queued runs (> 15m past eligibility); ignores cooldown-deferred runs and maintenance drain.
        if not draining:
            app_run_cols = {r[1] for r in db.execute("PRAGMA table_info(app_runs)")}
            cutoff_15m = datetime.fromtimestamp(stamp - 900, UTC).isoformat()
            if "not_before" in app_run_cols:
                stuck_runs = db.execute(
                    "SELECT count(*) FROM app_runs WHERE status='queued' AND created_at <= ? AND COALESCE(not_before, 0) <= ?",
                    (cutoff_15m, stamp - 900),
                ).fetchone()[0]
            else:
                stuck_runs = db.execute(
                    "SELECT count(*) FROM app_runs WHERE status='queued' AND created_at <= ?",
                    (cutoff_15m,),
                ).fetchone()[0]
            if stuck_runs >= 1:
                firing["runs_queue_stuck"] = {
                    "severity": "warning",
                    "title": "Queued runs stalled",
                    "summary": f"{stuck_runs} run(s) have been queued for more than 15 minutes.",
                    "meta": {"count": stuck_runs},
                }

    # 8. Outbox digest/Telegram degradation (>= 3 failed/uncertain in 1h)
    cutoff_1h = datetime.fromtimestamp(stamp - 3600, UTC).isoformat()
    for table, label in (("email_deliveries", "Email digest"), ("deliveries", "Telegram digest")):
        if not _table_exists(db, table):
            continue
        bad = db.execute(
            f"SELECT count(*) FROM {table} WHERE status IN ('failed','uncertain') AND updated_at >= ?",
            (cutoff_1h,),
        ).fetchone()[0]
        if bad >= 3:
            firing[f"outbox_{table}"] = {
                "severity": "warning",
                "title": f"{label} deliveries failing",
                "summary": f"{bad} {label.lower()} delivery row(s) entered failed/uncertain in the last hour.",
                "meta": {"table": table, "count": bad},
            }

    # 9. Telegram command listener unhealthy (only when accounts use bot commands)
    if _table_exists(db, "telegram_command_accounts") and db.execute("SELECT 1 FROM telegram_command_accounts LIMIT 1").fetchone():
        hb = db.execute("SELECT status, heartbeat FROM service_heartbeats WHERE service='telegram_listener'").fetchone() if _table_exists(db, "service_heartbeats") else None
        if hb and stamp - hb["heartbeat"] > HEARTBEAT_STALE_SECONDS:
            firing["telegram_listener_stale"] = {
                "severity": "warning",
                "title": "Telegram command listener heartbeat stale",
                "summary": f"No listener heartbeat for {int(stamp - hb['heartbeat'])}s while bot accounts are active.",
                "meta": {"age_seconds": int(stamp - hb["heartbeat"])},
                "hold_seconds": WARNING_HOLD_SECONDS,
            }
        elif _table_exists(db, "telegram_bot_state"):
            err_rows = db.execute(
                "SELECT error FROM telegram_bot_state WHERE error IS NOT NULL AND last_poll IS NOT NULL AND last_poll >= ?",
                (stamp - 900,),
            ).fetchall()
            if err_rows:
                persistent = sum(1 for r in err_rows if r["error"] in TELEGRAM_PERSISTENT_ERRORS)
                recent_poll_errors = (
                    db.execute(
                        "SELECT count(*) FROM system_events WHERE ts >= ? AND event='telegram.poll_error'",
                        (stamp - 900,),
                    ).fetchone()[0]
                    if has_events
                    else 0
                )
                if persistent >= 1 or recent_poll_errors >= TELEGRAM_POLL_ERROR_THRESHOLD:
                    firing["telegram_bot_poll_error"] = {
                        "severity": "warning",
                        "title": "Telegram bot polling error",
                        "summary": f"{len(err_rows)} Telegram bot(s) reported sustained polling errors ({recent_poll_errors} errors in the last 15m).",
                        "meta": {"bots_with_errors": len(err_rows), "poll_errors_15m": recent_poll_errors, "persistent_errors": persistent},
                        "hold_seconds": WARNING_HOLD_SECONDS,
                    }

    # 10. Pending account deletions stuck > 30m
    if _table_exists(db, "account_deletions"):
        stuck_del = db.execute(
            "SELECT count(*) FROM account_deletions WHERE requested_at <= ?",
            (datetime.fromtimestamp(stamp - 1800, UTC).isoformat(),),
        ).fetchone()[0]
        if stuck_del >= 1:
            firing["account_deletion_stuck"] = {
                "severity": "warning",
                "title": "Account erasure backlog",
                "summary": f"{stuck_del} pending account deletion(s) have waited more than 30 minutes.",
                "meta": {"count": stuck_del},
            }

    # 11. Persistent Freehire rate-limiting (>= 3 consecutive 429 cooldowns)
    if _table_exists(db, "provider_rate_limits"):
        fh = db.execute(
            "SELECT cooldown_until, consecutive_429, total_429 FROM provider_rate_limits WHERE provider=?",
            (rate_limits.FREEHIRE_PROVIDER,),
        ).fetchone()
        if fh and int(fh["consecutive_429"] or 0) >= 3 and float(fh["cooldown_until"] or 0) > stamp:
            rem = int(float(fh["cooldown_until"]) - stamp)
            firing["freehire_rate_limited"] = {
                "severity": "warning",
                "title": "Freehire sustained rate limiting",
                "summary": f"Freehire hit {fh['consecutive_429']} consecutive 429 cooldowns (active cooldown {rem}s remaining; total_429={fh['total_429']}).",
                "meta": {"consecutive_429": fh["consecutive_429"], "cooldown_seconds": rem, "total_429": fh["total_429"]},
                "hold_seconds": WARNING_HOLD_SECONDS,
            }

    # 12. Web service heartbeat stale (only after web has checked in at least once)
    if _table_exists(db, "service_heartbeats"):
        web_hb = db.execute("SELECT heartbeat FROM service_heartbeats WHERE service='web'").fetchone()
        if web_hb and stamp - float(web_hb["heartbeat"]) > HEARTBEAT_STALE_SECONDS:
            age = int(stamp - float(web_hb["heartbeat"]))
            firing["web_heartbeat_stale"] = {
                "severity": "warning",
                "title": "Web service heartbeat stale",
                "summary": f"No web heartbeat for {age}s (threshold {HEARTBEAT_STALE_SECONDS}s).",
                "meta": {"age_seconds": age},
                "hold_seconds": WARNING_HOLD_SECONDS,
            }

    return firing


def evaluate_health(store, *, now_ts: float | None = None) -> dict[str, dict]:
    """Reconcile live health checks into deduplicated admin_alerts rows."""
    stamp = time.time() if now_ts is None else now_ts
    created = now() if now_ts is None else datetime.fromtimestamp(stamp, UTC).isoformat()
    firing = detect_alerts(store.db, db_path=getattr(store, "path", None), now_ts=stamp)
    with store.transaction():
        existing = {
            row["fingerprint"]: dict(row)
            for row in store.db.execute("SELECT * FROM admin_alerts")
        }
        for fp, info in firing.items():
            meta_json = json.dumps(telemetry.sanitize_meta(info.get("meta")), ensure_ascii=True, separators=(",", ":"))
            hold_seconds = int(info.get("hold_seconds") or 0)
            prev = existing.get(fp)
            if prev is None or prev["status"] == "resolved":
                initial_email_status = "suppressed" if hold_seconds > 0 else "pending"
                store.db.execute(
                    "INSERT INTO admin_alerts "
                    "(fingerprint,severity,status,title,summary,first_seen_at,last_seen_at,last_notified_at,resolved_at,occurrences,email_status,email_error_code,email_kind,meta_json) "
                    "VALUES (?,?,'firing',?,?,?,?,0,NULL,1,?,NULL,'firing',?) "
                    "ON CONFLICT(fingerprint) DO UPDATE SET "
                    "severity=excluded.severity,status='firing',title=excluded.title,summary=excluded.summary,"
                    "first_seen_at=excluded.first_seen_at,last_seen_at=excluded.last_seen_at,last_notified_at=0,resolved_at=NULL,"
                    "occurrences=1,email_status=excluded.email_status,email_error_code=NULL,email_kind='firing',meta_json=excluded.meta_json",
                    (fp, info["severity"], info["title"], info["summary"], created, created, initial_email_status, meta_json),
                )
            else:
                reminder_wait = CRITICAL_REMINDER_SECONDS if info["severity"] == "critical" else WARNING_REMINDER_SECONDS
                next_email_status = prev["email_status"]
                next_email_kind = prev["email_kind"]
                if prev["email_status"] == "suppressed" and prev["last_notified_at"] == 0:
                    first_ts = _iso_to_epoch(prev["first_seen_at"])
                    if first_ts is None or (stamp - first_ts) >= hold_seconds:
                        next_email_status = "pending"
                        next_email_kind = "firing"
                elif prev["email_status"] == "failed" and prev["last_notified_at"] == 0 and _table_exists(store.db, "admin_alert_sends"):
                    # Bounded retry with 5-minute backoff so transient SMTP outages do not permanently silence an incident.
                    recent_fail = store.db.execute(
                        "SELECT count(*) AS c, MAX(sent_at) AS last_at FROM admin_alert_sends "
                        "WHERE fingerprint=? AND status='failed' AND sent_at >= ?",
                        (fp, stamp - 3600),
                    ).fetchone()
                    if recent_fail and int(recent_fail["c"] or 0) < 3 and (recent_fail["last_at"] is None or stamp - float(recent_fail["last_at"]) >= 300):
                        next_email_status = "pending"
                        next_email_kind = "firing"
                elif prev["email_status"] in {"sent", "suppressed", "failed"} and prev["last_notified_at"] > 0 and (stamp - prev["last_notified_at"]) >= reminder_wait:
                    next_email_status = "pending"
                    next_email_kind = "reminder"
                store.db.execute(
                    "UPDATE admin_alerts SET severity=?,title=?,summary=?,last_seen_at=?,occurrences=occurrences+1,"
                    "email_status=?,email_kind=?,meta_json=? WHERE fingerprint=?",
                    (info["severity"], info["title"], info["summary"], created, next_email_status, next_email_kind, meta_json, fp),
                )
        for fp, prev in existing.items():
            if prev["status"] == "firing" and fp not in firing:
                if prev["last_notified_at"] > 0:
                    email_status, email_kind = "pending", "resolved"
                else:
                    email_status, email_kind = "suppressed", prev["email_kind"]
                store.db.execute(
                    "UPDATE admin_alerts SET status='resolved',resolved_at=?,email_status=?,email_error_code=NULL,email_kind=? WHERE fingerprint=?",
                    (created, email_status, email_kind, fp),
                )
    return firing


def recover_alerts(store) -> None:
    """Mark in-flight admin alert emails uncertain after a worker restart."""
    if not _table_exists(store.db, "admin_alerts"):
        return
    with store.transaction():
        store.db.execute(
            "UPDATE admin_alerts SET email_status='uncertain',email_error_code='worker_restarted' WHERE email_status='sending'"
        )
        if _table_exists(store.db, "admin_alert_sends"):
            store.db.execute(
                "UPDATE admin_alert_sends SET status='uncertain',error_code='worker_restarted' WHERE status='sending'"
            )


def _alert_rate_limited(db: sqlite3.Connection, stamp: float) -> bool:
    hour_sent = db.execute(
        "SELECT count(*) FROM admin_alert_sends WHERE sent_at >= ? AND status IN ('sent','sending','uncertain')",
        (stamp - 3600,),
    ).fetchone()[0]
    if hour_sent >= MAX_ALERTS_PER_HOUR:
        return True
    hour_all = db.execute("SELECT count(*) FROM admin_alert_sends WHERE sent_at >= ?", (stamp - 3600,)).fetchone()[0]
    if hour_all >= MAX_ALERTS_PER_HOUR * 3:
        return True
    day_sent = db.execute(
        "SELECT count(*) FROM admin_alert_sends WHERE sent_at >= ? AND status IN ('sent','sending','uncertain')",
        (stamp - 86400,),
    ).fetchone()[0]
    return day_sent >= MAX_ALERTS_PER_DAY


def process_alert_email(store, mail_config, send_mail=mail.send, *, now_ts: float | None = None) -> bool:
    """Send at most one pending admin alert email (or optional daily health digest) via operator SMTP."""
    if not mail_config:
        return False
    recipient_state, recipient = alert_email_status()
    if recipient_state != "ready" or not recipient:
        return False
    stamp = time.time() if now_ts is None else now_ts

    # 1. Check pending firing/reminder/resolved alert (read-only pre-check avoids idle BEGIN IMMEDIATE locks)
    row = None
    if store.db.execute("SELECT 1 FROM admin_alerts WHERE email_status='pending' LIMIT 1").fetchone():
        with store.transaction():
            if _alert_rate_limited(store.db, stamp):
                return False
            candidate = store.db.execute(
                "SELECT * FROM admin_alerts WHERE email_status='pending' "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, last_seen_at ASC LIMIT 1"
            ).fetchone()
            if candidate is not None:
                row = dict(candidate)
                store.db.execute(
                    "UPDATE admin_alerts SET email_status='sending',email_error_code=NULL WHERE fingerprint=?",
                    (row["fingerprint"],),
                )
    if row is not None:
        kind = row["email_kind"]
        prefix = "RESOLVED" if kind == "resolved" else row["severity"].upper()
        subject = f"[Job Radar {prefix}] {row['title']}"
        body = (
            f"Status: {kind.upper()} ({row['severity'].upper()})\n"
            f"Alert: {row['title']}\n"
            f"Summary: {row['summary']}\n"
            f"First seen: {row['first_seen_at']}\n"
            f"Last seen: {row['last_seen_at']}\n"
            f"Occurrences: {row['occurrences']}\n"
            f"Dashboard: {mail_config.origin}/admin?view=health\n"
            f"CLI diagnostics: docker compose exec web job-radar diagnose --since 1h\n"
        )
        outcome, code = send_mail(
            mail_config,
            {
                "purpose": "admin-alert",
                "id": f"alert-{row['fingerprint']}-{int(stamp)}",
                "recipient": recipient,
                "subject": subject,
                "plain": body,
            },
        )
        final_status = "sent" if outcome == "sent" else ("uncertain" if outcome == "uncertain" else "failed")
        with store.transaction():
            store.db.execute(
                "UPDATE admin_alerts SET email_status=?,email_error_code=?,last_notified_at=CASE WHEN ?='sent' THEN ? ELSE last_notified_at END WHERE fingerprint=?",
                (final_status, code, final_status, stamp, row["fingerprint"]),
            )
            store.db.execute(
                "INSERT INTO admin_alert_sends (fingerprint,kind,sent_at,status,error_code) VALUES (?,?,?,?,?)",
                (row["fingerprint"], kind, stamp, final_status, code),
            )
        if final_status != "sent":
            telemetry.emit(
                "worker",
                "admin_alert.email_failed",
                level="error",
                store=store,
                code=code or final_status,
                meta={"fingerprint": row["fingerprint"], "kind": kind, "outcome": final_status},
            )
        return True

    # 2. Optional daily health digest (dead-man's switch when ADMIN_HEALTH_DIGEST_UTC_HOUR is configured)
    target_hour = digest_utc_hour()
    if target_hour is None:
        return False
    dt = datetime.fromtimestamp(stamp, UTC)
    if dt.hour != target_hour:
        return False
    day_start = datetime(dt.year, dt.month, dt.day, tzinfo=UTC).timestamp()
    with store.transaction():
        already = store.db.execute(
            "SELECT 1 FROM admin_alert_sends WHERE fingerprint='daily_health_digest' AND sent_at >= ? "
            "AND status IN ('sent','sending','uncertain') LIMIT 1",
            (day_start,),
        ).fetchone()
        failed_today = store.db.execute(
            "SELECT count(*) AS c, MAX(sent_at) AS last_at FROM admin_alert_sends "
            "WHERE fingerprint='daily_health_digest' AND sent_at >= ? AND status='failed'",
            (day_start,),
        ).fetchone()
        if (
            already
            or _alert_rate_limited(store.db, stamp)
            or (failed_today and int(failed_today["c"] or 0) >= 3)
            or (failed_today and failed_today["last_at"] is not None and stamp - float(failed_today["last_at"]) < 300)
        ):
            return False
        store.db.execute(
            "INSERT INTO admin_alert_sends (fingerprint,kind,sent_at,status,error_code) VALUES ('daily_health_digest','digest',?,'sending',NULL)",
            (stamp,),
        )
        send_id = store.db.execute("SELECT last_insert_rowid()").fetchone()[0]
    report = snapshot(store, db_path=getattr(store, "path", None), since_seconds=86400, limit=15, now_ts=stamp)
    subject = f"[Job Radar Daily Health: {report['status'].upper()}] {dt.strftime('%Y-%m-%d')} UTC"
    plain = format_markdown(report) + f"\nDashboard: {mail_config.origin}/admin?view=health\n"
    outcome, code = send_mail(
        mail_config,
        {
            "purpose": "admin-alert",
            "id": f"daily-health-{dt.strftime('%Y%m%d')}",
            "recipient": recipient,
            "subject": subject,
            "plain": plain,
        },
    )
    final_status = "sent" if outcome == "sent" else ("uncertain" if outcome == "uncertain" else "failed")
    with store.transaction():
        store.db.execute(
            "UPDATE admin_alert_sends SET status=?,error_code=? WHERE id=?",
            (final_status, code, send_id),
        )
    return True


def format_markdown(report: dict) -> str:
    """Render a compact, agent- and human-friendly Markdown health report."""
    lines = [
        f"# Job Radar Health Snapshot — {report['status'].upper()}",
        f"- Generated: `{report['generated_at']}` (window: `{report['window_seconds']}s`)",
    ]
    if report.get("trace_id"):
        lines.append(f"- Trace filter: `{report['trace_id']}`")
    maint = report.get("maintenance") or {}
    if maint.get("draining"):
        lines.append(f"- Maintenance drain: `draining` (reason: `{maint.get('reason') or 'release'}`, in-flight: `{maint.get('in_flight_work', 0)}`, queued: `{maint.get('queued_runs', 0)}`)")
    if report["issues"]:
        lines.append("\n## Active Issues")
        for issue in report["issues"]:
            lines.append(f"- {issue}")

    svc = report["services"]
    lines += [
        "\n## Services",
        f"- Worker: `{svc['worker']['status']}` (heartbeat age: `{svc['worker']['age_seconds']}s`)",
        f"- Web: `{svc['web']['status']}` (heartbeat age: `{svc['web']['age_seconds']}s`)",
        f"- Mail: `{svc['mail']['status']}` (config: `{svc['mail']['configured_status']}`, admin_alert_email: `{svc['mail']['admin_alert_email']}`, age: `{svc['mail']['age_seconds']}s`)",
        f"- Telegram listener: `{svc['telegram_listener']['status']}` (enabled accounts: `{svc['telegram_listener']['enabled_accounts']}`, bot errors: `{len(svc['telegram_listener']['bot_errors'])}`)",
        f"- CV parser: `{svc['cv_parser']['status']}` (heartbeat age: `{svc['cv_parser']['age_seconds']}s`)",
    ]

    db_info = report["database"]
    lines += [
        "\n## Database",
        f"- Schema: `{db_info['schema_version']}` | DB: `{db_info['file_bytes']}` B | WAL: `{db_info['wal_bytes']}` B | Logs: `{db_info['logs_bytes']}` B",
        f"- Pending account deletions: `{db_info['pending_account_deletions']}` (oldest: `{db_info['oldest_deletion_seconds']}s`)",
    ]

    runs = report["runs"]
    lines += [
        "\n## Runs & Pipeline",
        f"- Active: queued=`{runs['active']['queued']}` (oldest `{runs['oldest_queued_seconds']}s`), running=`{runs['active']['running']}` (oldest `{runs['oldest_running_seconds']}s`), cancelling=`{runs['active']['cancel_requested']}`",
        f"- Window outcomes: {json.dumps(runs['window_statuses'])}",
        f"- Failure codes: {json.dumps(runs['failure_codes'])}",
        f"- Unconfirmed reservations: `{runs['unconfirmed_reservations']['count']}` (`${runs['unconfirmed_reservations']['reserved_usd']:.4f}`) | Ingestion errors: `{runs['ingestion_errors']}`",
    ]

    rl = report.get("rate_limits") or {}
    if rl:
        lines += [
            "\n## Rate Limits & Query Cache",
            f"- Cached public pages: `{rl.get('cache_entries', 0)}` | Deferred queued runs: `{rl.get('deferred_runs', 0)}` | Active cooldowns: `{len(rl.get('active_cooldowns', []))}`",
        ]
        for pname, pinfo in (rl.get("providers") or {}).items():
            lines.append(
                f"- `{pname}`: cooldown=`{pinfo['cooldown_seconds']}s`, consecutive_429=`{pinfo['consecutive_429']}`, "
                f"total_429=`{pinfo['total_429']}`, cache_hits=`{pinfo['cache_hits']}`, cache_misses=`{pinfo['cache_misses']}`, "
                f"hit_rate=`{pinfo['cache_hit_rate']}`"
            )

    lines.append("\n## Outboxes")
    for name, info in report["outboxes"].items():
        if any((info["queued"], info["sending"], info["failed"], info["uncertain"])):
            lines.append(
                f"- `{name}`: queued={info['queued']} (oldest={info['oldest_queued_seconds']}s), "
                f"sending={info['sending']}, failed={info['failed']}, uncertain={info['uncertain']}, errors={json.dumps(info['error_codes'])}"
            )
    if lines[-1] == "\n## Outboxes":
        lines.append("- All outboxes clear.")

    ev = report["events"]
    lines += [
        "\n## System Events",
        f"- Counts: {json.dumps(ev['counts_by_level'])}",
    ]
    if ev["grouped_errors"]:
        lines.append("### Top Errors")
        for g in ev["grouped_errors"][:10]:
            lines.append(
                f"- `{g['service']}.{g['event']}` ({g['level']}, x{g['count']}, users={g['distinct_users']}) "
                f"route=`{g['route']}` exc=`{g['exc_type']}` at=`{g['location']}` req=`{g['sample_request_id']}` run=`{g['sample_run_id']}`"
            )
            if g.get("sample_traceback"):
                lines.append("  - tb: " + " -> ".join(g["sample_traceback"][-4:]))
    if ev["slow_routes"]:
        lines.append("### Slow Routes")
        for s in ev["slow_routes"][:10]:
            lines.append(f"- `{s['route']}`: count={s['count']}, avg={s['avg_ms']}ms, max={s['max_ms']}ms")

    if report["logs"]:
        lines.append(f"\n## Recent JSONL Log Entries ({len(report['logs'])})")
        for entry in report["logs"][-20:]:
            lines.append(
                f"- `{entry.get('ts')}` [{entry.get('level')}] `{entry.get('service')}.{entry.get('event')}` "
                f"code=`{entry.get('code')}` route=`{entry.get('route')}` exc=`{entry.get('exc_type')}` "
                f"at=`{entry.get('location')}` req=`{entry.get('request_id')}` run=`{entry.get('run_id')}`"
            )
    return "\n".join(lines) + "\n"
