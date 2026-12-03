"""Managed hosting (Cloudflare container): provisioning, sleep decisions and isolation."""
import base64
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_radar import cli
from job_radar.platform import cv_parser
from job_radar.platform.activity import activity
from job_radar.platform.provisioning import provision_admin
from job_radar.platform.security import Vault, password_matches
from job_radar.platform.store import Store

ROOT = Path(__file__).resolve().parents[1]
KEY = 'sk-ant-api03-' + 'a' * 40
NOW = 1_800_000_000.0


def load_supervisor():
    spec = importlib.util.spec_from_file_location('cloudflare_supervisor', ROOT / 'cloudflare/container/supervisor.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def paths(tmp_path):
    db, key = str(tmp_path / 'radar.sqlite3'), str(tmp_path / 'master.key')
    with Store(db):
        pass
    return db, key


def test_provisioning_creates_the_first_administrator_once_and_never_resets_it(paths):
    db, key = paths
    first = provision_admin(db, key, ' Owner@Example.test ', 'a-long-first-password', KEY)
    assert first == {'account': 'created', 'anthropic_key': 'imported'}
    again = provision_admin(db, key, 'owner@example.test', 'a-different-password!', 'sk-ant-api03-' + 'b' * 40)
    assert again == {'account': 'existing', 'anthropic_key': 'unchanged'}
    with Store(db) as store:
        user = store.db.execute('SELECT * FROM users').fetchone()
        assert user['is_admin'] == 1 and user['email'] == 'owner@example.test'
        assert password_matches(user['password_hash'], 'a-long-first-password')
        assert store.secret(user['id'], 'anthropic', Vault(key)) == KEY
        assert store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?', (user['id'],)).fetchone()[0] == 0


def test_provisioning_imports_a_key_only_when_the_dashboard_has_none(paths):
    db, key = paths
    provision_admin(db, key, 'owner@example.test', 'a-long-first-password')
    assert provision_admin(db, key, 'owner@example.test', None, KEY)['anthropic_key'] == 'imported'
    with Store(db) as store:
        owner = store.db.execute('SELECT id FROM users').fetchone()[0]
        store.save_secret(owner, 'anthropic', 'sk-ant-api03-' + 'c' * 40, Vault(key))
    assert provision_admin(db, key, 'owner@example.test', None, KEY)['anthropic_key'] == 'unchanged'
    with Store(db) as store:
        assert store.secret(owner, 'anthropic', Vault(key)).endswith('c' * 40)


def test_provisioning_never_creates_a_second_admin_or_promotes_a_member(paths):
    db, key = paths
    provision_admin(db, key, 'owner@example.test', 'a-long-first-password')
    assert provision_admin(db, key, 'new@example.test', 'a-long-other-password')['account'] == 'skipped'
    with Store(db) as store:
        store.create_user('member@example.test', 'a-long-member-password')
    assert provision_admin(db, key, 'member@example.test', None, KEY) == {
        'account': 'skipped', 'reason': 'account exists without administrator access', 'anthropic_key': 'unchanged'}
    with Store(db) as store:
        assert [r[0] for r in store.db.execute('SELECT email FROM users WHERE is_admin=1')] == ['owner@example.test']
        assert not store.db.execute('SELECT 1 FROM user_secrets').fetchone()


@pytest.mark.parametrize('password,key', [(None, None), ('short', None), ('a-long-first-password', 'not a key')])
def test_provisioning_rejects_missing_or_invalid_inputs(paths, password, key):
    db, key_path = paths
    with pytest.raises(ValueError):
        provision_admin(db, key_path, 'owner@example.test', password, key)
    with Store(db) as store:
        assert not store.db.execute('SELECT 1 FROM users').fetchone()


def test_provision_command_reads_deployment_secrets(paths, monkeypatch, capsys):
    db, key = paths
    monkeypatch.setenv('JOB_RADAR_ADMIN_EMAIL', 'owner@example.test')
    monkeypatch.setenv('JOB_RADAR_ADMIN_PASSWORD', 'a-long-first-password')
    monkeypatch.setenv('ANTHROPIC_API_KEY', KEY)
    assert cli.main(['--db', db, '--master-key-file', key, 'provision-admin']) == 0
    assert json.loads(capsys.readouterr().out) == {'account': 'created', 'anthropic_key': 'imported'}
    monkeypatch.delenv('JOB_RADAR_ADMIN_EMAIL')
    assert cli.main(['--db', db, '--master-key-file', key, 'provision-admin']) == 1


def _owner(store):
    return store.create_user('owner@example.test', 'a-long-first-password')


def _run(store, owner, run_id, status, not_before=0.0):
    store.db.execute("INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at,not_before) VALUES (?,?,?,?,?,?,?)",
                     (run_id, owner, 'collect', status, '{}', 'now', not_before))


def test_activity_is_idle_for_a_new_installation(paths, capsys):
    db, _ = paths
    assert activity(db, NOW) == {'busy': False, 'reasons': [], 'next_due': None}
    assert cli.main(['--db', db, 'activity']) == 0
    assert json.loads(capsys.readouterr().out)['busy'] is False


@pytest.mark.parametrize('status,not_before,busy', [
    ('running', 0, True), ('cancel_requested', 0, True), ('queued', NOW - 1, True),
    ('queued', NOW + 600, False), ('complete', 0, False), ('interrupted', 0, False)])
def test_activity_keeps_running_and_due_runs_awake(paths, status, not_before, busy):
    db, _ = paths
    with Store(db) as store:
        owner = _owner(store)
        with store.transaction():
            _run(store, owner, 'run-1', status, not_before)
    result = activity(db, NOW)
    assert result['busy'] is busy and result['reasons'] == (['runs'] if busy else [])
    assert result['next_due'] == (NOW + 600 if status == 'queued' and not busy else None)


def test_activity_reports_the_next_schedulable_run(paths):
    db, _ = paths
    with Store(db) as store:
        owner = _owner(store)
        other = store.create_user('member@example.test', 'a-long-member-password')
        paused = store.create_user('paused@example.test', 'a-long-paused-password')
        with store.transaction():
            insert = ('INSERT INTO pipeline_schedules (user_id,enabled,next_run_at,retry_after,updated_at,mode_selected,admin_paused) '
                      'VALUES (?,?,?,?,?,?,?)')
            store.db.execute(insert, (owner, 1, NOW + 7200, NOW + 9000, 'now', 1, 0))   # retry pushes it later
            store.db.execute(insert, (other, 0, NOW + 60, 0, 'now', 1, 0))              # disabled
            store.db.execute(insert, (paused, 1, NOW + 60, 0, 'now', 1, 1))             # paused by an admin
    assert activity(db, NOW) == {'busy': False, 'reasons': [], 'next_due': NOW + 9000}
    assert activity(db, NOW + 9000)['reasons'] == ['schedules']


def test_activity_counts_email_only_when_mail_can_be_sent(paths):
    db, _ = paths
    with Store(db) as store:
        owner = _owner(store)
        with store.transaction():
            _run(store, owner, 'run-1', 'complete')
            store.db.execute("INSERT INTO email_deliveries (id,user_id,run_id,recipient,payload_json,next_attempt_at,created_at,updated_at) "
                             "VALUES ('mail-1',?,?,?,?,?,?,?)", (owner, 'run-1', 'owner@example.test', '{}', NOW - 5, 'now', 'now'))
            store.db.execute("INSERT INTO mail_state VALUES (1,'unconfigured',?) ON CONFLICT(id) DO UPDATE SET status='unconfigured'", (NOW,))
    # Without SMTP the queue can never drain; it must not keep the app awake forever.
    assert activity(db, NOW)['busy'] is False
    with Store(db) as store, store.transaction():
        store.db.execute("UPDATE mail_state SET status='ready'")
    assert activity(db, NOW)['reasons'] == ['email']
    with Store(db) as store, store.transaction():
        store.db.execute('UPDATE email_deliveries SET next_attempt_at=?', (NOW + 300,))
    assert activity(db, NOW) == {'busy': False, 'reasons': [], 'next_due': NOW + 300}


def test_activity_never_writes(paths):
    db, _ = paths
    before = Path(db).stat().st_mtime_ns
    activity(db, NOW)
    assert Path(db).stat().st_mtime_ns == before


ZERO_CAPS = 'Name:\tpython\nCapEff:\t0000000000000000\n'


@pytest.fixture
def parser_account(monkeypatch):
    monkeypatch.setenv('JOB_RADAR_CV_SANDBOX', '1')
    monkeypatch.setattr(os, 'getuid', lambda: 1001)
    monkeypatch.setattr(os, 'geteuid', lambda: 1001)


def test_account_isolation_accepts_a_parser_that_cannot_reach_the_data(parser_account, monkeypatch, tmp_path):
    monkeypatch.setattr(os, 'access', lambda *_: False)
    # The app account owns the data; pin it so the runner's own uid cannot match the parser's.
    monkeypatch.setattr(os, 'stat', lambda _: SimpleNamespace(st_uid=1000))
    assert cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path)) is None
    monkeypatch.setattr(os, 'stat', lambda _: (_ for _ in ()).throw(PermissionError()))
    assert cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path)) is None


def test_account_isolation_rejects_readable_or_owned_data(parser_account, monkeypatch, tmp_path):
    monkeypatch.setattr(os, 'access', lambda *_: True)
    assert cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path)) == 'data'
    monkeypatch.setattr(os, 'access', lambda *_: False)
    with monkeypatch.context() as patch:
        # The parser account owning the data directory is never isolation.
        patch.setattr(os, 'stat', lambda _: SimpleNamespace(st_uid=1001))
        problem = cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path))
    assert problem == 'data'


def test_account_isolation_still_requires_sandbox_flag_no_root_and_no_capabilities(parser_account, monkeypatch, tmp_path):
    monkeypatch.setattr(os, 'access', lambda *_: False)
    assert cv_parser.isolation_problem('account', 'CapEff:\t00000000a80425fb\n', str(tmp_path)) == 'capabilities'
    assert cv_parser.isolation_problem('account', ZERO_CAPS, '') == 'data'
    assert cv_parser.isolation_problem('unknown', ZERO_CAPS, str(tmp_path)) == 'mode'
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    assert cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path)) == 'sandbox'
    monkeypatch.setattr(os, 'geteuid', lambda: 1001)
    monkeypatch.delenv('JOB_RADAR_CV_SANDBOX')
    assert cv_parser.isolation_problem('account', ZERO_CAPS, str(tmp_path)) == 'sandbox'


def _settings_env(**extra):
    env = {'JOB_RADAR_MASTER_KEY': base64.urlsafe_b64encode(b'k' * 32).decode(),
           'JOB_RADAR_PUBLIC_ORIGIN': 'https://jobs.example.test/',
           'R2_ACCOUNT_ID': 'a' * 32, 'R2_BUCKET': 'job-radar-backups',
           'R2_ACCESS_KEY_ID': 'r2-id', 'R2_SECRET_ACCESS_KEY': 'r2-secret',
           'JOB_RADAR_ADMIN_EMAIL': 'owner@example.test', 'JOB_RADAR_ADMIN_PASSWORD': 'admin-password',
           'ANTHROPIC_API_KEY': KEY, 'SMTP_PASSWORD': 'smtp-secret', 'GOOGLE_CLIENT_SECRET': 'google-secret',
           'UNRELATED_SECRET': 'never-forwarded'}
    return env | extra


def test_supervisor_gives_each_process_only_its_own_secrets():
    supervisor = load_supervisor()
    settings = supervisor.load_settings(_settings_env())
    assert settings.origin == 'https://jobs.example.test' and settings.allowed_hosts == 'jobs.example.test'
    envs = {role: supervisor.child_env(settings, role)
            for role in ('litestream', 'cv-parser', 'migrate', 'provision', 'web', 'worker')}
    for role, env in envs.items():
        values = '\n'.join(env.values())
        assert 'never-forwarded' not in values and 'k' * 40 not in values
        assert ('r2-secret' in values) is (role == 'litestream')
        assert ('admin-password' in values or KEY in values) is (role == 'provision')
        assert ('smtp-secret' in values) is (role == 'worker')
        assert ('google-secret' in values) is (role == 'web')
    assert envs['litestream']['R2_ENDPOINT'] == f'https://{"a" * 32}.r2.cloudflarestorage.com'
    assert envs['cv-parser'] == supervisor.BASE_ENV | {
        'JOB_RADAR_CV_SANDBOX': '1', 'JOB_RADAR_CV_ISOLATION': 'account', 'JOB_RADAR_DATA_DIR': '/app/data'}
    assert envs['web']['JOB_RADAR_SECURE_COOKIES'] == 'true'
    assert envs['web']['JOB_RADAR_MASTER_KEY_FILE'] == '/app/data/master.key'
    # The default proxy list must pass the app's own validation.
    assert cli.trusted_proxies(envs['web']['JOB_RADAR_TRUSTED_PROXIES'])


@pytest.mark.parametrize('change,message', [
    ({'JOB_RADAR_MASTER_KEY': 'short'}, 'JOB_RADAR_MASTER_KEY'),
    ({'JOB_RADAR_PUBLIC_ORIGIN': 'http://jobs.example.test'}, 'https origin'),
    ({'JOB_RADAR_PUBLIC_ORIGIN': 'https://jobs.example.test/app'}, 'https origin'),
    ({'R2_SECRET_ACCESS_KEY': ''}, 'R2_SECRET_ACCESS_KEY'),
    ({'R2_ACCOUNT_ID': 'x.example.test/'}, 'account ID'),
    ({'JOB_RADAR_BACKUP': 'sometimes'}, 'r2 or off'),
])
def test_supervisor_refuses_incomplete_settings_without_echoing_values(change, message):
    supervisor = load_supervisor()
    with pytest.raises(supervisor.SettingsError, match=message) as error:
        supervisor.load_settings(_settings_env(**change))
    assert 'r2-secret' not in str(error.value) and 'admin-password' not in str(error.value)


def test_supervisor_allows_an_explicit_throwaway_trial_without_backups():
    supervisor = load_supervisor()
    env = {k: v for k, v in _settings_env(JOB_RADAR_BACKUP='off').items() if not k.startswith('R2_')}
    settings = supervisor.load_settings(env)
    assert settings.backup is None
    assert supervisor.child_env(settings, 'litestream') == supervisor.BASE_ENV
