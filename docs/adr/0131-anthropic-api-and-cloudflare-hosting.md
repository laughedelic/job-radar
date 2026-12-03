# 0131: Anthropic API as the AI provider and Cloudflare container hosting

- **Status**: Accepted
- **Date**: 2026-12-03
- Supersedes [0011](0011-openrouter-only.md) (OpenRouter as the sole AI provider). Adds a managed hosting option next to the Compose deployment of [0007](0007-python-dashboard-and-private-compose.md) and [0008](0008-reviewed-public-deployment.md).

## Context

This fork runs Job Radar for one person who already pays for the Anthropic API and does not want to operate a VM. Two changes follow:

1. Calls go straight to the Anthropic Messages API through the official Python SDK instead of through OpenRouter, using current Claude models.
2. The app must run on Cloudflare without a server to maintain, and should cost little while nobody uses it.

## Decision

### Anthropic API

- Each account saves its own Anthropic API key (encrypted, kind `anthropic`) under **Connectors**; there is still no shared environment key and no provider selector. A key check lists one model, which proves the key without generating anything.
- Reviewed models and prices live in `providers.py`: Claude Haiku 5.5 for quick screening (internal stage name `jev`), Claude Sonnet 5.5 for verification and summaries (`low` effort by default), and Claude Opus 5.5 for search drafts. Settings fields are `ai_model`, `ai_effort` and `screening_model`. Default budgets rise to $2 per run and $20 per month to match the higher per-token prices.
- `anthropic_api.py` sends exactly one request per budget reservation: SDK retries are off (`max_retries=0`), redirects and ambient proxy settings are refused, and timeouts come from the run deadline. Structured outputs (`output_config.format`) carry the existing strict JSON schemas.
- Opus and Sonnet requests opt into server-side refusal fallback. Cost is computed from `usage.iterations` when present, so a declined first attempt and its fallback are both charged.
- Billing outcomes: HTTP 4xx and 529 settle at $0 as `rejected` (Anthropic does not bill requests it refuses before generating); timeouts, connection failures and other 5xx keep their reservation as `uncertain`; reported usage settles even when the envelope is unusable. One bounded retry inside the same reservation is allowed for a 429 whose `Retry-After` fits the run deadline.
- Failure codes become `anthropic_missing`, `anthropic_invalid`, `anthropic_credit`, `anthropic_limit`, `anthropic_rate`, `anthropic_overloaded` and `anthropic_forbidden`, classified from the documented status and error type only.
- Saved settings snapshots with the old OpenRouter fields are rejected as unsupported, in line with the pre-launch policy: start from a fresh database.

### Cloudflare hosting

- `cloudflare/` holds a Worker, one Durable Object (`JobRadar`, a single instance named `main`) and a container image built from the repository. The Durable Object uses the native container API with the `durable_object` scheduling policy.
- The container's PID 1 (`cloudflare/container/supervisor.py`) validates settings, writes the master key, restores SQLite from R2 with Litestream, migrates, provisions the first administrator from secrets (`job-radar provision-admin`), and then runs Litestream replication, the CV parser, web and worker. On SIGTERM it stops web and worker before Litestream's final sync.
- Each child runs under its own account with no capabilities, `no_new_privs`, and only the environment it needs: R2 credentials reach Litestream only (installed execute-only, so the kernel hides its environment from the app account), the admin password and an optional `ANTHROPIC_API_KEY` reach the one-off provisioning step only, SMTP settings reach the worker only.
- The CV parser cannot have its own network namespace inside one container. A new `JOB_RADAR_CV_ISOLATION=account` mode requires instead that the parser account can neither own nor read the data directory, still refuses root and any capability, and keeps the per-document seccomp sandbox that removes network and file-writing system calls. The socket is shared through a dedicated group.
- Sleep: every 5 minutes the Durable Object runs `job-radar activity` inside the container. It reports running, cancelling and due queued runs, due schedules and due email (only when SMTP is configured), plus the next due time. After an idle window (15 minutes by default) with no visits and no such work, the container stops; an alarm at the next due time wakes it again, and a cron trigger every 6 hours is a backstop for Telegram commands and anything the activity check does not cover.
- A deploy does not interrupt a running container. It restarts on the new image once nothing is running and nobody has clicked for 2 minutes.

## Consequences

- Cloudflare costs follow awake time (memory is billed for the provisioned instance), so a personal installation stays close to the $5 Workers Paid minimum.
- SQLite still has one writer: the single Durable Object guarantees one container at a time. Writes reach R2 about a second after commit; a crash can lose that last second.
- The first visit after sleep waits for a cold start (restore, migrate, start) and sees an auto-refreshing "waking up" page.
- Telegram commands sent while the app sleeps are answered on the next wake-up.
- The Compose deployment is unchanged and remains the reference for self-hosting on a VM.
