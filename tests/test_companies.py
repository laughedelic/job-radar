"""Public source identity and private note ownership, without research writers."""
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from test_dashboard import platform


def prepare(platform, **changes):
    db, key, alice, bob = platform
    vault = Vault(key)
    with Store(db) as store:
        settings = store.settings(alice).model_copy(update=changes)
        store.save_settings(alice, settings)
        store.save_secret(alice, 'anthropic', 'fake-anthropic-only-key', vault)
        company = dict(store.db.execute('SELECT * FROM companies').fetchone())
    return db, vault, alice, bob, company


def test_source_identity_contains_only_source_facts(platform):
    db, *_ = platform
    with Store(db) as store:
        assert {r[1] for r in store.db.execute('PRAGMA table_info(companies)')} == {'id','source_name','updated_at'}
        assert store.db.execute('SELECT source_name FROM companies').fetchone()[0] == 'Acme'
