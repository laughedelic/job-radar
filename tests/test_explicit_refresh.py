"""Transparent evaluator updates, preserved stale results, and explicit refresh runs."""
import httpx
from fastapi.testclient import TestClient

from job_radar.platform import evaluation
from job_radar.platform.evaluation import evaluation_key, rule_assessment
from job_radar.platform.inbox import inbox
from job_radar.platform.models import Assessment, Finding
from job_radar.platform.notifications import select_notifications
from job_radar.platform.results import save_evaluation
from job_radar.platform.run_execution import estimate_work, execute_run
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import fake_text, platform, run_job, sign_in


def _approved_assessment(settings, summary="Strong backend match."):
    findings = []
    for c in settings.active_criteria():
        if c.kind == "requirement":
            findings.append(Finding(criterion_id=c.id, value="met", confidence=0.95, reason=f"{c.name} met."))
        elif c.kind == "rating":
            findings.append(Finding(criterion_id=c.id, value=8.5, confidence=0.9, reason=f"{c.name} strong."))
    return Assessment(
        findings=findings,
        summary=summary,
        position_summary=summary,
        fit_summary="Good alignment with backend profile.",
        provider="openrouter",
        model="test-model",
        stage="complete",
    )


def test_evaluator_version_bump_is_transparent_to_users_digests_and_queue(platform, monkeypatch):
    db, key, alice, _ = platform
    vault = Vault(key)
    calls = []
    with Store(db) as store:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        job = dict(store.db.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        save_evaluation(store, alice, job, evaluation_key(job, settings), _approved_assessment(settings, "Evaluated on 4.4."), settings)

    monkeypatch.setattr(evaluation, "EVALUATOR_VERSION", "4.6.0")
    with Store(db) as store, httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or fake_text(req))) as client:
        store.save_secret(alice, "openrouter", "fake-key", vault)
        item = inbox(store, alice)[0]
        assert not item["stale"] and not item["old_settings"] and not item["posting_updated"] and not item["pending"]
        assert item["assessment"]["position_summary"] == "Evaluated on 4.4."
        assert item["ranking"]["status"] == "match"
        assert len(select_notifications(store, alice, store.settings(alice))) == 1
        assert estimate_work(store, alice, store.settings(alice))["pending"] == 0
        assert estimate_work(store, alice, store.settings(alice), refresh_scope="old_settings")["pending"] == 0
        assert estimate_work(store, alice, store.settings(alice), refresh_scope="posting_updated")["pending"] == 0
        assert run_job(store, vault, alice, client)[0] == "complete"
        assert calls == []

    with TestClient(create_app(db, key)) as web:
        sign_in(web)
        inbox_html = web.get("/?view=match").text
        assert "Evaluated on 4.4." in inbox_html
        assert "Evaluated with old settings" not in inbox_html
        assert "Posting has updates" not in inbox_html
        detail_html = web.get("/jobs/1").text
        assert "Evaluated with old settings" not in detail_html
        assert "Posting has updates" not in detail_html


def test_old_settings_preserves_results_blocks_digests_and_refreshes_only_explicitly(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    calls = []
    with Store(db) as store:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "openrouter", "fake-key", vault)
        job = dict(store.db.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        save_evaluation(store, alice, job, evaluation_key(job, settings), _approved_assessment(settings, "Original summary."), settings)

    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        # Semantic settings edit via Preferences shows post-save bridge to /runs.
        saved = web.post("/preferences/target-role", data={"csrf": csrf, "target_roles": "Staff Platform Engineer"})
        assert saved.status_code == 200
        assert "evaluated with old settings" in saved.text
        assert 'href="/runs"' in saved.text

        # Job stays in Selected for you by AI with previous values and label.
        match_html = web.get("/?view=match").text
        assert "Original summary." in match_html
        assert "Evaluated with old settings" in match_html
        assert "Needs refresh" not in match_html

        # Detail page keeps previous summary, shows warning and explicit button.
        detail_html = web.get("/jobs/1").text
        assert "Original summary." in detail_html
        assert "Evaluated with old settings." in detail_html
        assert "Evaluate with current settings" in detail_html

        # Runs page exposes explicit refresh button without queuing routine pending work.
        runs_html = web.get("/runs").text
        assert "Re-evaluate jobs with old settings (1)" in runs_html
        assert 'name="refresh_scope" value="old_settings"' in runs_html

    with Store(db) as store, httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or fake_text(req))) as client:
        current = store.settings(alice)
        assert select_notifications(store, alice, current) == []
        assert estimate_work(store, alice, current)["pending"] == 0
        assert estimate_work(store, alice, current, refresh_scope="old_settings")["pending"] == 1
        # Routine run does not spend credits on old-settings jobs.
        assert run_job(store, vault, alice, client)[0] == "complete"
        assert len(calls) == 0
        assert inbox(store, alice)[0]["old_settings"]
        # Explicit refresh run re-evaluates and clears stale state.
        assert run_job(store, vault, alice, client, refresh_scope="old_settings")[0] == "complete"
        assert len(calls) == 1
        refreshed = inbox(store, alice)[0]
        assert not refreshed["stale"] and not refreshed["old_settings"] and not refreshed["pending"]


def test_posting_updates_label_and_re_evaluate_new_version_flow(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    calls = []
    with Store(db) as store:
        settings = store.settings(alice)
        settings.screening = "llm"
        store.save_settings(alice, settings)
        store.save_secret(alice, "openrouter", "fake-key", vault)
        job = dict(store.db.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        save_evaluation(store, alice, job, evaluation_key(job, settings), _approved_assessment(settings, "Before edit."), settings)
        with store.transaction():
            store.db.execute("UPDATE jobs SET content_hash=?,description=? WHERE id=1", ("new-posting-hash", job["description"] + "\nUpdated salary."))

    with TestClient(create_app(db, key)) as web:
        csrf = sign_in(web)
        match_html = web.get("/?view=match").text
        assert "Before edit." in match_html
        assert "Posting has updates" in match_html
        assert "Evaluated with old settings" not in match_html

        detail_html = web.get("/jobs/1").text
        assert "Before edit." in detail_html
        assert "Posting has updates." in detail_html
        assert "Re-evaluate new version" in detail_html

        runs_html = web.get("/runs").text
        assert "Re-evaluate new version (1)" in runs_html
        assert 'name="refresh_scope" value="posting_updated"' in runs_html

        # Invalid refresh_scope or combining with job_id is rejected.
        assert web.post("/runs", data={"csrf": csrf, "mode": "evaluate", "refresh_scope": "invalid"}).status_code == 400
        assert web.post("/runs", data={"csrf": csrf, "mode": "evaluate", "job_id": "1", "refresh_scope": "posting_updated"}).status_code == 400
        assert web.post("/runs", data={"csrf": csrf, "mode": "pipeline", "refresh_scope": "posting_updated"}).status_code == 400

    with Store(db) as store, httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or fake_text(req))) as client:
        current = store.settings(alice)
        assert select_notifications(store, alice, current) == []
        assert run_job(store, vault, alice, client)[0] == "complete" and len(calls) == 0
        assert run_job(store, vault, alice, client, refresh_scope="posting_updated")[0] == "complete" and len(calls) == 1
        refreshed = inbox(store, alice)[0]
        assert not refreshed["stale"] and not refreshed["posting_updated"] and not refreshed["pending"]


def test_screened_only_stays_pending_and_decided_jobs_skip_batch_refresh(platform):
    db, key, alice, _ = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice)
        job = dict(store.db.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        screened = rule_assessment(job, settings).model_copy(update={"stage": "screened"})
        save_evaluation(store, alice, job, "screen-only-key", screened, settings)
        item = inbox(store, alice)[0]
        assert item["pending"] and not item["stale"] and not item["old_settings"] and not item["posting_updated"]

        # Replace with a completed evaluation, then change settings AND mark job Want to Apply.
        save_evaluation(store, alice, job, evaluation_key(job, settings), _approved_assessment(settings), settings)
        settings.filtering_notes = "Updated focus"
        store.save_settings(alice, settings)
        with store.transaction():
            store.db.execute("INSERT INTO user_jobs (user_id,job_id,state,updated_at) VALUES (?,?,?,?)", (alice, 1, "want_to_apply", "2026-11-22T00:00:00+00:00"))
        assert estimate_work(store, alice, settings, refresh_scope="old_settings")["pending"] == 0
        run_id = store.enqueue(alice, "evaluate", refresh_scope="old_settings")
        assert execute_run(store, vault, store.claim()) == "complete"
        assert not store.db.execute("SELECT 1 FROM usage_ledger").fetchone()
        run_row = store.db.execute("SELECT progress_json FROM app_runs WHERE id=?", (run_id,)).fetchone()
        assert '"evaluated": 0' in run_row[0] and '"deferred": 1' in run_row[0]


def test_completed_assessments_tagged_outside_destinations_still_reach_digests(platform):
    db, _, alice, _ = platform
    with Store(db) as store:
        store.db.execute("UPDATE jobs SET countries='[\"us\"]', regions='[\"north_america\"]' WHERE id=1")
        store.db.commit()
        settings = store.settings(alice)
        assert settings.location_prefilter
        job = dict(store.db.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        save_evaluation(store, alice, job, evaluation_key(job, settings), _approved_assessment(settings, "Assessed before the filter."), settings)
        item = inbox(store, alice)[0]
        assert item["queue"]["deferred"] == "outside_destinations" and item["ranking"]["status"] == "match"
        assert len(select_notifications(store, alice, settings)) == 1
