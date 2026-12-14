import json
import sqlite3
import secrets
import time
import uuid
from datetime import UTC, datetime

from job_radar.platform.models import Settings
from job_radar.platform.provider_protocol import Diagnostic
from job_radar.platform.security import digest, password_hash
from job_radar.storage.repository import Repository, now


class Store(Repository):
    def settings(self, user_id: str) -> Settings:
        row = self.db.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
        return Settings.model_validate_json(row[0]) if row else Settings()

    def settings_revision(self, user_id: str) -> int:
        row = self.db.execute('SELECT revision FROM user_settings WHERE user_id=?', (user_id,)).fetchone()
        return row[0] if row else 0

    def search_initialized(self, user_id: str) -> bool:
        row = self.db.execute('SELECT search_initialized FROM workspace_state WHERE user_id=?', (user_id,)).fetchone()
        return bool(row and row[0])

    def search_source(self, user_id: str) -> dict:
        row = self.db.execute(
            'SELECT search_initialized,search_source,search_source_label FROM workspace_state WHERE user_id=?',
            (user_id,),
        ).fetchone()
        if not row or not row['search_initialized']:
            return {'kind': None, 'label': ''}
        return {'kind': row['search_source'] or 'manual', 'label': row['search_source_label'] or ''}

    def initialize_search(self, user_id: str, *, source: str = 'manual', label: str = ''):
        """Record an explicit active-plan save inside its caller's transaction."""
        if source not in {'starter', 'generated', 'preset', 'manual'}:
            raise ValueError('Unknown search source')
        cleaned = str(label or '').strip()[:200]
        self.db.execute('''INSERT INTO workspace_state(user_id,search_initialized,search_source,search_source_label) VALUES (?,1,?,?)
            ON CONFLICT(user_id) DO UPDATE SET search_initialized=1,search_source=excluded.search_source,
            search_source_label=excluded.search_source_label''', (user_id, source, cleaned))

    def clear_search(self, user_id: str):
        """Remove active collection queries without deleting discovered jobs, notes or saved presets."""
        with self.transaction():
            current = self.settings(user_id)
            updated = Settings.model_validate(current.model_dump() | {'searches': []})
            self.save_settings(user_id, updated)
            self.db.execute('''INSERT INTO workspace_state(user_id,search_initialized,search_source,search_source_label) VALUES (?,0,NULL,'')
                ON CONFLICT(user_id) DO UPDATE SET search_initialized=0,search_source=NULL,search_source_label='' ''', (user_id,))

    def save_settings(self, user_id: str, settings: Settings, *, expected_revision=None):
        """Section edits merge live settings under the outer write transaction.

        Whole-document callers can additionally reject stale revisions.
        """
        with self.transaction():
            if expected_revision is not None and self.settings_revision(user_id) != expected_revision:
                raise ValueError('Settings changed; reload before saving.')
            self.db.execute("""INSERT INTO user_settings (user_id,settings_json,updated_at) VALUES (?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET settings_json=excluded.settings_json,
                updated_at=excluded.updated_at,revision=user_settings.revision+1""",
                (user_id, settings.model_dump_json(), now()))

    def create_user(self, email: str, password: str, admin: bool = False) -> str:
        email = email.strip().lower()
        if not 3 <= len(email) <= 254 or "@" not in email or any(c.isspace() for c in email):
            raise ValueError("Enter a valid email address")
        encoded = password_hash(password)
        user_id = str(uuid.uuid4())
        try:
            with self.transaction():
                self.db.execute("INSERT INTO users (id,email,password_hash,is_admin,created_at) VALUES (?,?,?,?,?)", (user_id, email, encoded, int(admin), now()))
                self.db.execute("INSERT INTO user_settings (user_id,settings_json,updated_at) VALUES (?,?,?)", (user_id, Settings().model_dump_json(), now()))
        except sqlite3.IntegrityError:
            raise ValueError("An account already exists for this email") from None
        return user_id

    def session(self, token: str):
        from job_radar.platform.sessions import lookup
        return lookup(self, token)

    def bootstrap_invite(self,email: str):
        email=email.strip().lower()
        if not 3<=len(email)<=254 or '@' not in email or any(c.isspace() for c in email):
            raise ValueError('Enter a valid email address')
        token=secrets.token_urlsafe(32)
        with self.transaction():

            if self.db.execute('SELECT 1 FROM users WHERE is_admin=1 LIMIT 1').fetchone():
                raise ValueError('Initial setup is available only before the first administrator exists')
            self.db.execute('UPDATE bootstrap_invitations SET used_at=? WHERE used_at IS NULL',(now(),))
            self.db.execute('INSERT INTO bootstrap_invitations VALUES (?,?,?,NULL)',(digest(token),email,time.time()+86400))
        return token

    def secret_status(self, user_id: str):
        return {row["kind"]: row["updated_at"] for row in self.db.execute("SELECT kind,updated_at FROM user_secrets WHERE user_id=?", (user_id,))}

    def secret(self, user_id: str, kind: str, vault):
        row = self.db.execute("SELECT ciphertext FROM user_secrets WHERE user_id=? AND kind=?", (user_id, kind)).fetchone()
        return vault.decrypt(user_id, kind, row[0]) if row else None

    def save_secret(self, user_id: str, kind: str, value: str, vault):
        encrypted = vault.encrypt(user_id, kind, value)
        with self.transaction():
            self.db.execute("INSERT INTO user_secrets VALUES (?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET ciphertext=excluded.ciphertext,updated_at=excluded.updated_at", (user_id, kind, encrypted, now()))

    def app_secret_status(self, kind: str) -> str | None:
        row = self.db.execute("SELECT updated_at FROM app_secrets WHERE kind=?", (kind,)).fetchone()
        return row[0] if row else None

    def app_secret(self, kind: str, vault) -> str | None:
        row = self.db.execute("SELECT ciphertext FROM app_secrets WHERE kind=?", (kind,)).fetchone()
        return vault.decrypt_app(kind, row[0]) if row else None

    def save_app_secret(self, kind: str, value: str, vault) -> str:
        encrypted = vault.encrypt_app(kind, value)
        stamp = now()
        with self.transaction():
            self.db.execute(
                "INSERT INTO app_secrets VALUES (?,?,?) ON CONFLICT(kind) DO UPDATE SET ciphertext=excluded.ciphertext,updated_at=excluded.updated_at",
                (kind, encrypted, stamp),
            )
        return stamp

    def delete_app_secret(self, kind: str) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM app_secrets WHERE kind=?", (kind,))

    def app_setting(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def save_app_setting(self, key: str, value: str) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now()),
            )

    def delete_app_setting(self, key: str) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM app_settings WHERE key=?", (key,))

    def enqueue(self, user_id: str, mode: str, target_job_id: int | None = None, retry_delivery_id: int | None = None, accept_duplicate: bool = False, retry_ai: bool = False, refresh_scope: str | None = None, priority: int = 0, sweep: bool = False):
        if mode not in {"evaluate", "collect", "pipeline", "notify"}:
            raise ValueError("Unknown run mode")
        if sweep and (mode != "collect" or target_job_id is not None):
            raise ValueError("A collection sweep is a collect-only run")
        if retry_ai and (mode!="evaluate" or target_job_id is None):
            raise ValueError("AI retry confirmation requires a single vacancy")
        if refresh_scope is not None:
            if refresh_scope not in {"old_settings", "posting_updated"}:
                raise ValueError("Unknown refresh scope")
            if mode != "evaluate" or target_job_id is not None:
                raise ValueError("Refresh scope requires a batch evaluate run")
        run_id = str(uuid.uuid4())
        with self.transaction():

            owner=self.db.execute('SELECT active,approval_status FROM users WHERE id=?',(user_id,)).fetchone()
            if not owner or not owner['active'] or owner['approval_status']!='approved':
                raise ValueError('Account access is inactive.')
            from .job_states import DECIDED_JOB_MESSAGE, review_stop_reason
            if target_job_id is not None and mode in {'evaluate','pipeline'} and review_stop_reason(self.job_review_state(user_id,target_job_id)):
                raise ValueError(DECIDED_JOB_MESSAGE)
            from .profile import needs_cv
            if mode != 'notify' and needs_cv(self.settings(user_id)):
                raise ValueError('Upload a CV and describe the roles you want before starting a run.')
            if mode in {'collect', 'pipeline'} and not self.search_initialized(user_id):
                from .discovery import SEARCH_REQUIRED
                raise ValueError(SEARCH_REQUIRED)
            if retry_delivery_id is not None:
                delivery = self.db.execute("SELECT d.status,r.status AS run_status FROM deliveries d JOIN app_runs r ON r.id=d.run_id WHERE d.id=? AND d.user_id=?", (retry_delivery_id, user_id)).fetchone()
                allowed = {"failed", "queued", "uncertain"} if accept_duplicate else {"failed", "queued"}
                if mode != "notify" or not delivery or delivery["status"] not in allowed or delivery["run_status"] in {"queued", "running", "cancel_requested"}:
                    raise ValueError("Invalid delivery retry")
            active = self.db.execute("SELECT 1 FROM app_runs WHERE user_id=? AND status IN ('queued','running','cancel_requested')", (user_id,)).fetchone()
            if active:
                raise ValueError("An active run is already queued for your account")
            if retry_delivery_id is not None:
                self.db.execute("UPDATE deliveries SET status='queued',updated_at=? WHERE id=? AND user_id=?", (now(), retry_delivery_id, user_id))
            self.db.execute("INSERT INTO app_runs (id,user_id,mode,settings_json,target_job_id,created_at,retry_delivery_id,refresh_scope,priority) VALUES (?,?,?,?,?,?,?,?,?)", (run_id, user_id, mode, self.settings(user_id).model_copy(update={"collection_sweep": sweep}).model_dump_json(), target_job_id, now(), retry_delivery_id, refresh_scope, int(priority)))
            if mode == 'pipeline':
                from .scheduling import record_manual_pipeline
                record_manual_pipeline(self, user_id)
            if retry_ai:
                self.db.execute('UPDATE app_runs SET retry_ai=1 WHERE id=? AND user_id=?',(run_id,user_id))
        return run_id

    def job_review_state(self,user_id,job_id):
        row=self.db.execute("""SELECT COALESCE(u.state,'new') AS state,
            COALESCE(u.overrides_json,'{}') AS overrides_json,COALESCE(a.tracked,0) AS application_tracked
            FROM jobs j LEFT JOIN user_jobs u ON u.job_id=j.id AND u.user_id=?
            LEFT JOIN applications a ON a.job_id=j.id AND a.user_id=? WHERE j.id=?""",(user_id,user_id,job_id)).fetchone()
        return dict(row) if row else {}

    def save_run_result(self, user_id, run_id, job_id, snapshot, replace=True):
        with self.transaction():
            if not self.db.execute("SELECT 1 FROM app_runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone():
                raise ValueError("Run not found")
            conflict = "DO UPDATE SET snapshot_json=excluded.snapshot_json" if replace else "DO NOTHING"
            self.db.execute("INSERT INTO run_results VALUES (?,?,?) ON CONFLICT(run_id,job_id) " + conflict,
                            (run_id, job_id, json.dumps(snapshot)))

    def run_results(self, user_id, run_id):
        return [json.loads(r[0]) for r in self.db.execute("""SELECT x.snapshot_json FROM run_results x JOIN app_runs r ON r.id=x.run_id
            WHERE r.user_id=? AND x.run_id=? ORDER BY x.job_id""", (user_id, run_id))]

    def claim(self, *, now_ts: float | None = None, interactive_only: bool = False):
        from job_radar.platform import rate_limits
        stamp = time.time() if now_ts is None else now_ts
        priority_clause = "AND priority=0 " if interactive_only else ""
        if not self.db.execute(
            "SELECT 1 FROM app_runs WHERE status='queued' AND not_before<=? " + priority_clause + "LIMIT 1",
            (stamp,),
        ).fetchone():
            return None
        with self.transaction():
            freehire_blocked = int(rate_limits.cooldown_remaining(self, rate_limits.FREEHIRE_PROVIDER, now_ts=stamp) > 0)
            row = self.db.execute(
                "SELECT * FROM app_runs WHERE status='queued' AND not_before<=? "
                + priority_clause
                + "AND NOT (mode IN ('collect','pipeline') AND ?>0) "
                "ORDER BY priority ASC, created_at ASC LIMIT 1",
                (stamp, freehire_blocked),
            ).fetchone()
            if not row:
                return None
            self.db.execute("UPDATE app_runs SET status='running',started_at=?,heartbeat=? WHERE id=?", (now(), stamp, row["id"]))
        return dict(row)

    def progress(self, run_id: str, progress: dict):
        with self.transaction():
            self.db.execute("UPDATE app_runs SET progress_json=?,heartbeat=? WHERE id=? AND status='running'", (json.dumps(progress), time.time(), run_id))
            self.db.execute("INSERT INTO worker_state VALUES (1,?) ON CONFLICT(id) DO UPDATE SET heartbeat=excluded.heartbeat", (time.time(),))

    def spending(self, user_id: str):
        from job_radar.storage.repository import month_bounds
        start, end = month_bounds()
        return self.db.execute(
            "SELECT COALESCE(SUM(COALESCE(charged_usd,reserved_usd)),0) FROM usage_ledger WHERE user_id=? AND created_at>=? AND created_at<?",
            (user_id, start, end),
        ).fetchone()[0]

    def reserve(self, user_id: str, run_id: str, provider: str, amount: float, settings: Settings, *, attempt=None, recovery_of=None):
        with self.transaction():

            active = self.db.execute("SELECT u.active,r.status,u.approval_status FROM users u JOIN app_runs r ON r.user_id=u.id WHERE u.id=? AND r.id=?", (user_id, run_id)).fetchone()
            if not active or not active[0] or active[2]!='approved' or active[1] not in {"queued", "running"}:
                return None
            if attempt:
                from .job_states import review_stop_reason, ReviewStopped
                decision=review_stop_reason(self.job_review_state(user_id,attempt[0]))
                if decision:raise ReviewStopped(decision)
            spent = self.db.execute("SELECT COALESCE(SUM(COALESCE(charged_usd,reserved_usd)),0) FROM usage_ledger WHERE user_id=? AND run_id=?", (user_id, run_id)).fetchone()[0]
            # Respect reductions made after this run was queued, too.
            current = self.settings(user_id)
            if spent + amount > min(settings.run_budget, current.run_budget) or self.spending(user_id) + amount > min(settings.monthly_budget, current.monthly_budget):
                return None
            if attempt:
                from job_radar.platform.attempts import reason, RetryBlocked
                job_id, stage, key = attempt
                blocked=reason(self,user_id,job_id,stage,key,run_id=run_id,recovery_of=recovery_of)
                if blocked:raise RetryBlocked(blocked)
            if recovery_of is not None:
                from .attempts import MAX_RUN_RECOVERIES, MAX_RECOVERY_USD, RECOVERY_BUDGET_SHARE, RetryBlocked
                if not attempt:raise RetryBlocked('recovery_unavailable')
                recovery = self.db.execute('''SELECT count(*),COALESCE(SUM(MAX(reserved_usd,COALESCE(charged_usd,0))),0)
                    FROM usage_ledger WHERE user_id=? AND run_id=? AND json_extract(diagnostics_json,'$.recovery_of') IS NOT NULL''', (user_id,run_id)).fetchone()
                cap = min(MAX_RECOVERY_USD, RECOVERY_BUDGET_SHARE * min(settings.run_budget, current.run_budget))
                if recovery[0] >= MAX_RUN_RECOVERIES:
                    raise RetryBlocked('recovery_limit')
                if recovery[1] + amount > cap:
                    raise RetryBlocked('recovery_budget')
            diagnostic = {'scope': attempt[1], 'code': 'requested', 'recovery_of': recovery_of} if recovery_of is not None else {}
            ledger=self.db.execute("INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,created_at,diagnostics_json) VALUES (?,?,?,?,?,?)", (user_id, run_id, provider, amount, now(),json.dumps(diagnostic))).lastrowid
            if attempt:
                self.db.execute('INSERT INTO ai_attempts VALUES (?,?,?,?,?,?)',(ledger,user_id,job_id,stage,key,now()))
            return ledger

    def settle(self, ledger_id: int, cost: float | None, input_tokens: int | None, output_tokens: int | None, status="complete"):
        with self.transaction():
            self.db.execute("UPDATE usage_ledger SET charged_usd=?,input_tokens=?,output_tokens=?,status=? WHERE id=?", (cost, input_tokens, output_tokens, status, ledger_id))

    def provider_diagnostic(self, user_id, run_id, ledger_id, diagnostic):
        data = Diagnostic.model_validate(diagnostic)
        with self.transaction():
            self.db.execute('UPDATE usage_ledger SET diagnostics_json=? WHERE id=? AND user_id=? AND run_id=?',
                            (data.model_dump_json(exclude_none=True), ledger_id, user_id, run_id))

    def provider_diagnostics(self, user_id, run_id):
        rows = self.db.execute('''SELECT id,provider,charged_usd,reserved_usd,input_tokens,output_tokens,diagnostics_json FROM usage_ledger
            WHERE user_id=? AND run_id=? ORDER BY id DESC LIMIT 100''', (user_id, run_id))
        results = []
        for row in rows:
            if row['diagnostics_json'] == '{}':
                continue
            results.append(dict(row) | {'diagnostic': Diagnostic.model_validate_json(row['diagnostics_json']).model_dump()})
        return list(reversed(results))

    def latest_evaluation(self, user_id: str, job_id: int):
        row = self.db.execute("SELECT * FROM evaluations WHERE user_id=? AND job_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (user_id, job_id)).fetchone()
        return dict(row) if row else None
