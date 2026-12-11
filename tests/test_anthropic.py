import asyncio
import json

import httpx2
import pytest

from job_radar.platform import anthropic_api, connections
from job_radar.platform.models import Settings
from job_radar.platform.evaluation import screening_key
from job_radar.platform.providers import TEXT_MODELS, token_cost
from job_radar.platform.security import Vault
from job_radar.platform.inbox import inbox
from job_radar.platform.store import Store
from anthropic_fakes import (API_KEY, SCREENING_COST, TEXT_COST, authorized, client, error, is_screening, message,
                             payload, reply, screening_answers)
from test_dashboard import platform, run_job


def kind(request):
    return "screening" if is_screening(request) else "text"


@pytest.mark.parametrize("screening", ["jev", "llm"])
def test_one_key_runs_screening_and_text_with_cache_and_isolated_usage(platform, screening):
    db, key, alice, bob = platform
    vault, requests = Vault(key), []
    def transport(request):
        requests.append(request)
        return reply(request)
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = screening
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert len(requests) == (2 if screening == "jev" else 1)
        job = inbox(store, alice)[0]
        assert not job["pending"] and job["ranking"]["match"] == 8
        assert store.spending(alice) == pytest.approx(SCREENING_COST + TEXT_COST if screening == "jev" else TEXT_COST)
        assert all(r[0].startswith("anthropic:claude-") for r in store.db.execute("SELECT provider FROM usage_ledger"))
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert len(requests) == (2 if screening == "jev" else 1)
        store.save_settings(bob, Settings.model_validate(settings.model_dump() | {'cv_context':store.settings(bob).cv_context}))
        assert run_job(store, vault, bob, http)[0] == "partial"
        assert len(requests) == (2 if screening == "jev" else 1)


def test_requests_use_structured_output_without_sdk_retries_or_tools(platform):
    db, key, alice, _ = platform
    vault, requests = Vault(key), []
    def transport(request):
        requests.append(request)
        return reply(request)
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "jev"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
    screen, text = (payload(r) for r in requests)
    for body in (screen, text):
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert not {"tools", "tool_choice", "thinking", "temperature", "stream"} & set(body)
        assert body["messages"][0]["role"] == "user" and isinstance(body["system"], str)
    assert screen["model"] == "claude-haiku-5-5" and screen["output_config"]["effort"] == "low"
    assert text["model"] == "claude-sonnet-5-5" and text["output_config"]["effort"] == "low"
    # Server-side refusal fallback exists only on the Sonnet and Opus routes.
    assert "fallbacks" not in screen and "anthropic-beta" not in requests[0].headers
    assert text["fallbacks"] == "default"
    assert anthropic_api.FALLBACK_BETA in requests[1].headers["anthropic-beta"]
    assert all("x-stainless-retry-count" not in r.headers or r.headers["x-stainless-retry-count"] == "0" for r in requests)


@pytest.mark.parametrize("model", list(TEXT_MODELS))
def test_supported_text_model_choices(platform, model):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store, client(reply) as http:
        settings = store.settings(alice)
        settings.screening, settings.ai_model = "llm", model
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert inbox(store, alice)[0]["assessment"]["model"] == model


def test_fallback_iterations_are_billed_per_attempt(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    usage = {"input_tokens": 1000, "output_tokens": 300, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "iterations": [{"model": "claude-sonnet-5-5", "input_tokens": 1000, "output_tokens": 20},
                            {"model": "claude-opus-5-5", "input_tokens": 1000, "output_tokens": 300}]}
    def transport(request):
        response = reply(request)
        body = json.loads(response.content)
        body["usage"] = usage
        return httpx2.Response(200, json=body)
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert store.spending(alice) == pytest.approx(token_cost("claude-sonnet-5-5", 1000, 20) + token_cost("claude-opus-5-5", 1000, 300))


@pytest.mark.parametrize("failure", ["timeout", "refusal", "max_tokens", "bad_json", "bad_envelope", "bad_usage", "invalid_schema"])
def test_failures_keep_work_pending_and_only_recover_confirmed_output_errors(platform, failure):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(request)
        if failure == "timeout": raise httpx2.ReadTimeout(API_KEY, request=request)
        if failure == "bad_json": return httpx2.Response(200, content=b"invalid")
        if failure == "bad_envelope": return httpx2.Response(200, json={"content": [None]})
        if failure == "bad_usage": return message({}, usage=[])
        if failure == "invalid_schema":
            return message({"findings": [{"criterion_id": "technical_fit", "confidence": API_KEY}]}, input_tokens=10, output_tokens=1)
        return message("{}", stop_reason="max_tokens" if failure == "max_tokens" else "refusal", input_tokens=10, output_tokens=1)
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        status, run = run_job(store, vault, alice, http)
        assert status == "partial" and len(calls) == (2 if failure in {"invalid_schema", "max_tokens"} else 1)
        assert inbox(store, alice)[0]["pending"]
        assert API_KEY not in store.db.execute("SELECT error FROM app_runs WHERE id=?", (run["id"],)).fetchone()[0]


@pytest.mark.parametrize(("response", "code"), [
    (lambda: error(401, "authentication_error"), "anthropic_invalid"),
    (lambda: error(402, "billing_error"), "anthropic_credit"),
    (lambda: error(403, "permission_error"), "anthropic_forbidden"),
    (lambda: error(429, "rate_limit_error", error_code="enforced_spend_limit_reached"), "anthropic_limit"),
    (lambda: error(529, "overloaded_error"), "anthropic_overloaded"),
    (lambda: error(500, "api_error"), "provider_error"),
])
def test_documented_errors_map_to_fixed_codes_without_retries(platform, response, code):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(request)
        return response()
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        status, run = run_job(store, vault, alice, http)
        row = store.db.execute("SELECT error,progress_json FROM app_runs WHERE id=?", (run["id"],)).fetchone()
        assert status in {"failed", "partial"} and len(calls) == 1
        assert "private-provider-error-text" not in row["error"]
        assert json.loads(row["progress_json"]).get("failure_code") in {code, "assessment_error"}
        diagnostic = json.loads(store.db.execute("SELECT diagnostics_json FROM usage_ledger").fetchone()[0])
        assert diagnostic["http_status"] == response().status_code
        assert "private-provider-error-text" not in json.dumps(diagnostic)


def test_model_changes_invalidate_cache_but_weight_changes_do_not():
    settings = Settings()
    original = settings.evaluation_config()
    settings.ai_model = "claude-opus-5-5"
    changed = settings.evaluation_config()
    assert changed != original
    settings.criteria[2].weight = 10
    assert settings.evaluation_config() == changed
    settings.ai_effort = "medium"
    assert settings.evaluation_config() != changed
    changed = settings.evaluation_config()
    settings.screening_model = "claude-sonnet-5-5"
    assert settings.evaluation_config() != changed


def test_unsupported_models_are_rejected():
    for field in ("ai_model", "screening_model", "search_generation_model"):
        with pytest.raises(ValueError, match="supported Claude model"):
            Settings.model_validate(Settings().model_dump() | {field: "claude-unknown"})
    with pytest.raises(ValueError, match="supported Claude model"):
        Settings.model_validate(Settings().model_dump() | {"screening_model": "claude-opus-5-5"})


def test_evidenced_preliminary_failure_receives_paid_verification(platform):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(kind(request))
        if not is_screening(request):
            return reply(request)
        data = screening_answers(request)
        data["answers"]["location"] = {"choice": "unmet", "confidence": .99}
        data["answers"]["location__evidence"] = {"choice": "p1", "confidence": .99}
        data["answers"]["technical_fit__evidence"] = {"choice": "p1", "confidence": .99}
        return message(data, model="claude-haiku-5-5")
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "jev"
        settings.auto_reject = False
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        job = inbox(store, alice)[0]
        assert job["ranking"]["status"] == "match" and job["ranking"]["match"] == 8.0 and not job["pending"]
        assert job['assessment']['provider'] == 'jev+anthropic'
        assert calls == ["screening", "text"]


def test_text_model_changes_reuse_screening_but_criterion_changes_do_not(platform):
    db, key, alice, bob = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(kind(request))
        return reply(request)
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        settings.screening = "jev"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert calls == ["screening", "text"]
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        original_key = screening_key(job, settings)
        settings.ai_model = "claude-opus-5-5"
        store.save_settings(alice, settings)
        assert screening_key(job, settings) == original_key
        assert run_job(store, vault, alice, http, refresh_scope="old_settings")[0] == "complete"
        assert calls.count("screening") == 1 and calls.count("text") == 2
        assert store.db.execute("SELECT count(*) FROM evaluations WHERE user_id=? AND json_extract(result_json,'$.stage')='screened'", (alice,)).fetchone()[0] == 1
        settings.reject_threshold = .99
        store.save_settings(alice, settings)
        assert screening_key(job, settings) == original_key
        assert run_job(store, vault, alice, http, refresh_scope="old_settings")[0] == "complete"
        assert calls.count("screening") == 1 and calls.count("text") == 3
        settings.criteria[2].instructions += " Prioritize distributed storage."
        store.save_settings(alice, settings)
        assert screening_key(job, settings) != original_key
        assert run_job(store, vault, alice, http, refresh_scope="old_settings")[0] == "complete"
        assert calls.count("screening") == 2
        store.save_settings(bob, Settings.model_validate(settings.model_dump() | {'cv_context':store.settings(bob).cv_context}))
        store.save_secret(bob, "anthropic", API_KEY, vault)
        assert run_job(store, vault, bob, http)[0] == "complete"
        assert calls.count("screening") == 3


def test_weak_screening_failure_is_verified_by_text_model(platform):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(kind(request))
        if not is_screening(request):
            return reply(request)
        data = screening_answers(request)
        data["answers"]["engineering_role"] = {"choice": "unmet", "confidence": .67}
        data["answers"]["engineering_role__evidence"] = {"choice": "p1", "confidence": .99}
        return message(data, model="claude-haiku-5-5")
    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice); settings.screening = "jev"
        store.save_settings(alice, settings)
        store.save_secret(alice, "anthropic", API_KEY, vault)
        assert run_job(store, vault, alice, http)[0] == "complete"
        job = inbox(store, alice)[0]
        assert job["criterion_values"]["engineering_role"] == "met"
        assert calls == ["screening", "text"]


def test_rules_failure_keeps_text_verification_independent_of_jev_threshold(platform):
    from job_radar.platform.evaluation import evaluation_key

    db, key, alice, _ = platform
    vault, calls = Vault(key), []

    def transport(request):
        calls.append(kind(request))
        return reply(request)

    with Store(db) as store, client(transport) as http:
        settings = store.settings(alice)
        assert settings.screening == "rules" and settings.summaries
        with store.db:
            store.db.execute("UPDATE jobs SET title='Principal Software Engineer'")
        store.save_secret(alice, "anthropic", API_KEY, vault)
        job = dict(store.db.execute("SELECT * FROM jobs").fetchone())
        original_key = evaluation_key(job, settings)
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert calls == ["text"]
        assert inbox(store, alice)[0]["criterion_values"]["engineering_role"] == "met"
        settings.reject_threshold = 1.0
        store.save_settings(alice, settings)
        assert evaluation_key(job, settings) == original_key
        assert run_job(store, vault, alice, http)[0] == "complete"
        assert calls == ["text"]  # Final result is reusable.


@pytest.mark.parametrize(("response", "status"), [
    (lambda r: httpx2.Response(200, json={"data": [], "has_more": False, "first_id": None, "last_id": None}), "valid"),
    (lambda r: error(401, "authentication_error"), "invalid"),
    (lambda r: error(403, "permission_error"), "blocked"),
    (lambda r: error(500, "api_error"), "unavailable"),
])
def test_key_check_lists_models_without_generation(response, status):
    seen = []
    def transport(request):
        seen.append(request)
        return response(request)
    result = asyncio.run(connections.check("anthropic", API_KEY, httpx2.MockTransport(transport)))
    assert result == {"status": status}
    assert len(seen) == 1 and seen[0].method == "GET" and seen[0].url.path == "/v1/models"
    assert authorized(seen[0])
    assert asyncio.run(connections.check("anthropic", "short", httpx2.MockTransport(transport))) == {"status": "invalid"}
