"""Idempotent first-administrator provisioning for hosts without an interactive shell.

Managed hosts (such as the Cloudflare container) cannot run ``create-user`` and
prompt for a password, so the administrator comes from deployment secrets
instead. Provisioning never resets a password, promotes an existing member or
replaces a key that someone saved through the dashboard: those stay owned by
the dashboard once the account exists.
"""
import re

from job_radar.platform.security import Vault
from job_radar.platform.store import Store


def provision_admin(db_path: str, key_path: str, email: str, password: str | None = None,
                    anthropic_key: str | None = None) -> dict:
    email = email.strip().lower()
    anthropic_key = (anthropic_key or '').strip()
    if anthropic_key and not re.fullmatch(r'[\x21-\x7e]{20,400}', anthropic_key):
        raise ValueError('ANTHROPIC_API_KEY does not look like an Anthropic API key')
    with Store(db_path) as store:
        row = store.db.execute('SELECT id,is_admin FROM users WHERE email=?', (email,)).fetchone()
        if row is None:
            if store.db.execute('SELECT 1 FROM users WHERE is_admin=1 LIMIT 1').fetchone():
                # Another administrator already owns this installation; a changed
                # secret must not silently mint a second one.
                return {'account': 'skipped', 'reason': 'another administrator exists', 'anthropic_key': 'unchanged'}
            if not password:
                raise ValueError('JOB_RADAR_ADMIN_PASSWORD is required to create the first administrator')
            user_id = store.create_user(email, password, admin=True)
            with store.transaction():
                store.db.execute('INSERT INTO workspace_state (user_id,setup_complete) VALUES (?,0)', (user_id,))
            account = 'created'
        elif not row['is_admin']:
            return {'account': 'skipped', 'reason': 'account exists without administrator access', 'anthropic_key': 'unchanged'}
        else:
            user_id, account = row['id'], 'existing'
        key_status = 'unchanged'
        if anthropic_key and 'anthropic' not in store.secret_status(user_id):
            store.save_secret(user_id, 'anthropic', anthropic_key, Vault(key_path))
            key_status = 'imported'
    return {'account': account, 'anthropic_key': key_status}
