"""Tests for Freehire shared query cache, global rate-limit gate, queue priority/deferral, schedule jitter/backpressure, and Anthropic 429 resilience."""
from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from job_radar.api.client import FreehireClient, RateLimitedError
from job_radar.platform import diagnostics, discovery, evaluation, rate_limits, scheduling, telemetry
from job_radar.platform.models import Settings
from job_radar.platform.run_execution import execute_run
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from anthropic_fakes import client as fake_client, error, message
from job_radar.storage.repository import now
from job_radar.web.app import create_app


def _sample_page(offset: int = 0, limit: int = 20) -> dict:
    return {
        "data": [
            {
                "public_slug": f"acme-backend-{offset}",
                "title": "Senior Backend Engineer",
                "company": "Acme GmbH",
                "description": "Python and SQLite engineering role in Berlin.",
                "location": "Berlin, Germany",
                "countries": ["DE"],
                "regions": ["eu"],
                "work_mode": "remote",
            }
        ],
        "meta": {"total": 1, "limit": limit, "offset": offset, "ignored_params": [], "ignored_values": []},
    }


def _make_store(tmp_path):
    db_path = tmp_path / "app.sqlite3"
    key_path = tmp_path / "master.key"
    return db_path, key_path, Store(db_path), Vault(key_path)


def test_shared_freehire_query_cache_and_token_bypass(tmp_path):
    _, _, store, _ = _make_store(tmp_path)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_sample_page(offset=0, limit=20))

    transport = httpx.MockTransport(handler)
    params = {"q": "backend", "q_fields": "title", "countries": "DE", "limit": 20, "offset": 0}
    with store:
        # First public request hits Freehire and caches
        with FreehireClient(interval=0, transport=transport, store=store, use_cache=True, rate_limit_provider="freehire") as client:
            page1, _ = client.page(params)
        assert len(calls) == 1
        assert len(page1.data) == 1

        # Second public request (even from another FreehireClient instance / user) hits shared cache
        with FreehireClient(interval=0, transport=transport, store=store, use_cache=True, rate_limit_provider="freehire") as client2:
            page2, _ = client2.page(params)
        assert len(calls) == 1
        assert page2.data[0].public_slug == "acme-backend-0"

        # Authenticated personal Freehire token bypasses shared cache
        with FreehireClient(interval=0, token="personal-tok", use_environment_token=False, transport=transport, store=store, use_cache=True, rate_limit_provider="freehire") as client3:
            client3.page(params)
        assert len(calls) == 2

        summary = rate_limits.status_summary(store)
        assert summary["cache_entries"] == 1
        assert summary["providers"]["freehire"]["cache_hits"] == 1
        assert summary["providers"]["freehire"]["cache_misses"] == 1
        assert summary["providers"]["freehire"]["cache_hit_rate"] == 0.5


def test_global_pacing_and_429_cooldown_defers_collect_without_blocking_evaluate(tmp_path):
    _, _, store, vault = _make_store(tmp_path)
    with store:
        u1 = store.create_user("u1@example.com", "UserOnePass1234!", False)
        u2 = store.create_user("u2@example.com", "UserTwoPass1234!", False)
        with store.transaction():
            store.db.execute("UPDATE users SET approval_status='approved',email_verified_at=? WHERE id IN (?,?)", (now(), u1, u2))
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'pipeline', 'queued', ?, ?, 1)",
                ("run-pipe", u1, Settings().model_dump_json(), now()),
            )
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'evaluate', 'queued', ?, ?, 1)",
                ("run-eval", u2, Settings().model_dump_json(), now()),
            )

        # Global slot pacing reserves sequential non-overlapping slots
        t0 = 1_800_000_000.0
        w1, c1 = rate_limits.acquire_slot(store, "freehire", interval=1.2, now_ts=t0)
        w2, c2 = rate_limits.acquire_slot(store, "freehire", interval=1.2, now_ts=t0 + 0.2)
        assert (w1, c1) == (0.0, 0.0)
        assert pytest.approx(w2, abs=0.05) == 1.0 and c2 == 0.0

        # Trigger Freehire 429 cooldown
        wait = rate_limits.record_rate_limit(store, "freehire", retry_after=90, status_code=429, now_ts=t0)
        assert wait >= 90

        # During Freehire cooldown, claim() skips pipeline run and claims evaluate run instead!
        claimed = store.claim(now_ts=t0 + 10)
        assert claimed is not None and claimed["id"] == "run-eval"
        assert store.claim(now_ts=t0 + 10) is None

        # After cooldown expires, pipeline run is claimable
        claimed2 = store.claim(now_ts=t0 + wait + 1)
        assert claimed2 is not None and claimed2["id"] == "run-pipe"


def test_run_defers_cleanly_on_freehire_rate_limit(tmp_path, monkeypatch):
    _, _, store, vault = _make_store(tmp_path)
    with store:
        uid = store.create_user("defer@example.com", "DeferPass12345!", False)
        with store.transaction():
            store.db.execute("UPDATE users SET approval_status='approved',email_verified_at=? WHERE id=?", (now(), uid))
            store.db.execute("INSERT INTO workspace_state (user_id,setup_complete,search_initialized) VALUES (?,1,1)", (uid,))
        settings = Settings(searches=discovery.preset("backend"))
        store.save_settings(uid, settings)
        run_id = "run-defer-1"
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'collect', 'running', ?, ?, 0)",
                (run_id, uid, settings.model_dump_json(), now()),
            )
        run = dict(store.db.execute("SELECT * FROM app_runs WHERE id=?", (run_id,)).fetchone())

        def fake_collect(*args, **kwargs):
            raise RateLimitedError("retry_later", "cooldown", 429, retry_after=120)

        monkeypatch.setattr("job_radar.platform.discovery.collect", fake_collect)
        result = execute_run(store, vault, run)
        assert result == "deferred"
        updated = store.db.execute("SELECT status, not_before, defer_count, error FROM app_runs WHERE id=?", (run_id,)).fetchone()
        assert updated["status"] == "queued"
        assert updated["defer_count"] == 1
        assert updated["not_before"] > time.time() + 60
        assert updated["error"] is None
        # Zero failure alerts/deliveries queued
        assert store.db.execute("SELECT count(*) FROM email_deliveries").fetchone()[0] == 0


def test_queue_priority_schedule_jitter_and_backpressure(tmp_path):
    _, _, store, _ = _make_store(tmp_path)
    with store:
        users = []
        for i in range(4):
            uid = store.create_user(f"p{i}@example.com", "PriorityPass1234!", False)
            users.append(uid)
            with store.transaction():
                store.db.execute("UPDATE users SET approval_status='approved',email_verified_at=? WHERE id=?", (now(), uid))
                store.db.execute("INSERT INTO workspace_state (user_id,setup_complete,search_initialized) VALUES (?,1,1)", (uid,))
            s = store.settings(uid)
            s.screening, s.summaries = "rules", False
            store.save_settings(uid, s)

        # Manual run (priority=0) jumps ahead of older scheduled run (priority=1)
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'evaluate', 'queued', ?, '2026-01-01T00:00:00+00:00', 1)",
                ("sched-old", users[0], Settings().model_dump_json()),
            )
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'evaluate', 'queued', ?, '2026-01-02T00:00:00+00:00', 0)",
                ("manual-new", users[1], Settings().model_dump_json()),
            )
        first = store.claim()
        assert first["id"] == "manual-new"
        second = store.claim()
        assert second["id"] == "sched-old"

        # Deterministic positive jitter stays in [0, 1800] for daily schedules
        jitters = [scheduling.jitter_seconds(uid, 86400) for uid in users]
        assert all(0 <= j <= 1800 for j in jitters)
        assert len(set(jitters)) > 1
        scheduling.save(store, users[2], True, 1, clock=1_800_000_000, jitter=True)
        due = scheduling.get(store, users[2])["next_run_at"]
        assert 1_800_000_000 + 86400 <= due <= 1_800_000_000 + 86400 + 1800

        # Backpressure pauses scheduled tick() when >= SCHEDULE_QUEUE_BACKPRESSURE_LIMIT scheduled runs are queued
        scheduling.save(store, users[3], True, 1, clock=1_800_000_000, jitter=False)
        with store.transaction():
            for i in range(scheduling.SCHEDULE_QUEUE_BACKPRESSURE_LIMIT):
                store.db.execute(
                    "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,priority) VALUES (?,?, 'pipeline', 'queued', ?, ?, 1)",
                    (f"bp-{i}", users[0], Settings().model_dump_json(), now()),
                )
        assert scheduling.tick(store, clock=1_800_000_000 + 90000) is None


def test_anthropic_429_bounded_preflight_retry_and_systemic_cooldown(tmp_path, monkeypatch):
    _, _, store, vault = _make_store(tmp_path)
    monkeypatch.setattr(evaluation, "sleep", lambda _: None)
    with store:
        u1 = store.create_user("ai1@example.com", "AnthropicPass1!", False)
        u2 = store.create_user("ai2@example.com", "AnthropicPass2!", False)
        for uid in (u1, u2):
            with store.transaction():
                store.db.execute("UPDATE users SET approval_status='approved',email_verified_at=? WHERE id=?", (now(), uid))
            store.save_secret(uid, "anthropic", f"sk-ant-test-{uid}", vault)
        settings = Settings(screening="llm", summaries=True)
        run1 = "or-run-1"
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at) VALUES (?,?, 'evaluate', 'running', ?, ?)",
                (run1, u1, settings.model_dump_json(), now()),
            )

        # 429 with explicit Retry-After <= 15s performs 1 safe unbilled pre-flight retry reusing the same ledger
        attempts_seen = 0

        def transport_retry_ok(request):
            nonlocal attempts_seen
            attempts_seen += 1
            if attempts_seen == 1:
                return error(429, "rate_limit_error", headers={"Retry-After": "2"})
            return message('{"ok": true}', input_tokens=100, output_tokens=20)

        with fake_client(transport_retry_ok) as http_client:
            ev = evaluation.Evaluator(store, vault, u1, run1, settings, client=http_client)
            res = ev.request("text", {"model": settings.ai_model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 100})
        assert attempts_seen == 2
        assert res["stop_reason"] == "end_turn" and res["text"] == '{"ok": true}'
        assert store.db.execute("SELECT count(*) FROM usage_ledger").fetchone()[0] == 1

        # Single user's 429 does NOT trip systemic model cooldown; 2nd distinct user DOES!
        model_provider = f"anthropic:{settings.ai_model}"
        assert rate_limits.cooldown_remaining(store, model_provider) == 0.0
        wait = rate_limits.record_rate_limit(
            store, model_provider, retry_after=45, status_code=429,
            user_hash=telemetry.user_hash(u2, vault=vault), systemic_only=True,
        )
        assert wait >= 45
        assert rate_limits.cooldown_remaining(store, model_provider) > 0

        # Next user hitting that model raises SystemicRateLimitError BEFORE reserving budget
        before_ledger = store.db.execute("SELECT count(*) FROM usage_ledger").fetchone()[0]
        with fake_client(lambda req: pytest.fail("No request during a systemic cooldown")) as http_client:
            ev2 = evaluation.Evaluator(store, vault, u2, run1, settings, client=http_client)
            with pytest.raises(evaluation.SystemicRateLimitError):
                ev2.request("text", {"model": settings.ai_model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 100})
        assert store.db.execute("SELECT count(*) FROM usage_ledger").fetchone()[0] == before_ledger


def test_city_suggestions_lru_cache_and_diagnostics_rate_limits(tmp_path, monkeypatch):
    db_path, key_path, store, _ = _make_store(tmp_path)
    with store:
        admin_id = store.create_user("admin@example.com", "AdminPass12345!", True)
        with store.transaction():
            store.db.execute("UPDATE users SET approval_status='approved',email_verified_at=? WHERE id=?", (now(), admin_id))
        telemetry.touch_heartbeat("admin_alerts", store=store, status="ready")
        for _ in range(3):
            rate_limits.record_rate_limit(store, "freehire", retry_after=120, status_code=429)
        firing = diagnostics.detect_alerts(store.db)
        assert "freehire_rate_limited" in firing
        snap = diagnostics.snapshot(store, db_path=db_path)
        assert snap["services"]["mail"]["admin_alert_email"] == "ready"
        assert snap["rate_limits"]["active_cooldowns"]
        assert "Rate Limits & Query Cache" in diagnostics.format_markdown(snap)

    # Clear cooldown and verify /locations/suggest caches identical queries
    with Store(db_path) as s, s.transaction():
        s.db.execute("DELETE FROM provider_rate_limits")

    upstream_calls = []

    class FakeStream:
        status_code = 200
        headers = {"content-encoding": "identity"}
        is_stream_consumed = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield json.dumps({"data": [{"value": "Berlin", "country": "DE"}]}).encode("utf-8")

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, params=None, headers=None):
            upstream_calls.append(params)
            return FakeStream()

    monkeypatch.setattr("job_radar.web.location_routes.httpx.AsyncClient", FakeAsyncClient)
    app = create_app(db_path=db_path, key_path=key_path, secure_cookies=False)
    client = TestClient(app)
    csrf = client.get("/login").cookies.get("jr_login_csrf", "")
    client.post("/login", data={"csrf": csrf, "email": "admin@example.com", "password": "AdminPass12345!"})

    r1 = client.get("/locations/suggest?q=Berlin")
    r2 = client.get("/locations/suggest?q=berlin")
    assert r1.status_code == 200 and r1.json() == {"cities": ["Berlin · Germany"], "available": True}
    assert r2.status_code == 200 and r2.json() == {"cities": ["Berlin · Germany"], "available": True}
    assert len(upstream_calls) == 1
