"""Paid requests are mocked; only confirmed output failures permit one final recovery."""
import json

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from job_radar.ingestion.normalize import normalize
from job_radar.models import WireJob
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import execute_run
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in
from anthropic_fakes import client as fake_client, content, error, is_screening, kind, message, reply, replace_content


def prepare(store, vault, user, payload, count=3, screening="llm"):
    for i in range(2, count+1):
        item = payload | {"public_slug": f"isolation-case-{i}", "title": f"Senior Backend Engineer {i}"}
        job_id,_ = store.upsert(normalize(WireJob.model_validate(item), item), "S01")
        store.db.execute("INSERT INTO user_discoveries VALUES (?,?,'fixture')",(user,job_id))
    store.db.commit()
    settings = store.settings(user).model_copy(update={"screening": screening, "max_jobs": count})
    store.save_settings(user, settings)
    store.save_secret(user, "anthropic", "fake-anthropic-only-key", vault)
    return settings


def perform(store, vault, user, client, telegram_client=None):
    run_id = store.enqueue(user, "evaluate")
    status = execute_run(store, vault, store.claim(), client=client, telegram_client=telegram_client)
    run = dict(store.db.execute("SELECT * FROM app_runs WHERE id=?", (run_id,)).fetchone())
    return status, run, json.loads(run["progress_json"]), store.run_results(user, run_id)


def malformed(request, failure):
    response = reply(request)
    if failure == "jev":
        return replace_content(response, {"answers": {}})
    if failure == "json":
        return replace_content(response, "<script>fake-anthropic-only-key</script>")
    if failure == "schema":
        return replace_content(response, '{"findings":true}')
    if failure == "duplicate":
        answer = content(response)
        answer["findings"].append(answer["findings"][0])
        return replace_content(response, answer)
    if failure == "length":
        return replace_content(response, content(response), stop_reason="max_tokens")
    if failure == "refusal":
        return replace_content(response, "", stop_reason="refusal")
    raise AssertionError(failure)


def with_usage(response, usage):
    body = json.loads(response.content)
    body["usage"] = usage
    return httpx2.Response(200, json=body)


@pytest.mark.parametrize("failure", ["json", "schema", "duplicate", "length", "refusal", "jev"])
def test_bad_job_does_not_block_next_jobs_and_preserves_charge_and_private_error(platform, payload, failure):
    db, key, alice, bob = platform
    vault, calls = Vault(key), []
    failed_job = [None]
    def transport(request):
        body = json.loads(request.content)
        state = json.loads(body["messages"][-1]["content"])["state"]
        title = json.loads(state["passages"]["p0"])["title"]
        calls.append((title, request.url.path))
        if len(calls) == 1 or title == failed_job[0]:
            failed_job[0] = title
            return malformed(request, failure)
        return reply(request)
    with Store(db) as store, fake_client(transport) as client:
        prepare(store, vault, alice, payload, screening="jev" if failure == "jev" else "llm")
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and progress["evaluated"] == 2 and progress["failed"] == 1 and progress["pending"] == 1
        failed = next(j for j in results if j["title"] == failed_job[0])
        assert failed["pending"] and failed["error"]
        assert sum(title == failed_job[0] for title, _ in calls) == (1 if failure in {"refusal", "jev"} else 2)
        assert all(not j["pending"] for j in results if j is not failed)
        assert "fake-anthropic-only-key" not in json.dumps(results) + run["error"]
        assert store.db.execute("SELECT charged_usd FROM usage_ledger ORDER BY id LIMIT 1").fetchone()[0] > 0
        assert store.run_results(bob, run["id"]) == []
        failed_id, run_id = failed["id"], run["id"]
    with Store(db) as store:
        assert next(j for j in store.run_results(alice, run_id) if j["id"] == failed_id)["error"]
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        page = client.get(f"/runs/{run_id}")
        assert page.status_code == 200 and "Assessment incomplete in this run:" in page.text
        assert "fake-anthropic-only-key" not in page.text


@pytest.mark.parametrize("failure", [401, 402, 403, 404, 422, 429, 500, 502, 503, 529, "timeout", "envelope", "paid_envelope"])
def test_account_route_or_service_failure_stops_before_next_job(platform, payload, failure):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx2.ReadTimeout("fake-anthropic-only-key", request=request)
        if failure in {"envelope", "paid_envelope"}:
            body = {"type": "message", "content": "fake-anthropic-only-key"}
            if failure == "paid_envelope":
                body["usage"] = {"input_tokens": 50, "output_tokens": 10}
            return httpx2.Response(200, json=body)
        return httpx2.Response(failure, text="fake-anthropic-only-key")
    with Store(db) as store, fake_client(transport) as client:
        prepare(store, vault, alice, payload)
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 1
        assert progress["failed"] == 1 and progress["pending"] == 3 and progress["evaluated"] == 0
        assert all(j["pending"] for j in results)
        assert "fake-anthropic-only-key" not in json.dumps(results) + run["error"]
        ledger = store.db.execute("SELECT * FROM usage_ledger").fetchone()
        if failure == "paid_envelope":
            assert ledger["charged_usd"] == pytest.approx(.0002) and ledger["status"] == "complete"
        elif failure in {401, 402, 403, 404, 422, 429, 529}:
            # Rejected before generation: Anthropic does not bill these.
            assert ledger["charged_usd"] == 0 and ledger["status"] == "rejected"
        else:
            assert ledger["charged_usd"] is None and ledger["reserved_usd"] > 0


def test_three_consecutive_invalid_results_stop_spending_on_a_broken_route(platform, payload):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return malformed(request, "schema")
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=5)
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 3
        assert progress["failed"] == 3 and progress["pending"] == 5
        assert "three consecutive" in run["error"]
        assert sum("error" in j for j in results) == 3


def test_single_job_http_400_is_isolated_while_three_consecutive_400s_stop_batch(platform, payload):
    db, key, alice, _ = platform
    vault = Vault(key)
    calls = []
    def one_bad(request):
        calls.append(request)
        if len(calls) == 1:
            return error(400, "invalid_request_error")
        return reply(request)
    with Store(db) as store, fake_client(one_bad) as client:
        prepare(store, vault, alice, payload, count=3)
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 3
        assert progress["failed"] == 1 and progress["evaluated"] == 2
        assert "private-provider-error-text" not in run["error"]
    calls.clear()
    with Store(db) as store, fake_client(lambda req: calls.append(req) or httpx2.Response(400, text="bad")) as client:
        for i in range(4, 8):
            item = payload | {"public_slug": f"bad-400-{i}", "title": f"Bad 400 {i}"}
            job_id, _ = store.upsert(normalize(WireJob.model_validate(item), item), "S01")
            store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,?,'fixture')", (alice, job_id))
        store.db.commit()
        status, run, progress, _ = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 3 and progress["failed"] == 3
        assert "three consecutive" in run["error"]


def test_a_success_resets_the_consecutive_failure_guard(platform, payload):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return reply(request) if len(calls) == 3 else malformed(request, "schema")
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=5)
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 6
        assert progress["failed"] == 4 and progress["evaluated"] == 1 and progress["pending"] == 4
        assert "three consecutive" in run["error"]
        assert progress["stop_reason"] == "assessment_circuit"


def test_luna_failure_keeps_jev_and_a_later_explicit_run_reuses_it(platform, payload):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(kind(request))
        if len(calls) in {2,5}:
            return malformed(request, "schema")
        return reply(request)
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=2, screening="jev")
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and progress["evaluated"] == 1 and len(calls) == 5
        pending = next(j for j in results if j["pending"])
        assert pending["assessment"]["provider"] == "jev" and pending["assessment"]["stage"] == "screened"
        store.enqueue(alice, "evaluate", pending["id"])
        assert execute_run(store, vault, store.claim(), client=client) == "complete"
        assert len(calls)==5  # An ordinary single-job run cannot bypass the retry guard.
        store.enqueue(alice, "evaluate", pending["id"],retry_ai=True)
        assert execute_run(store, vault, store.claim(), client=client) == "complete"
        assert len(calls) == 6 and calls[-1] == "text"


def test_budget_still_stops_new_calls_after_an_individual_failure(platform, payload):
    db, key, alice, _ = platform
    calls = []
    with Store(db) as store:
        vault = Vault(key)
        prepare(store, vault, alice, payload)
        def transport(request):
            calls.append(request)
            # A user lowering a limit must apply before the next reservation.
            settings = store.settings(alice)
            settings.run_budget = 0
            store.save_settings(alice, settings)
            return malformed(request, "schema")
        with fake_client(transport) as client:
            status, run, progress, _ = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 1 and progress["failed"] == 1
        assert "budget reached" in run["error"]


def test_optional_null_error_fields_do_not_reject_successful_responses(platform, payload):
    db, key, alice, _ = platform
    def transport(request):
        data = json.loads(reply(request).content)
        data.update(container=None, context_management=None, stop_details=None)
        data["content"][0]["citations"] = None
        return httpx2.Response(200, json=data)
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=2)
        status, _, progress, _ = perform(store, vault, alice, client)
        assert status == "complete" and progress["evaluated"] == 2 and progress["failed"] == 0


def test_oversized_job_is_skipped_before_billing_and_next_job_proceeds(platform, payload):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return reply(request)
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=2)
        with store.db:
            store.db.execute("UPDATE jobs SET description=? WHERE id=2", ("🛰"*48000,))
        status, _, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 1 and progress["evaluated"] == 1
        assert progress["failed"] == 1 and progress["pending"] == 1
        assert "context is too large" in next(j for j in results if j["id"] == 2)["error"]
        assert store.db.execute("SELECT count(*) FROM usage_ledger").fetchone()[0] == 1


def test_cancellation_after_bad_job_prevents_next_paid_request(platform, payload):
    db, key, alice, _ = platform
    calls = []
    with Store(db) as store:
        vault = Vault(key)
        prepare(store, vault, alice, payload)
        def transport(request):
            calls.append(request)
            with store.db:
                store.db.execute("UPDATE app_runs SET status='cancel_requested' WHERE status='running'")
            return malformed(request, "schema")
        with fake_client(transport) as client:
            status, _, progress, _ = perform(store, vault, alice, client)
        assert status == "cancelled" and len(calls) == 1
        assert progress["failed"] == 1 and progress["pending"] == 3


def test_partial_batch_still_sends_completion_digest_with_failed_count(platform, payload):
    db, key, alice, _ = platform
    calls, sent = [], []
    def provider(request):
        calls.append(request)
        return malformed(request, "schema") if len(calls) in {1,4} else reply(request)
    def telegram(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
    with Store(db) as store, fake_client(provider) as client, httpx.Client(transport=httpx.MockTransport(telegram)) as delivery:
        vault = Vault(key)
        settings = prepare(store, vault, alice, payload)
        settings.telegram_enabled, settings.notify_quiet, settings.telegram_chat = True, True, "123"
        store.save_settings(alice, settings)
        store.save_secret(alice, "telegram", "fake-telegram-only", vault)
        status, _, progress, _ = perform(store, vault, alice, client, delivery)
        assert status == "partial" and progress["evaluated"] == 2 and progress["failed"] == 1
        assert len(sent) == 1 and "completed with assessment issues" in sent[0]["text"] and "Action needed" in sent[0]["text"]
        assert store.db.execute("SELECT status FROM deliveries").fetchone()[0] == "sent"


@pytest.mark.parametrize("body,screening", [
    ({}, "llm"), ({"content": None}, "llm"), ({"content": "text"}, "llm"),
    ({"content": [None]}, "llm"), ({"content": [{}]}, "llm"),
    ({"content": [{"type": "text", "text": "{}"}]}, "llm"),
    ({"content": [{"type": "text", "text": "{}"}], "stop_reason": "unexpected"}, "llm"),
    ({}, "jev"), ({"content": []}, "jev"),
])
def test_unusable_provider_envelope_stops_the_batch_immediately(platform, payload, body, screening):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return httpx2.Response(200, json=body)
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, screening=screening)
        status, run, progress, _ = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 1 and progress["failed"] == 1
        assert progress["evaluated"] == 0 and progress["pending"] == 3
        assert "unusable response envelope" in run["error"]
        assert store.db.execute("SELECT charged_usd,status FROM usage_ledger").fetchone()[0] is None


@pytest.mark.parametrize("usage", [
    {}, {"input_tokens": 100}, {"output_tokens": 5}, {"input_tokens": True, "output_tokens": -1},
    {"input_tokens": "100", "output_tokens": 5}, {"input_tokens": 2**63, "output_tokens": 5},
    {"input_tokens": 10**400, "output_tokens": 5}, [],
])
def test_unusable_token_counters_keep_the_reservation_without_rejecting_a_valid_answer(platform, payload, usage):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return with_usage(reply(request), usage)
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload, count=1)
        status, _, progress, _ = perform(store, vault, alice, client)
        assert len(calls) == 1 and status == "complete"
        ledger = store.db.execute("SELECT * FROM usage_ledger").fetchone()
        assert ledger["charged_usd"] is None and ledger["status"] == "usage_unknown"
        assert (ledger["input_tokens"], ledger["output_tokens"]) == (None, None)
        assert store.spending(alice) == ledger["reserved_usd"] > 0


@pytest.mark.parametrize("output_tokens", [10**6, 2**62])
def test_large_reported_usage_enforces_budget_before_next_job(platform, payload, output_tokens):
    db, key, alice, _ = platform
    calls = []
    def transport(request):
        calls.append(request)
        return with_usage(malformed(request, "schema"), {"input_tokens": 100, "output_tokens": output_tokens})
    with Store(db) as store, fake_client(transport) as client:
        vault = Vault(key)
        prepare(store, vault, alice, payload)
        status, run, progress, _ = perform(store, vault, alice, client)
        assert status == "partial" and len(calls) == 1 and progress["pending"] == 3
        assert "budget reached" in run["error"]
        assert store.spending(alice) == pytest.approx((100 * 2 + output_tokens * 10) / 1_000_000)


@pytest.mark.parametrize("failure", [401, 402, 503, 529, "timeout"])
def test_default_jev_systemic_failure_stops_before_next_job(platform, payload, failure):
    db, key, alice, _ = platform
    vault, calls = Vault(key), []
    def transport(request):
        calls.append(kind(request))
        if failure == "timeout":
            raise httpx2.ReadTimeout("fake-anthropic-only-key", request=request)
        return httpx2.Response(failure, text="fake-anthropic-only-key")
    with Store(db) as store, fake_client(transport) as client:
        prepare(store, vault, alice, payload, screening="jev")
        status, run, progress, results = perform(store, vault, alice, client)
        assert status == "partial" and calls == ["screening"]
        assert progress["failed"] == 1 and progress["pending"] == 3 and progress["evaluated"] == 0
        assert "fake-anthropic-only-key" not in json.dumps(results) + run["error"]
