"""Opt-in browser check: RUN_BROWSER=1 uv run pytest -q -m browser."""
from browser_helpers import submit_native, open_navigation_group, reveal_navigation
import os
from contextlib import contextmanager
import socket
import threading
import time

import pytest
import uvicorn

from job_radar.web.app import create_app
from test_dashboard import platform
from test_cv_profiles import docx_bytes, parser


@contextmanager
def dashboard_server(platform, app=None):
    db, key, *_ = platform
    app = app if app is not None else create_app(db, key)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(.025)
        assert server.started
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


@pytest.mark.browser
@pytest.mark.skipif(os.getenv("RUN_BROWSER") != "1", reason="Explicit browser smoke test")
def test_dashboard_browser_flow(browser_factory, browser_artifacts, platform,parser):
    from playwright.sync_api import expect

    directory = browser_artifacts
    directory.mkdir(exist_ok=True)
    with dashboard_server(platform) as origin:
        browser = browser_factory("chromium")
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin)
        page.get_by_label("Email address").fill("alice@example.test")
        page.get_by_label("Password", exact=True).fill("a-long-test-password-only")
        submit_native(page, page.get_by_role("button", name="Sign in"))
        page.screenshot(path=str(directory / "after-login.png"), full_page=True)
        expect(page).to_have_url(origin + "/overview")
        expect(page.get_by_role("heading", name="Your overview.", exact=True)).to_be_visible()
        reveal_navigation(page, "/").click()
        page.get_by_role("heading", name="Inbox").wait_for()
        page.screenshot(path=str(directory / "inbox-desktop.png"), full_page=True)
        reveal_navigation(page, "/preferences").click()
        page.locator('[name="cv_file"]').set_input_files({'name':'cv.docx','mimeType':'application/octet-stream','buffer':docx_bytes()})
        page.wait_for_url(origin+'/preferences/cv?saved=1')
        page.locator('.profile-tabs a[href="/preferences/target-role"]').click()
        page.get_by_label("Roles & work you want", exact=True).fill("Build backend and platform services")
        page.get_by_role("button", name="Save profile", exact=True).click()
        reveal_navigation(page, "/preferences/products").click()
        page.get_by_label("Product anti-interests", exact=True).fill("Gambling and advertising technology")
        page.get_by_role("button", name="Save preferences", exact=True).click()
        reveal_navigation(page, "/weights").click()
        page.get_by_label("Weight for Technical fit").fill("3")
        page.get_by_role("button", name="Save weights").click()
        page.wait_for_load_state("networkidle")
        expect(page.get_by_text("Changes saved.", exact=True)).to_be_visible()
        assert not page.locator(".error-panel").count(), page.locator(".error-panel").inner_text()
        reveal_navigation(page, "/preferences/products").click()
        assert page.get_by_label("Product anti-interests", exact=True).input_value() == "Gambling and advertising technology"
        reveal_navigation(page, "/connections").click()
        expect(page).to_have_url(origin + "/connections")
        expect(page.get_by_role("heading", name="Anthropic", exact=True)).to_be_visible()
        page.locator("section").filter(has=page.get_by_role("heading", name="Anthropic", exact=True)).get_by_label("API key", exact=True).fill("browser-anthropic-fake-key")
        page.locator("section").filter(has=page.get_by_role("heading", name="Anthropic", exact=True)).get_by_role("button", name="Save securely").click()
        page.goto(origin + '/budget')
        expect(page.get_by_label('Run limit, USD')).to_be_visible()
        page.goto(origin + '/evaluation?section=ai')
        page.get_by_label("Text model", exact=True).select_option("claude-opus-5-5")
        page.locator('select[name="screening"]').select_option("llm")
        page.get_by_role('button', name='Save AI evaluation', exact=True).click()
        expect(page.locator('select[name="ai_model"] option')).to_have_count(3)
        assert page.get_by_label("Text model", exact=True).input_value() == "claude-opus-5-5"
        page.goto(origin + '/preferences/search')
        page.get_by_label("Fresh posting window, days", exact=True).fill("7")
        page.get_by_label("Posting age limit, days", exact=True).fill("90")
        page.get_by_role('button', name='Save preferences', exact=True).click()
        expect(page.get_by_text('Changes saved.', exact=True)).to_be_visible()
        assert page.get_by_label("Posting age limit, days", exact=True).input_value() == "90"
        page.goto(origin + '/evaluation')
        page.get_by_label("Evaluation share for older Inbox jobs, %", exact=True).fill("30")
        expect(page.get_by_text('Reserves this share of evaluation slots',exact=False)).to_be_visible()
        page.get_by_role('button', name='Save collection & queue', exact=True).click()
        expect(page.get_by_text('Posting age limit: 90 days', exact=False)).to_be_visible()
        from job_radar.platform.security import Vault
        from job_radar.platform.store import Store
        with Store(platform[0]) as store:
            store.save_secret(platform[2], "telegram", "123456:" + ("t" * 35), Vault(platform[1]))
        page.goto(origin + '/connections?section=telegram')
        page.get_by_label('Keep website only', exact=True).uncheck()
        page.get_by_text('Advanced setup', exact=True).click()
        page.get_by_text('Advanced: group destination or manual IDs', exact=True).click()
        page.get_by_label("Enable /run, /track, /links, /history, /settings and /help", exact=True).check()
        page.get_by_label("Update destination or private controller IDs", exact=True).check()
        page.get_by_label("Private controller ID (optional)", exact=True).fill("123456")
        page.get_by_role('button', name='Save Telegram preferences', exact=True).click()
        page.get_by_text('Advanced setup', exact=True).click()
        page.get_by_text('Advanced: group destination or manual IDs', exact=True).click()
        assert page.get_by_label("Allow bot commands", exact=True).is_checked()
        assert page.get_by_label("Private controller ID (optional)", exact=True).input_value() == "123456"
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.set_viewport_size({"width": 1440, "height": 1000})
        assert "browser-anthropic-fake-key" not in page.content()
        reveal_navigation(page, "/").click()
        page.get_by_role("link", name="Senior Backend Engineer", exact=True).click()
        page.get_by_label("Private notes").fill("Ask about team ownership")
        page.get_by_label("Private notes").blur()
        page.wait_for_load_state("networkidle")
        page.locator(".application-actions").get_by_role("button", name="Want to apply", exact=True).click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_label("Private notes").input_value() == "Ask about team ownership"
        page.screenshot(path=str(directory / "job-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        reveal_navigation(page, "/").click()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(directory / "inbox-mobile.png"), full_page=True)
        assert not errors, errors

@pytest.mark.browser
@pytest.mark.skipif(os.getenv("RUN_BROWSER") != "1", reason="Explicit browser smoke test")
@pytest.mark.parametrize("width", [375, 768, 1440])
def test_dashboard_responsive_surfaces(browser_factory, browser_artifacts, platform, payload, width):
    """Exercise real pages with mixed evidence states, local assets and mobile access."""
    from copy import deepcopy
    from playwright.sync_api import expect
    from job_radar.ingestion.normalize import normalize
    from job_radar.models import WireJob
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import record_result, save_evaluation
    from job_radar.platform.store import Store

    db, _, alice, _ = platform
    with Store(db) as store:
        for index, (company, title) in enumerate([
            ("Northstar", "Staff Platform Engineer"),
            ("Atlas", "Senior Distributed Systems Engineer"),
            ("Orbit", "Senior Product Engineer"),
            ("Fieldwork", "Tech Lead, Data Infrastructure"),
            ("Example Company With A Deliberately Long Name", "Senior Software Engineer, Reliability and Distributed Database Infrastructure"),
        ], start=1):
            raw = deepcopy(payload)
            raw.update(public_slug=f"browser-fixture-{index}", title=title, company=company)
            store.upsert(normalize(WireJob.model_validate(raw), raw), "S01")
        store.db.commit()
        settings = store.settings(alice)
        for index, raw in enumerate(store.db.execute("SELECT * FROM jobs ORDER BY id").fetchall()):
            if index == 0:
                continue  # Keep an unevaluated job alongside numeric ratings.
            job = dict(raw)
            rating = [9.1, 6.3, 3.8, None, 8.4][index - 1]
            findings = [Finding(criterion_id=c.id, value=("met" if c.kind == "requirement" else rating if c.kind == "rating" else c.options[0]), confidence=.9, reason="Synthetic browser fixture.") for c in settings.criteria]
            assessment = Assessment(provider="browser fixture", model="synthetic", findings=findings,
                                    summary="Own backend services and platform reliability. Review scope, growth opportunities and the supporting evidence.")
            save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)
        run_id = store.enqueue(alice, "evaluate")
        for raw in store.db.execute("SELECT * FROM jobs").fetchall():
            job = dict(raw)
            result = Assessment(findings=[Finding(criterion_id=c.id, value="met" if c.kind == "requirement" else 8 if c.kind == "rating" else c.options[0]) for c in settings.criteria],
                                summary="Own backend services and distributed systems.\n\nThis complete summary remains readable in the run snapshot, alongside ratings and source evidence.")
            record_result(store, alice, run_id, job, result, settings)
        with store.db:
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?", (run_id,))
            ledger = store.db.execute("INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,charged_usd,status,created_at) VALUES (?,?,'anthropic:claude-sonnet-5-5',.04,.009,'complete','2026-11-10')", (alice,run_id)).lastrowid
        store.provider_diagnostic(alice,run_id,ledger,{'scope':'text','code':'answer_json','http_status':200,
            'response_id':'msg_'+'A'*24,'finish':'end_turn','content_chars':47})

    directory = browser_artifacts
    directory.mkdir(exist_ok=True)
    with dashboard_server(platform) as origin:
        browser = browser_factory("chromium")
        page = browser.new_page(viewport={"width": width, "height": 1000})
        errors, external = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: external.append(request.url) if not request.url.startswith(origin) else None)
        page.goto(origin)
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.fonts.check('13px \"JetBrains Mono\"')")
        page.screenshot(path=str(directory / f"login-{width}.png"), full_page=True)
        page.get_by_label("Email address").fill("alice@example.test")
        page.get_by_label("Password", exact=True).fill("a-long-test-password-only")
        submit_native(page, page.get_by_role("button", name="Sign in"))
        expect(page).to_have_url(origin + "/overview")
        reveal_navigation(page, "/").click()
        expect(page.locator(".job-card")).to_have_count(6)
        for tone in ("positive", "notice", "negative", "neutral"):
            assert page.locator(f".match-number.score.tone-{tone}").count() > 0
        assert page.locator(".icon").first.evaluate("e => getComputedStyle(e).stroke") != "none"
        page.screenshot(path=str(directory / f"populated-inbox-{width}.png"), full_page=True)
        for path in ("/", "/jobs/1", "/preferences", "/criteria", "/connections", "/runs", f"/runs/{run_id}", "/account"):
            response = page.goto(origin + path, wait_until="networkidle")
            assert response.status == 200
            overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
            if overflow:
                page.screenshot(path=str(directory / f"overflow-{width}.png"), full_page=True)
            assert not overflow, (width, path, page.evaluate("Array.from(document.querySelectorAll('main *')).filter(e => e.getBoundingClientRect().right > innerWidth + 1).map(e => ({tag:e.tagName, cls:e.className, width:e.getBoundingClientRect().width})).slice(0,20)"))
            open_navigation_group(page, 'settings')
            assert page.get_by_role("button", name="Sign out", exact=True).is_visible()
            menu = page.locator('[data-menu]')
            if menu.is_visible() and menu.get_attribute('aria-expanded') == 'true':
                menu.click()
            assert page.locator(".window-bar").count() == 0
            if path == "/runs":
                assert page.get_by_role("heading", name="AI usage history", exact=True).count() == 1
            if path in ("/jobs/1", "/connections", "/runs"):
                page.screenshot(path=str(directory / f"{path.strip('/').replace('/', '-')}-{width}.png"), full_page=True)
            if path == f"/runs/{run_id}":
                assert page.locator('.run-result').count() == 6
                page.locator('[data-technical-details] > summary').click()
                page.get_by_text('Job evaluation · Answer was not a JSON object', exact=True).click()
                assert page.get_by_text('Provider reference:', exact=False).is_visible()
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                assert "This complete summary remains readable" in page.locator('.run-summary').first.inner_text()
                page.screenshot(path=str(directory / f"run-results-{width}.png"), full_page=True)
        # Account navigation and logout must work even on a narrow screen and error page.
        reveal_navigation(page, "/account").click()
        expect(page).to_have_url(origin + "/account")
        page.goto(origin + "/jobs/999999")
        assert page.locator(".error-panel").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        open_navigation_group(page, 'settings')
        page.get_by_role("button", name="Sign out", exact=True).click()
        expect(page).to_have_url(origin + "/login")
        page.goto(origin + "/register")
        assert page.get_by_role("button", name="Send verification link").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.goto(origin)
        page.keyboard.press("Tab")
        assert page.get_by_role("link", name="Skip to content").evaluate("e => e === document.activeElement")
        assert not errors, errors
        assert not external, external

@pytest.mark.browser
@pytest.mark.skipif(os.getenv('RUN_BROWSER') != '1', reason='Opt-in local browser check')
@pytest.mark.parametrize('width', [375, 1440])
def test_application_status_tracking_and_private_feedback(browser_factory, browser_artifacts, platform, width):
    with dashboard_server(platform) as origin:
        browser = browser_factory("chromium")
        page = browser.new_page(viewport={'width': width, 'height': 1000})
        page.goto(origin)
        page.get_by_label('Email address').fill('alice@example.test')
        page.get_by_label('Password', exact=True).fill('a-long-test-password-only')
        submit_native(page, page.get_by_role('button', name='Sign in'))
        page.goto(origin + '/jobs/1')
        assert page.get_by_label('Status', exact=True).count() == 0
        assert page.get_by_label('Snooze until', exact=True).count() == 0
        page.get_by_label('Private notes', exact=True).fill('My private application tracking note.')
        page.get_by_label('Private notes', exact=True).blur()
        page.wait_for_load_state('networkidle')
        for button_name, state, label in [('Want to apply', 'want_to_apply', 'Want to apply'), ('Mark applied', 'applied', 'Applied')]:
            submit_native(page, page.locator('.application-actions').get_by_role('button', name=button_name, exact=True))
            assert page.get_by_label('Private notes', exact=True).input_value() == 'My private application tracking note.'
            page.goto(origin + '/?view=' + state)
            assert page.locator('.application-card' if state=='applied' else '.job-card').count() == 1
            assert page.locator('.application-tags' if state=='applied' else '.job-card .card-top').get_by_text(label, exact=True).is_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.goto(origin + '/jobs/1')
        page.locator('.application-reference-links').get_by_role('link', name='Open application →', exact=True).click()
        page.locator('details.application-maintenance > summary').click()
        page.locator('.application-remove [data-remove-trigger]').click()
        submit_native(page, page.locator('#remove-dialog').get_by_role('button', name='Delete & ignore', exact=True))
        page.goto(origin + '/jobs/1')
        assert page.get_by_label('Private notes', exact=True).input_value() == 'My private application tracking note.'
        page.screenshot(path=str(browser_artifacts / f'application-status-{width}.png'), full_page=True)
        page.goto(origin + '/?view=all')
        assert page.locator('.job-card').count() == 1
        reveal_navigation(page, '/').click()
        if width<800:
            page.get_by_label('Opportunity view',exact=True).select_option(label='Ignored')
        else:
            page.locator('nav[aria-label="Inbox views"]').get_by_role('link', name='Ignored', exact=True).click()
        page.wait_for_url('**/?view=ignore')
        assert page.locator('.job-card').count() == 1
        open_navigation_group(page, 'settings')
        page.get_by_role('button', name='Sign out', exact=True).click()
        page.get_by_label('Email address').fill('bob@example.test')
        page.get_by_label('Password', exact=True).fill('a-long-test-password-only')
        submit_native(page, page.get_by_role('button', name='Sign in'))
        page.goto(origin + '/jobs/1')
        assert page.locator('.application-actions').get_by_role('button', name='Want to apply', exact=True).is_visible()
        assert page.get_by_label('Private notes', exact=True).input_value() == ''
