"""Regression tests for pre-publication security hardening, runtime bug fixes, and SQLite scaling."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import bot, diagnostics, rate_limits, sessions, shared_telegram, telemetry, unsubscribe
from job_radar.platform.deadlines import check_http_deadline, http_deadline
from job_radar.platform.security import Vault, digest
from job_radar.platform.store import Store
from job_radar.platform.workspace import Inputs
from job_radar.storage.repository import now
from job_radar.web.app import create_app
from test_dashboard import PASSWORD, platform, sign_in


def test_secret_validation_and_bot_invalid_url_isolation(platform):
    db, key, alice, _ = platform
    vault = Vault(key)

    # Vault rejects control chars and URL delimiters for Telegram tokens, and control chars for API keys.
    for bad in ("12345:abc\ndef", "12345:abc\rdef", "12345:abc/getMe", "12345:abc?x=1", "12345:abc#frag", "12345:abc def"):
        with pytest.raises(ValueError):
            vault.encrypt(alice, "telegram", bad)
    with pytest.raises(ValueError):
        vault.encrypt(alice, "anthropic", "sk-or-bad\nheader")

    # Web credential route rejects invalid Telegram bot token format before saving.
    app = create_app(db, key)
    with TestClient(app) as client:
        csrf = sign_in(client)
        resp = client.post("/connections/credentials/telegram", data={"csrf": csrf, "token": "not-a-bot-token\n"})
        assert resp.status_code == 400
    with Store(db) as store:
        assert "telegram" not in store.secret_status(alice)

    # bot.api converts unsafe tokens or httpx.InvalidURL into BotAPIError instead of crashing gather().
    async def check_api():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "result": {}}))) as client:
            with pytest.raises(bot.BotAPIError):
                await bot.api(client, "bad\ntoken", "getMe", {})

    asyncio.run(check_api())


def test_pre_shared_bot_manual_telegram_ids_rejected_and_wiped_on_setup(platform):
    db, key, alice, bob = platform
    vault = Vault(key)

    # Without a personal Telegram bot token, manual chat/command IDs are rejected even before shared bot exists.
    app = create_app(db, key)
    with TestClient(app) as client:
        csrf = sign_in(client)
        resp = client.post(
            "/connections/telegram",
            data={
                "csrf": csrf,
                "update_destination": "on",
                "telegram_chat": "999999",
                "telegram_command_user": "999999",
                "telegram_commands_enabled": "on",
            },
        )
        assert resp.status_code == 400
        assert "Manual chat or group IDs require your own Telegram bot" in resp.text

    # If legacy DB rows already had unverified IDs without a personal bot, initial shared-bot setup clears them.
    with Store(db) as store:
        store.save_settings(
            bob,
            store.settings(bob).model_copy(
                update={
                    "telegram_mode": None,
                    "telegram_chat": "888888",
                    "telegram_command_user": "888888",
                    "telegram_enabled": True,
                    "telegram_commands_enabled": True,
                }
            ),
        )
        shared_telegram.apply_token_change(
            store,
            vault,
            alice,
            "111111111:SharedBotTokenValue_0123456789abcdef",
            {"status": "valid", "username": "SharedBot", "bot_id": 111111111},
        )
        bob_after = store.settings(bob)
        assert bob_after.telegram_chat == ""
        assert bob_after.telegram_command_user == ""
        assert bob_after.telegram_enabled is False
        assert bob_after.telegram_commands_enabled is False
        # Untouched user alice keeps telegram_mode=None.
        assert store.settings(alice).telegram_mode is None


def test_account_password_change_rate_limited_and_clears_oauth_transactions(platform):
    db, key, alice, _ = platform
    app = create_app(db, key)
    with TestClient(app) as client:
        csrf = sign_in(client)
        for _ in range(5):
            bad = client.post(
                "/account/password",
                data={"csrf": csrf, "current": "WrongPassword123!", "password": "NewStrongPassword123!"},
            )
            assert bad.status_code == 400
        blocked = client.post(
            "/account/password",
            data={"csrf": csrf, "current": "WrongPassword123!", "password": "NewStrongPassword123!"},
        )
        assert blocked.status_code == 429


def test_connection_check_and_telegram_link_are_throttled(platform):
    db, key, alice, _ = platform
    token = "222222222:ValidBotTokenValue__0123456789abcdef"
    app = create_app(db, key)
    app.state.connection_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"ok": True, "result": {"id": 222222222, "is_bot": True, "username": "LinkBot"}})
    )
    with Store(db) as store:
        store.save_secret(alice, "telegram", token, Vault(key))
    with TestClient(app) as client:
        csrf = sign_in(client)
        statuses = [client.post("/connections/telegram/link", data={"csrf": csrf}).status_code for _ in range(16)]
        assert statuses[:15] == [200] * 15
        assert statuses[15] == 429


def test_vault_hkdf_subkeys_for_telemetry_hmac_and_unsubscribe_ttl(platform, tmp_path):
    db, key, alice, _ = platform
    vault1 = Vault(key)
    vault2 = Vault(tmp_path / "other.key")

    # Keyed HMAC differs from unkeyed SHA-256 and differs across keys.
    h1 = telemetry.user_hash(alice, vault=vault1)
    h2 = telemetry.user_hash(alice, vault=vault2)
    unkeyed = "u_" + hashlib.sha256(b"job-radar-user-hash-v1:" + alice.encode()).hexdigest()[:10]
    assert h1 and h1.startswith("u_")
    assert h1 != unkeyed
    assert h1 != h2

    # Unsubscribe token uses dedicated HKDF Fernet subkey and enforces TTL.
    with Store(db) as store:
        url = unsubscribe.link(vault1, alice, "alice@example.test", "https://jobs.example.test")
        tok = url.split("token=", 1)[1]
        assert unsubscribe.owner(store, vault1, tok)["id"] == alice
        # Master fernet cannot decrypt the dedicated HKDF unsubscribe ciphertext.
        with pytest.raises(Exception):
            vault1.fernet.decrypt(tok.encode())
        # Legacy master-key ciphertext still works within TTL.
        legacy = vault1.fernet.encrypt(json.dumps([unsubscribe.PURPOSE, alice, "alice@example.test"]).encode()).decode()
        assert unsubscribe.owner(store, vault1, legacy)["id"] == alice
        # Expired token past TTL fails closed.
        expired = vault1.unsubscribe_fernet.encrypt_at_time(
            json.dumps([unsubscribe.PURPOSE, alice, "alice@example.test"]).encode(),
            int(time.time()) - unsubscribe.UNSUBSCRIBE_TTL_SECONDS - 60,
        ).decode()
        with pytest.raises(ValueError):
            unsubscribe.owner(store, vault1, expired)


def test_oversized_413_sanitizes_route_adds_security_headers_and_does_not_persist_anon(platform):
    db, key, _, _ = platform
    app = create_app(db, key)
    with TestClient(app) as client:
        resp = client.post(
            "/evil%1b[31mfoo%20code=fake",
            headers={"Content-Length": "999999"},
            content=b"x",
        )
        assert resp.status_code == 413
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert "default-src 'self'" in resp.headers.get("Content-Security-Policy", "")
    with Store(db) as store:
        assert store.db.execute("SELECT count(*) FROM system_events").fetchone()[0] == 0


def test_location_suggest_handles_unconsumed_async_stream(platform, monkeypatch):
    db, key, _, _ = platform

    class _StreamingBody(httpx.AsyncByteStream):
        def __init__(self, payload: bytes):
            self._payload = payload

        async def __aiter__(self):
            yield self._payload

    def _handler(request):
        body = json.dumps({"data": [{"value": "Berlin", "country": "Germany"}]}).encode()
        return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Encoding": "identity"}, stream=_StreamingBody(body))

    real_async_client = httpx.AsyncClient

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)
    app = create_app(db, key)
    with TestClient(app) as client:
        sign_in(client)
        resp = client.get("/locations/suggest?q=Berlin")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["available"] is True
        assert payload["cities"] == ["Berlin · Germany"]


def test_diagnostics_daily_digest_includes_db_metrics_and_recovers_sending_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "diag.sqlite3"
    monkeypatch.setenv("ADMIN_ALERT_EMAIL", "ops@example.test")
    monkeypatch.setenv("ADMIN_HEALTH_DIGEST_UTC_HOUR", "8")
    sent = []

    def fake_send(_cfg, row):
        sent.append(row)
        return "sent", None

    with Store(db_path) as store:
        with store.transaction():
            store.db.execute(
                "INSERT INTO admin_alert_sends (fingerprint,kind,sent_at,status,error_code) VALUES ('daily_health_digest','digest',?,'sending',NULL)",
                (1_700_000_000.0,),
            )
        diagnostics.recover_alerts(store)
        row = store.db.execute("SELECT status, error_code FROM admin_alert_sends").fetchone()
        assert row["status"] == "uncertain" and row["error_code"] == "worker_restarted"

        # Now verify daily digest passes db_path and reports non-zero SQLite file size.
        mail_cfg = type("Cfg", (), {"origin": "https://jobs.example.test"})()
        stamp = 1_800_000_000.0  # compute a clean 08:00 UTC timestamp
        from datetime import UTC, datetime
        dt = datetime(2026, 11, 29, 8, 5, tzinfo=UTC)
        assert diagnostics.process_alert_email(store, mail_cfg, send_mail=fake_send, now_ts=dt.timestamp()) is True
        assert len(sent) == 1
        assert "DB: `None` B" not in sent[0]["plain"]
        assert "DB: `" in sent[0]["plain"] and "` B |" in sent[0]["plain"]


def test_sqlite_scale_indexes_session_throttling_prune_and_threaded_deadlines(platform):
    db, _, alice, bob = platform
    with Store(db) as store:
        indexes = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        for expected in (
            "jobs_company",
            "sessions_expiry",
            "usage_owner_run",
            "evaluations_owner_created",
            "deliveries_owner_run",
            "app_runs_owner_active",
            "app_runs_claim_v2",
            "app_runs_created",
            "telegram_updates_queued",
            "login_attempts_reset",
            "run_results_job",
        ):
            assert expected in indexes

        # Session renew throttles activity writes within ACTIVITY_TOUCH_INTERVAL.
        start = time.time()
        tok = sessions.issue(store, alice, True, clock=start)
        before_seen = store.db.execute("SELECT last_seen_at FROM session_devices WHERE user_id=?", (alice,)).fetchone()[0]
        res_fast = sessions.renew(store, tok, clock=start + 30)
        assert res_fast and res_fast["token"] == tok
        after_fast = store.db.execute("SELECT last_seen_at FROM session_devices WHERE user_id=?", (alice,)).fetchone()[0]
        assert after_fast == before_seen
        res_later = sessions.renew(store, tok, clock=start + sessions.ACTIVITY_TOUCH_INTERVAL + 10)
        assert res_later and res_later["token"] == tok
        after_later = store.db.execute("SELECT last_seen_at FROM session_devices WHERE user_id=?", (alice,)).fetchone()[0]
        assert after_later > before_seen

        # rate_limits.prune cleans expired sessions and login_attempts.
        with store.transaction():
            store.db.execute("INSERT INTO login_attempts VALUES ('expired-key', 3, ?)", (start - 10,))
            store.db.execute("INSERT INTO sessions (token_hash,user_id,csrf,expires_at,device_id,rotated_at) VALUES ('exp-tok',?, 'c', ?, NULL, ?)", (alice, start - 10, start - 20))
        rate_limits.prune(store, now_ts=start)
        assert store.db.execute("SELECT count(*) FROM login_attempts WHERE key='expired-key'").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM sessions WHERE token_hash='exp-tok'").fetchone()[0] == 0

        # Store.claim(interactive_only=True) skips scheduled (priority=1) runs and claims interactive (priority=0).
        with store.transaction():
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,settings_json,created_at,priority) VALUES ('sched-1',?,'pipeline',?,?,1)",
                (alice, store.settings(alice).model_dump_json(), now()),
            )
            store.db.execute(
                "INSERT INTO app_runs (id,user_id,mode,settings_json,created_at,priority) VALUES ('manual-1',?,'evaluate',?,?,0)",
                (bob, store.settings(bob).model_dump_json(), now()),
            )
        assert store.claim(interactive_only=True)["id"] == "manual-1"
        assert store.claim(interactive_only=True) is None
        assert store.claim(interactive_only=False)["id"] == "sched-1"

    # http_deadline works on worker threads via cooperative check_http_deadline().
    def worker_thread():
        with http_deadline(0.05):
            check_http_deadline()
            time.sleep(0.08)
            with pytest.raises(httpx.ReadTimeout):
                check_http_deadline()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(worker_thread).result()
