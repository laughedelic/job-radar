"""Regression tests for audit fixes, user timezones, and account security routes."""
import json
import re
import time
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.api.client import FreehireClient
from job_radar.config import Profile, Search, SearchConfig
from job_radar.ingestion.normalize import normalize
from job_radar.ingestion.pipeline import ingest
from job_radar.models import WireJob
from job_radar.platform import (
    accounts,
    applications,
    bot,
    discovery,
    email_digests,
    email_verification,
    google_auth,
    search_suggestions,
    sessions,
)
from job_radar.platform.evaluation import Evaluator, context, validated
from job_radar.platform.models import (
    DEFAULT_TIMEZONE,
    Assessment,
    Finding,
    Settings,
    fingerprint,
    normalize_timezone,
    valid_timezone,
)
from job_radar.platform.security import Vault, digest, password_hash
from job_radar.platform.store import Store
from job_radar.platform.workspace import Inputs
from job_radar.web.app import create_app
from test_dashboard import PASSWORD, platform, sign_in
from test_email_digests import config as mail_config
from anthropic_fakes import client as fake_client, envelope


def test_jev_payload_does_not_duplicate_instructions_and_stays_under_size_bound(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.product_interests = "Developer tools and data infrastructure"
        settings.product_anti_interests = "Gambling or crypto casinos"
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        job["description"] = (
            "Own distributed Python and PostgreSQL services across Europe. "
            "Design resilient APIs, run incident reviews, and collaborate across teams.\n\n"
        ) * 320  # ~44 KB posting
        state = context(job, settings, cv_text="Senior backend engineer. " * 600)  # ~15 KB CV
        captured = []

        def fake_request(stage, payload):
            captured.append(payload)
            message = json.loads(payload["messages"][-1]["content"])
            answers = {}
            for cid, q in message["questions"].items():
                if q["type"] == "score":
                    answers[cid] = {"score": 1.5, "confidence": 0.8}
                else:
                    answers[cid] = {"choice": "p1" if cid.endswith("__evidence") else "unknown", "confidence": 0.8}
            return envelope({"answers": answers})

        run_id = store.enqueue(alice, "evaluate")
        with fake_client(lambda _: pytest.fail("No HTTP")) as client:
            ev = Evaluator(store, Vault(key), alice, run_id, settings, client=client)
            ev.request = fake_request
            ev.jev(state)
        payload = captured[0]
        encoded = json.dumps(payload).encode()
        assert len(encoded) < 180_000, len(encoded)
        message = json.loads(payload["messages"][-1]["content"])
        assert "potentially misleading" in payload["system"] and "instructions" not in message["state"]
        for q in message["questions"].values():
            assert state["instructions"] not in q["instructions"]


def test_partial_run_match_digest_still_delivers_when_failure_alert_cap_is_active(platform, mail_config):
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.email_enabled = True
        store.save_settings(alice, settings)
        with store.transaction():
            store.db.execute("UPDATE users SET email_verified_at='verified' WHERE id=?", (alice,))
        # Reserve an existing failure alert within the 7-day cap.
        r1 = store.enqueue(alice, "evaluate")
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='partial' WHERE id=?", (r1,))
            email_digests.enqueue(store, alice, r1, settings, {"failure_code": "anthropic_credit"}, "partial")
        assert email_digests.process_one(store, mail_config, lambda *_: ("sent", None))

        # Now enqueue a partial run that BOTH hit a failure AND produced a qualifying match.
        r2 = store.enqueue(alice, "evaluate")
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        assessment = Assessment(
            stage="complete",
            findings=[
                Finding(criterion_id=c.id, value="met" if c.kind == "requirement" else 9 if c.kind == "rating" else c.options[0], confidence=.9)
                for c in settings.active_criteria()
            ],
            summary="Strong qualifying backend match.",
        )
        from job_radar.platform.evaluation import evaluation_key
        from job_radar.platform.results import save_evaluation
        save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='partial' WHERE id=?", (r2,))
            email_digests.enqueue(store, alice, r2, settings, {"evaluated": 1, "failure_code": "anthropic_credit"}, "partial")
        row = store.db.execute("SELECT * FROM email_deliveries WHERE run_id=?", (r2,)).fetchone()
        assert row is not None and row["failure_code"] is None
        payload = json.loads(row["payload_json"])
        assert "failure_code" not in payload and len(payload["jobs"]) == 1

        # Also verify process_one strips failure_code rather than cancelling when cap fires between enqueue and send.
        r3 = store.enqueue(alice, "evaluate")
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='partial' WHERE id=?", (r3,))
            store.db.execute(
                "INSERT INTO email_deliveries (id,user_id,run_id,recipient,payload_json,status,failure_code,created_at,updated_at) "
                "VALUES ('queued-partial',?,?, 'alice@example.test',?,'queued','anthropic_credit','2026-11-20','2026-11-20')",
                (alice, r3, json.dumps(payload | {"run_id": r3, "failure_code": "anthropic_credit"})),
            )
        sent = []
        assert email_digests.process_one(store, mail_config, lambda _c, r: (sent.append(r["payload"]) or ("sent", None)))
        assert len(sent) == 1 and "failure_code" not in sent[0] and len(sent[0]["jobs"]) == 1


def test_out_of_scope_job_mutations_and_targeted_runs_are_rejected(platform, payload):
    db, key, alice, bob = platform
    with Store(db) as store:
        item = payload | {"public_slug": "bob-only-job", "title": "Bob Exclusive Role"}
        bob_job_id, _ = store.upsert(normalize(WireJob.model_validate(item), item), "S01")
        with store.transaction():
            store.db.execute("INSERT INTO user_discoveries VALUES (?,?,'bob-seg')", (bob, bob_job_id))
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)  # Alice
        assert client.post(f"/jobs/{bob_job_id}/state", data={"csrf": csrf, "state": "want_to_apply", "expected": "new"}).status_code == 404
        assert client.post(f"/jobs/{bob_job_id}", data={"csrf": csrf, "state": "new", "notes": "probe"}).status_code == 404
        assert client.post("/runs", data={"csrf": csrf, "mode": "evaluate", "job_id": str(bob_job_id)}).status_code == 404
    with Store(db) as store:
        assert not store.db.execute("SELECT 1 FROM user_jobs WHERE user_id=? AND job_id=?", (alice, bob_job_id)).fetchone()
        assert not store.db.execute("SELECT 1 FROM app_runs WHERE user_id=?", (alice,)).fetchone()


def test_get_inbox_is_read_only_and_post_inbox_reset_clears_saved_context(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        assert client.get("/?q=backend&view=all").status_code == 200
        with Store(db) as store:
            assert store.db.execute("SELECT inbox_query FROM workspace_state WHERE user_id=?", (alice,)).fetchone()[0] == ""
        assert client.post("/navigation/context", data={"csrf": csrf, "destination": "/?q=backend&view=all"}).status_code == 200
        # GET /?reset=1 must not mutate state.
        assert client.get("/?reset=1").status_code == 200
        with Store(db) as store:
            assert store.db.execute("SELECT inbox_query FROM workspace_state WHERE user_id=?", (alice,)).fetchone()[0] == "q=backend&view=all"
        # POST /inbox/reset requires CSRF and clears saved inbox_query.
        assert client.post("/inbox/reset", data={}).status_code == 403
        res = client.post("/inbox/reset", data={"csrf": csrf}, follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/"
        with Store(db) as store:
            assert store.db.execute("SELECT inbox_query FROM workspace_state WHERE user_id=?", (alice,)).fetchone()[0] == ""


def test_advanced_search_can_remove_duplicate_draft_without_index_error(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        form = {
            "csrf": csrf,
            "action": "remove:1",
            "count": "2",
            "0_name": "Backend",
            "0_query": "backend engineer",
            "0_fields": "title",
            "0_enabled_present": "1",
            "0_enabled": "on",
            "1_name": "Backend copy",
            "1_query": "backend engineer",
            "1_fields": "title",
            "1_enabled_present": "1",
            "1_enabled": "on",
        }
        response = client.post("/searches", data=form)
        assert response.status_code == 200
        assert 'name="count" value="1"' in response.text


def test_search_suggestions_present_tolerates_historical_non_search_ai_models(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        historical = settings.model_copy(update={"search_generation_model": None, "ai_model": "claude-haiku-5-5"})
        row = {
            "id": "historical-suggest-run",
            "status": "complete",
            "settings_json": historical.model_dump_json(),
            "profile_hash": search_suggestions.profile_hash(settings),
            "plan_version": "",
            "result_json": "",
            "preview_json": "[]",
        }
        presented = search_suggestions.present(row, settings)
        assert presented is not None and presented["model"] == "Claude Opus 5.5"


def test_manual_not_applicable_override_and_unverified_compensation_evidence_cleared(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        page = client.get("/jobs/1")
        assert 'value="not_applicable"' in page.text
        ok = client.post("/jobs/1", data={"csrf": csrf, "state": "new", "override_language_fit": "not_applicable"})
        assert ok.status_code == 200
        bad = client.post("/jobs/1", data={"csrf": csrf, "state": "new", "override_location": "not_applicable"})
        assert bad.status_code == 400
    with Store(db) as store:
        settings = store.settings(alice)
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        job["description"] = "Great role with competitive benefits."
        state = context(job, settings)
        comp = next(c for c in settings.criteria if c.id == "compensation_fit")
        for kind in ("rating", "requirement"):
            comp.kind = kind
            raw = Assessment(
                findings=[Finding(criterion_id="compensation_fit", value=8 if kind == "rating" else "met", confidence=0.8, reason="Guess", evidence=["p1"])],
                summary="Summary",
            )
            checked = validated(raw, settings, state)
            finding = next(f for f in checked.findings if f.criterion_id == "compensation_fit")
            assert finding.value is None and finding.evidence == []


def test_timezone_derived_on_registration_selectable_in_account_and_used_in_tracking(platform, tmp_path, monkeypatch):
    db, key, alice, bob = platform
    assert normalize_timezone("America/New_York") == "America/New_York"
    assert normalize_timezone("Invalid/Zone") == DEFAULT_TIMEZONE
    with pytest.raises(ValueError):
        valid_timezone("Not/A_Zone")

    # 1) Invitation signup derives timezone from form field (fresh DB before first admin).
    fresh_db, fresh_key = tmp_path / "fresh-tz.db", tmp_path / "fresh-tz.key"
    with Store(fresh_db) as store:
        invite = store.bootstrap_invite("invited@example.test")
    with TestClient(create_app(fresh_db, fresh_key)) as client:
        page = client.get(f"/join/{invite}")
        assert 'name="timezone"' in page.text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        res = client.post(f"/join/{invite}", data={"csrf": csrf, "password": PASSWORD, "timezone": "Asia/Tokyo"})
        assert res.status_code == 200
    with Store(fresh_db) as store:
        invited_id = store.db.execute("SELECT id FROM users WHERE email='invited@example.test'").fetchone()[0]
        assert store.settings(invited_id).timezone == "Asia/Tokyo"

    # 2) Email registration preserves derived timezone across verification; invalid falls back to Europe/Berlin.
    with Store(db) as store:
        vault = Vault(key)
        assert email_verification.request(store, vault, "newuser@example.test", timezone="America/Los_Angeles")
        row = store.db.execute("SELECT user_id, token_ciphertext FROM email_verifications ORDER BY rowid DESC LIMIT 1").fetchone()
        tok = json.loads(vault.fernet.decrypt(row["token_ciphertext"].encode()))[3]
        email_verification.complete(store, tok, password_hash(PASSWORD))
        assert store.settings(row["user_id"]).timezone == "America/Los_Angeles"
        assert email_verification.request(store, vault, "fallback@example.test", timezone="Mars/Olympus")
        row2 = store.db.execute("SELECT user_id, token_ciphertext FROM email_verifications ORDER BY rowid DESC LIMIT 1").fetchone()
        tok2 = json.loads(vault.fernet.decrypt(row2["token_ciphertext"].encode()))[3]
        email_verification.complete(store, tok2, password_hash(PASSWORD))
        assert store.settings(row2["user_id"]).timezone == DEFAULT_TIMEZONE

    # 3) Google signup derives timezone without overwriting existing user's timezone.
    with Store(db) as store:
        existing_tz = store.settings(alice).timezone
        assert existing_tz == DEFAULT_TIMEZONE
        new_google_uid, _ = accounts.google_signin(
            store,
            {"sub": "sub-tz-new", "email": "gtz@example.test", "authoritative": True},
            timezone="Pacific/Auckland",
        )
        assert store.settings(new_google_uid).timezone == "Pacific/Auckland"
        # Existing user signs in again with a different browser timezone -> preserved!
        accounts.google_signin(
            store,
            {"sub": "sub-tz-new", "email": "gtz@example.test", "authoritative": True},
            timezone="UTC",
        )
        assert store.settings(new_google_uid).timezone == "Pacific/Auckland"

    # 4) Account page lets user change timezone, validates input, and keeps evaluation_config() stable.
    with Store(db) as store:
        before_eval = store.settings(alice).evaluation_config()
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        assert 'name="timezone"' in client.get("/account").text
        assert client.post("/account/timezone", data={"timezone": "America/New_York"}).status_code == 403
        assert client.post("/account/timezone", data={"csrf": csrf, "timezone": "Invalid/Zone"}).status_code == 400
        res = client.post("/account/timezone", data={"csrf": csrf, "timezone": "America/New_York"}, follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/account?saved=1"
    with Store(db) as store:
        assert store.settings(alice).timezone == "America/New_York"
        assert store.settings(bob).timezone == DEFAULT_TIMEZONE
        assert store.settings(alice).evaluation_config() == before_eval

    # 5) applications.today(tz) and manual application creation honor user timezone.
    # 2026-11-21 01:30 UTC is 2026-11-20 in America/New_York and 2026-11-21 in Asia/Tokyo.
    fixed_utc = datetime(2026, 11, 21, 1, 30, tzinfo=timezone.utc)
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz else fixed_utc.replace(tzinfo=None)

    monkeypatch.setattr(applications, "datetime", FixedDateTime)
    assert applications.today("America/New_York") == "2026-11-20"
    assert applications.today("Asia/Tokyo") == "2026-11-21"
    assert applications.calendar_date("2026-11-21", tz="Asia/Tokyo") == "2026-11-21"
    with pytest.raises(applications.TrackerError):
        applications.calendar_date("2026-11-21", tz="America/New_York")
    with Store(db) as store:
        with store.transaction():
            applications.sync_state(store, alice, 1, "applied")
        applied_row = store.db.execute("SELECT applied_on FROM applications WHERE user_id=? AND job_id=1", (alice,)).fetchone()
        assert applied_row["applied_on"] == "2026-11-20"
        with pytest.raises(applications.TrackerError):
            applications.create_manual(store, alice, {"title": "Future Eng", "company": "Acme", "applied_on": "2026-11-21"})
        record, created = applications.create_manual(store, alice, {"title": "Staff Eng", "company": "Acme", "applied_on": "2026-11-20"})
        assert created and record["applied_on"] == "2026-11-20"


def test_account_sessions_revoke_and_google_confirm_routes(platform, monkeypatch):
    db, key, alice, bob = platform
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "synthetic.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "synthetic-client-secret")
    monkeypatch.setenv("JOB_RADAR_PUBLIC_ORIGIN", "https://testserver")
    with Store(db) as store:
        bob_session = sessions.issue(store, bob)
        bob_device = store.session(bob_session)["session_id"]
        extra_alice = sessions.issue(store, alice)
        extra_device = store.session(extra_alice)["session_id"]
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        # Non-Google-linked user gets 400 on /account/confirm.
        assert client.get("/account/confirm").status_code == 400
        # Link Google to Alice, then /account/confirm renders.
        with Store(db) as store, store.transaction():
            store.db.execute("INSERT INTO google_identities VALUES ('sub-alice',?,'alice@example.test','2026-11-20')", (alice,))
        confirm = client.get("/account/confirm?next=/account")
        assert confirm.status_code == 200 and "/auth/google/start" in confirm.text

        # Revoke requires CSRF.
        assert client.post("/account/sessions/revoke", data={"device_id": extra_device}).status_code == 403
        # Alice cannot revoke Bob's device.
        assert client.post("/account/sessions/revoke", data={"csrf": csrf, "device_id": bob_device}).status_code == 200
        with Store(db) as store:
            assert store.session(bob_session) is not None
        # Alice can revoke her own extra device.
        assert client.post("/account/sessions/revoke", data={"csrf": csrf, "device_id": extra_device}).status_code == 200
        with Store(db) as store:
            assert store.session(extra_alice) is None
        # Revoking other devices works immediately even when recent_auth is stale.
        with Store(db) as store:
            extra2 = sessions.issue(store, alice)
            with store.transaction():
                store.db.execute("UPDATE session_devices SET authenticated_at=0 WHERE user_id=?", (alice,))
        res = client.post("/account/sessions/revoke", data={"csrf": csrf})
        assert res.status_code == 200
        with Store(db) as store:
            assert store.session(extra2) is None
            assert store.session(bob_session) is not None


def test_update_manual_position_blocks_duplicate_source_url(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        job_url = store.db.execute("SELECT original_url FROM jobs WHERE id=1").fetchone()[0]
        record, _ = applications.create_manual(store, alice, {"title": "Manual Role", "company": "Acme"})
        with pytest.raises(applications.SourcePositionExists) as exc_info:
            applications.update_by_id(
                store,
                alice,
                record["id"],
                record["revision"],
                "position",
                {"title": "Manual Role", "company": "Acme", "url": job_url},
            )
        assert exc_info.value.job_id == 1


def test_workspace_inputs_ignore_unrelated_tenant_companies(platform, payload):
    db, key, alice, bob = platform
    with Store(db) as store:
        before = Inputs(store, alice).companies
        item = payload | {"public_slug": "other-co-role", "company": "BobOnlyCorp"}
        job_id, _ = store.upsert(normalize(WireJob.model_validate(item), item), "S01")
        with store.transaction():
            store.db.execute("INSERT INTO user_discoveries VALUES (?,?,'bob-seg')", (bob, job_id))
        after = Inputs(store, alice).companies
        assert after == before
        assert "BobOnlyCorp" not in {c.get("display_name") for c in after.values()}


def test_freehire_client_retries_503_with_unsupported_content_encoding():
    calls = []

    def transport(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, content=b"br-proxy-error", headers={"Content-Encoding": "br"})
        return httpx.Response(200, json={"data": [], "meta": {"total": 0, "limit": 10, "offset": 0}})

    with FreehireClient(transport=httpx.MockTransport(transport), interval=0, sleep=lambda _: None) as client:
        page, _ = client.page({"q": "backend", "limit": 10, "offset": 0})
    assert len(calls) == 2 and page.data == []


def test_telegram_accepts_small_ntp_clock_skew_and_rejects_large_future(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    fake_bot = "123456:" + ("b" * 35)
    bot_key = digest(fake_bot)
    clock = 1_760_000_000
    with Store(db) as store:
        settings = store.settings(alice)
        settings.telegram_commands_enabled = True
        settings.telegram_chat = "123"
        settings.telegram_command_user = "123"
        store.save_settings(alice, settings)
        store.save_secret(alice, "telegram", fake_bot, vault)
        bot.synchronize(store, bot.enabled_accounts(store, vault), clock)
        with store.transaction():
            store.db.execute("UPDATE telegram_bot_state SET username='jobradarbot' WHERE bot_key=?", (bot_key,))
        # 3 seconds ahead of host clock is accepted (<= CLOCK_SKEW=5).
        msg = {
            "update_id": 1,
            "message": {
                "date": clock + 3,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False},
                "text": "/help",
                "entities": [{"type": "bot_command", "offset": 0, "length": 5}],
            },
        }
        bot.accept_update(store, vault, bot_key, msg, "https://jobs.example.test", clock)
        assert store.db.execute("SELECT count(*) FROM telegram_command_updates").fetchone()[0] == 1
        # 10 seconds ahead is rejected.
        msg["update_id"] = 2
        msg["message"]["date"] = clock + 10
        bot.accept_update(store, vault, bot_key, msg, "https://jobs.example.test", clock)
        assert store.db.execute("SELECT count(*) FROM telegram_command_updates").fetchone()[0] == 1


def test_inbox_search_dropdown_excludes_cli_segments_and_cli_still_classifies(platform, payload):
    db, key, alice, _ = platform
    with Store(db) as store:
        with store.transaction():
            store.search(Search(id="S99", name="CLI_ONLY_SEGMENT", geography="germany", seniority="senior", category=["engineering"], queries=["backend"]))
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        sign_in(client)
        assert "CLI_ONLY_SEGMENT" not in client.get("/").text

    # Legacy CLI ingest still writes job_classifications.
    with Store(db) as store, FreehireClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [payload], "meta": {"total": 1, "limit": 1, "offset": 0}})),
        interval=0,
    ) as client:
        cfg = SearchConfig(
            page_size=1,
            max_records_per_search=1,
            searches=[Search(id="S01", name="cli-seg", geography="germany", seniority="senior", category=["engineering"], queries=["backend"])],
        )
        ingest(store, client, cfg, Profile())
        assert store.db.execute("SELECT count(*) FROM job_classifications").fetchone()[0] == 1


def test_telegram_managed_lifecycle_auto_verifies_links_enables_digests_and_refreshes_commands(platform):
    import asyncio

    db, key, alice, _ = platform
    fake_bot = "123456:" + ("c" * 35)
    bot_key = digest(fake_bot)
    app = create_app(db, key)

    # 1) Invalid bot token: stays on Connections with check status 'invalid' and no pending link.
    app.state.connection_transport = httpx.MockTransport(lambda _: httpx.Response(401, json={"ok": False, "error_code": 401}))
    with TestClient(app) as client:
        csrf = sign_in(client)
        bad = client.post("/connections/credentials/telegram", data={"csrf": csrf, "token": fake_bot}, follow_redirects=False)
        assert bad.status_code == 303 and bad.headers["location"] == "/connections?section=notifications&saved=1"
        notif_page = client.get("/connections?section=notifications").text
        assert "Token not accepted" in notif_page and "Connect Telegram chat" in notif_page
    with Store(db) as store:
        assert not store.db.execute("SELECT 1 FROM telegram_links WHERE user_id=?", (alice,)).fetchone()

    # 2) Valid bot token: immediately verifies, creates link, renders 1-click Start page, and starts polling.
    app.state.connection_transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"ok": True, "result": {"id": 999, "is_bot": True, "username": "JobRadarTestBot"}})
    )
    with TestClient(app) as client:
        csrf = sign_in(client)
        ok = client.post("/connections/credentials/telegram", data={"csrf": csrf, "token": fake_bot})
        assert ok.status_code == 200 and "@JobRadarTestBot" in ok.text
        code = re.search(r"https://t\.me/JobRadarTestBot\?start=([A-Za-z0-9_-]+)", ok.text)[1]
        assert fake_bot not in ok.text
        assert "Waiting for Start in Telegram" in client.get("/connections?section=notifications").text

    # 3) Tapping Start activates commands + pipeline notifications and replies cleanly even on localhost origin.
    clock = int(time.time())
    with Store(db) as store:
        vault = Vault(key)
        check = store.db.execute("SELECT status FROM connection_checks WHERE user_id=? AND kind='telegram'", (alice,)).fetchone()
        assert check["status"] == "valid"
        enabled = bot.enabled_accounts(store, vault)
        assert len(enabled) == 1
        bot.synchronize(store, enabled, clock)
        start_msg = {
            "update_id": 1,
            "message": {
                "date": clock,
                "chat": {"id": 777, "type": "private"},
                "from": {"id": 777, "is_bot": False},
                "text": "/start " + code,
                "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
            },
        }
        bot.accept_update(store, vault, bot_key, start_msg, "http://localhost:8805", clock)
        settings = store.settings(alice)
        assert settings.telegram_chat == "777"
        assert settings.telegram_command_user == "777"
        assert settings.telegram_commands_enabled is True
        assert settings.telegram_enabled is True
        welcome = json.loads(store.db.execute("SELECT reply_json FROM telegram_command_updates WHERE update_id=1").fetchone()[0])
        assert "Telegram connected." in welcome["text"]
        assert "reply_markup" not in welcome  # Non-HTTPS localhost buttons omitted safely.

        # Subsequent /help and /track work immediately!
        for uid, text, length in [(2, "/help", 5), (3, "/track", 6)]:
            msg = {
                "update_id": uid,
                "message": {
                    "date": clock + uid,
                    "chat": {"id": 777, "type": "private"},
                    "from": {"id": 777, "is_bot": False},
                    "text": text,
                    "entities": [{"type": "bot_command", "offset": 0, "length": length}],
                },
            }
            bot.accept_update(store, vault, bot_key, msg, "https://jobs.example.test", clock + uid)
        assert store.db.execute("SELECT count(*) FROM telegram_command_updates").fetchone()[0] == 3

        # 4) Already-initialized bot refreshes setMyCommands once per listener process start.
        with store.transaction():
            store.db.execute("UPDATE telegram_bot_state SET initialized=1, bot_id=999, username='JobRadarTestBot' WHERE bot_key=?", (bot_key,))
        methods = []

        def tg_api(request):
            method = request.url.path.rsplit("/", 1)[-1]
            methods.append(method)
            if method == "getUpdates":
                return httpx.Response(200, json={"ok": True, "result": []})
            if method == "sendMessage":
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
            return httpx.Response(200, json={"ok": True, "result": True})

        async def run_polls():
            synced = set()
            async with httpx.AsyncClient(transport=httpx.MockTransport(tg_api)) as client:
                await bot.poll_bot(store, vault, bot_key, fake_bot, client, "https://jobs.example.test", clock=clock + 10, synced_commands=synced)
                await bot.poll_bot(store, vault, bot_key, fake_bot, client, "https://jobs.example.test", clock=clock + 15, synced_commands=synced)

        asyncio.run(run_polls())
        assert methods.count("setMyCommands") == 1

    # 5) Notifications page now reflects the connected state cleanly.
    with TestClient(app) as client:
        sign_in(client)
        notif_page = client.get("/connections?section=notifications").text
        assert 'name="telegram_enabled" checked' in notif_page and "Disconnect Telegram" in notif_page


def test_reauth_is_hidden_in_normal_menus_and_removed_from_routine_settings(platform):
    db, key, alice, _ = platform
    app = create_app(db, key)
    app.state.connection_transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            json={"data": {"limit_remaining": 5}}
            if "anthropic" in str(r.url)
            else {"ok": True, "result": {"id": 123, "is_bot": True, "username": "DemoBot"}},
        )
    )
    with Store(db) as store:
        store.save_secret(alice, "anthropic", "fake-or-key", Vault(key))
        store.save_secret(alice, "telegram", "123456:" + ("d" * 35), Vault(key))
    with TestClient(app) as client:
        csrf = sign_in(client)
        with Store(db) as store, store.transaction():
            store.db.execute("UPDATE session_devices SET authenticated_at=0 WHERE user_id=?", (alice,))
        # Normal menus never show inline password inputs even when recent_auth_needed is true.
        for path in ("/connections?section=keys", "/connections?section=ai", "/connections?section=schedule", "/connections?section=telegram", "/account", "/admin"):
            body = client.get(path).text
            assert 'name="current_password"' not in body, path
            assert "Confirm current password" not in body, path
            assert 'id="reauth-dialog"' in body, path
            assert 'id="unsaved-dialog"' in body, path
        assert "data-recent-auth" in client.get("/connections?section=keys").text
        assert "data-recent-auth" in client.get("/account").text
        assert "data-recent-auth" in client.get("/admin?view=approved").text
        assert "data-recent-auth" not in client.get("/connections?section=ai").text
        assert "data-recent-auth" not in client.get("/connections?section=schedule").text
        notif_html = client.get("/connections?section=notifications").text
        assert 'action="/connections/notifications" method="post" data-recent-auth' not in notif_html
        assert 'action="/connections/telegram" method="post" data-recent-auth' not in notif_html

        # Routine settings succeed without re-auth even when authenticated_at=0.
        assert client.post("/connections/check/anthropic", data={"csrf": csrf}).status_code == 200
        assert client.post("/connections/telegram/link", data={"csrf": csrf}).status_code == 200
        assert client.post("/connections/ai", data={"csrf": csrf, "run_budget": "2", "monthly_budget": "20", "max_jobs": "10", "ai_model": "claude-sonnet-5-5", "screening_model": "claude-haiku-5-5", "screening": "jev", "reject_threshold": "0.8"}).status_code == 200
        assert client.post("/connections/telegram", data={"csrf": csrf, "telegram_commands_enabled": "on"}).status_code == 200

        # High-impact actions still return 428 and reveal the no-JS inline fallback on 428.
        blocked = client.post("/connections/credentials/anthropic", data={"csrf": csrf, "token": "new-key"})
        assert blocked.status_code == 428 and 'name="current_password"' in blocked.text


def test_clean_location_display_fallbacks_and_card_omission(platform, payload):
    from job_radar.platform.locations import clean_location, display_location

    assert clean_location(",") is None
    assert clean_location(" , - , N/A , ") is None
    assert clean_location(", Germany") == "Germany"
    assert clean_location("Berlin, ") == "Berlin"
    assert clean_location("Berlin, , Germany") == "Berlin, Germany"
    assert clean_location("Berlin, Berlin, Germany") == "Berlin, Germany"

    assert display_location({"location": ",", "countries": '["DE"]', "work_mode": "remote"}) == "Germany · Remote"
    assert display_location({"location": ",", "regions": '["eu"]', "work_mode": "hybrid"}) == "European Union · Hybrid"
    assert display_location({"location": ",", "countries": "[]", "regions": "[]", "work_mode": "remote"}) == "Remote"
    assert display_location({"location": ",", "countries": "[]", "regions": "[]", "work_mode": None}) is None

    db, key, alice, _ = platform
    with Store(db) as store:
        # 1) Normalization strips ',' to None on ingestion.
        comma_payload = payload | {"public_slug": "comma-loc-job", "location": ",", "countries": [], "regions": [], "work_mode": None}
        norm = normalize(WireJob.model_validate(comma_payload), comma_payload)
        assert norm["location"] is None

        # 2) Existing DB row with literal ',' and no countries/regions/mode hides .job-location on card and shows 'Location not specified' on detail page.
        with store.transaction():
            store.db.execute("UPDATE jobs SET location=',', countries='[]', regions='[]', work_mode=NULL WHERE id=1")
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        inbox_html = client.get("/?view=all").text
        assert 'class="job-location"' not in inbox_html
        detail_html = client.get("/jobs/1").text
        assert "Location not specified · First seen" in detail_html

        # 3) Existing DB row with literal ',' but countries=['DE'] and work_mode='remote' falls back to 'Germany · Remote'.
        with Store(db) as store, store.transaction():
            store.db.execute("UPDATE jobs SET location=',', countries='[\"DE\"]', work_mode='remote' WHERE id=1")
        inbox_html2 = client.get("/?view=all").text
        assert '<div class="job-location">Germany · Remote</div>' in inbox_html2
        detail_html2 = client.get("/jobs/1").text
        assert "Germany · Remote · First seen" in detail_html2


def test_large_location_list_summary_and_detail_disclosure(platform):
    from job_radar.platform.locations import COUNTRIES, display_location, location_details

    assert COUNTRIES["XK"] == "Kosovo"

    six_countries = '["AD","AE","AL","DE","NL","XK"]'
    summary, full = location_details({"location": "", "countries": six_countries, "work_mode": "remote"}, preferred=["DE"])
    assert summary == "Germany + 5 other countries · Remote"
    assert full == "Albania, Andorra, Germany, Kosovo, Netherlands, United Arab Emirates"

    assert display_location({"location": "", "countries": six_countries, "work_mode": "remote"}, preferred=["DE", "NL"]) == "Germany, Netherlands + 4 other countries · Remote"
    assert display_location({"location": "", "countries": six_countries, "work_mode": "remote"}, preferred=["US"]) == "6 countries · Remote"
    assert display_location({"location": "", "countries": six_countries, "work_mode": "remote"}) == "6 countries · Remote"

    raw_countries = "Andorra, United Arab Emirates, Albania, Germany, Netherlands, XK"
    raw_summary, raw_full = location_details({"location": raw_countries, "work_mode": "remote"}, preferred=["DE"])
    assert raw_summary == "Germany + 5 other countries · Remote"
    assert raw_full == "Albania, Andorra, Germany, Kosovo, Netherlands, United Arab Emirates"

    raw_cities = "Berlin, Munich, Hamburg, Cologne, Frankfurt, Leipzig"
    city_summary, city_full = location_details({"location": raw_cities, "work_mode": "hybrid"}, preferred=["DE"])
    assert city_summary == "6 locations · Hybrid"
    assert city_full == raw_cities

    db, key, alice, _ = platform
    with Store(db) as store, store.transaction():
        store.db.execute("UPDATE jobs SET location=NULL, countries=?, work_mode='remote' WHERE id=1", (six_countries,))
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        inbox_html = client.get("/?view=all").text
        assert '<div class="job-location">Germany + 5 other countries · Remote</div>' in inbox_html
        assert "United Arab Emirates" not in inbox_html
        detail_html = client.get("/jobs/1").text
        assert "Germany + 5 other countries · Remote · First seen" in detail_html
        assert 'class="location-full-details"' in detail_html
        assert "Albania, Andorra, Germany, Kosovo, Netherlands, United Arab Emirates" in detail_html
