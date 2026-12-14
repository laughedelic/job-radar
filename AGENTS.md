# Job Radar: project guide for agents

## Current contract & scope

- Single CV-backed dashboard contract ([0068](docs/adr/0068-prelaunch-current-contract-and-schema.md)): one CV-backed profile/settings representation (`snapshot_version: 1`), one `simple_destinations` model, shared working/posting languages, known-evidence Match ranking and clean pre-launch SQLite baseline (`001_prelaunch.sql` + forward-only migrations).
- Historical pre-baseline or unversioned populated databases fail closed on open — never reset them automatically. The legacy Germany engineering CLI (`config.Profile`, deterministic classifier) remains independent.
- Scope: vacancy discovery/persistence through freehire, multi-user authenticated FastAPI/Jinja2/SQLite dashboard, configurable criteria/weights, account-owned encrypted Anthropic/Telegram credentials, budgeted Jev → Luna evaluation, plain company/position notes, manual/external application tracking, and optional email/Telegram digests & bot commands.
- Out of scope (never add): automatic job applications, company web research/Anthropic web tools, web crawlers, company-level AI scoring, CDNs or a frontend build pipeline.
- Live SQLite tables, ownership and erasure boundaries are documented in [docs/schema-inventory.md](docs/schema-inventory.md) (checked in CI via `scripts/schema_inventory.py --check`).

## Branches, commits, reviews & deployment

- Work on descriptive non-`main` branches (e.g. `codex/*` or `antigravity/*`) and merge through pull requests into `main`. Never develop in `/opt/job-radar/current` (immutable release symlink).
- **PR & deploy cadence**: do **not** push, open a PR, or deploy after every change. Commit locally on the branch and **ask the user** whether they want to deploy. Only after the user approves (and all local tests pass): push, create the PR, record exact-head `agent-review`, wait for CI, merge, and deploy.
- **External / fork PRs**: fetch `refs/pull/<n>/head` into a local branch to review and test. When adding maintainer fixes (with `maintainer_can_modify`), add new commits on top of the contributor's commits (never rewrite or force-push away their history), run local verification, and only push to the contributor's PR branch after user approval (with a short note on the PR). Inspect any `.github/workflows/` changes before approving first-time contributor CI runs. Record exact-head `agent-review` on the final head SHA, wait for CI, and merge with a regular merge commit pinned to that exact SHA so contributor authorship is preserved.
- **Git identity**: leave Codex's repo git config untouched. When committing from Antigravity, pass `-c user.name="Valerii Zhyla" -c user.email=35999452+ValeriiZhyla@users.noreply.github.com` and add the trailer `Co-authored-by: Google Antigravity <noreply@google.com>` (never use `antigravity@users.noreply.github.com`, which maps to an unrelated GitHub account).
- **Branch stacks**: use `sudo ./scripts/develop.sh` (set `JOB_RADAR_DEV_PORT` for simultaneous stacks). Never copy production data, encryption keys or credentials into development. `scripts/develop.sh reset --confirm` resets only that branch's `.development/<slug>/` state.
- **Focused exact-head reviews** ([0024](docs/adr/0024-focused-reviews-and-proportional-verification.md), [0091](docs/adr/0091-agent-reviews-codex-and-antigravity.md)): before merging, the active subscription-authenticated Codex or Antigravity agent reviews the PR diff and directly affected behavior (security, tenant boundaries, fault tolerance, persistence/migrations, deployment). Full audits and separate reviewer processes run only on user request. Never provision an AI API key or API-billed review action.
- **Recording reviews**: resolve blocking findings and record a fresh report/status for the exact final PR head using `/opt/personal-infra/scripts/record-agent-review.py --reviewer <codex|antigravity>` (`agent-review` status; legacy `scripts/record-codex-review.py` remains supported for Codex). State scope, base/prior reviewed SHAs, reused evidence and new checks honestly; never carry a passing status to an unreviewed head.
- **Semantic versioning & automatic releases**: before opening/merging a PR into `main`, bump `[project].version` in `pyproject.toml` and refresh `uv.lock` (`uv lock --offline`) using SemVer: **no bump** for docs/test/CI/internal-only PRs; **`PATCH`** (`X.Y.Z+1`) for bug fixes, UI/copy polish, alert/performance tuning, or security hardening; **`MINOR`** (`X.Y+1.0`) for new user-facing features, pages/settings, or forward-only SQL migrations; **`MAJOR`** (`X+1.0.0`, including `1.0.0`) only with explicit user approval. Merging a new version to `main` automatically creates tag `vX.Y.Z` and publishes a GitHub Release via `.github/workflows/release.yml` (never tag manually before merge).
- **Automatic production release**: push to `main` triggers `.github/workflows/deploy.yml` → VM root-owned `/usr/local/libexec/job-radar-release`. It verifies every new first-parent `main` commit has a merged PR into `main` (same-repo or fork), exact-head `agent-review` (or legacy `codex-review`) from the owner, and passing PR checks before building. Only `web` joins `proxy`; `worker` stays private; trust forwarded headers only from configured proxy CIDRs. Production DB and `master.key` live in ignored `data/`, backed up before container replacement; releases defer if runs are queued/active/cancelling and never auto-restore on failed migrations. See [docs/deployment.md](docs/deployment.md).

## Working commands & verification

Run from the repository root with `uv` (`/home/agent/.local/bin/uv` on this VM):

```bash
uv sync --frozen
uv run --offline --frozen pytest -q -n auto --dist worksteal -m 'not browser'
uv run --frozen python scripts/schema_inventory.py --check
uv run --frozen python scripts/check_browser_ci.py
uv build
# Browser checks (focused files on local commits; full parallel suite when shared UI/shell/auth/JS changed before PR):
RUN_BROWSER=1 uv run --frozen pytest -q -n 3 --dist worksteal -m 'browser and not benchmark'
# Optional isolated timing / live API checks:
RUN_BROWSER=1 uv run --frozen pytest -q -m benchmark
RUN_LIVE_API=1 uv run pytest -q -m live
```

- **Two-tier local-first verification (CI is last line of defence)** ([0024](docs/adr/0024-focused-reviews-and-proportional-verification.md), [0084](docs/adr/0084-prepared-and-parallel-ci.md), [0093](docs/adr/0093-faster-and-outlier-resilient-ci.md), [0098](docs/adr/0098-lean-ci-minute-budget.md)):
  - **Local commits (iterating before deploy approval)**: run only the affected offline + browser test files (fast feedback, ~1 min), plus `schema_inventory.py --check` if schema/docs changed.
  - **Before creating a PR** (except pure docs-only changes): run the parallel offline suite (`-n auto --dist worksteal -m 'not browser'`), `schema_inventory.py --check`, `check_browser_ci.py`, `uv build`, and affected Playwright browser tests — or the full parallel browser suite (`-n 3 --dist worksteal -m 'browser and not benchmark'`) when touching shared layout/CSS/JS/navigation/auth (and `-m benchmark` alone when rendering/performance changed). Never use PR CI as a "push → test fails → fix → push" loop; `.github/workflows/checks.yml` (offline suite, 2 balanced Playwright shards, sequential outlier-resilient benchmark, packaging, Compose validation; pure docs-only PRs take the fail-closed fast path via `scripts/classify_ci_changes.py`) is the **last line of defence**.
- AI and Telegram tests use mock transports; never spend real account credits, send real messages or run live ingestion (`job-radar ingest`) as a routine test. Run `-m benchmark` without competing test processes; refresh `.github/browser-durations.json` after substantial browser test changes, and update the image pin when Playwright changes.
- **VPS troubleshooting & health checks**: when asked to analyze logs or system health, run `job-radar-diagnose --since 24h` (or `job-radar-diagnose --trace <id>` / `uv run job-radar diagnose`) first instead of probing private user tables or raw secrets; see [docs/operations.md](docs/operations.md).

## Core cross-cutting invariants

- **Tenant isolation**: share only public source vacancies (`jobs`) and minimal source employer identities (`companies`). Settings, CVs, credentials, searches/presets, evaluations, attempts, runs, usage, tracking, notes, exports and deliveries are strictly owner-scoped. Admin Operations shows bounded operational aggregates only, never private user content or credentials.
- **Secrets & privacy**: credentials are write-only and encrypted with tenant/purpose-bound Fernet using `data/master.key` (persistent, `0600`, out of Git/images/logs, backed up with SQLite). Never echo credentials, raw upstream bodies, prompts, CV text/ciphertext or secret URLs into logs, diagnostics or public caches.
- **Mutations & HTTP safety**: every dashboard mutation requires CSRF and an allowed origin; `GET` requests never write state, trigger AI calls or apply drafts. Enforce actual streamed byte/time/field bounds on forms and uploads (`web/requests.py`).
- **Explicit transactions**: use `Repository.transaction()` (`BEGIN IMMEDIATE` for writes, `write=False` for read snapshots); nested helpers join without committing their caller. Keep password hashing, document parsing and external network requests outside write transactions.
- **Budgeted paid work & failure safety**: reserve estimated AI cost atomically before paid calls (including thinking output) and retain reservations on ambiguous failures. Only bounded confirmed text-output recovery under [0112](docs/adr/0112-stable-assessments-and-bounded-recovery.md) may repeat paid AI work automatically; never replay uncertain AI or SMTP/Telegram sends without explicit acknowledgement. Never start background/paid work implicitly on save or `GET`.
- **Personal decisions stop review** ([0088](docs/adr/0088-all-personal-decisions-stop-review.md)): Want to Apply, Ignored, Applied and any current owner Tracking record (open or closed) stop vacancy evaluation across admission, worker checks, brief stages and paid reservation.
- **Data & backup safety**: keep credentials, SQLite databases, backups and full-description review packs out of Git. Never overwrite a backup destination or delete persistent data/backups/unrelated resources. See [docs/operations.md](docs/operations.md).

## Architecture map

| Area | Path | Responsibility |
| --- | --- | --- |
| CLI & legacy pipeline | `src/job_radar/cli.py`, `config.py`, `models.py`, `api/`, `ingestion/`, `filtering/`, `reporting/` | Entry point, Germany engineering CLI, freehire client, normalization, deterministic classifier, reports. |
| Persistence | `src/job_radar/storage/repository.py`, `storage/migrations/`, `platform/store.py` | SQLite lifecycle, forward-only migrations (`001_prelaunch.sql`+), transactional store, queues, cost reservations. |
| Domain services | `src/job_radar/platform/` | Auth/sessions/OAuth, CV sandbox IPC, profile/locations/search setup, Anthropic evaluation/queue, tracking, notes, worker, schedules, email, Telegram. |
| MCP server | `src/job_radar/agent_mcp/`, `platform/mcp_oauth.py`, `web/mcp_oauth_routes.py` | `job-radar mcp --user` stdio server and remote `/mcp` + `/oauth` OAuth 2.1 server with live `/admin?view=mcp` controls ([0133](docs/adr/0133-remote-mcp-oauth-and-prompt-injection-containment.md), [0134](docs/adr/0134-remote-mcp-multi-tenant-hardening-and-admin-controls.md)): owner-scoped `query_only` read tools and guarded write tools ([0131](docs/adr/0131-read-only-local-mcp-server.md), [0132](docs/adr/0132-mcp-write-tools-through-dashboard-guards.md)). |
| Web dashboard | `src/job_radar/web/` (`app.py`, `*_routes.py`, `templates/`, `static/`), `visuals/` | Server-rendered FastAPI/Jinja2 dashboard, local CSS/fonts/icons, progressive-enhancement JS, visual guide. |
| Containers & CI | `compose.yaml`, `compose.public.yaml`, `compose.development.yaml`, `Dockerfile`, `scripts/`, `.github/workflows/` | Unprivileged `web`/`worker`/networkless `cv-parser` services, dev stacks, CI checks, production deploy trigger. |
| Docs, tests & config | `docs/`, `tests/`, `config/`, `reports/` | User guides, ADRs (`0001`+), schema inventory, offline/browser/benchmark tests, legacy YAML defaults, dated evidence. |

## Subsystem guides (read before editing)

Before modifying a subsystem, read its current-state invariant guide:

| When working on… | Read first |
| --- | --- |
| Auth, registration, Google OAuth, remote-MCP OAuth, sessions, recovery, erasure, secrets, admin ops, `.env` bootstrap | [docs/agents/auth-and-security.md](docs/agents/auth-and-security.md) |
| CV upload/sandbox, profile tabs, destinations/languages, search setup, presets, Sol generation, discovery | [docs/agents/profile-and-search.md](docs/agents/profile-and-search.md) |
| Anthropic screening→text evaluation, semantic caches, criteria/weights/Match, queue, retries, tracking, `/track`, notes, exports, MCP tools | [docs/agents/evaluation-and-tracking.md](docs/agents/evaluation-and-tracking.md) |
| Single durable worker, schedules/execution choice, SMTP/email digests, unsubscribe, Telegram digests/bot, failure alerts | [docs/agents/notifications-and-worker.md](docs/agents/notifications-and-worker.md) |
| Templates, CSS/palette/fonts, controls, copy, Overview/Inbox/Tracking layout, progressive navigation, CV/switch JS | [docs/agents/web-and-ui.md](docs/agents/web-and-ui.md) |
| Legacy Germany engineering CLI, freehire `/api/v1/agent/jobs/search` client, normalization, deterministic classifier | [docs/agents/legacy-cli.md](docs/agents/legacy-cli.md) |

Tiny pointer files in [src/job_radar/web/AGENTS.md](src/job_radar/web/AGENTS.md) and [src/job_radar/platform/AGENTS.md](src/job_radar/platform/AGENTS.md) mirror this routing for hierarchical agent discovery. Sibling `CLAUDE.md` files only import their `AGENTS.md` (`@AGENTS.md`) because Claude Code does not load `AGENTS.md`; keep instructions in `AGENTS.md`.

## Documentation & maintenance conventions

- **Keep root `AGENTS.md` under 16 KiB** (enforced by `tests/test_agents_docs.py` so Codex's 32 KiB cap and Antigravity's rule loader never truncate it). Do not append chronological ADR summaries here.
- **Edit subsystem guides in place**: when behavior changes, record the decision as a new ADR `docs/adr/NNNN-short-kebab-case-name.md` (status, date, context, decision, consequences), update [docs/index.md](docs/index.md) (linking superseded ADRs without deleting history), and update the **current-state** section of the relevant `docs/agents/*.md` guide in place.
- Keep `README.md` brief and user-facing; put extended guides in `docs/cli.md`, `docs/user-guide.md` and `docs/operations.md`; keep dated experiment/verification observations in `reports/`.
