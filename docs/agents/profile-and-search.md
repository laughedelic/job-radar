# Profile, CV, locations and search setup

Read this guide before changing CV uploads/parsing, profile tabs, destination/language preferences, search setup subpages, starter presets, Sol search generation, or personal discovery.

## Key modules

- `src/job_radar/platform/profile.py` — single CV-backed profile contract and bounded section field/path allowlists.
- `src/job_radar/platform/cv.py`, `cv_contract.py` — encrypted current CV storage/revisions, bounded parser IPC, encrypted frozen text snapshots.
- `src/job_radar/platform/cv_parser.py`, `cv_extract.py`, `cv_sandbox.py` — isolated networkless, data-less Compose service with fresh-child PDF/DOCX/ODT/TXT/MD extraction and Linux seccomp restrictions.
- `src/job_radar/platform/locations.py`, `destination_locations.py`, `countries.json` — simple destinations/attendance model, country exclusions, offline names.
- `src/job_radar/platform/search_preferences.py` — bounded geography/attendance, employment/language preferences and posting-age/freshness section parsing.
- `src/job_radar/platform/discovery.py`, `search_presets.py` — personal search plans (1–10 queries), starter groups, private preset library and owner/query backfill cursors.
- `src/job_radar/platform/search_suggestions.py` — explicit budgeted Claude Opus 5.5 profile-to-search drafts and read-only source previews.
- `src/job_radar/web/cv_routes.py`, `location_routes.py`, `preference_routes.py`, `search_suggestion_routes.py`, `search_setup.py`, `workspace_routes.py` — routes and read-only checklists.

## CV-backed profile and preferences

- Single CV-backed profile contract ([0056](../adr/0056-private-cv-and-profile-enrichment.md), [0057](../adr/0057-simple-cv-profile-and-navigation.md), [0068](../adr/0068-prelaunch-current-contract-and-schema.md)): requires CV + target roles for profile completion, with separate optional free-form additions — never require years of experience, a career ladder/grade picker, a current-title editor, or structured education fields.
- Profile tabs are: **CV**, **Target role**, **Additional experience** (`background` key), **Additional skills**, **Additional education** (6,000-char `education` text), and **Filtering notes**.
- Search customization has separate section links (**Your profile**, **Location preferences**, **Search preferences**, **Compensation**, **Product preferences**, **Ranking weights**) before criteria/searches ([0052](../adr/0052-focused-preferences-and-education.md)). Each owner-bound `POST` merges only its allowed section fields under a short write lock, preserves omitted values, never starts work and never rewrites active queries.
- `search_notes` reaches only search generation; `filtering_notes` reaches only vacancy evaluation ([0055](../adr/0055-explicit-discovery-preferences-and-split-notes.md)).
- Freeze tenant/purpose-bound encrypted CV text in queued run settings; expose only a content hash in evaluation configuration (invalidating only changed CV semantics, not filenames/nonces) and include CV bytes in offline estimates. Never write CV ciphertext or plaintext into evaluation config, history, exports of config, or logs.
- Profile completion/CV removal updates setup admission; manual/bot/scheduled runs recheck readiness.

## CV upload and parser isolation

- Validate bounded PDF/DOCX/ODT/TXT/MD structure, never MIME claims ([0056](../adr/0056-private-cv-and-profile-enrichment.md), [0129](../adr/0129-cv-parser-pdf-structure-and-odt-text-formats.md)). Enforce actual streamed bytes/time (streamed outside parser slots), authenticated CSRF/origin, 3-slot bounded-wait web parser admission (`cv_parser` supports up to 3 concurrent sandboxed children), bounded actual ZIP entry reads, context-aware iterative PDF inspection (tolerating `/Outlines` `/Next` and tagged `/StructElem` `/A` attributes), and per-owner attempt limits (`cv_upload_attempts`). Close multipart temporary files on every path.
- Never parse documents inside `web` or `worker`, and never introduce an unsafe host fallback.
- The `cv-parser` Compose service has `network_mode: none`, no account-data mount or secrets, read-only root, strict resource/PID limits and a private tmpfs Unix socket shared only with `web`. Each document enters a fresh child process with Linux seccomp restrictions blocking new sockets, processes, exec, process memory access, parent signals and alternate ABIs.
- Keep fixed bounded IPC/errors, reject active/embedded/encrypted/archive/XML hazards and never follow links. Original files stay encrypted in `user_cvs` and are never served back.
- Replace/remove requires live owner + exact revision under a transaction; failures retain the previous CV. Account erasure purges all owner CV records.

## Locations, destinations and languages

- Current `simple_destinations` contract ([0062](../adr/0062-location-fit-without-relocation-or-visa.md), [0068](../adr/0068-prelaunch-current-contract-and-schema.md)): separate current residence from complete destination alternatives (country, optional city, work modes) plus country exclusions; destinations imply willingness to work there, with no relocation or visa-sponsorship controls.
- Bounds on Location forms: up to 101 destinations, 50 physical places per mode, 50 exclusions, 900 fields and 128,000 actual streamed bytes.
- Compile saved role queries with frozen snapshot arrangement groups into at most 30 source searches ([0058](../adr/0058-shared-location-arrangements.md)); country/city/region alternatives intentionally OR (never add a city qualifier as a country-wide alternative). Adopted shared places govern collection/review — search setup and presets cannot override them.
- Authenticated city suggestions (`web/location_routes.py`): bounded public-source lookup with no keys, redirects, retries or raw upstream errors, per-owner/global concurrency & rate limits, a 24-hour 2,000-entry in-memory LRU cache, active Freehire cooldown checks and a total deadline. Outages or empty suggestions must never block offline country selection or manual city entry, and must never widen a query.
- Shared working/posting languages, employment types and role duration ([0061](../adr/0061-shared-working-and-posting-languages.md), [0099](../adr/0099-search-defaults-overview-processing-and-card-ux.md), [0120](../adr/0120-recommendation-quality-and-luna-low-reasoning.md)): Search preferences owns `languages` (`list[str]`; `[]` leaves posting language unfiltered and uses CV-only open-world language review; non-empty filters source postings and treats any unlisted mandatory language as `AI mismatch`), `employment_types` (authoritative across all active queries via `discovery.effective_searches()`, replacing per-query Advanced checkboxes while rejecting retired `fellowship` values), and `contract_duration` (`any` [default] / `unlimited` / `limited`, evaluated via built-in `employment_fit`). Canonicalize bounded catalog codes; never infer human-language fluency from posting/CV language, nationality or residence.

## Search setup, explicit choice and Sol generation

- New dashboard accounts have no assigned queries ([0073](../adr/0073-explicit-search-choice.md)). Activation requires explicit owner **Use** / **Save** / **Apply** via one of three subpages under Search setup ([0074](../adr/0074-focused-search-setup-subpages.md)), recording provenance in `workspace_state.search_source` (`starter`, `generated`, `preset`, `manual`) and `search_source_label` (shown on `Current search` alongside the always-visible method cards with a `Current` highlight). Users can explicitly remove their active search via CSRF-protected `POST /searches/clear`, returning to `No search active` without deleting discovered positions, notes, evaluations or private saved presets:
  - **Presets (Quick start)**: 10 unselected starter groups; preview/edit never saves, calls upstream sources or starts paid work.
  - **From your profile (Tailored for you)**: explicit `suggest_searches` flow (`Generate/Regenerate → Preview → Use this search`).
  - **Advanced**: manual queries, private saved presets (`search_presets`) and generated API/JSON, closed on ordinary visits and opened for manual drafts/errors/actions.
- Search initialization gates manual, scheduled, bot and worker collection/pipelines (while existing-position review and notifications keep their own rules). Explicit manual Save, preset Apply or generated Use sets initialization atomically; generation, preview or profile edits alone do not ([0071](../adr/0071-automatic-search-setup-checklist.md)).
- Automatic search setup checklist (`web/search_setup.py`): required and optional entries are read-only and linked; keep required entries visible and optional context collapsed. Compare section changes against the latest usable successful generation (CV diffs use text hashes). Posting age and freshness live in Search preferences; per-run volume (`max_jobs`), base per-query fetch limit (`collection_limit`), optional unused-quota redistribution (`redistribute_collection_quota`, on by default), and older-job queue allocation (`queue_backlog_percent`) live together in **Collection** (`/evaluation`) with a read-only age summary.
- Owner-scoped query usefulness (`discovery.segment_usefulness` / `discovery.role_usefulness`): computed from the owner's `job_search_matches`, latest `evaluations`, `user_jobs`, and `applications`; displayed per query on Search setup (`_current_search.html`) and Run details (`run_detail.html`). When `redistribute_collection_quota` is enabled across multiple active segments, `ingest()` runs a Pass 2 redistribution that reassigns unused base slots from dry queries to unexhausted queries weighted by historical usefulness up to `max_jobs` ready pending postings (skipping low-yield queries with `<25%` usefulness after `10+` evaluated jobs and never exceeding `100` per query).
- Profile-to-search generation ([0055](../adr/0055-explicit-discovery-preferences-and-split-notes.md), [0072](../adr/0072-sol-search-generation.md)):
  - Enqueued only by the dedicated CSRF-protected user action (`suggest_searches`), reusing worker admission, cancellation, interruption and owner budget reservations. Never schedule suggestions or send digests for them.
  - Uses the owner's Anthropic key and the reviewed search model (Opus 5.5 by default, Sonnet 5.5 allowed) at medium effort with a bounded output limit (independent of vacancy-review models/keys) to generate strict role groups only ([0104](../adr/0104-portable-strict-schemas-resilient-search-plans-and-400-isolation.md)). Safe normalization trims whitespace, expands harmless parenthetical/slash title variants, allows lowercase `"and"` while still rejecting uppercase `OR`/`AND`/`NOT`, `:`, quotes, blank names and unknown categories, deduplicates terms/categories/groups, and records granular `finish`/`refusal`/`empty_content`/`answer_json`/`schema` diagnostics on rejection. Server code compiles title OR queries and combines them with explicit location/attendance and employment/language preferences (1–10 queries); never infer preferences from existing queries or allow model-supplied parameters/URLs.
  - Exclude pay, equity, product and career-grade filters from generation; additional education may inform title context, never credential filters.
  - Preview fetches at most 3 positions/query through the bounded agent client without ingesting into `jobs`. Distinguish preview overlap from actual per-query unique contribution recorded on ingestion page commits.
  - Apply rechecks admission and original profile/plan hashes.

## Personal discovery and cursors

- Collection isolation and time sharing ([0114](../adr/0114-collection-isolation-and-evaluation-quality-guards.md)): invalid source records are skipped with safe index/count audits, while source envelope/filter/pagination guarantees remain strict. Source counts, not accepted counts, govern offsets and cursor exhaustion. Pipeline discovery uses at most 300 seconds within the 900-second run allowance so retained positions can still be evaluated; collection-only runs retain 900 seconds.
- Personal discovery uses 1–10 validated searches against the fixed freehire origin with ignored-filter and pagination guards ([0042](../adr/0042-personal-discovery-and-workspace-completion.md), [0043](../adr/0043-reliable-discovery-and-private-presets.md)).
- Snapshot plans with run settings; keep personal queries, audits and search matches owner-associated.
- Owner/query backfill cursors (`discovery_cursors`) commit only with ingestion pages, refresh newest plus bounded backfill, and survive query rename/pause.
- Private preset mutations are owner/revision-bound and never start work.
- Source/AI HTTP wall-clock timers (`platform/deadlines.py`) run only on the Linux worker/CLI main thread, never across DB transactions.
