import json
import re
import time
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from job_radar.config import Search
from job_radar.platform.evaluation import context, evaluation_key, rule_assessment, validated
from job_radar.platform.models import Assessment, Criterion, Finding, Settings, score
from job_radar.platform.security import Vault, digest
from job_radar.platform.run_execution import execute_run
from job_radar.platform.inbox import inbox
from job_radar.platform.notifications import notify, send_delivery
from job_radar.platform.results import save_evaluation
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from settings_helpers import saved_searches
from anthropic_fakes import TEXT_USAGE, client as fake_client, is_screening, kind, message

PASSWORD = "a-long-test-password-only"


def create_platform(tmp_path, row):
    path, key = tmp_path / "app.sqlite3", tmp_path / "master.key"
    with Store(path) as store:
        alice = store.create_user("alice@example.test", PASSWORD, True)
        bob = store.create_user("bob@example.test", PASSWORD)
        store.search(Search(id="S01", name="Backend", geography="germany", seniority="senior", category=["backend"], queries=['title:"senior backend"']))
        store.upsert(row, "S01")
        for owner in (alice,bob):
            store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,1,'fixture')",(owner,))
        store.db.commit()
    return path, key, alice, bob


@pytest.fixture
def empty_platform(tmp_path, row):
    return create_platform(tmp_path, row)


@pytest.fixture
def platform(tmp_path, row):
    from job_radar.platform import cv
    result = create_platform(tmp_path, row)
    db, key, alice, bob = result
    with Store(db) as store:
        vault = Vault(key)
        for owner in (alice, bob):
            settings = store.settings(owner)
            # Most regression fixtures deliberately exercise the saved legacy
            # rules/text choice; new-setup Jev defaults have dedicated coverage.
            settings.screening = 'rules'
            settings.target_roles = 'Backend and platform engineering'
            settings.searches = saved_searches()
            settings.notifications_configured = True
            store.save_settings(owner, settings)
            cv.replace(store, vault, owner, 'none', 'fixture.pdf', b'synthetic-private-file',
                       'Built Python services and distributed PostgreSQL systems.')
            with store.transaction():
                store.initialize_search(owner)
                store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,1,'fixture')", (owner,))
    return result


def sign_in(client, email="alice@example.test"):
    client.cookies.clear()
    page = client.get("/login")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    response = client.post("/login", data={"email": email, "password": PASSWORD, "csrf": csrf})
    assert response.status_code == 200
    with Store(client.app.state.db_path) as store:
        return store.session(client.cookies["jr_session"])["csrf"]


def fake_text(request):
    """A complete text assessment, or brief, for the requested schema."""
    assert request.url.host == "api.anthropic.com"
    body = json.loads(request.content)
    prompt = json.loads(body["messages"][-1]["content"])
    summary_only = "findings" not in body["output_config"]["format"]["schema"]["properties"]
    result = {"summary": "Build backend services and own distributed systems.", "concerns": ["Confirm compensation"], "questions": ["What is the on-call rotation?"]}
    if not summary_only:
        findings = []
        for c in prompt["criteria"]:
            value = "met" if c["kind"] == "requirement" else 8 if c["kind"] == "rating" else c["options"][0]
            findings.append({"criterion_id": c["id"], "value": value, "confidence": .99, "evidence": ["p1"], "reason": "Supported by supplied posting."})
        result["findings"] = findings
    return message(result, model=body["model"], **TEXT_USAGE)


def run_job(store, vault, user, client=None, *, refresh_scope=None):
    store.enqueue(user, "evaluate", refresh_scope=refresh_scope)
    run = store.claim()
    result = execute_run(store, vault, run, client=client)
    return result, run


@pytest.mark.parametrize("path", ["/", "/preferences", "/criteria", "/connections", "/runs", "/account", "/export", "/jobs/1"])
def test_private_routes_require_login(platform, path):
    db, key, *_ = platform
    with TestClient(create_app(db, key)) as client:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == ('/login?'+urlencode({'next':path}) if path in {"/runs", "/preferences", "/connections",'/account','/criteria','/jobs/1'} else "/login")


def test_dashboard_pages_render_and_escape(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        for path in ["/", "/preferences", "/criteria", "/connections", "/runs", "/account", "/jobs/1"]:
            assert client.get(path).status_code == 200, path
        response = client.post("/jobs/1", data={"csrf": csrf, "notes": "<script>alert('x')</script>", "state": "want_to_apply"})
        assert response.status_code == 200
        assert "&lt;script&gt;" in response.text and "<script>alert" not in response.text
        assert client.get("/export").json()[0]["notes"].startswith("<script>")


def test_csrf_and_cross_origin_protection(platform):
    db, key, *_ = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        assert client.post("/runs", data={"mode": "evaluate"}).status_code == 403
        assert client.post("/runs", data={"mode": "evaluate", "csrf": csrf}, headers={"origin": "https://attacker.example"}).status_code == 403
        assert client.get("/", headers={"host": "attacker.example"}).status_code == 400
        assert client.post("/runs", content=b"x"*128001).status_code == 413


def test_credentials_are_write_only_and_tenant_bound(platform):
    db, key, alice, bob = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        value = "not-a-real-api-credential"
        response = client.post("/connections/credentials/anthropic", data={"csrf": csrf, "token": value, "user_id": bob})
        assert value not in response.text
        with Store(db) as store:
            row = store.db.execute("SELECT * FROM user_secrets").fetchone()
            assert row["user_id"] == alice and value not in row["ciphertext"]
            assert store.secret(alice, "anthropic", client.app.state.vault) == value
            assert store.secret(bob, "anthropic", client.app.state.vault) is None
            with pytest.raises(ValueError):
                client.app.state.vault.decrypt(bob, "anthropic", row["ciphertext"])
        client.post("/connections/credentials/anthropic", data={"csrf": csrf, "token": ""})
        with Store(db) as store:
            assert store.secret(alice, "anthropic", client.app.state.vault) == value
        client.post("/connections/credentials/anthropic", data={"csrf": csrf, "action": "delete"})
        with Store(db) as store:
            assert store.secret_status(alice) == {}


def test_private_feedback_and_sources_do_not_cross_accounts(platform):
    db, key, alice, bob = platform
    with TestClient(create_app(db, key)) as a, TestClient(create_app(db, key)) as b:
        ac, bc = sign_in(a), sign_in(b, "bob@example.test")
        a.post("/jobs/1", data={"csrf": ac, "state": "want_to_apply", "notes": "private-alice-note", "override_technical_fit": "9"})
        a.post("/companies/1/notes", data={"csrf": ac, "text": "private-alice-company-evidence"})
        assert "private-alice-note" not in b.get("/jobs/1").text
        assert "private-alice-company-evidence" not in b.get("/jobs/1").text
        assert b.get("/export").json()[0]["overrides"] == {}
        assert b.post("/companies/1/notes/1", data={"csrf": bc, "revision": "1", "action": "delete"}).status_code == 404
        assert "private-alice-company-evidence" in a.get("/jobs/1").text
        assert b.get("/admin").status_code == 403


def test_other_users_cannot_cancel_runs_or_retry_deliveries(platform):
    db, key, alice, bob = platform
    with Store(db) as store:
        run = store.enqueue(alice, "evaluate")
        with store.db:
            store.db.execute("INSERT INTO deliveries (user_id,run_id,fingerprint,payload_json,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (alice, run, "one", "{}", "failed", "now", "now"))
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client, "bob@example.test")
        client.post(f"/runs/{run}/cancel", data={"csrf": csrf})
        assert client.post("/deliveries/1/retry", data={"csrf": csrf}).status_code == 400
        with Store(db) as store:
            assert store.db.execute("SELECT status FROM app_runs WHERE id=?", (run,)).fetchone()[0] == "queued"
        assert run not in client.get("/runs").text


def test_password_revokes_sessions(platform):
    db,key,_,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        cookie=client.cookies['jr_session']
        assert client.post('/account/password',data={'csrf':csrf,'current':PASSWORD,'password':'another-long-test-password'}).status_code==200
        with Store(db) as store:assert store.session(cookie) is None


def test_criteria_and_weights_edit_through_dashboard(platform):
    db, key, alice, _ = platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        response = client.post("/criteria/new", data={"csrf": csrf, "name": "On-call burden", "kind": "rating", "instructions": "Rate the documented on-call burden.", "weight": 2, "enabled": "on", "low": "Constant overnight pages", "middle": "Weekly shared rotation", "high": "No on-call required"})
        assert response.status_code == 200
        with Store(db) as store:
            settings = store.settings(alice)
            cid=settings.criteria[-1].id
            assert cid.startswith('custom_') and settings.criteria[-1].name=='On-call burden'
            before = settings.evaluation_config()
        data = {k: getattr(settings, k) for k in ["background", "country", "currency", "product_interests", "salary_min"]}
        data.update(csrf=csrf, **{'weight_'+cid:9})
        assert client.post("/weights", data=data).status_code == 200
        with Store(db) as store:
            changed = store.settings(alice)
            assert changed.criteria[-1].weight == 9
            assert changed.evaluation_config() == before
            assert store.db.execute("SELECT COUNT(*) FROM usage_ledger").fetchone()[0] == 0


def test_unknown_coverage_and_requirement_gates():
    settings = Settings(criteria=[Criterion(id="eligible", name="Eligible", kind="requirement", instructions="The role is eligible"), Criterion(id="fit", name="Fit", kind="rating", instructions="Rate skill fit", weight=2), Criterion(id="growth", name="Growth", kind="rating", instructions="Rate learning opportunities", weight=2)])
    confirmed = Assessment(findings=[Finding(criterion_id="eligible", value="unmet", confidence=.99, evidence=["source"]), Finding(criterion_id="fit", value=10, confidence=.9, evidence=["source"])])
    result = score(confirmed.model_dump(), settings)
    assert result["match"] == 10 and result["coverage"] == .5 and result["status"] == "excluded"
    # Legacy auto_reject=False still routes confirmed requirement failures to AI mismatch while keeping the score.
    settings.auto_reject = False
    assert score(confirmed.model_dump(), settings)["status"] == "excluded"
    assert score(confirmed.model_dump(), settings)["match"] == 10
    uncertain = Assessment(findings=[Finding(criterion_id="eligible", value="unmet", confidence=.60, evidence=["source"]), Finding(criterion_id="fit", value=10, confidence=.9, evidence=["source"])])
    assert score(uncertain.model_dump(), settings)["status"] == "review"
    assert score(uncertain.model_dump(), settings)["match"] == 10
    result = score(confirmed.model_dump(), settings, {"eligible": "met", "growth": 0})
    assert result["match"] == 5 and result["coverage"] == 1 and result["status"] == "match"


def test_evidence_references_are_validated_and_retired_product_interest_is_dropped(row):
    settings = Settings()
    result = Assessment(findings=[Finding(criterion_id="technical_fit", value=9, evidence=["invented"]), Finding(criterion_id="product_interest", value=9, evidence=["p0"])])
    result = validated(result, settings, context(row, settings)["passages"])
    values = {f.criterion_id: f.value for f in result.findings}
    assert values["technical_fit"] is None and "product_interest" not in values


def test_text_evaluation_cache_and_feedback_survive(platform):
    db, key, alice, bob = platform
    vault = Vault(key)
    calls = []
    def transport(request):
        calls.append(request)
        return fake_text(request)
    with Store(db) as store, fake_client(transport) as client:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", "fake-key", vault)
        assert run_job(store, vault, alice, client)[0] == "complete"
        assert len(calls) == 1
        first = inbox(store, alice)[0]
        assert not first["pending"] and first["ranking"]["match"] == 8
        assert "product_interest" not in first["criterion_values"]
        assert inbox(store, bob)[0]["pending"]
        settings.criteria[2].weight = 10
        store.save_settings(alice, settings)
        assert not inbox(store, alice)[0]["stale"]
        assert run_job(store, vault, alice, client)[0] == "complete" and len(calls) == 1
        assert store.spending(alice) == pytest.approx(.0002)
        settings.product_anti_interests = "Gambling"
        store.save_settings(alice, settings)
        assert inbox(store, alice)[0]["stale"] and inbox(store, alice)[0]["old_settings"]
        # Routine evaluate does not auto-re-evaluate already-assessed jobs.
        assert run_job(store, vault, alice, client)[0] == "complete" and len(calls) == 1
        assert inbox(store, alice)[0]["stale"]
        # Explicit old-settings refresh re-evaluates under the new settings.
        assert run_job(store, vault, alice, client, refresh_scope="old_settings")[0] == "complete" and len(calls) == 2
        assert not inbox(store, alice)[0]["stale"]
        settings.product_anti_interests = ""
        store.save_settings(alice, settings)
        run_job(store, vault, alice, client)
        assert len(calls) == 2 and not inbox(store, alice)[0]["stale"]


def test_no_network_when_budget_exhausted(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        settings.run_budget = 0
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", "fake-key", vault)
        def forbidden(request):
            raise AssertionError("Budget must be checked before network")
        with fake_client(forbidden) as client:
            status, run = run_job(store, vault, alice, client)
        assert status == "partial" and inbox(store, alice)[0]["pending"]
        assert store.db.execute("SELECT COUNT(*) FROM usage_ledger").fetchone()[0] == 0


def test_uncertain_provider_cost_is_reserved_and_error_sanitized(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    secret = "never-echo-this-test-key"
    with Store(db) as store:
        store.save_secret(alice, "anthropic", secret, vault)
        def timeout(request):
            raise httpx2.ReadTimeout(secret, request=request)
        with fake_client(timeout) as client:
            status, run = run_job(store, vault, alice, client)
        assert status == "partial" and store.spending(alice) > 0
        row = store.db.execute("SELECT * FROM app_runs WHERE id=?", (run["id"],)).fetchone()
        assert secret not in row["error"] and "timeout" in row["error"]
        assert store.db.execute("SELECT status FROM usage_ledger").fetchone()[0] == "uncertain"


def test_atomic_budget_reservations(platform):
    db, _, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.run_budget = .1
        store.save_settings(alice, settings)
        run_id = store.enqueue(alice, "evaluate")
    def reserve(_):
        with Store(db) as store:
            return store.reserve(alice, run_id, "anthropic", .03, settings)
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(reserve, range(8)))
    assert sum(v is not None for v in result) == 3


def test_jev_then_summary_uses_one_key_and_reuses_screen_after_manual_retry(platform):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def response(request):
        assert request.url.host == "api.anthropic.com"
        assert request.headers["Authorization"] == "Bearer fake-anthropic"
        calls.append(kind(request))
        if not is_screening(request):
            # A later explicit run retries only the summary, not the screening pass.
            return httpx2.Response(503) if len(calls) == 2 else fake_text(request)
        body = json.loads(request.content)
        questions = json.loads(body["messages"][-1]["content"])["questions"]
        answers = {}
        for cid, question in questions.items():
            if cid.endswith("__evidence"):
                answers[cid] = {"choice": "p0", "confidence": .99}
            elif question["type"] == "score":
                answers[cid] = {"score": 1.5, "confidence": .9}
            else:
                answers[cid] = {"choice": "met" if "met" in question["criteria"] else "o0", "confidence": .99}
        return message({"answers": answers}, model=body["model"], input_tokens=1000, output_tokens=200)
    with Store(db) as store, fake_client(response) as client:
        settings = store.settings(alice)
        settings.screening = "jev"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", "fake-anthropic", vault)
        assert run_job(store, vault, alice, client)[0] == "partial"
        assert inbox(store, alice)[0]["assessment"]["stage"] == "screened"
        assert run_job(store, vault, alice, client)[0] == "complete"  # Deferred, no paid replay.
        assert len(calls)==2
        store.enqueue(alice,"evaluate",1,retry_ai=True)
        assert execute_run(store,vault,store.claim(),client=client)=="complete"
        assert calls == ["screening", "text", "text"]
        assert inbox(store, alice)[0]["ranking"]["match"] == 8


def test_telegram_deduplication_and_delivery_uncertainty(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        settings.notify_review = True
        settings.telegram_enabled = True
        settings.telegram_chat = "123456"
        store.save_secret(alice, "telegram", "fake-bot-token", vault)
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        result = Assessment(findings=[Finding(criterion_id=c.id, value="met" if c.kind == "requirement" else 9 if c.kind == "rating" else c.options[0], evidence=["posting"], confidence=.99) for c in settings.criteria], summary="Strong backend responsibilities.")
        save_evaluation(store, alice, job, evaluation_key(job, settings), result)
        run_id = store.enqueue(alice, "notify")
        calls = []
        def sent(request):
            calls.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
        with httpx.Client(transport=httpx.MockTransport(sent)) as client:
            notify(store, vault, alice, run_id, settings, {"new": 1}, "complete", client)
            notify(store, vault, alice, run_id, settings, {"new": 0}, "complete", client)
        assert len(calls) == 1
        assert store.db.execute("SELECT COUNT(*) FROM notified_jobs").fetchone()[0] == 1
        with store.db:
            # A pending first attempt, rather than replaying an accepted page.
            payload = json.loads(store.db.execute("SELECT payload_json FROM deliveries").fetchone()[0])
            payload["sent_count"] = 0
            payload["message_ids"] = []
            store.db.execute("UPDATE deliveries SET status='queued',payload_json=?", (json.dumps(payload),))
        delivery = dict(store.db.execute("SELECT * FROM deliveries").fetchone())
        def timeout(request):
            raise httpx.ReadTimeout("ambiguous", request=request)
        with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
            send_delivery(store, vault, delivery, client)
        assert store.db.execute("SELECT status FROM deliveries").fetchone()[0] == "uncertain"


def test_no_ai_mode_and_missing_key_do_not_reject_jobs(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        settings.summaries = False
        store.save_settings(alice, settings)
        assert run_job(store, vault, alice)[0] == "complete"
        assert store.spending(alice) == 0
        settings.summaries = True
        store.save_settings(alice, settings)
        assert run_job(store, vault, alice)[0] == "complete"  # Routine run does not auto-re-evaluate.
        assert run_job(store, vault, alice, refresh_scope="old_settings")[0] == "partial"
        assert inbox(store, alice)[0]["ranking"]["status"] != "excluded"


def test_master_key_survives_restart_and_refuses_loose_permissions(platform):
    _, key, alice, _ = platform
    first = Vault(key)
    encrypted = first.encrypt(alice, "anthropic", "fake-key")
    assert Vault(key).decrypt(alice, "anthropic", encrypted) == "fake-key"
    key.chmod(0o644)
    with pytest.raises(ValueError, match="permissions"):
        Vault(key)


def test_master_key_is_not_regenerated_for_existing_secrets(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        store.save_secret(alice, "anthropic", "fake-key", vault)
    key.rename(key.with_suffix(".backup"))
    with pytest.raises(ValueError, match="restore"):
        create_app(db, key)
    assert not key.exists()


def test_assessment_history_is_private_and_keeps_configuration(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        settings.summaries = False
        store.save_settings(alice, settings)
        run_job(store, vault, alice)
        evaluation = store.latest_evaluation(alice, 1)
        endpoint = f"/jobs/1/evaluations/{evaluation['id']}"
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        result = client.get(endpoint)
        assert result.status_code == 200 and result.json()["configuration"]["background"] == settings.background
        assert result.json()["run_id"]
    with TestClient(create_app(db, key)) as client:
        sign_in(client, "bob@example.test")
        assert client.get(endpoint).status_code == 404


def test_login_rate_limit_and_secure_cookie_flags(platform):
    db, key, *_ = platform
    with TestClient(create_app(db, key, secure_cookies=True), base_url="https://testserver") as client:
        csrf = sign_in(client)
        session = next(c for c in client.cookies.jar if c.name == "jr_session")
        assert session.secure and session._rest.get("HttpOnly") is None
        assert client.get("/").headers["strict-transport-security"]
    with TestClient(create_app(db, key)) as client:
        client.get("/login")
        token = client.cookies["jr_login_csrf"]
        for _ in range(10):
            assert client.post("/login", data={"csrf": token, "email": "nobody@example.test", "password": PASSWORD}).status_code == 400
        assert client.post("/login", data={"csrf": token, "email": "nobody@example.test", "password": PASSWORD}).status_code == 429



def test_dry_estimate_makes_no_network_calls(platform):
    from job_radar.platform.run_execution import estimate_work
    db, key, alice, _ = platform
    with Store(db) as store:
        result = estimate_work(store, alice, store.settings(alice))
        assert result["pending"] == result["planned_jobs"] == 1
        assert result["estimated_usd"] > 0
        assert store.db.execute("SELECT COUNT(*) FROM usage_ledger").fetchone()[0] == 0


def test_link_labels_keep_long_urls_from_crowding_out_digest_jobs(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        settings.telegram_chat = "123"
        settings.notification_limit = 10
        store.save_secret(alice, "telegram", "fake-token", vault)
        first = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        for i in range(3):
            row = {k: v for k, v in first.items() if k not in {"id", "first_seen_at", "last_seen_at", "last_updated_at"}}
            row["public_slug"], row["original_url"] = f"job-{i}", "https://example.com/" + "x"*1850
            identity, _ = store.upsert(row, "S01")
            store.db.commit()
            job = dict(store.db.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone())
            result = Assessment(findings=[Finding(criterion_id=c.id, value="met" if c.kind == "requirement" else 9 if c.kind == "rating" else c.options[0], evidence=["posting"], confidence=.99) for c in settings.criteria])
            save_evaluation(store, alice, job, evaluation_key(job, settings), result)
        run_id = store.enqueue(alice, "notify")
        def sent(request):
            from html import unescape
            text = unescape(re.sub(r"<[^>]*>", "", json.loads(request.content)["text"]))
            assert len(text.encode("utf-16-le")) // 2 <= 4096
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
        with httpx.Client(transport=httpx.MockTransport(sent)) as client:
            notify(store, vault, alice, run_id, settings, {}, "complete", client)
        count = store.db.execute("SELECT COUNT(*) FROM notified_jobs").fetchone()[0]
        assert count == 3


def test_cli_dry_run_uses_profile_country(tmp_path, capsys):
    from job_radar.cli import main
    profile = tmp_path / "profile.yaml"
    profile.write_text("country: FR\n")
    assert main(["--profile", str(profile), "ingest", "--search", "S01", "--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result[0]["params"]["countries"] == "FR"


def test_account_wide_panels_and_connections_saved_credential_ux(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        account_html = client.get("/account").text
        assert account_html.count('class="panel wide-panel') == 5
        assert "<summary>Session limits</summary>" not in account_html
        assert "Trusted devices: 90-day maximum, 30-day inactivity limit." in account_html

        before_keys = client.get("/connections?section=keys").text
        before_notifications = client.get("/connections?section=notifications").text
        assert 'data-saved-credential="anthropic"' not in before_keys
        assert 'data-saved-credential="telegram"' not in before_notifications
        assert "Save securely" in before_keys

        with Store(db) as store:
            store.save_secret(alice, "anthropic", "sk-secret-anthropic-test", vault)
            store.save_secret(alice, "telegram", "123456:secret-telegram-token", vault)

        after_keys = client.get("/connections?section=keys").text
        after_notifications = client.get("/connections?section=notifications").text
        assert "sk-secret-anthropic-test" not in after_keys
        assert "123456:secret-telegram-token" not in after_keys
        assert "123456:secret-telegram-token" not in after_notifications
        assert 'data-saved-credential="anthropic"' in after_keys
        assert "API key saved (encrypted)" in after_keys
        assert "Check Anthropic key" in after_keys
        assert 'class="button danger" name="action" value="delete"' in after_keys
        assert "Remove key" in after_keys
        assert "<summary>Replace API key</summary>" in after_keys
        assert 'data-saved-credential="telegram"' in after_notifications
        assert "Bot token saved (encrypted)" in after_notifications
        assert "Check Telegram token" in after_notifications
        assert 'class="button danger" name="action" value="delete"' in after_notifications
        assert "Remove token" in after_notifications
        assert "<summary>Replace bot token</summary>" in after_notifications

