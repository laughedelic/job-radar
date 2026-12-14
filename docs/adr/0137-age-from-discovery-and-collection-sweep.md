# 0137: Age postings from discovery, separate source window and collection sweep

- Status: accepted
- Date: 2026-12-11

## Context

Recency queueing ([0016](0016-recency-aware-evaluation-queue.md)) ages a posting by its source posting date and never lets discovery, update or last-seen timestamps rejuvenate it. The same `queue_max_age_days` limit is also sent to freehire as `open_within_days`.

Measured against freehire on 2026-12-11:

- `open_within_days` counts from when freehire first indexed a posting, not from its original posting date, and freehire returns only still-open postings.
- A long-open, re-listed role (posted November 2025, indexed June 2026, still hiring) was invisible. Its posting date is over the 365-day maximum, so it can never count as fresh, and in a 365-day window it sits around position 1,100 of a newest-indexed-first result list. At 30 postings per query per run, the routine cursor would take about 90 runs to reach it.
- freehire accepts `sort=last_seen_at` but silently falls back to its default order, so there is no source-side "still open" ordering.

For a job seeker, a role that is still hiring is a live opportunity whatever its original date.

## Decision

- Add the owner setting `queue_age_basis` (`posted`, the default, or `discovered`) in **Search preferences**. With `discovered`, `queue.queue_metadata` ages a posting from `jobs.first_seen_at`, the time Job Radar first stored it, for the age limit, the fresh lane and priority. Future timestamps still fall back to the posting date. Update and last-seen times never rejuvenate a posting.
- Add `source_window_days` (0–365, default 0) in **Search preferences**. `discovery.source_window()` sends it as freehire `open_within_days`, falling back to `queue_max_age_days` when it is 0. This keeps "how far back to search the source" separate from "how old a posting may be for automatic review".
- Add a one-time **collection sweep**. **Collection** (`/evaluation`) has a "Collect all still-open postings" form that posts `/runs` with `mode=collect` and `sweep=on`. `Store.enqueue(..., sweep=True)` accepts it only for batch collect runs and freezes `collection_sweep=True` into the run's settings snapshot; account forms never set the flag. A sweep reads each enabled query from offset 0 in the routine 20-record pages (which stay within the client's 2 MiB response bound), to the end of the source result list (`discovery.SWEEP_LIMIT`, the source's 10,000-result paging bound), without quota redistribution. It keeps its own per-query progress (`sweep:<query key>` rows in `discovery_cursors`) and never moves the routine cursor. A sweep cut short by the run deadline resumes on the next sweep: finished queries are skipped and a partly read query continues after its last saved page. Progress is cleared once every query has finished, so the following sweep starts afresh. It skips the shared 3-hour source cache, because freehire was observed returning stale results for deep pages, and it makes no AI calls. Later runs evaluate the collected postings through the normal queue and location prefilter.
- None of the three settings is part of `Settings.evaluation_config()`, so changing them never invalidates AI caches or starts work.

## Consequences

- Owners who choose `discovered` see long-open roles as new when they are first found. A sweep can mark hundreds of postings fresh at once. Per-run `max_jobs`, budgets and the location prefilter still bound AI work, but priority within the fresh lane then reflects the sweep date rather than the source date.
- `jobs.first_seen_at` is global. In a multi-owner deployment, a posting another owner discovered earlier looks older. The per-owner `user_discoveries.discovered_at` could replace it later.
- A sweep costs one source request per 20 open postings per query (about 57 for a 1,100-posting query, roughly 70 seconds at the source rate limit). Very large result lists may need more than one sweep to finish.
- Queue metadata gains `posting_dated`, so pages say "since discovery" instead of "posting date unknown" when age deliberately counts from discovery. Search-draft sample staleness fingerprints the effective source window. Routine runs keep their cursor paging.
- The default behavior is unchanged: posting-date ages, a source window equal to the age limit and no sweep.
