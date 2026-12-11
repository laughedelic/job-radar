from pathlib import Path

import pytest

from job_radar.cli import main
from job_radar.platform.development import bootstrap_test_user
from job_radar.platform.security import Vault, digest, password_matches
from job_radar.platform.store import Store


@pytest.fixture
def development(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_RADAR_ENV", "development")
    monkeypatch.delenv("JOB_RADAR_PUBLIC_ORIGIN", raising=False)
    monkeypatch.setenv("JOB_RADAR_SECURE_COOKIES", "false")
    directory = tmp_path / ".development" / "test"
    env = tmp_path / ".env"
    values = {"JOB_RADAR_DEV_BOOTSTRAP": "true", "TEST_USER_EMAIL": "developer@example.test",
              "TEST_USER_PASSWORD": "test-password-only-$123#", "TEST_ANTHROPIC_API_KEY": "fake-development-anthropic",
              "TEST_SCREENING": "jev", "TEST_RUN_BUDGET": "0.1"}

    def write(**changes):
        values.update(changes)
        env.write_text("\n".join(f"{k}='{v}'" for k, v in values.items()) + "\n")
        env.chmod(0o600)
        return directory / "app.sqlite3", directory / "master.key", env

    return write


def test_disabled_bootstrap_creates_no_database(development):
    db, key, env = development(JOB_RADAR_DEV_BOOTSTRAP="false")
    assert not bootstrap_test_user(db, key, env)
    assert not db.exists() and not key.exists()


def test_bootstrap_is_idempotent_and_encrypts_literal_tokens(development):
    db, key, env = development(TEST_ANTHROPIC_API_KEY="fake-$KEY-${UNSET_VARIABLE}-#token")
    assert bootstrap_test_user(db, key, env)
    with Store(db) as store:
        user = dict(store.db.execute("SELECT * FROM users").fetchone())
        before = dict(store.db.execute("SELECT * FROM user_secrets").fetchone())
        assert user["is_admin"] == 1
        assert password_matches(user["password_hash"], "test-password-only-$123#")
        assert store.settings(user["id"]).ai_model == "claude-sonnet-5-5"
        assert store.secret(user["id"], "anthropic", Vault(key)) == "fake-$KEY-${UNSET_VARIABLE}-#token"
        assert "fake-" not in before["ciphertext"]
    assert bootstrap_test_user(db, key, env)
    with Store(db) as store:
        assert dict(store.db.execute("SELECT * FROM users").fetchone()) == user
        assert dict(store.db.execute("SELECT * FROM user_secrets").fetchone()) == before


@pytest.mark.parametrize("guard", ["environment", "data", "key", "public", "cookies", "permissions"])
def test_rejects_production_or_unsafe_bootstrap(development, monkeypatch, tmp_path, guard):
    db, key, env = development()
    if guard == "environment": monkeypatch.setenv("JOB_RADAR_ENV", "production")
    elif guard == "data": db = tmp_path / "data" / "app.sqlite3"
    elif guard == "key": key = tmp_path / "data" / "master.key"
    elif guard == "public": monkeypatch.setenv("JOB_RADAR_PUBLIC_ORIGIN", "https://jobs.example.test")
    elif guard == "cookies": monkeypatch.setenv("JOB_RADAR_SECURE_COOKIES", "true")
    else: env.chmod(0o644)
    with pytest.raises(ValueError): bootstrap_test_user(db, key, env)
    assert not db.exists()


def test_existing_normal_account_cannot_be_overwritten(development):
    db, key, env = development()
    with Store(db) as store:
        normal = store.create_user("developer@example.test", "a-normal-user-password")
        original = dict(store.db.execute("SELECT * FROM users WHERE id=?", (normal,)).fetchone())
    with pytest.raises(ValueError, match="unmanaged"):
        bootstrap_test_user(db, key, env)
    with Store(db) as store:
        assert dict(store.db.execute("SELECT * FROM users WHERE id=?", (normal,)).fetchone()) == original


def test_password_rotation_revokes_only_owned_sessions_and_blank_preserves_tokens(development):
    db, key, env = development()
    bootstrap_test_user(db, key, env)
    with Store(db) as store:
        owned = store.db.execute("SELECT user_id FROM development_account").fetchone()[0]
        normal = store.create_user("normal@example.test", "normal-account-password")
        with store.db:
            for user, token in ((owned, "owned-session"), (normal, "normal-session")):
                store.db.execute("INSERT INTO sessions (token_hash,user_id,csrf,expires_at) VALUES (?,?,?,?)", (digest(token), user, "csrf", 9999999999))
    development(TEST_USER_PASSWORD="changed-development-password", TEST_ANTHROPIC_API_KEY="")
    bootstrap_test_user(db, key, env)
    with Store(db) as store:
        assert store.session("owned-session") is None
        assert store.session("normal-session")
        assert store.secret(owned, "anthropic", Vault(key)) == "fake-development-anthropic"
        assert password_matches(store.db.execute("SELECT password_hash FROM users WHERE id=?", (owned,)).fetchone()[0], "changed-development-password")


def test_invalid_settings_roll_back_account_creation_without_secret_output(development, capsys):
    db, key, env = development(TEST_LLM_MODEL="unsupported-model", TEST_USER_PASSWORD="sensitive-test-password")
    assert main(["--db", str(db), "--master-key-file", str(key), "bootstrap-test-user", "--env-file", str(env)]) == 1
    output = capsys.readouterr()
    assert "sensitive-test-password" not in output.err + output.out
    assert "fake-development-anthropic" not in output.err + output.out
    with Store(db) as store:
        assert store.db.execute("SELECT count(*) FROM users").fetchone()[0] == 0


def test_missing_key_and_active_work_fail_closed(development):
    db, key, env = development()
    bootstrap_test_user(db, key, env)
    with Store(db) as store:
        user = store.db.execute("SELECT user_id FROM development_account").fetchone()[0]
        run = store.enqueue(user, "notify")
    with pytest.raises(ValueError, match="runs"):
        bootstrap_test_user(db, key, env)
    with Store(db) as store, store.db:
        store.db.execute("UPDATE app_runs SET status='cancelled' WHERE id=?", (run,))
    key.unlink()  # Temporary fixture only, simulating key loss.
    with pytest.raises(ValueError, match="missing"):
        bootstrap_test_user(db, key, env)
    assert not key.exists()
