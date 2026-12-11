"""Reusable help, login destinations and live, owner-private setup readiness."""
import re

from fastapi.testclient import TestClient

from job_radar.platform import cv
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import PASSWORD, empty_platform, platform, sign_in
from test_search_setup import checklist_row


def checked(html, ident):
    return 'checked' in re.search(r'<input[^>]*>', checklist_row(html, ident))[0]


def test_guide_is_revisitable_private_and_read_only_and_first_login_shows_guide_once(empty_platform):
    db, key, alice, _ = empty_platform
    app = create_app(db, key)
    with TestClient(app) as client:
        for path in ('/setup', '/how-it-works'):
            assert client.get(path, follow_redirects=False).status_code == 303
        client.get('/login')
        response = client.post('/login', data={'csrf': client.cookies['jr_login_csrf'],
            'email': 'alice@example.test', 'password': PASSWORD})
        assert response.url.path == '/how-it-works'
        with Store(db) as store:
            before = store.settings(alice).model_dump_json()
        for _ in range(2):
            legacy = client.get('/setup', follow_redirects=False)
            assert legacy.status_code == 303 and legacy.headers['location'] == '/how-it-works'
            page = client.get('/how-it-works')
            assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
            assert 'How it works.' in page.text and 'Go to Overview' in page.text
            assert '<div class="page-heading"><h1>How it works.</h1></div>' in page.text
            assert 'class="guide-cta"' in page.text
            assert 'Your setup checklist is ready there.' in page.text
            assert 'Automatic waits for your confirmation on Overview' in page.text
            assert 'name="cv_file"' not in page.text
            assert 'Search finds postings. Evaluation checks the fit.' in page.text and 'Ranking weights' in page.text
            notes = page.text.index('data-navigation-group="notes"')
            guide = page.text.index('guide-navigation')
            settings = page.text.index('data-navigation-group="settings"')
            assert notes < guide < settings
            assert '<svg' not in page.text[guide:settings]
            assert 'href="/how-it-works" class="selected" aria-current=page' in page.text
        with Store(db) as store:
            assert store.settings(alice).model_dump_json() == before
            assert not store.search_initialized(alice)
            for table in ('app_runs', 'usage_ledger', 'deliveries', 'email_deliveries'):
                assert not store.db.execute('SELECT 1 FROM '+table).fetchone()
        # Second sign-in goes straight to Overview even while setup is incomplete.
        client.cookies.clear()
        client.get('/login')
        second = client.post('/login', data={'csrf': client.cookies['jr_login_csrf'],
            'email': 'alice@example.test', 'password': PASSWORD})
        assert second.url.path == '/overview'
        # Explicit ?next= is always honored, even on a brand-new user's first sign-in.
        client.cookies.clear()
        client.get('/login?next=/preferences/target-role')
        response = client.post('/login', data={'csrf': client.cookies['jr_login_csrf'],
            'email': 'bob@example.test', 'password': PASSWORD, 'next': '/preferences/target-role'})
        assert response.url.path == '/preferences/target-role'


def test_checklist_follows_real_profile_search_key_and_budget_and_disappears(empty_platform):
    db, key, alice, bob = empty_platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        html = client.get('/overview').text
        for ident in ('cv', 'target-role', 'search-plan', 'anthropic', 'notifications', 'schedule'):
            assert not checked(html, ident)
        for ident in ('location', 'criteria', 'weights'):
            assert checked(html, ident)
        for check in re.findall(r'<input type="checkbox"[^>]*>', html):
            assert 'disabled' in check and 'name=' not in check
        assert 'Finish setting up your personal profile' not in html
        # Save through the real source sections; checklist itself has no mutation.
        client.post('/preferences/target-role', data={'csrf': csrf, 'target_roles': 'Backend engineer'})
        with Store(db) as store:
            cv.replace(store, Vault(key), alice, 'none', 'cv.pdf', b'private synthetic document', 'Python developer.')
            store.save_secret(alice, 'anthropic', 'synthetic-owner-key', Vault(key))
        assert client.post('/connections/schedule', data={'csrf': csrf, 'schedule_editor':'2', 'mode':'manual'}).status_code == 200
        client.post('/searches', data={'csrf': csrf, 'action': 'save', 'count': '1',
            '0_name': 'Backend', '0_query': 'backend'})
        # Still blocked until notifications choice is explicitly saved (even website-only).
        assert 'overview-configuration-heading' in client.get('/overview').text
        assert not checked(client.get('/overview').text, 'notifications')
        assert client.post('/connections/notifications', data={'csrf': csrf}).status_code == 200
        assert 'overview-configuration-heading' not in client.get('/overview').text
        with Store(db) as store:
            settings = store.settings(alice)
            settings.run_budget = 0
            store.save_settings(alice, settings)
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not checked(client.get('/overview').text, 'budget')
        with Store(db) as store:
            settings = store.settings(alice)
            settings.screening = 'rules'
            settings.summaries = False
            store.save_settings(alice, settings)
        assert 'overview-configuration-heading' not in client.get('/overview').text
        sign_in(client, 'bob@example.test')
        html = client.get('/overview').text
        assert not checked(html, 'cv') and not checked(html, 'anthropic')
        assert 'synthetic-owner-key' not in html and 'Python developer.' not in html


def test_only_enabled_integrations_need_configuration_and_paused_search_is_configured(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.summaries = False
        settings.searches = [s.model_copy(update={'enabled': False}) for s in settings.searches]
        settings.telegram_enabled = True
        settings.telegram_commands_enabled = True
        store.save_settings(alice, settings)
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        client.post('/connections/schedule', data={'csrf':csrf, 'schedule_editor':'2', 'mode':'manual'})
        html = client.get('/overview').text
        assert checked(html, 'search-plan') and 'Saved · paused' in html
        assert not checked(html, 'notifications') and 'data-setup-part="telegram-commands"' not in html
        with Store(db) as store:
            store.save_secret(alice, 'telegram', 'synthetic-bot-token', Vault(key))
            settings = store.settings(alice)
            settings.telegram_chat = '-12345'
            settings.telegram_command_user = '12345'
            store.save_settings(alice, settings)
        assert 'overview-configuration-heading' not in client.get('/overview').text
        with Store(db) as store:
            settings = store.settings(alice)
            settings.email_enabled = True
            store.save_settings(alice, settings)
            with store.db: store.db.execute('UPDATE users SET email_verified_at=NULL WHERE id=?', (alice,))
        assert not checked(client.get('/overview').text, 'notifications')


def test_key_failures_are_revision_bound_and_budget_counts_held_reservations(platform):
    db, key, alice, _ = platform
    with Store(db) as store:
        store.save_secret(alice, 'anthropic', 'synthetic-first-key', Vault(key))
        revision = store.secret_status(alice)['anthropic']
        with store.db:
            store.db.execute("INSERT INTO connection_checks(user_id,kind,status,checked_at,secret_updated_at) VALUES (?,'anthropic','invalid','now',?)", (alice, revision))
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        client.post('/connections/schedule', data={'csrf':csrf, 'schedule_editor':'2', 'mode':'manual'})
        assert not checked(client.get('/overview').text, 'anthropic')
        with Store(db) as store:
            store.save_secret(alice, 'anthropic', 'synthetic-replacement-key', Vault(key))
            assert store.secret_status(alice)['anthropic'] != revision
        assert 'overview-configuration-heading' not in client.get('/overview').text
        with Store(db) as store:
            settings = store.settings(alice)
            settings.monthly_budget = settings.run_budget
            store.save_settings(alice, settings)
            run = store.enqueue(alice, 'evaluate')
            assert store.reserve(alice, run, 'text', settings.monthly_budget, settings)
        assert not checked(client.get('/overview').text, 'budget')


def test_unified_notifications_setup_respects_admin_channels_and_website_only_choice(empty_platform):
    import time
    from job_radar.platform import shared_telegram
    db, key, alice, _ = empty_platform
    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        # Legacy ?section=telegram redirects cleanly to unified Notifications tab.
        redir = client.get('/connections?section=telegram', follow_redirects=False)
        assert redir.status_code == 302 and redir.headers['location'] == '/connections?section=notifications#telegram'

        # Neither admin SMTP nor admin shared Telegram bot configured:
        # Email and shared bot are unavailable; personal bot setup stays under Advanced.
        notif = client.get('/connections?section=notifications').text
        assert 'name="email_enabled"' not in notif
        assert 'Job Radar Telegram bot' not in notif
        assert 'Set up your own Telegram bot' in notif
        assert 'name="website_only"' in notif and 'Keep website only' in notif
        assert 'checked' not in notif.split('name="website_only"')[1][:30]
        # Overview shows exactly one Notifications checklist row.
        overview_html = client.get('/overview').text
        assert overview_html.count('data-setup-part="notifications"') == 1
        assert 'Choose how to get notified' in overview_html and not checked(overview_html, 'notifications')

        # Admin configures SMTP + shared Telegram bot -> both options appear, still off by default.
        with Store(db) as store:
            with store.transaction():
                store.db.execute("INSERT INTO mail_state VALUES (1,'ready',?)", (time.time(),))
            shared_telegram.apply_token_change(
                store, Vault(key), alice, '123456:' + ('a' * 35),
                {'status': 'valid', 'username': 'JobRadarOfficialBot', 'bot_id': 123456},
                icon_source='default',
            )
            before_eval = store.settings(alice).evaluation_config()
        notif = client.get('/connections?section=notifications').text
        assert 'name="email_enabled"' in notif and 'checked' not in notif.split('name="email_enabled"')[1][:30]
        assert 'Job Radar Telegram bot' in notif and '@JobRadarOfficialBot' in notif
        assert 'id="telegram-custom"' in notif and '<summary>Advanced setup</summary>' in notif
        assert 'Shared digest preferences' in notif and 'Applies to email and Telegram digests.' in notif

        # Confirming "Keep website only" disables channels, completes Notifications, and renders checked.
        assert client.post('/connections/notifications', data={'csrf': csrf, 'website_only': 'on', 'email_enabled': 'on'}).status_code == 200
        with Store(db) as store:
            current = store.settings(alice)
            assert current.notifications_configured is True
            assert current.email_enabled is False and current.telegram_enabled is False
            assert current.evaluation_config() == before_eval
        notif_after = client.get('/connections?section=notifications').text
        assert 'checked' in notif_after.split('name="website_only"')[1][:30]
        assert checked(client.get('/overview').text, 'notifications')
