"""Account-owned, offline evaluation planning. Queue priority is not a fit rating."""
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from job_radar.platform.evaluation import rule_assessment, key_builder
from job_radar.platform.models import Assessment, assessment_complete, fingerprint, score
from job_radar.platform.job_states import review_stop_reason
from job_radar.platform.locations import outside_destinations
from job_radar.platform import discovery, attempts
from job_radar.platform.workspace import resolve_evaluation

QUEUE_REASONS = {"billing_uncertain": "AI cost unconfirmed · confirm retry on the vacancy", "attempt_limit": "Needs attention · automatic AI attempts exhausted; confirm retry on the vacancy", "retry_cooldown": "AI retry cooldown · see the vacancy for its next eligible time", "age_limit": "Beyond your automatic age limit", "source_closed": "Source reports this vacancy closed",
                 "outside_destinations": "Source location tags list only places outside your destinations",
                 "ignore": "Ignored by you", "applied": "Already applied", "want_to_apply": "Want to Apply · your decision is saved",
                 "dismissed": "Dismissed by you", "snoozed": "Snoozed by you"}  # Old run snapshots only.


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def queue_metadata(job, settings, at=None, explicit=False):
    at = at or datetime.now(UTC)
    posted = timestamp(job.get("posted_at"))
    observed = timestamp(job.get("first_seen_at"))
    # Updated/last-seen timestamps never rejuvenate a posting. Discovery time replaces the
    # source date only when the owner chose to age postings from first discovery.
    if settings.queue_age_basis == "discovered" and observed and observed <= at:
        basis = "first_seen_at"
    else:
        basis = "posted_at" if posted and posted <= at else "first_seen_at"
    dated = posted if basis == "posted_at" else observed
    age = max(0, (at - dated).days) if dated else None
    closed = timestamp(job.get("closed_at"))
    reason = None
    decision=review_stop_reason(job)
    if decision:
        reason = 'source_closed' if closed and closed <= at else decision
    elif not explicit:
        if closed and closed <= at:
            reason = "source_closed"
        elif age is not None and age > settings.queue_max_age_days:
            reason = "age_limit"
        elif settings.location_prefilter and outside_destinations(job, settings.location_setup):
            reason = "outside_destinations"
    return {"age_days": age, "age_basis": basis if dated else "unknown", "posting_dated": bool(posted and posted <= at), "deferred": reason,
            "lane": "fresh" if age is not None and age <= settings.queue_fresh_days else "backlog"}


@dataclass
class QueueItem:
    job: dict
    key: str
    assessment: Assessment
    cached: bool
    complete: bool
    queue: dict
    priority: float


@dataclass
class QueuePlan:
    items: list[QueueItem]
    selected: list[QueueItem]

    @property
    def pending(self):
        return sum(not item.complete and not item.queue["deferred"] for item in self.items)

    @property
    def deferred(self):
        return sum(not item.complete and bool(item.queue["deferred"]) for item in self.items)


def load_queue_rows(store, user_id, target_job_id=None):
    """Fetch job columns needed for planning without loading unused raw_payload blobs."""
    job_cols = ','.join(
        'j."' + r[1].replace('"', '""') + '"'
        for r in store.db.execute('PRAGMA table_info(jobs)')
        if r[1] != 'raw_payload'
    )
    if target_job_id is None:
        return [
            dict(r)
            for r in store.db.execute(
                discovery.owned_jobs_cte()
                + f"""SELECT {job_cols},u.state,u.overrides_json,a.tracked AS application_tracked
                FROM owned_jobs oj JOIN jobs j ON j.id=oj.job_id
                LEFT JOIN user_jobs u ON u.job_id=j.id AND u.user_id=?
                LEFT JOIN applications a ON a.job_id=j.id AND a.user_id=?
                ORDER BY j.first_seen_at DESC,j.id DESC""",
                (*(user_id,) * 6, user_id, user_id),
            )
        ]
    return [
        dict(r)
        for r in store.db.execute(
            f"""SELECT {job_cols},u.state,u.overrides_json,a.tracked AS application_tracked FROM jobs j
            LEFT JOIN user_jobs u ON u.job_id=j.id AND u.user_id=?
            LEFT JOIN applications a ON a.job_id=j.id AND a.user_id=?
            WHERE j.id=? ORDER BY j.first_seen_at DESC,j.id DESC""",
            (user_id, user_id, target_job_id),
        )
    ]


def plan_queue(store, user_id, settings, target_job_id=None, run_id=None, at=None, *, inputs=None, baselines=None, refresh_scope=None, rows=None):
    """Use only current owned caches, rules and user corrections; make no paid calls."""
    if refresh_scope not in {None, 'old_settings', 'posting_updated'}:
        raise ValueError('Unknown refresh scope')
    at = at or datetime.now(UTC)
    if inputs is not None and inputs.owner != user_id:
        raise ValueError('Workspace owner mismatch')
    items = []
    baseline = baselines.bind(user_id, settings) if baselines is not None else lambda job: rule_assessment(job, settings)
    final_key, screen_key = key_builder(settings), key_builder(settings, screening=True)
    config_fp = fingerprint(settings.evaluation_config())
    if inputs is not None:
        evals_by_job = inputs.evaluations_by_job
    else:
        evals_by_job = defaultdict(list)
        eval_query = 'SELECT id,job_id,evaluation_key,input_hash,result_json,config_json,created_at FROM evaluations WHERE user_id=?'
        eval_args = [user_id]
        if target_job_id is not None:
            eval_query += ' AND job_id=?'
            eval_args.append(target_job_id)
        eval_query += ' ORDER BY created_at DESC,id DESC'
        for r in store.db.execute(eval_query, eval_args):
            evals_by_job[r['job_id']].append(dict(r))
    if rows is None:
        rows = load_queue_rows(store, user_id, target_job_id=target_job_id)
    for row in rows:
        job = dict(row)
        key = final_key(job)
        screen = screen_key(job) if settings.screening == 'jev' else None
        job_evals = evals_by_job.get(job['id'], ())
        resolved = resolve_evaluation(job_evals, job['content_hash'], key, config_fp)
        final_row = resolved['row']
        exact_cached = final_row['result_json'] if resolved['exact'] else None
        screened = None
        if not exact_cached and settings.screening == "jev":
            screened = (inputs.results.get((job['id'],screen)),) if inputs is not None and (job['id'],screen) in inputs.cached else None
            if inputs is None:
                screened = next(((r['result_json'],) for r in job_evals if r['evaluation_key'] == screen), None)
        overrides = json.loads(job['overrides_json'] or '{}')
        if target_job_id is not None:
            assessment = Assessment.model_validate_json(exact_cached or screened[0]) if (exact_cached or screened) else baseline(job)
            complete = bool(exact_cached) and assessment_complete(assessment.model_dump(), settings, overrides)
            is_cached = bool(exact_cached)
        elif refresh_scope == 'old_settings':
            needs_refresh = final_row is not None and resolved['old_settings']
            if needs_refresh:
                assessment = Assessment.model_validate_json(screened[0]) if screened else baseline(job)
                complete = False
                is_cached = False
            else:
                assessment = Assessment.model_validate_json(final_row['result_json']) if final_row is not None else (Assessment.model_validate_json(screened[0]) if screened else baseline(job))
                complete = True
                is_cached = bool(exact_cached)
        elif refresh_scope == 'posting_updated':
            needs_refresh = final_row is not None and resolved['posting_updated']
            if needs_refresh:
                assessment = Assessment.model_validate_json(screened[0]) if screened else baseline(job)
                complete = False
                is_cached = False
            else:
                assessment = Assessment.model_validate_json(final_row['result_json']) if final_row is not None else (Assessment.model_validate_json(screened[0]) if screened else baseline(job))
                complete = True
                is_cached = bool(exact_cached)
        else:
            # Routine runs evaluate unassessed or recoverable-brief jobs only;
            # never auto-re-evaluate jobs with a completed evaluation.
            if final_row is not None:
                assessment = Assessment.model_validate_json(final_row['result_json'])
                complete = assessment_complete(assessment.model_dump(), settings, overrides)
                is_cached = bool(exact_cached)
                if not complete and not exact_cached:
                    assessment = Assessment.model_validate_json(screened[0]) if screened else baseline(job)
            else:
                assessment = Assessment.model_validate_json(screened[0]) if screened else baseline(job)
                complete = False
                is_cached = False
        meta = queue_metadata(job, settings, at, explicit=target_job_id is not None)
        if not complete and not meta['deferred']:
            meta['deferred']=attempts.pending_reason(store,user_id,job,settings,run_id=run_id,at=at.timestamp(),inputs=inputs,final_key=key,screen_key=screen)
        rank = score(assessment.model_dump(), settings, overrides)
        components = rank["components"]
        weight = sum(c["weight"] for c in components)
        # Provisional ratings can help order work even before enough coverage
        # exists to publish a match. Unknowns are a neutral prior, never zero fit.
        rating = sum(c["value"] * c["weight"] for c in components) / weight if weight else 5
        known_met = sum(overrides.get(f.criterion_id, f.value) == "met" for f in assessment.findings
                        if any(c.id == f.criterion_id and c.kind == "requirement" and c.enabled for c in settings.active_criteria()))
        priority = (rating + known_met) * (.25 if rank["unmet"] else 1) * 2 ** (-(meta["age_days"] or 0) / 30)
        items.append(QueueItem(job, key, assessment, is_cached, complete, meta, priority))

    def newest(item):
        dated = timestamp(item.job.get(item.queue["age_basis"]))
        return (min(dated, at).timestamp() if dated else 0, item.job["id"])

    available = [item for item in items if not item.complete and not item.queue["deferred"]]
    fresh = sorted((item for item in available if item.queue["lane"] == "fresh"), key=newest, reverse=True)
    backlog = sorted((item for item in available if item.queue["lane"] != "fresh"),
                     key=lambda item: (item.priority, newest(item)), reverse=True)
    # Carry the share across small/budget-limited runs using completed automatic
    # evaluations, rather than rounding a 20% slot down forever for max_jobs=1.
    offset = store.db.execute("""SELECT COALESCE(SUM(CAST(json_extract(progress_json,'$.evaluated') AS INTEGER)),0)
        FROM app_runs WHERE user_id=? AND target_job_id IS NULL AND mode IN ('evaluate','pipeline')
        AND ended_at IS NOT NULL AND id IS NOT ?""", (user_id, run_id)).fetchone()[0]
    selected = []
    for i in range(min(settings.max_jobs, len(available))):
        position = offset + i
        use_backlog = (position+1)*settings.queue_backlog_percent//100 > position*settings.queue_backlog_percent//100
        lane = backlog if use_backlog else fresh
        if not lane:
            lane = fresh if fresh else backlog
        selected.append(lane.pop(0))
    return QueuePlan(items, selected)
