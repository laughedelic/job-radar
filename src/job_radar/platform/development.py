"""Explicit development account provisioning. Never runs during ordinary startup."""
import os
import stat
import uuid
from pathlib import Path

from dotenv import dotenv_values
from pydantic import ValidationError

from job_radar.platform.models import Settings
from job_radar.platform import cv
from job_radar.platform.security import Vault, password_hash, password_matches
from job_radar.platform.store import Store
from job_radar.storage.repository import now

SECRET_FIELDS = {
    "TEST_ANTHROPIC_API_KEY": "anthropic", "TEST_TELEGRAM_BOT_TOKEN": "telegram",
    "TEST_FREEHIRE_API_TOKEN": "freehire",
}
SETTING_FIELDS = {
    "TEST_SCREENING": "screening",
    "TEST_LLM_MODEL": "ai_model", "TEST_SCREENING_MODEL": "screening_model",
    "TEST_TELEGRAM_CHAT_ID": "telegram_chat", "TEST_RUN_BUDGET": "run_budget",
    "TEST_MONTHLY_BUDGET": "monthly_budget", "TEST_MAX_JOBS": "max_jobs",
}


def bootstrap_test_user(db_path, key_path, env_file):
    path = Path(env_file)
    if not path.is_file():
        raise ValueError("Development environment file does not exist")
    # Interpolation is deliberately off: passwords/tokens containing $ are literal.
    values = dotenv_values(path, interpolate=False)
    if values.get("JOB_RADAR_DEV_BOOTSTRAP", "").lower() != "true":
        return False
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("Development credentials file must have permissions 0600")
    db_path, key_path = Path(db_path).resolve(), Path(key_path).resolve()
    if (os.getenv("JOB_RADAR_ENV") != "development"
            or ".development" not in db_path.parts or ".development" not in key_path.parts
            or db_path.parent != key_path.parent
            or os.getenv("JOB_RADAR_PUBLIC_ORIGIN")
            or os.getenv("JOB_RADAR_SECURE_COOKIES", "false").lower() != "false"):
        raise ValueError("Test bootstrap requires isolated .development data and private development mode")
    email = (values.get("TEST_USER_EMAIL") or "").strip().lower()
    password = values.get("TEST_USER_PASSWORD") or ""
    if not 3 <= len(email) <= 254 or "@" not in email or any(c.isspace() for c in email):
        raise ValueError("Set a valid TEST_USER_EMAIL")
    if not 12 <= len(password) <= 256:
        raise ValueError("Set TEST_USER_PASSWORD to 12–256 characters")
    credentials = {kind: (values.get(field) or "").strip() for field, kind in SECRET_FIELDS.items()}
    if any(len(value) > 4000 for value in credentials.values()):
        raise ValueError("A development token exceeds the allowed length")
    with Store(db_path) as store:
        if not key_path.exists() and (store.db.execute("SELECT 1 FROM user_secrets LIMIT 1").fetchone() or cv.key_required(store)):
            raise ValueError("Development master key is missing; restore it before provisioning")
        vault = Vault(key_path)
        # Argon2 work must finish before acquiring SQLite's write lock.
        ownership = store.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='development_account'").fetchone()
        previous = store.db.execute('SELECT u.* FROM users u JOIN development_account d ON d.user_id=u.id WHERE d.id=1').fetchone() if ownership else None
        previous_hash = previous['password_hash'] if previous else None
        password_changed = not previous or not password_matches(previous_hash, password)
        encoded = password_hash(password) if password_changed else previous_hash
        with store.transaction():

            store.db.execute("CREATE TABLE IF NOT EXISTS development_account (id INTEGER PRIMARY KEY CHECK(id=1), user_id TEXT NOT NULL REFERENCES users(id))")
            ownership = store.db.execute("SELECT user_id FROM development_account WHERE id=1").fetchone()
            user = store.db.execute("SELECT * FROM users WHERE id=?", (ownership[0],)).fetchone() if ownership else None
            if (user['password_hash'] if user else None) != previous_hash:
                raise ValueError('Development account changed; retry provisioning.')
            collision = store.db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if collision and (not user or collision[0] != user["id"]):
                raise ValueError("Test email belongs to an existing unmanaged account; choose another email")
            if ownership and not user:
                raise ValueError("Development account ownership is invalid")
            if user and not user["active"]:
                raise ValueError("Development account is disabled; enable it explicitly before provisioning")
            if user and store.db.execute("SELECT 1 FROM app_runs WHERE user_id=? AND status IN ('queued','running','cancel_requested')", (user["id"],)).fetchone():
                raise ValueError("Finish or cancel development runs before provisioning credentials")
            settings = store.settings(user["id"]) if user else Settings()
            config = settings.model_dump()
            for field, setting in SETTING_FIELDS.items():
                if values.get(field) not in {None, ""}:
                    config[setting] = values[field]
            if values.get("TEST_SUMMARIES") not in {None, ""}:
                if values["TEST_SUMMARIES"].lower() not in {"true", "false"}:
                    raise ValueError("TEST_SUMMARIES must be true or false")
                config["summaries"] = values["TEST_SUMMARIES"].lower() == "true"
            try:
                settings = Settings.model_validate(config)
            except ValidationError:
                raise ValueError("Invalid development provider/model, budget or Telegram settings") from None
            user_id = user["id"] if user else str(uuid.uuid4())
            if not user:
                store.db.execute("INSERT INTO users (id,email,password_hash,is_admin,created_at) VALUES (?,?,?,1,?)", (user_id, email, encoded, now()))
                store.db.execute("INSERT INTO development_account VALUES (1,?)", (user_id,))
            elif user["email"] != email or password_changed:
                store.db.execute("UPDATE users SET email=?,password_hash=?,password_enabled=1 WHERE id=?", (email, encoded, user_id))
                store.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
                store.db.execute('DELETE FROM session_devices WHERE user_id=?',(user_id,))
            if not user or settings.model_dump() != store.settings(user_id).model_dump():
                store.save_settings(user_id, settings)
            for kind, value in credentials.items():
                if value and value != store.secret(user_id, kind, vault):
                    ciphertext = vault.encrypt(user_id, kind, value)
                    store.db.execute("INSERT INTO user_secrets VALUES (?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET ciphertext=excluded.ciphertext,updated_at=excluded.updated_at", (user_id, kind, ciphertext, now()))
    return True
