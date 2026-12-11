# Development account & AI credentials

Isolated branch stacks can optionally provision a single development admin account and Anthropic/Telegram settings from an ignored `.env` file (`0600`). Production `web` and `worker` containers never read `TEST_*` variables.

## Configure `.env` (mode `0600`, ignored by Git)

```dotenv
JOB_RADAR_DEV_BOOTSTRAP=true
TEST_USER_EMAIL=dev@example.test
TEST_USER_PASSWORD='choose-a-unique-development-password'
TEST_ANTHROPIC_API_KEY='your-development-key'
TEST_SCREENING=jev
TEST_SCREENING_MODEL=claude-haiku-5-5
TEST_LLM_MODEL=claude-sonnet-5-5
TEST_SUMMARIES=true
TEST_RUN_BUDGET=0.10
TEST_MONTHLY_BUDGET=1
TEST_MAX_JOBS=5
TEST_TELEGRAM_BOT_TOKEN=
TEST_TELEGRAM_CHAT_ID=
```

- Single-quote values containing spaces or `#`; `$` is treated literally (no shell interpolation).
- Use a dedicated Anthropic API key with a small spending limit (set it in the Claude Console). Normal users always save their own keys in **Connectors**.
- `TEST_TELEGRAM_CHAT_ID` must be your personal chat ID (not the bot's ID from `getMe`).

## Run branch bootstrap

```bash
sudo ./scripts/develop.sh            # build, bootstrap if enabled, start
sudo ./scripts/develop.sh bootstrap  # resync .env later
sudo ./scripts/develop.sh stop       # retains .development/ data
```

The `bootstrap` container runs with `network_mode: none`, mounts `.env` read-only, encrypts tokens into the managed test account, and exits before `web`/`worker` start. It never adopts existing normal users, never starts paid runs on startup, and fails closed if runs are active. Set `JOB_RADAR_DEV_BOOTSTRAP=false` to stop resyncing while keeping the test account.

For direct CLI development (without Docker):

```bash
JOB_RADAR_ENV=development uv run job-radar \
  --db .development/manual/job-radar.sqlite3 \
  --master-key-file .development/manual/master.key \
  bootstrap-test-user --env-file .env
```

## Model routing & cache notes

- **Anthropic only**: Claude Haiku 5.5 (`claude-haiku-5-5`) handles fast first-pass screening; Claude Sonnet 5.5 (`claude-sonnet-5-5`, `low` effort) is the default verification/summarization model and Claude Opus 5.5 (`claude-opus-5-5`) drafts searches. The allowlist and prices live in `src/job_radar/platform/providers.py`.
- **Two-stage caches**: Screening (`SCREENING_VERSION`) and final assessments (`EVALUATOR_VERSION`) cache independently. Changing weights, queue limits, queries, timezone, or notification settings never invalidates AI caches.
- **Triage**: Confirmed requirement failures at or above your mismatch confidence threshold route to **AI mismatch**; uncertain/low-confidence requirements and product anti-interest cautions route to **Needs human review**.
- **Budgets**: Estimated costs (including thinking tokens) are reserved atomically before paid calls; set a spending limit in the Claude Console as well.
