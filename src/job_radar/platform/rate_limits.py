"""Shared public source query cache and cross-process provider rate-limit coordination."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import sqlite3
import time

from job_radar.platform import telemetry

FREEHIRE_PROVIDER = "freehire"
FREEHIRE_INTERVAL_SECONDS = 1.2
FREEHIRE_NEWEST_TTL_SECONDS = 25 * 60
FREEHIRE_BACKFILL_TTL_SECONDS = 3 * 3600
FREEHIRE_MAX_CACHE_ROWS = 2000

DEFAULT_COOLDOWN_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 600.0
MAX_DEFERRALS = 3

AI_PREFLIGHT_RETRY_MAX_SECONDS = 15
AI_SYSTEMIC_WINDOW_SECONDS = 120
AI_SYSTEMIC_MIN_USERS = 2


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def query_cache_key(params: dict) -> str:
    canonical = json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _bump_cache_counter(store, provider: str, column: str, stamp: float) -> None:
    if column not in {"cache_hits", "cache_misses"}:
        return
    try:
        with store.transaction():
            store.db.execute(
                f"INSERT INTO provider_rate_limits (provider, {column}, updated_at) VALUES (?, 1, ?) "
                f"ON CONFLICT(provider) DO UPDATE SET {column}={column}+1, updated_at=excluded.updated_at",
                (provider, stamp),
            )
    except sqlite3.Error:
        pass


def cache_get(store, params: dict, *, provider: str = FREEHIRE_PROVIDER, now_ts: float | None = None) -> dict | None:
    """Fetch a non-expired validated public source page; returns None on miss."""
    if store is None or not _has_table(store.db, "source_query_cache"):
        return None
    stamp = time.time() if now_ts is None else now_ts
    key = query_cache_key(params)
    row = store.db.execute(
        "SELECT response_json FROM source_query_cache WHERE request_hash=? AND expires_at>?",
        (key, stamp),
    ).fetchone()
    if row is None:
        _bump_cache_counter(store, provider, "cache_misses", stamp)
        return None
    try:
        parsed = json.loads(row["response_json"])
    except (ValueError, TypeError):
        _bump_cache_counter(store, provider, "cache_misses", stamp)
        return None
    if not isinstance(parsed, dict):
        _bump_cache_counter(store, provider, "cache_misses", stamp)
        return None
    _bump_cache_counter(store, provider, "cache_hits", stamp)
    return parsed


def cache_put(store, params: dict, raw_payload: dict, *, now_ts: float | None = None) -> None:
    """Persist a public Freehire response page with offset-aware TTL."""
    if store is None or not _has_table(store.db, "source_query_cache"):
        return
    stamp = time.time() if now_ts is None else now_ts
    offset = int(params.get("offset", 0) or 0)
    ttl = FREEHIRE_NEWEST_TTL_SECONDS if offset == 0 else FREEHIRE_BACKFILL_TTL_SECONDS
    key = query_cache_key(params)
    encoded = json.dumps(raw_payload, separators=(",", ":"), ensure_ascii=False)
    try:
        with store.transaction():
            store.db.execute(
                "INSERT INTO source_query_cache (request_hash,response_json,fetched_at,expires_at) VALUES (?,?,?,?) "
                "ON CONFLICT(request_hash) DO UPDATE SET response_json=excluded.response_json,"
                "fetched_at=excluded.fetched_at,expires_at=excluded.expires_at",
                (key, encoded, stamp, stamp + ttl),
            )
    except sqlite3.Error:
        pass


def cooldown_remaining(db_or_store, provider: str, *, now_ts: float | None = None) -> float:
    db = db_or_store.db if hasattr(db_or_store, "db") else db_or_store
    if not _has_table(db, "provider_rate_limits"):
        return 0.0
    stamp = time.time() if now_ts is None else now_ts
    row = db.execute("SELECT cooldown_until FROM provider_rate_limits WHERE provider=?", (provider,)).fetchone()
    if not row:
        return 0.0
    return max(0.0, float(row["cooldown_until"]) - stamp)


def acquire_slot(
    store,
    provider: str,
    *,
    interval: float = FREEHIRE_INTERVAL_SECONDS,
    now_ts: float | None = None,
) -> tuple[float, float]:
    """Atomically reserve the next pacing slot. Returns (wait_seconds, active_cooldown_seconds)."""
    if store is None or not _has_table(store.db, "provider_rate_limits"):
        return 0.0, 0.0
    stamp = time.time() if now_ts is None else now_ts
    with store.transaction():
        row = store.db.execute(
            "SELECT next_allowed_at, cooldown_until FROM provider_rate_limits WHERE provider=?",
            (provider,),
        ).fetchone()
        if row and float(row["cooldown_until"]) > stamp:
            return 0.0, float(row["cooldown_until"]) - stamp
        next_allowed = float(row["next_allowed_at"]) if row else 0.0
        scheduled = max(stamp, next_allowed)
        new_next = scheduled + max(0.0, float(interval))
        store.db.execute(
            "INSERT INTO provider_rate_limits (provider,next_allowed_at,cooldown_until,updated_at) VALUES (?,?,0,?) "
            "ON CONFLICT(provider) DO UPDATE SET next_allowed_at=excluded.next_allowed_at,updated_at=excluded.updated_at",
            (provider, new_next, stamp),
        )
    return max(0.0, scheduled - stamp), 0.0


def record_success(store, provider: str, *, now_ts: float | None = None) -> None:
    if store is None or not _has_table(store.db, "provider_rate_limits"):
        return
    stamp = time.time() if now_ts is None else now_ts
    try:
        with store.transaction():
            store.db.execute(
                "INSERT INTO provider_rate_limits (provider,consecutive_429,updated_at) VALUES (?,0,?) "
                "ON CONFLICT(provider) DO UPDATE SET consecutive_429=0,updated_at=excluded.updated_at",
                (provider, stamp),
            )
    except sqlite3.Error:
        pass


def record_rate_limit(
    store,
    provider: str,
    *,
    retry_after: float | None = None,
    status_code: int = 429,
    user_hash: str | None = None,
    systemic_only: bool = False,
    now_ts: float | None = None,
) -> float:
    """Record a 429/503 event and activate shared cooldown (subject to systemic_only threshold)."""
    if store is None or not _has_table(store.db, "provider_rate_limits"):
        return float(retry_after) if retry_after is not None else DEFAULT_COOLDOWN_SECONDS
    stamp = time.time() if now_ts is None else now_ts
    with store.transaction():
        if _has_table(store.db, "provider_rate_events"):
            store.db.execute(
                "INSERT INTO provider_rate_events (provider,user_hash,status_code,ts) VALUES (?,?,?,?)",
                (provider, user_hash, int(status_code), stamp),
            )
        if systemic_only and _has_table(store.db, "provider_rate_events"):
            distinct = store.db.execute(
                "SELECT count(DISTINCT COALESCE(user_hash, 'anon')) FROM provider_rate_events WHERE provider=? AND ts>=?",
                (provider, stamp - AI_SYSTEMIC_WINDOW_SECONDS),
            ).fetchone()[0]
            if distinct < AI_SYSTEMIC_MIN_USERS:
                return 0.0
        row = store.db.execute(
            "SELECT consecutive_429, cooldown_until FROM provider_rate_limits WHERE provider=?",
            (provider,),
        ).fetchone()
        consecutive = (int(row["consecutive_429"]) if row else 0) + 1
        existing_until = float(row["cooldown_until"]) if row else 0.0
        backoff = DEFAULT_COOLDOWN_SECONDS * (2 ** min(consecutive - 1, 3))
        wait = min(MAX_COOLDOWN_SECONDS, max(float(retry_after or 0.0), backoff))
        cooldown_until = max(existing_until, stamp + wait)
        store.db.execute(
            "INSERT INTO provider_rate_limits (provider,cooldown_until,consecutive_429,total_429,updated_at) "
            "VALUES (?,?,?,1,?) "
            "ON CONFLICT(provider) DO UPDATE SET cooldown_until=excluded.cooldown_until,"
            "consecutive_429=excluded.consecutive_429,total_429=total_429+1,updated_at=excluded.updated_at",
            (provider, cooldown_until, consecutive, stamp),
        )
    telemetry.emit(
        "worker",
        "provider.rate_limited",
        level="warning",
        db_path=getattr(store, "path", None),
        store=store,
        code=f"{provider}_429",
        user_id=None,
        status_code=status_code,
        meta={"provider": provider, "cooldown_seconds": int(wait), "consecutive_429": consecutive},
    )
    return wait


def prune(store, *, now_ts: float | None = None, max_cache_rows: int = FREEHIRE_MAX_CACHE_ROWS) -> int:
    """Remove expired public query cache rows and old rate-limit events."""
    if store is None or not _has_table(store.db, "source_query_cache"):
        return 0
    stamp = time.time() if now_ts is None else now_ts
    with store.transaction():
        deleted = store.db.execute("DELETE FROM source_query_cache WHERE expires_at <= ?", (stamp,)).rowcount or 0
        overflow = store.db.execute(
            "DELETE FROM source_query_cache WHERE request_hash NOT IN "
            "(SELECT request_hash FROM source_query_cache ORDER BY fetched_at DESC LIMIT ?)",
            (max_cache_rows,),
        ).rowcount or 0
        if _has_table(store.db, "provider_rate_events"):
            store.db.execute("DELETE FROM provider_rate_events WHERE ts < ?", (stamp - 86400,))
        if _has_table(store.db, "sessions"):
            store.db.execute("DELETE FROM sessions WHERE expires_at <= ?", (stamp,))
        if _has_table(store.db, "session_devices"):
            store.db.execute(
                "DELETE FROM session_devices WHERE (absolute_expires_at <= ? OR last_seen_at + idle_seconds <= ?) "
                "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.device_id = session_devices.id)",
                (stamp, stamp),
            )
        if _has_table(store.db, "login_attempts"):
            store.db.execute("DELETE FROM login_attempts WHERE reset_at <= ?", (stamp,))
        if _has_table(store.db, "ingestion_pages"):
            cutoff_30d = datetime.fromtimestamp(stamp - 30 * 86400, UTC).isoformat()
            store.db.execute("DELETE FROM ingestion_pages WHERE fetched_at < ?", (cutoff_30d,))
    return deleted + overflow


def status_summary(db_or_store, *, now_ts: float | None = None) -> dict:
    """Read-only summary of shared cache efficiency, active cooldowns and deferred queue rows."""
    db = db_or_store.db if hasattr(db_or_store, "db") else db_or_store
    stamp = time.time() if now_ts is None else now_ts
    providers: dict[str, dict] = {}
    active_cooldowns: list[dict] = []
    if _has_table(db, "provider_rate_limits"):
        for row in db.execute(
            "SELECT provider, cooldown_until, consecutive_429, total_429, cache_hits, cache_misses FROM provider_rate_limits ORDER BY provider"
        ):
            rem = max(0, int(float(row["cooldown_until"]) - stamp))
            hits = int(row["cache_hits"] or 0)
            misses = int(row["cache_misses"] or 0)
            total_lookups = hits + misses
            entry = {
                "cooldown_seconds": rem,
                "consecutive_429": int(row["consecutive_429"] or 0),
                "total_429": int(row["total_429"] or 0),
                "cache_hits": hits,
                "cache_misses": misses,
                "cache_hit_rate": round(hits / total_lookups, 3) if total_lookups else None,
            }
            providers[row["provider"]] = entry
            if rem > 0:
                active_cooldowns.append({"provider": row["provider"], "cooldown_seconds": rem, "consecutive_429": entry["consecutive_429"]})
    cache_entries = 0
    if _has_table(db, "source_query_cache"):
        cache_entries = db.execute("SELECT count(*) FROM source_query_cache WHERE expires_at > ?", (stamp,)).fetchone()[0]
    deferred_runs = 0
    if _has_table(db, "app_runs"):
        cols = {r[1] for r in db.execute("PRAGMA table_info(app_runs)")}
        if "not_before" in cols:
            deferred_runs = db.execute("SELECT count(*) FROM app_runs WHERE status='queued' AND not_before > ?", (stamp,)).fetchone()[0]
    return {
        "providers": providers,
        "active_cooldowns": active_cooldowns,
        "cache_entries": cache_entries,
        "deferred_runs": deferred_runs,
    }
