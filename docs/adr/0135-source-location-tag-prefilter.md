# 0135: Source location-tag prefilter for automatic review

- Status: Accepted
- Date: 2026-12-11
- Extends: [0016](0016-recency-aware-evaluation-queue.md), [0058](0058-shared-location-arrangements.md), [0062](0062-location-fit-without-relocation-or-visa.md).

## Context

Remote arrangements compile to worldwide source queries ([0058](0058-shared-location-arrangements.md)): the source has no "remote from my country" filter, and country/region parameters can only include places, so restricting them would also drop untagged and worldwide postings. Broad title queries therefore return large remote pools that are dominated by postings advertised for other continents. In one measured account (Norway, remote/hybrid), a single remote "platform engineer" query matched 880 postings in 60 days: 43% were tagged only for the US/Canada, 12% only for Asia/Pacific and 3% only for Latin America. Of 180 evaluated vacancies, all 74 tagged only for US/Canada or India/Australia received `location` `unmet` or `unknown`, never `met`, so roughly 40% of paid evaluation reached a verdict the source tags already implied. Those postings also took ready-pending slots, which suppresses unused-quota redistribution toward useful queries.

Source geography remains a union of advertised places, never proof of eligibility ([0062](0062-location-fit-without-relocation-or-visa.md)), so any use of it must stay a conservative scheduling signal rather than a fit verdict.

## Decision

- Add the owner setting `location_prefilter` (default on), edited on **Collection** (`/evaluation`) beside unused-quota redistribution and saved through the existing `queue` settings group (`collection_options_present` distinguishes an unchecked box from an omitted field).
- `locations.outside_destinations(job, location_setup)` returns true only when the posting names countries or regions and none of them can cover a destination:
  - untagged postings and any `global` region tag are kept;
  - a tagged destination country (any work mode) keeps the posting;
  - a tagged source region containing a destination country keeps it (`SOURCE_REGION_COUNTRIES`; the source's `eu` region covers wider Europe such as Norway, Switzerland and Ukraine, while `uk` and `cis` stay separate; plain "Europe" also maps to `eu`, so `eu` also covers UK destinations);
  - any region tag outside the bundled map keeps the posting;
  - if any destination country (including countries the source dictionary cannot resolve, such as Cuba) has no known source region, the check is disabled rather than guessed.
- `queue.queue_metadata` defers such postings with reason `outside_destinations` ("Source location tags list only places outside your destinations") after the source-closure and age checks. Like `age_limit`, the deferral applies only to automatic planning: explicit single-job review bypasses it, the posting stays discovered and visible, and existing results, notes, decisions and caches are untouched. Digests still include completed assessments of such postings.
- Runs queued before this setting existed load their frozen settings with the prefilter off, so their eligibility does not change after queueing.
- The setting is not part of `Settings.evaluation_config()`, so toggling it never invalidates AI caches, marks assessments stale or starts work.

## Consequences

- Routine runs stop paying to confirm out-of-area remote postings, and deferred postings no longer count as ready-pending, so redistribution and larger `collection_limit` values reach more relevant postings for the same AI budget.
- Region-level matching is deliberately loose: a posting tagged only for Germany is still reviewed for a Norway destination, and country-restricted remote rules stay with the AI `location` criterion.
- Postings with wrong or missing source tags can be skipped or kept incorrectly; owners can evaluate any skipped posting from its page or turn the prefilter off. Destinations outside the bundled region map keep the previous behaviour.
