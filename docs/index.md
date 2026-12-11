# Documentation

## For humans

- [Installation & configuration](installation.md): Docker Compose quick start, `.env` reference, optional Google sign-in and SMTP.
- [User guide](user-guide.md): Profile & CV, searches, AI evaluation, inbox, tracking, notes, budget and scheduling.
- [Notifications & Telegram](notifications.md): Email digests, Telegram setup, private bot commands and admin pending-approval alerts.
- [Operations & administration](operations.md): Account approval policy, backups/restore, health alerts, `job-radar diagnose` and tests.
- [Standalone CLI & freehire API](cli.md): Direct CLI commands, YAML config and freehire API notes.
- [MCP for AI assistants](mcp.md): Local stdio and optional remote HTTPS/OAuth MCP server to review and update your workspace from Claude, ChatGPT, Claude Code, Codex and other clients.
- [Security & privacy](../SECURITY.md): Data boundaries, encryption and vulnerability reporting.

## For AI agents & contributors

- [Project guide for agents](../AGENTS.md): Project scope, workflow commands, cross-cutting invariants and subsystem routing.
- [Subsystem invariant guides](agents/): Current-state contracts for [auth & security](agents/auth-and-security.md), [profile & search](agents/profile-and-search.md), [evaluation & tracking](agents/evaluation-and-tracking.md), [notifications & worker](agents/notifications-and-worker.md), [web & UI](agents/web-and-ui.md) and [legacy CLI](agents/legacy-cli.md).
- [Database schema inventory](schema-inventory.md): Live SQLite tables, ownership and erasure boundaries (CI-checked).
- [Production deployment & releases](deployment.md): Public HTTPS overlay, isolated branch stacks, agent reviews and automatic releases.
- [Development credentials](development-credentials.md): Isolated `.env` test-account bootstrap for branch stacks.
- [Visual guide](../visuals/README.md): Monochrome palette, console typography, semantic accents and component reference.
- Historical plans: [Functionality plan](adr/functionality-plan.md), [Refactoring plan](adr/refactoring-plan.md).

## Architecture Decision Records (`docs/adr/`)

- [0137: Age postings from discovery, separate source window and collection sweep](adr/0137-age-from-discovery-and-collection-sweep.md): owner `queue_age_basis` (`posted` default, or `discovered` to age from `jobs.first_seen_at`) and `source_window_days` (freehire `open_within_days`, 0 follows the age limit) in Search preferences, plus a one-time AI-free collect-run sweep (`sweep=on`, frozen `collection_sweep`, reading each query to the end of its still-open list) on Collection; extends [0016](adr/0016-recency-aware-evaluation-queue.md).
- [0136: Anthropic API as the AI provider](adr/0136-anthropic-api-provider.md): per-account Anthropic keys through the official SDK (Haiku 5.5 screening, Sonnet 5.5 verification, Opus 5.5 search drafts), one request per reservation with SDK retries off, $0 settlement for refused requests, `anthropic_*` failure codes; supersedes [0011](adr/0011-openrouter-only.md).
- [0135: Source location-tag prefilter for automatic review](adr/0135-source-location-tag-prefilter.md): owner `location_prefilter` setting (default on, **Collection**) defers automatic AI review of postings whose source country/region tags name only places outside every destination (`outside_destinations` queue reason), keeping untagged, worldwide, destination-country and destination-region postings and disabling itself for destinations without a known source region; explicit review bypasses it and AI caches are unaffected; extends [0016](adr/0016-recency-aware-evaluation-queue.md), [0058](adr/0058-shared-location-arrangements.md) and [0062](adr/0062-location-fit-without-relocation-or-visa.md).
- [0134: Remote MCP multi-tenant hardening, fair concurrency queue, and live admin controls](adr/0134-remote-mcp-multi-tenant-hardening-and-admin-controls.md): live `disabled`/`active`/`read_only`/`paused` activation from **Administration → Remote MCP** (`/admin?view=mcp`) on HTTPS + Secure-cookie deployments, `.env` `JOB_RADAR_MCP_*` server defaults, 3-tier (per-grant/per-user/global) write/run quotas, verified-grant `/mcp` rate limits, `FairQueue` fair-share concurrency scheduler, SQLite indexes/bounds (`021_mcp_oauth_grant_events.sql`), and `/oauth/consent` `same-origin` + `data-no-dirty` fixes; extends [0133](adr/0133-remote-mcp-oauth-and-prompt-injection-containment.md), [0118](adr/0118-system-health-telemetry-and-admin-alerts.md) and [0123](adr/0123-prepublication-hardening-and-sqlite-scaling.md).
- [0133: Remote MCP with built-in OAuth and prompt-injection containment](adr/0133-remote-mcp-oauth-and-prompt-injection-containment.md): opt-in `JOB_RADAR_REMOTE_MCP` inside `web`; Job Radar as its own OAuth 2.1 authorization server under `/oauth` (open DCR with caps and admin kill switch, PKCE, hashed codes, rotating tokens bound to `/mcp`), consent with separate read/write/run scopes and recent auth for elevated access, Connected apps, revocation with sessions; containment through least privilege, an untrusted-content envelope, per-grant limits and grant events; extends [0131](adr/0131-read-only-local-mcp-server.md), [0132](adr/0132-mcp-write-tools-through-dashboard-guards.md), [0025](adr/0025-persistent-sessions-and-account-setup.md) and [0130](adr/0130-web-memory-headroom-and-abuse-alert-tuning.md).
- [0132: MCP write tools through the dashboard's guards](adr/0132-mcp-write-tools-through-dashboard-guards.md): opt-in via `--allow-writes` (read-only by default), `set_decision`, `save_note`, `record_application`, `update_application` and `start_run` run in one write transaction through the dashboard's guarded platform functions (decision change moved into `job_states.change_state()`), require last-read state/revision/note hashes, and gate AI-spending runs on explicit `confirm_ai_spend`; extends [0131](adr/0131-read-only-local-mcp-server.md), [0088](adr/0088-all-personal-decisions-stop-review.md) and [0115](adr/0115-dedicated-tracking-workspace-and-shared-notes.md).
- [0131: Read-only local MCP server for one account](adr/0131-read-only-local-mcp-server.md): `job-radar mcp --user` serves six read-only, owner-scoped tools (Inbox triage, briefs with evidence, Tracking, notes, usage) over the official `mcp` Python SDK stdio transport, with true read-only (`mode=ro`, `query_only`) snapshots, a bounded `Baselines` cache, allowlisted fields, untrusted-content labelling and no new network surface; extends [0078](adr/0078-settings-exports-without-top-bar.md) and [0106](adr/0106-three-way-ai-triage-mismatch-tab-and-explanations.md).
- [0130: Web memory headroom, glibc arena bounding, and operational hardening](adr/0130-web-memory-headroom-and-abuse-alert-tuning.md): set `MALLOC_ARENA_MAX=2`, lower per-connection SQLite `PRAGMA cache_size` to `-4000` (4 MiB), raise `web`/`worker` `mem_limit` to `2g` and `/tmp` to `64m`, immediately release CV upload spool files, fix `sqlite_contention`/SMTP retry/`runs_queue_stuck`/`auth_mail_degraded`/`security_abuse_spike` alerts and add `web_heartbeat_stale`/`systemic_openrouter_rate`, eliminate event-loop SQLite blocking and idle write-lock churn, omit unused `raw_payload`/`settings_json` blobs, prune resolved alerts/expired devices/old `ingestion_pages`, and cache `404` responses for legacy browser icon probes; extends [0118](adr/0118-system-health-telemetry-and-admin-alerts.md) and [0123](adr/0123-prepublication-hardening-and-sqlite-scaling.md).
- [0129: Spec-accurate PDF validation and ODT, TXT, and MD CV formats](adr/0129-cv-parser-pdf-structure-and-odt-text-formats.md): context-aware iterative BFS PDF validation (supporting `/Outlines` `/Next` sibling chains and tagged `/StructElem` `/A` attributes while closing `/Next` action-array chaining) plus sandboxed `.odt`, `.txt`, and `.md` CV parsing and upload UI support; extends [0056](adr/0056-private-cv-and-profile-enrichment.md) and [0064](adr/0064-direct-cv-upload-and-in-place-switches.md).
- [0128: Return the linking browser tab to Notifications](adr/0128-telegram-linking-browser-return.md): owner-scoped read-only observation of completed Telegram `/start`, automatic original-tab return to Notifications, bounded visible-only polling, and manual/failure fallbacks for shared and personal bots.
- [0127: Coherent notification channel settings](adr/0127-coherent-notification-channel-settings.md): stable single-column Telegram/Email layout, explicit shared digest filters, and website-only mode that hides external options and pauses digests plus commands while retaining the connection; refines [0125](adr/0125-unified-notifications-setup-and-mobile-bar-stability.md).
- [0126: Mobile 100dvh app-shell scroll container](adr/0126-mobile-app-shell-scroll-container.md): locked `100dvh` flex shell on authenticated mobile viewports (`html.enhanced.has-workspace`, `overflow: hidden; overscroll-behavior: none`) with static flex `.sidebar`, clipped `.workspace` scroll container between top/bottom bars, clean `.primary-navigation` without `translate3d`/bleed skirts, `visualViewport` keyboard height sync, and `.workspace`-aware JS scroll restoration; supersedes the window-scroll/bleed-skirt portion of [0125](adr/0125-unified-notifications-setup-and-mobile-bar-stability.md).
- [0125: Unified notifications setup and iOS/Android mobile bar stability](adr/0125-unified-notifications-setup-and-mobile-bar-stability.md): single-row explicit-choice Notifications setup in Overview (`notifications_configured`), streamlined two-tab Connectors (`API keys` + unified `Notifications` showing Email/shared Telegram only when admin-configured + collapsible Advanced custom bot, redirecting legacy `?section=telegram`), and fixed mobile top/bottom bars with `viewport-fit=cover`, `#0b0b0b` edge bleed skirts, and `body.keyboard-open` bottom-bar auto-hide (mobile scroll anchoring superseded by [0126](adr/0126-mobile-app-shell-scroll-container.md)).
- [0124: Mobile navigation, responsive Inbox/Tracking ergonomics and settings polish](adr/0124-mobile-navigation-and-responsive-polish.md): slim `56px` sticky mobile header + fixed 4-tab bottom bar + auto-closing overlay `More` drawer (`Escape` + `.has-active` indicator, refines mobile `more` persistence in [0086](adr/0086-preserved-sidebar-menu-state.md)), contextual `.mobile-section-nav` pills and sticky mobile save bar on settings, single-column Inbox cards with 2-column `Label`+`Sort`, collapsible mobile Tracking dates and `2×2` stage pills, touch-visible evidence/budget metadata, and zero-overflow `320px`/`200%`-scale responsiveness.
- [0123: Pre-publication security hardening, release hygiene, and ~100-user SQLite scaling](adr/0123-prepublication-hardening-and-sqlite-scaling.md): secret format validation and isolated `bot.listen()`, pre-shared-bot manual chat-ID guards, narrowly scoped `password_slot()` and password/link throttling, HKDF subkeys for telemetry HMAC and 90-day unsubscribe TTL, sanitized 413 telemetry, `location_routes.py` `aiter_raw()` and daily health digest fixes, clean sdist/Compose/fork-safe CI hygiene, migration `017_sqlite_scale_indexes.sql` + `owned_jobs` CTE + `synchronous=NORMAL` + throttled sessions, concurrent single-worker threadpool with interactive fast-lane, O(1) `bot.authorize()`, and 3-child `cv-parser`.
- [0122: Cooperative deployment drain, graceful web cutover, and resilient note autosave](adr/0122-cooperative-deployment-drain-and-graceful-cutover.md): `app_settings.deploy_state` cooperative worker/mail drain preserving `queued` runs, `job-radar drain` and `job-radar migrate` CLI primitives, `uvicorn` 15s graceful shutdown + `web` 25s grace period, Caddy `lb_try_duration` cutover guidance, note autosave transient retries, draining notice banner, and `/admin?view=health` drain controls.
- [0121: Admin-managed shared Telegram bot with website branding and optional BYO bots](adr/0121-shared-admin-telegram-bot-and-branding.md): deployment-scoped encrypted `app_secrets` (`016_shared_telegram_bot.sql`), one-click managed Telegram bot as default with optional BYO bot fallback (`Settings.telegram_mode`), private-chat-only enforcement and `bot_id`-preserving token rotation, `429 Retry-After` / shared-`401` separation, and `/admin?view=telegram` controls for name, description, and profile icon (`setMyProfilePhoto` with default black-circle Job Radar icon).
- [0120: Recommendation quality contracts, role duration preference and Luna low reasoning](adr/0120-recommendation-quality-and-luna-low-reasoning.md): `contract_duration` preference (`any`/`unlimited`/`limited`), shared `employment_types` authority, dormant-until-configured `employment_fit` criterion, closed-world `language_fit` mismatches when working languages are set, explicit foreign-remote `Location fit` mismatches, anti-interest non-expansion + `0.75` confidence gate + `crypto / web3`, structured evaluation prompts (`EVALUATOR_VERSION` 5.0.0 / `SCREENING_VERSION` 4.0.0), and `low` reasoning default on GPT-6 Luna backed by [evaluation-quality-comparison-2026-11-28.md](../reports/evaluation-quality-comparison-2026-11-28.md).
- [0119: Provider rate-limit coordination, shared Freehire query cache and queue fairness](adr/0119-provider-rate-limiting-and-query-cache.md): shared public Freehire page cache (`source_query_cache`, `014_rate_limiting_and_cache.sql`), 24h `/locations/suggest` LRU, global pacing/429 cooldown (`provider_rate_limits`), `app_runs` priority & deferral (`not_before`), schedule jitter/backpressure, and safe unbilled OpenRouter 429 handling.
- [0118: System health telemetry, email-only admin alerts and read-only diagnostics](adr/0118-system-health-telemetry-and-admin-alerts.md): operator-owned observability tables (`013_observability.sql`), persistent sanitized JSONL logs (`5 × 10 MB`), 60s worker health checks with deduplicated email-only admin alerts (`ADMIN_ALERT_EMAIL`, optional daily digest), **Administration → System health**, and read-only `job-radar diagnose`.
- [0117: Tracking modal closure, application notes, and editable history](adr/0117-tracking-modal-closure-application-notes-and-history-controls.md): modal popup for closing applications, owner-private `application_notes` (`012_application_notes.sql`), notes-first layout without Next action/Activity feed, and collapsed editable/deletable History under Application details; supersedes the inline close disclosure and main Activity/Next action sections in [0115](adr/0115-dedicated-tracking-workspace-and-shared-notes.md) and [0116](adr/0116-direct-application-progression-and-closure.md).
- [0116: Direct application progression and closure](adr/0116-direct-application-progression-and-closure.md): separate application actions, one-step stage progression and required closing reasons with optional notes; supersedes the primary stage editor in [0115](adr/0115-dedicated-tracking-workspace-and-shared-notes.md).
- [0115: Dedicated Tracking workspace and shared notes](adr/0115-dedicated-tracking-workspace-and-shared-notes.md): independent application pages, linked captured evaluations, visible shared notes/activity and private manual company-note sharing.
- [Tracking workspace verification](../reports/tracking-workspace-verification-2026-11-26.md): migration and privacy checks, shared notes, saved evaluations, native/mobile flows and rendering timings.

- [0114: Collection isolation and evaluation quality guards](adr/0114-collection-isolation-and-evaluation-quality-guards.md): per-record source validation with original pagination, discovery time allowance, verified AI rejection, deterministic salary outputs, zero-confidence unknowns and independent optional components; refines the screening/brief behavior in [0090](adr/0090-jev-luna-default-and-assessment-contracts.md) and output recovery in [0112](adr/0112-stable-assessments-and-bounded-recovery.md).
- [0113: Actionable pipeline error information](adr/0113-actionable-pipeline-error-information.md): accurate stop reasons, named assessment/recovery outcomes, current retry status alongside frozen history, direct links across pagination and safe discovery failure guidance; refines the presentation in [0112](adr/0112-stable-assessments-and-bounded-recovery.md).
- [0112: Stable assessment generation and bounded recovery](adr/0112-stable-assessments-and-bounded-recovery.md): required criterion fields, one budgeted text recovery after unaffected postings, private diagnostics and separate pipeline/backlog status; supersedes the no-same-run-retry provisions of [0015](adr/0015-isolate-assessment-failures.md), [0043](adr/0043-reliable-discovery-and-private-presets.md) and [0104](adr/0104-portable-strict-schemas-resilient-search-plans-and-400-isolation.md).
- [0111: Named fact cards (`Title + Description`) for Additional experience, skills, and education](adr/0111-profile-fact-cards.md): replace cramped 7-row textareas on Additional experience, skills, and education with wider repeatable `Title (optional) + auto-growing Description` cards serialized cleanly to `## Title\nDescription` blocks with progressive JS + no-JS fallback.
- [0110: Retire `product_interest` weighted rating while keeping `product_category` and `product_anti_interests`](adr/0110-retire-product-interest-rating.md): remove `product_interest` from default criteria, weights, evaluation, and `/preferences/products` (stripping legacy entries cleanly on load) while keeping the descriptive `product_category` label and optional `product_anti_interests` caution flag.
- [0109: Split Inbox newest sort with persistent preference and Overview alert dismissal](adr/0109-inbox-sort-split-memory-and-overview-alert-dismissal.md): split Inbox `Newest first` into `Newest postings first` (`newest`) and `Newest evaluations first` (`newest_evaluations`), persist `workspace_state.inbox_sort` across views and Overview links, and add a CSRF-protected per-run **Dismiss** action (`POST /overview/dismiss-alert`) on Overview's run-failure banner (`010_workspace_sort_and_dismissed_alert.sql`).
- [0108: Approximate offline salary currency conversion](adr/0108-approximate-salary-currency-conversion.md): convert disclosed annual base salaries across major hiring currencies using offline reference rates in `compensation.py`, annotate approximate conversions in `compensation_fit` reasons, and align text evaluation prompts.
- [0107: Resilient assessment normalization, schema descriptions, and `answer_json` parse diagnostics](adr/0107-resilient-assessment-normalization-and-parse-diagnostics.md): add portable wire schema descriptions and prompt caps for evidence arrays (`EVALUATOR_VERSION` 4.5.1), normalize/deduplicate evidence and last-resort oversized prose before Pydantic validation, tolerate harmless fence/control-char quirks in `object_json()`, and record allowlisted `parse_error` diagnostics on `answer_json`.
- [0106: Three-way AI triage, AI mismatch Inbox tab, contextual explanations, location metadata fit and dormant product interest](adr/0106-three-way-ai-triage-mismatch-tab-and-explanations.md): always route confirmed requirement failures to `AI mismatch` (`/?view=excluded`, undecided by default, muted preserved score), keep product anti-interests in `Needs human review`, show brief triage explanations only while `state == 'new'`, permit `p0` location metadata for positive `Location fit` (`EVALUATOR_VERSION` 4.5.0), and hide dormant `Product interest` rows when blank.
- [0105: Stay in place on run actions and route bot/digest links to Overview and Job pages](adr/0105-stay-in-place-run-actions-and-overview-digest-links.md): keep `POST /runs` and retries in place with live-refreshing status on Overview, Job Detail, and `/runs`, route Telegram `/run`, `/history`, and Telegram/Email digests to `/overview` and `/jobs/{id}`, and reserve `/runs/{run_id}` for explicit selection from Overview or Runs.
- [0104: Portable strict JSON schemas, resilient search plan normalization, bounded passages, per-job HTTP 400 isolation, and non-sticky Overview alerts](adr/0104-portable-strict-schemas-resilient-search-plans-and-400-isolation.md): strip non-portable JSON Schema keywords in `strict_schema()`, cap postings to `<= 20` passages, isolate per-job HTTP `400` as `JobAssessmentError`, give Sol `12000` `max_tokens` with safe plan normalization and granular diagnostics, and clear Overview's failure banner when a newer run starts or finishes.
- [0103: Confirmed OpenRouter 402 classification, allowlisted diagnostics, bounded in-flight retry, and budget-only 402 emails](adr/0103-confirmed-openrouter-402-diagnostics-and-email-gating.md): record allowlisted `limit_source`/`error_reason` diagnostics, perform a bounded single pre-flight retry on `openrouter_in_flight_budget` (only when unbilled), separate unconfirmed `402` (`openrouter_payment_rejected`) from confirmed exhausted budget (`openrouter_credit`/`openrouter_limit`), and suppress failure emails for transient/unconfirmed 402s.
- [0102: Undecided-by-default AI Inbox tabs and split Pipeline/Budget Overview cards](adr/0102-undecided-ai-tabs-and-overview-pipeline-budget-cards.md): exclude already-decided positions by default from `Selected for you by AI` and `Needs human review` (with opt-in `decision=all`), remove the Inbox monthly spend pill, merge `Latest runs` into Overview's `Pipeline` card, and add a dedicated `Budget` card on Overview.
- [0101: Transparent evaluator updates, preserved stale results and explicit re-evaluation](adr/0101-transparent-evaluator-updates-and-explicit-refresh.md): make `EVALUATOR_VERSION`/`RULES_VERSION` bumps transparent, keep previous AI values in Inbox tabs with `Evaluated with old settings` / `Posting has updates` labels, stop automatic re-evaluation, and add explicit `refresh_scope` batch actions on `/runs`.
- [0100: Split Posting summary (position_summary) and Posting fit (fit_summary) plus subgrid tag-row alignment](adr/0100-position-summary-fit-summary-and-card-alignment.md): separate concise `position_summary` and personalized `fit_summary` in text assessments (`EVALUATOR_VERSION` 4.4.0), display Posting summary & Posting fit across UI/digests, and align card tag rows via CSS `subgrid`.
- [0099: Search preference defaults, Overview in-processing metric and cleaner position cards](adr/0099-search-defaults-overview-processing-and-card-ux.md): explicit Search preference and language defaults, Overview `In processing now` metric, positive-only `Bonuses`/`Equity` card tags, full-card click opening, and streamlined card status buttons.
- [0098: Lean CI minute budget and consolidated PR jobs](adr/0098-lean-ci-minute-budget.md): fold change classification into `tests`, run two balanced Playwright shards with sequential isolated benchmark in shard 1, and drop duplicate post-merge `main` test runs.
- [0097: Clean location sanitization, structured fallbacks and card omission](adr/0097-clean-location-display-and-fallbacks.md): strip comma/placeholder location artifacts, fall back to structured countries/regions/work mode, omit unknown location lines on cards, and show `Location not specified` only on detail headers.
- [0096: Modal re-authentication for high-impact actions only](adr/0096-modal-reauth-for-sensitive-actions.md): remove step-up re-auth from routine Connections and session-revoke controls, and present re-auth in a `<dialog>` popup (with 428 no-JS fallback) instead of inline menu fields.
- [0095: Managed Telegram bot lifecycle and one-click chat activation](adr/0095-managed-telegram-bot-lifecycle.md): saving a Telegram bot token verifies it, starts the listener and opens the one-click Start link; pressing Start activates commands, confirmation reply and pipeline run notifications together.
- [0094: Audit fixes, read-only GET invariants and per-user timezone](adr/0094-audit-fixes-and-user-timezone.md): per-user IANA timezone derived on signup and editable in Account, Jev payload deduplication, read-only `GET /`, partial-run match digest delivery, tenant scope guards and dead-code/doc/test cleanup.
- [0093: Faster offline tests, outlier-resilient benchmark and docs-only CI fast path](adr/0093-faster-and-outlier-resilient-ci.md): test-only fast Argon2id, per-route best-of-2 + median benchmark assertions and fail-closed docs-only PR CI.
- [0092: Modular agent instructions and size guardrails](adr/0092-modular-agent-instructions.md): slim root `AGENTS.md` (<= 16 KiB), six current-state `docs/agents/` subsystem guides, tiny subdirectory pointers and automated link/size checks.
- [0091: Agent reviews from Codex and Antigravity](adr/0091-agent-reviews-codex-and-antigravity.md): allow honest exact-head `agent-review` records from Codex or Antigravity while preserving legacy `codex-review` compatibility.
- [0090: Jev → Luna default and assessment contracts](adr/0090-jev-luna-default-and-assessment-contracts.md): audited shared context, typed criteria, compact references and preserved saved choices.
- [Jev → Luna context/contract audit](../reports/jev-luna-default-audit-2026-11-19.md): input inventory, request/schema findings and offline verification.

- [0089: Manual applications and Telegram /track](adr/0089-manual-applications-and-telegram-track.md): private external applications share Tracking, outcomes, exports and insights through web and guided Telegram entry.
- [Manual application verification](../reports/manual-application-tracking-verification-2026-11-19.md): migration preservation, private command confirmation, duplicate prevention and responsive/native forms.
- [0088: All personal decisions stop vacancy review](adr/0088-all-personal-decisions-stop-review.md): block all review/retry paths for Want to Apply, Ignored and Tracking, including at paid reservation.
- [0087: Want to Apply ends AI review](adr/0087-want-to-apply-ends-ai-review.md): preserve the owner's decision, stop further review and reserve backlog slots for unreviewed Inbox jobs.
- [0086: Preserve sidebar menu expansion](adr/0086-preserved-sidebar-menu-state.md): keep disclosures across navigation/reloads with owner-bound tab preferences and safe storage fallback.
- [0085: Single-column setup and account pipeline status](adr/0085-overview-pipeline-readiness.md): vertical readiness groups and accurate account status instead of a shared worker badge.

- [0084: Prepared and parallel CI](adr/0084-prepared-and-parallel-ci.md): prepared browser images, balanced browser shards, process isolation and complete coverage checks.

- [0083: Explicit execution choice and setup-ready start](adr/0083-explicit-execution-choice-and-setup-ready-start.md): required manual/automatic choice, hours/days and a first automatic run when setup is ready.
- [0082: Simple AI spending and advanced settings](adr/0082-simple-ai-spending-and-advanced-settings.md): prominent spending limits and review summary, with technical controls in a native disclosure.
- [0081: Single-column connections and status colors](adr/0081-single-column-connections-and-status-colors.md): vertically stacked connections and fields, with explicit missing and unchecked credential accents.
- [0080: Overview workflow sections](adr/0080-overview-workflow-sections.md): decision queues, saved positions, current application stages and exact filtered destinations.

- [0079: How it works address and single-column guide](adr/0079-how-it-works-address-and-single-column.md): matching page address, text-only menu link and six broad cards.

- [0078: Settings exports without the top bar](adr/0078-settings-exports-without-top-bar.md): separate jobs, notes and execution-history downloads, native attachments and simpler page chrome.

- [0077: Reusable guide and Overview configuration checklist](adr/0077-reusable-guide-and-overview-configuration.md): permanent How it works page, default Overview and automatic linked setup readiness.

- [0076: Clear sign-in action group](adr/0076-clear-sign-in-action-group.md): shared session preference, grouped email/Google actions and a quiet sign-up link.

- [0075: Actionable run failure alerts](adr/0075-actionable-run-failure-alerts.md): credential guidance, per-run website/Telegram actions, weekly email alerts and encryption limits.

- [0074: Focused search setup subpages](adr/0074-focused-search-setup-subpages.md): separate presets, profile generation and Advanced, explicit review, semantic states and spacious controls.

- [0073: Explicit search choice](adr/0073-explicit-search-choice.md): no assigned queries, ten free starter groups, explicit activation and collection guards.
- [Explicit search-choice verification](../reports/explicit-search-choice-verification-2026-11-18.md): activation, migration, guarded entry points and responsive/native checks.

- [0072: Sol search generation](adr/0072-sol-search-generation.md): search-only GPT-6.2 Sol at medium reasoning, schema-aligned title constraints and varied examples.

- [Search-generation model evaluation](../reports/search-model-evaluation-2026-11-18.md): 24 live Luna/Sol generations, application validity, synthetic title coverage, cost and latency.

- [0071: Automatic search setup checklist](adr/0071-automatic-search-setup-checklist.md): required/optional readiness, section changes since generation and first-search guidance in Overview.
- [Search checklist verification](../reports/search-checklist-verification-2026-11-18.md): first-time completion, generation comparisons, activation guards, migration and responsive/native browser checks.

- [0070: Restrained semantic color accents](adr/0070-restrained-semantic-color-accents.md): Emotional Damage palette, context-specific status tones and monochrome controls.

- [0069: Current results and recoverable briefs](adr/0069-current-results-and-recoverable-briefs.md): live corrections, semantic caches, generic attendance and atomic key publication.
- [Current review remediation](../reports/current-review-remediation-2026-11-17.md): five follow-up fixes and regression evidence.
- [0068: Current dashboard contract and pre-launch baseline](adr/0068-prelaunch-current-contract-and-schema.md): retired entities, explicit transactions, workflow modules and development reset.
- [Live schema inventory](schema-inventory.md): ownership, SQL consumers, retention and erasure.
- [Refactoring verification](../reports/prelaunch-refactoring-2026-11-17.md): offline, browser, packaging and disposable Compose checks.

- [0067: Review boundaries and reliability](adr/0067-review-boundaries-and-reliability.md): bounded requests/transports, responsive authentication, atomic settings and safe live refresh.
- [Pre-launch refactoring plan](adr/refactoring-plan.md): current contracts, entity cleanup, a fresh schema baseline, transactions, modules and tests.
- [Review remediation verification](../reports/review-remediation-2026-11-17.md): fixes for all ten review findings, regression coverage and final sweep/follow-up evidence.

- [0066: Known-evidence ranking and default checks](adr/0066-known-evidence-ranking-and-default-checks.md): known-only Match, 4/2/1 weights, separate language/optional education and preserved historical scoring.
- [0065: Profile-first search setup](adr/0065-profile-first-search-setup.md): current search, profile generation and previews, with manual configuration under Advanced.
- [Search setup verification](../reports/simpler-search-setup-verification-2026-11-16.md): saved/draft separation, native/mobile workflows and private preset controls.

- [0064: Direct CV upload and in-place criterion switches](adr/0064-direct-cv-upload-and-in-place-switches.md): one-step file selection and switches that preserve the current screen.
- [Direct-action verification](../reports/direct-actions-verification-2026-11-16.md): CV selection, in-place saves, draft/history preservation and failure recovery.

- [Criterion card verification](../reports/criterion-cards-verification-2026-11-16.md): switch state, safe previews and native/mobile/desktop flows.
- [0063: Clear criterion cards and switches](adr/0063-clear-criterion-cards-and-switches.md): purpose previews and a single accessible enable switch.

- [Simple destination verification](../reports/simple-destinations-verification-2026-11-16.md): location-only review, legacy snapshots and native/mobile/desktop flows.
- [0062: Location fit without relocation or visa](adr/0062-location-fit-without-relocation-or-visa.md): destination and attendance choices without immigration controls.

- [Shared language verification](../reports/shared-languages-verification-2026-11-16.md): private snapshots/source filters and native/mobile/desktop flows.
- [0061: Shared working and posting languages](adr/0061-shared-working-and-posting-languages.md): one private multi-select for collection and CV-aware review.

- [CV and profile](user-guide.md): private upload, experience/skills/education enrichment and target roles.
- [0057: Simple CV profile and navigation](adr/0057-simple-cv-profile-and-navigation.md): CV-first additions and fewer navigation shortcuts.
- [0060: Destinations and country sponsorship](adr/0060-destinations-and-country-sponsorship.md): independent work/relocation alternatives, shared country visa needs and themed searchable pickers.
- [0059: Base location and office attendance](adr/0059-base-and-office-location-editor.md): worldwide remote from your base, excluded work countries and one per-place Hybrid/Office list.
- [0058: Shared location arrangements](adr/0058-shared-location-arrangements.md): Remote/Hybrid/Office, searchable places and next-run shared collection/review.
- [Location verification](../reports/location-arrangements-verification-2026-11-16.md): snapshot/source/owner contracts, lookup failure handling and native/mobile/desktop checks.
- [Simple profile verification](../reports/simple-profile-verification-2026-11-16.md): private education compatibility, AI inputs, browser flows and Compose smoke.
- [CV verification](../reports/private-cv-verification-2026-11-16.md): document isolation, private replacement, frozen prompts and browser/container checks.
- [0056: Private CV and profile enrichment](adr/0056-private-cv-and-profile-enrichment.md): document isolation, encryption, frozen inputs and compatibility.
- [0055: Explicit discovery preferences and split notes](adr/0055-explicit-discovery-preferences-and-split-notes.md): saved location rules, adaptive query counts and measured overlap.
- [Discovery preference verification](../reports/discovery-preferences-verification-2026-11-16.md): note isolation, adaptive compilation, migration, mobile/desktop and persistence checks.
- [0054: Profile-based search suggestions](adr/0054-profile-based-search-suggestions.md): manual Luna drafts, read-only source samples and explicit application.
- [Search suggestion verification](../reports/profile-search-suggestions-verification-2026-11-15.md): owner/budget/failure contracts, browser flows and isolated deployment.

- [Administrator operations](operations.md): per-user usage, schedule holds and cancellation.
- [0040: Administrator operations and cooperative cancellation](adr/0040-admin-operations-and-cooperative-stop.md).
- [Administrator operations verification](../reports/admin-operations-verification-2026-11-13.md).

- [Pipeline scheduling](user-guide.md): recurring per-user execution and timing.
- [0039: Scheduled pipelines and mailbox opt-out](adr/0039-scheduled-pipelines-and-email-opt-out.md).
- [Scheduling verification](../reports/scheduling-verification-2026-11-13.md).

- [Reliable discovery verification](../reports/reliable-discovery-verification-2026-11-14.md): retries, HTTP limits, backfill and private presets.

- [Existing-password Google verification](../reports/google-existing-accounts-verification-2026-11-14.md): account preservation, admission, identity conflicts and phone/desktop OAuth flows.

- [Fast navigation verification](../reports/fast-navigation-verification-2026-11-15.md): HAR diagnosis, live invalidation, event-loop responsiveness and measured browser timings.

- [Private criteria verification](../reports/private-criteria-verification-2026-11-15.md): account isolation, default toggles, internal identities and phone/desktop type explanations.

- [Grouped navigation verification](../reports/grouped-navigation-verification-2026-11-15.md): daily views, secondary disclosures, mobile access, history and native fallbacks.

- [Workspace split verification](../reports/workspace-split-verification-2026-11-15.md): AI processing, explicit private selection, submitted-application outcomes and context preservation.

## Historical decisions table

| ID | Decision | Status |
| --- | --- | --- |
| 0071 | [Automatic search setup checklist](adr/0071-automatic-search-setup-checklist.md) | Accepted |
| 0065 | [Profile-first search setup](adr/0065-profile-first-search-setup.md) | Accepted |
| 0064 | [Direct CV upload and in-place criterion switches](adr/0064-direct-cv-upload-and-in-place-switches.md) | Accepted |
| 0056 | [Private CV and profile enrichment](adr/0056-private-cv-and-profile-enrichment.md) | Accepted |
| 0057 | [Simple CV profile and navigation](adr/0057-simple-cv-profile-and-navigation.md) | Accepted |
| 0063 | [Clear criterion cards and switches](adr/0063-clear-criterion-cards-and-switches.md) | Accepted |
| 0062 | [Location fit without relocation or visa](adr/0062-location-fit-without-relocation-or-visa.md) | Accepted |
| 0061 | [Shared working and posting languages](adr/0061-shared-working-and-posting-languages.md) | Accepted |
| 0060 | [Destinations and country sponsorship](adr/0060-destinations-and-country-sponsorship.md) | Relocation/visa policy superseded by 0062 |
| 0059 | [Base location and office attendance](adr/0059-base-and-office-location-editor.md) | Editor superseded by 0060 |
| 0058 | [Shared location arrangements](adr/0058-shared-location-arrangements.md) | Editor superseded by 0059 |
| 0055 | [Explicit discovery preferences and split notes](adr/0055-explicit-discovery-preferences-and-split-notes.md) | Accepted |
| 0054 | [Profile-based search suggestions](adr/0054-profile-based-search-suggestions.md) | Location/count policy superseded by 0055 |
| 0053 | [Soft product review and equity preference](adr/0053-soft-product-review-and-equity-preference.md) | Accepted |
| 0052 | [Focused preferences and education context](adr/0052-focused-preferences-and-education.md) | Accepted |
| 0049 | [Separate Inbox, Matches and Tracking](adr/0049-separate-inbox-matches-and-tracking.md) | Tabs/Notes superseded by 0050 |
| 0050 | [Simple notes and Applied in Tracking](adr/0050-simple-notes-and-applied-tracking.md) | Shortlist/Inbox superseded by 0051 |
| 0051 | [Position activity and one Want to Apply view](adr/0051-position-activity-and-single-shortlist.md) | Accepted |
| 0048 | [Task-focused workspace navigation](adr/0048-task-focused-workspace-navigation.md) | Accepted |
| 0047 | [Private defaults and custom criteria](adr/0047-private-default-and-custom-criteria.md) | Accepted |
| 0046 | [Fast workspace reads](adr/0046-fast-workspace-reads.md) | Accepted |
| 0045 | [Separate experience from expectations](adr/0045-profile-experience-and-expectations.md) | Accepted |
| 0044 | [Google sign-in for password accounts](adr/0044-google-sign-in-for-password-accounts.md) | Accepted |
| 0043 | [Reliable discovery and private presets](adr/0043-reliable-discovery-and-private-presets.md) | Accepted |
| [0001](adr/0001-python-cli-and-sqlite.md) | A local Python CLI with SQLite | Accepted |
| [0002](adr/0002-vacancy-identity-and-ingestion-history.md) | Source identity, idempotent ingestion and audit history | Accepted |
| [0003](adr/0003-evidence-based-classification.md) | Deterministic classification with explicit uncertainty | Accepted |
| [0004](adr/0004-quality-evaluation-before-ai.md) | Evaluate discovery quality before adding AI | Accepted |
| [0005](adr/0005-account-owned-evaluation-and-secrets.md) | Account ownership and encrypted credentials | Accepted |
| [0006](adr/0006-durable-budgeted-ai-and-delivery.md) | Durable, budgeted AI evaluation and delivery | Provider selection superseded by 0011 |
| [0007](adr/0007-python-dashboard-and-private-compose.md) | Python dashboard and private Compose services | Accepted |
| [0008](adr/0008-reviewed-public-deployment.md) | Public HTTPS, isolated development and subscription-reviewed releases | Review scope superseded by 0024 |
| [0009](adr/0009-monochrome-console-interface.md) | Monochrome console interface and semantic accents | Typography superseded by 0029 |
| [0010](adr/0010-development-bootstrap-and-openrouter.md) | Explicit development account bootstrap and unified AI provider | Routing superseded by 0011 |
| [0011](adr/0011-openrouter-only.md) | OpenRouter as the sole AI provider | Superseded by 0136 |
| [0012](adr/0012-verified-assessments-and-stage-caches.md) | Verified assessments, evidence gates and independent stage caches | Accepted |
| [0013](adr/0013-formatted-digests-and-run-snapshots.md) | Formatted digests, run snapshots and checkpointed delivery | Accepted |
| [0014](adr/0014-private-telegram-commands.md) | Private Telegram commands with durable polling | Accepted |
| [0015](adr/0015-isolate-assessment-failures.md) | Isolate assessment failures within a batch | Accepted |
| [0016](adr/0016-recency-aware-evaluation-queue.md) | Posting-age priority and a fair older-job queue | Accepted |
| [0017](adr/0017-company-product-evidence-library.md) | Company/product evidence library and bounded research | Research superseded by 0021 |
| [0018](adr/0018-employer-review-and-pay-sources.md) | Indeed, Comparably and Levels.fyi with independent missing-source outcomes | Superseded by 0021 |
| [0019](adr/0019-provider-contracts-and-private-diagnostics.md) | Bounded provider contracts, successful empty results and private diagnostics | Accepted |
| [0020](adr/0020-staged-company-research.md) | Separate company discovery, private excerpts and fact extraction | Superseded by 0021 |
| [0021](adr/0021-retire-automatic-company-research.md) | Retire company research and prioritize vacancy processing | Accepted |
| [0022](adr/0022-private-company-marks.md) | Private company labels and local rating overrides | Accepted |
| [0023](adr/0023-application-statuses.md) | New, Want to apply, Applied and Ignore statuses | Accepted |
| [0024](adr/0024-focused-reviews-and-proportional-verification.md) | Focused reviews, evidence reuse and full audits on request | Reviewer scope extended by 0091 |
| [0025](adr/0025-persistent-sessions-and-account-setup.md) | Trusted-device sessions, revocation and deliberate account setup | Accepted |
| [0026](adr/0026-everyday-workflows.md) | Direct actions, guided connections and simpler everyday flows | Accepted |
| [0027](adr/0027-google-sign-in-and-account-approval.md) | Optional Google identity, public registration and admin approval | Invitation admission superseded by 0028 |

| [0028](adr/0028-open-signup-and-approval-email.md) | Open signup, administrator approval and durable service email | Ownership proof superseded by 0034 |

| [0029](adr/0029-readable-typography-and-lightweight-checks.md) | Readable typography and lightweight accessibility checks | Accepted |
| [0030](adr/0030-stable-font-loading.md) | Preloaded, content-addressed fonts without late swaps | Accepted |
| [0031](adr/0031-progressive-workspace-navigation.md) | Persistent workspace navigation with validated intent prefetch | Accepted |
| [0032](adr/0032-single-salary-target-and-benefit-flags.md) | One minimum base salary target and separate bonus/equity flags | Accepted |
| [0033](adr/0033-uniform-interface-controls.md) | Shared typography, geometry and responsive layout for interface controls | Accepted |

| [0034](adr/0034-email-first-registration-and-verification.md) | Email-first ownership verification before password setup and approval | Accepted |

| [0035](adr/0035-posting-fit-without-company-or-growth-scores.md) | Advertised-role fit without company or career-growth predictions | Accepted |
| [0036](adr/0036-compact-mobile-authentication.md) | Compact authentication screens with readable controls and natural overflow | Accepted |
| [0037](adr/0037-concise-task-focused-interface-copy.md) | Concise task headings, clear labels and relevant consequences | Accepted |
| [0038](adr/0038-independent-email-and-telegram-digests.md) | Independent opt-in email/Telegram digests and durable verified-address email | Accepted |
| [0041](adr/0041-manual-application-tracker-and-funnel.md) | Manual application milestones, closing outcomes and cohort insights | Accepted |
| [0042](adr/0042-personal-discovery-and-workspace-completion.md) | Personal search plans, account self-service, daily overview and complete history | Accepted |

Decision records document the existing MVP architecture. Their dates are the dates the decisions were recorded. Use the next unused four-digit ID and a short kebab-case filename for a new decision. Include status, date, context, decision and consequences. Link superseding records in both directions and update this index.

## Experiment evidence

- [Personal workspace verification](../reports/workspace-completion-verification-2026-11-13.md): personal search plans, account recovery/erasure, daily overview, historical browsing and responsive/container checks.

- [Application tracker verification](../reports/application-tracker-verification-2026-11-13.md): private milestones, ghosting, cohort counts, migration preservation and responsive browser flows.

- [Email digest verification](../reports/email-digests-verification-2026-11-13.md): channel combinations, verified recipients, recovery, migration preservation and responsive email; [HTML preview](../tests/fixtures/email-digest-preview.html).

- [Interface copy verification](../reports/interface-copy-verification-2026-11-13.md): application-wide copy review, preserved form contracts and mobile/desktop reflow.

- [Authentication layout verification](../reports/auth-layout-verification-2026-11-13.md): usable phone viewports, Chromium/WebKit geometry, concise signup and accessible scrolling fallbacks.

- [Known-evidence ranking verification](../reports/known-evidence-ranking-verification-2026-11-17.md): known-only Match, migrated defaults, separate optional checks, cache/history preservation and private UI verification.

- [Posting ranking verification](../reports/posting-ranking-verification-2026-11-13.md): retired-score isolation, source-claim handling, migration/history preservation and application notes.

- [Registration verification](../reports/registration-verification-2026-11-13.md): ownership/replay boundaries, delivery recovery, existing authentication flows and mobile/desktop signup.

- [Control verification](../reports/controls-verification-2026-11-13.md): measured uniform geometry, 108 workspace layouts, text enlargement and browser workflows.

- [Compensation verification](../reports/compensation-verification-2026-11-12.md): bracket boundaries, independent posting benefits, private UI/export/digest flows and migration preservation.

- [Navigation verification](../reports/navigation-verification-2026-11-12.md): persistent views, intent prefetch, browser safety checks and controlled before/after timings.

- [Font loading verification](../reports/font-loading-verification-2026-11-12.md): reproduced navigation flashes, cache privacy and delayed/unavailable-font browser checks.

- [Readability verification](../reports/readability-verification-2026-11-12.md): larger relative typography, 129 sampled layouts and before/after Lighthouse accessibility measurements.

- [Cheaper text-model comparison](../reports/cheap-model-comparison-2026-11-09.md): ten-case Luna/DeepSeek comparison, Qwen rate-limit findings, costs and evidence-quality limits; [JSON observations](../reports/cheap-model-comparison-2026-11-09.json).
- [Telegram digest verification](../reports/telegram-digest-verification-2026-11-09.json): formatted messages, run ownership, checkpoints and responsive result pages; [illustrative preview](../reports/telegram-digest-preview.html).

- [AI pilot](../reports/ai-pilot-2026-11-09.md): five-vacancy Jev/text comparison, evidence fixes, measured costs and Telegram configuration findings; [JSON observations](../reports/ai-pilot-2026-11-09.json).

- [UI verification](../reports/ui-verification-2026-11-08.json): monochrome refactor, isolated responsive browser workflows and packaged local assets.
- [Ingestion quality report](../reports/ingestion-quality.md): statistics, reviewed examples, shortlist and recommendation.
- [Experiment findings](../reports/experiment-findings.md): coverage, limitations and query refinement.
- [Verification snapshot](../reports/verification.json): recorded tests, database checks and idempotency results.

Reports are dated observations of the collected sample. They do not establish continuing vacancy availability or recall across the job market.

- [Company research pilot](../reports/company-research-stages-pilot-2026-11-11.md): staged extraction, four company cases, confirmed-domain control and complete measured costs; [safe diagnostics](../reports/company-research-stages-pilot-2026-11-11.json).
