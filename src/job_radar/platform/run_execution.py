import json
import sqlite3
import time
from job_radar.api.client import FreehireClient, CollectionCancelled, RateLimitedError
from job_radar.platform.evaluation import BudgetReached, Evaluator, JobAssessmentError, ProviderError, RecoveryUnavailable, SystemicRateLimitError, context, screening_key, screening_config, key_builder
from job_radar.platform.models import Assessment, Settings, brief_required, score
from job_radar.platform.providers import prices

# Planning estimates use typical answer sizes (including low-effort thinking);
# every call still reserves its conservative maximum before it is sent.
TYPICAL_SCREENING_OUTPUT = 1500
TYPICAL_TEXT_OUTPUT = 3000
from job_radar.platform.queue import plan_queue, queue_metadata
from job_radar.platform.job_states import review_stop_reason, ReviewStopped
from job_radar.platform.compensation import BENEFIT_INSTRUCTIONS
from job_radar.platform.cv_contract import CVError
from job_radar.platform import attempts, email_digests, discovery, rate_limits, run_alerts, telemetry
from job_radar.storage.repository import now
from job_radar.platform.results import record_result, save_evaluation
from job_radar.platform.notifications import notify, send_delivery


def estimate_work(store, user_id, settings, *, baselines=None, refresh_scope=None, inputs=None, rows=None):
    """Offline planning estimate; the exact atomic reservation still happens before each call."""
    from job_radar.platform.workspace import Inputs
    if inputs is None and baselines is not None:
        inputs = Inputs(store, user_id)
    plan, estimate = plan_queue(store, user_id, settings, inputs=inputs, baselines=baselines, refresh_scope=refresh_scope, rows=rows), 0.0
    criteria_size = len(json.dumps(settings.evaluation_config()["criteria"]).encode())
    screen_key = key_builder(settings, screening=True)
    for item in plan.selected:
        job = item.job
        state = context(job, settings)
        size = len(json.dumps(state).encode()) + criteria_size + 16000 + (settings.cv_context.text_bytes if settings.cv_context else 0)
        screened = ((job['id'],screen_key(job)) in inputs.cached if inputs is not None else store.db.execute("SELECT 1 FROM evaluations WHERE user_id=? AND job_id=? AND evaluation_key=?", (user_id, job["id"], screen_key(job))).fetchone()) if settings.screening == "jev" else None
        # About three bytes per token for mixed-language postings and JSON.
        if settings.screening == "jev" and not item.cached and not screened:
            tokens = (size + (len(settings.active_criteria())+len(BENEFIT_INSTRUCTIONS))*len(state["passages"])*100) / 3
            rate = prices(settings.screening_model, tokens)
            estimate += (tokens * rate[0] + TYPICAL_SCREENING_OUTPUT * rate[1]) / 1_000_000
        if settings.screening == "llm" or settings.summaries:
            rate = prices(settings.ai_model, size / 3)
            estimate += (size / 3 * rate[0] + TYPICAL_TEXT_OUTPUT * rate[1]) / 1_000_000
    return {"pending": plan.pending, "deferred": plan.deferred, "planned_jobs": len(plan.selected), "estimated_usd": round(estimate, 4), "run_limit": settings.run_budget,
            "recovery_allowance_usd": round(min(attempts.MAX_RECOVERY_USD, attempts.RECOVERY_BUDGET_SHARE*settings.run_budget),4) if plan.selected and (settings.screening=='llm' or settings.summaries) else 0,
            "monthly_remaining": round(max(0, settings.monthly_budget-store.spending(user_id)), 4)}


def run_settings(settings_json):
    """Load a run's frozen settings; runs queued before the location prefilter keep it off."""
    frozen = json.loads(settings_json)
    frozen.setdefault("location_prefilter", False)
    return Settings.model_validate_json(json.dumps(frozen))


def execute_run(store, vault, run, client=None, telegram_client=None):
    if run['mode'] == 'suggest_searches':
        from job_radar.platform.search_suggestions import execute
        return execute(store, vault, run, client=client)
    user_id, run_id = run["user_id"], run["id"]
    if run["mode"] not in {"collect", "evaluate", "pipeline", "notify"}:
        with store.transaction():
            store.db.execute("UPDATE app_runs SET status='cancelled',ended_at=?,error=? WHERE id=? AND user_id=?",
                             (now(), "This run mode has been retired; no request was made.", run_id, user_id))
        return "cancelled"
    settings = run_settings(run["settings_json"])
    progress = {"collected": 0, "new": 0, "updated": 0, "evaluated": 0, "cached": 0, "excluded": 0, "pending": 0, "deferred": 0, "failed": 0,
                "recovered": 0, "recovery_attempts": 0, "execution_outcome": "running"}
    from job_radar.platform.deadlines import RUN_SECONDS, COLLECTION_SECONDS
    deadline=time.monotonic()+RUN_SECONDS
    status, error, failure_code = "complete", None, None
    deferred_until = None
    collection_failed = False
    evaluator = Evaluator(store, vault, user_id, run_id, settings, client=client)
    evaluator.deadline=deadline
    def check_deadline():
        if time.monotonic()>=deadline:
            progress['stop_reason'] = 'deadline'
            raise ProviderError("Run time limit reached; completed work is retained.")
    def cancelled():
        row=store.db.execute('SELECT r.status,u.active,u.approval_status FROM app_runs r JOIN users u ON u.id=r.user_id WHERE r.id=? AND r.user_id=?',(run_id,user_id)).fetchone()
        return not row or row['status'] in {'cancel_requested','cancelled','interrupted'} or not row['active'] or row['approval_status']!='approved'
    evaluator.cancelled=cancelled
    try:
        if cancelled():raise CollectionCancelled
        if run["mode"] in {"collect", "pipeline"}:
            if not store.search_initialized(user_id):
                raise ProviderError(discovery.SEARCH_REQUIRED)
            token = store.secret(user_id, "freehire", vault)
            collection_deadline = min(deadline, time.monotonic()+COLLECTION_SECONDS) if run['mode']=='pipeline' else deadline
            with FreehireClient(interval=rate_limits.FREEHIRE_INTERVAL_SECONDS, token=token, use_environment_token=False,cancelled=cancelled,deadline=collection_deadline,
                                checkpoint=lambda: store.progress(run_id, progress),
                                store=store, use_cache=(token is None and not settings.collection_sweep), rate_limit_provider=rate_limits.FREEHIRE_PROVIDER) as source:
                results = discovery.collect(store,source,settings,user_id,cancelled,run_id=run_id)
            progress.update(collected=sum(r["retrieved"] for r in results), new=sum(r["new"] for r in results), updated=sum(r["updated"] for r in results))
            if cancelled() or any(r['status']=='cancelled' for r in results):raise CollectionCancelled
            if any(r["status"] != "complete" for r in results):
                collection_failed = True
                status, error = "partial", "Some collection segments failed; available jobs were retained."
                failure_code = 'collection_error'
        if run["mode"] in {"evaluate", "pipeline"}:
            refresh_scope = run["refresh_scope"] if "refresh_scope" in run.keys() else None
            plan = plan_queue(store, user_id, settings, run["target_job_id"], run_id, refresh_scope=refresh_scope)
            selected_ids = {item.job["id"] for item in plan.selected}
            if cancelled():
                raise CollectionCancelled
            with store.transaction():
                for item in plan.items:
                    item.queue["selected"] = item.job["id"] in selected_ids
                    if item.complete:
                        if refresh_scope is not None:
                            continue
                        if item.cached:
                            save_evaluation(store, user_id, item.job, item.key, item.assessment, settings, run_id)
                        progress["cached"] += 1
                    record_result(store, user_id, run_id, item.job, item.assessment, settings, pending=not item.complete, queue=item.queue)
            progress["pending"], progress["deferred"] = plan.pending, plan.deferred
            store.progress(run_id, progress)
            consecutive_job_errors = 0
            recoveries, failed_items = [], {}
            for item in plan.selected:
                check_deadline()
                job, key, cached = item.job, item.key, item.cached
                result = item.assessment
                if cancelled():
                    status = "cancelled"
                    break
                # Shortlist edits made while a run is active must still stop
                # new paid work. Keep the run's settings and source snapshot.
                live = store.job_review_state(user_id,job['id'])
                item.queue = queue_metadata(job | live, settings, explicit=run["target_job_id"] is not None) | {"selected": True}
                if item.queue["deferred"]:
                    record_result(store, user_id, run_id, job, result, settings, pending=True, queue=item.queue)
                    progress["pending"] -= 1
                    progress["deferred"] += 1
                    store.progress(run_id, progress)
                    continue
                try:
                    evaluator.job_attempt=(job["id"], {"jev":screening_key(job,settings),"text":key})
                    from job_radar.platform.cv import text as cv_text
                    state = context(job, settings, cv_text=cv_text(settings, vault, user_id))
                    if not cached and settings.screening == "jev":
                        stage_key = screening_key(job, settings)
                        screened = store.db.execute("SELECT result_json FROM evaluations WHERE user_id=? AND job_id=? AND evaluation_key=?", (user_id, job["id"], stage_key)).fetchone()
                        result = Assessment.model_validate_json(screened[0]) if screened else evaluator.jev(state)
                        if not screened:
                            save_evaluation(store, user_id, job, stage_key, result, settings, run_id, config=screening_config(settings))
                        save_evaluation(store, user_id, job, key, result, settings, run_id)
                    row = store.job_review_state(user_id,job['id'])
                    # A decision made during screening stops the separate paid brief.
                    # Keep the accepted screening result and its reported charges.
                    if review_stop_reason(row):
                        item.queue=queue_metadata(job|row,settings)|{'selected':True}
                        record_result(store,user_id,run_id,job,result,settings,pending=True,queue=item.queue)
                        progress['pending']-=1
                        progress['deferred']+=1
                        store.progress(run_id,progress)
                        continue
                    overrides = json.loads(row['overrides_json']) if row else {}
                    if settings.screening == "llm":
                        result = evaluator.text(state)
                    elif brief_required(result.model_dump(), settings, overrides):
                        result = evaluator.text(state, result)
                    elif settings.summaries:
                        result.stage = 'brief_skipped'
                        rank = score(result.model_dump(), settings, overrides)
                        result.summary = 'Review required: ' + ', '.join(rank['unmet']) + '. The AI summary was skipped because a requirement is unmet.'
                    else:
                        result.stage = 'complete'
                    save_evaluation(store, user_id, job, key, result, settings, run_id)
                    snapshot = record_result(store, user_id, run_id, job, result, settings, queue=item.queue)
                    progress["evaluated"] += 1
                    progress["pending"] -= 1
                    progress["excluded"] += snapshot['ranking']['status'] == 'excluded'
                    consecutive_job_errors = 0
                except ReviewStopped as exc:
                    item.queue=queue_metadata(job|store.job_review_state(user_id,job['id']),settings)|{'selected':True,'deferred':exc.reason}
                    record_result(store,user_id,run_id,job,result,settings,pending=True,queue=item.queue)
                    progress['pending']-=1
                    progress['deferred']+=1
                except BudgetReached as exc:
                    record_result(store, user_id, run_id, job, result, settings, pending=True, queue=item.queue)
                    status, error = "partial", str(exc)
                    progress['stop_reason'] = 'budget'
                    failure_code = 'budget_reached'
                    break
                except JobAssessmentError as exc:
                    failure_code = 'assessment_error'
                    progress["failed"] += 1
                    failed_items[job['id']] = (item, result, str(exc))
                    recovery_reason = 'not_recoverable'
                    if evaluator.last_ledger is not None and attempts.recoverable(evaluator.request_diagnostic):
                        recovery_reason = attempts.reason(store,user_id,job['id'],'text',key,run_id=run_id,recovery_of=evaluator.last_ledger)
                        if recovery_reason is None:
                            recoveries.append((item, result, evaluator.last_ledger))
                    item.queue['recovery_status'] = recovery_reason or 'waiting'
                    record_result(store, user_id, run_id, job, result, settings, pending=True, error=str(exc), queue=item.queue)
                    consecutive_job_errors += 1
                    status, error = "partial", f"{progress['failed']} assessment(s) failed and remain pending. Latest failure: {exc}"
                    store.progress(run_id, progress)
                    # A broken route must not receive a recovery pass.
                    if consecutive_job_errors >= 3:
                        progress['stop_reason'] = 'assessment_circuit'
                        failure_code = 'assessment_stopped'
                        error = "Stopped after three consecutive assessment failures; check the model route. " + error
                        break
                    continue
                except SystemicRateLimitError:
                    if progress['evaluated'] == 0 and progress['failed'] == 0 and int(run.get('defer_count') or 0) < rate_limits.MAX_DEFERRALS:
                        raise
                    failure_code = 'anthropic_rate'
                    item.queue['recovery_status'] = 'stopped'
                    record_result(store, user_id, run_id, job, result, settings, pending=True, error=run_alerts.message('anthropic_rate'), queue=item.queue)
                    failed_items[job['id']] = (item, result, run_alerts.message('anthropic_rate'))
                    progress['failed'] += 1
                    status, error = 'partial', run_alerts.message('anthropic_rate')
                    progress['stop_reason'] = 'provider'
                    break
                except (ProviderError, CVError) as exc:
                    failure_code = exc.code if isinstance(exc, ProviderError) else 'cv_error'
                    item.queue['recovery_status'] = 'stopped'
                    record_result(store, user_id, run_id, job, result, settings, pending=True, error=str(exc), queue=item.queue)
                    failed_items[job['id']] = (item, result, str(exc))
                    progress["failed"] += 1
                    status, error = "partial", str(exc)
                    progress['stop_reason'] = 'provider' if isinstance(exc, ProviderError) else 'cv'
                    # Configuration/credit failures affect subsequent jobs; stop rather than multiplying calls.
                    break
                store.progress(run_id, progress)
            # Recovery is a final pass, after unaffected postings. The original
            # ledger remains billed; each permitted call reserves independently.
            if not progress.get('stop_reason') and status != 'cancelled':
                for item, result, parent in recoveries:
                    check_deadline()
                    if cancelled():raise CollectionCancelled
                    job, key = item.job, item.key
                    evaluator.last_ledger = None
                    try:
                        live = store.job_review_state(user_id,job['id'])
                        decision = review_stop_reason(live)
                        if decision:raise ReviewStopped(decision)
                        evaluator.job_attempt = (job['id'], {'jev':screening_key(job,settings),'text':key})
                        evaluator.recovery_of = parent
                        from job_radar.platform.cv import text as cv_text
                        state = context(job,settings,cv_text=cv_text(settings,vault,user_id))
                        overrides = json.loads(live['overrides_json']) if live else {}
                        if settings.screening == 'jev' and not brief_required(result.model_dump(),settings,overrides):
                            item.queue['recovery_status'] = 'no_longer_required'
                            result.stage = 'brief_skipped'
                            rank = score(result.model_dump(),settings,overrides)
                            result.summary = 'Review required: ' + ', '.join(rank['unmet']) + '. The AI summary was skipped because a requirement is unmet.'
                        else:
                            result = evaluator.text(state, result if settings.screening == 'jev' else None)
                            item.queue['recovery_status'] = 'succeeded'
                        save_evaluation(store,user_id,job,key,result,settings,run_id)
                        snapshot = record_result(store,user_id,run_id,job,result,settings,queue=item.queue)
                        progress['recovered'] += 1
                        progress['evaluated'] += 1
                        progress['pending'] -= 1
                        progress['failed'] -= 1
                        progress['excluded'] += snapshot['ranking']['status'] == 'excluded'
                        failed_items.pop(job['id'],None)
                        consecutive_job_errors = 0
                    except RecoveryUnavailable as exc:
                        item.queue['recovery_status'] = str(exc)
                        continue
                    except ReviewStopped as exc:
                        item.queue = queue_metadata(job|store.job_review_state(user_id,job['id']),settings)|{'selected':True,'deferred':exc.reason}
                        item.queue['recovery_status'] = 'decision'
                        record_result(store,user_id,run_id,job,result,settings,pending=True,queue=item.queue)
                        progress['pending'] -= 1
                        progress['deferred'] += 1
                        progress['failed'] -= 1
                        failed_items.pop(job['id'],None)
                    except BudgetReached as exc:
                        item.queue['recovery_status'] = 'budget'
                        progress['stop_reason'] = 'budget'
                        failure_code = 'budget_reached'
                        status,error = 'partial',str(exc)
                        break
                    except JobAssessmentError as exc:
                        item.queue['recovery_status'] = 'failed'
                        failed_items[job['id']] = (item,result,str(exc))
                        consecutive_job_errors += 1
                        if consecutive_job_errors >= 3:
                            progress['stop_reason'] = 'assessment_circuit'
                            failure_code = 'assessment_stopped'
                            error = 'Stopped after three consecutive assessment failures; completed results are retained.'
                            break
                    except (ProviderError, CVError) as exc:
                        item.queue['recovery_status'] = 'failed' if evaluator.last_ledger is not None else 'stopped'
                        failure_code = exc.code if isinstance(exc,ProviderError) else 'cv_error'
                        failed_items[job['id']] = (item,result,str(exc))
                        progress['stop_reason'] = 'provider' if isinstance(exc,ProviderError) else 'cv'
                        status,error = 'partial',str(exc)
                        break
                    finally:
                        evaluator.recovery_of = None
                        progress['recovery_attempts'] = store.db.execute("SELECT count(*) FROM usage_ledger WHERE user_id=? AND run_id=? AND json_extract(diagnostics_json,'$.recovery_of') IS NOT NULL",(user_id,run_id)).fetchone()[0]
                        store.progress(run_id,progress)
            if failure_code == 'assessment_error' and not progress.get('stop_reason'):
                if progress['failed']:
                    error = f"Run completed with assessment issues. {progress['failed']} assessment(s) remain pending. Completed results are retained."
                else:
                    status,error,failure_code = ('partial','Some collection segments failed; available jobs were retained.','collection_error') if collection_failed else ('complete',None,None)
            if failed_items:
                from job_radar.platform.workspace import Inputs
                inputs = Inputs(store,user_id)
                for item,result,message in failed_items.values():
                    if item.queue.get('recovery_status') == 'waiting':
                        item.queue['recovery_status'] = 'stopped'
                    item.queue['recovery'] = attempts.pending_state(store,user_id,item.job,settings,inputs=inputs,final_key=item.key,screen_key=screening_key(item.job,settings))
                    record_result(store,user_id,run_id,item.job,result,settings,pending=True,error=message,queue=item.queue)
            if progress["pending"] > progress['failed'] and not progress.get('stop_reason') and status != 'cancelled':
                status = "partial"
                error = (error + ' ' if error else '') + "Job limit reached; remaining evaluations are pending."
                progress['stop_reason'] = 'job_limit'
        progress['incomplete_details'] = store.db.execute(
            """SELECT count(*) FROM run_results x JOIN app_runs r ON r.id=x.run_id
               WHERE x.run_id=? AND r.user_id=?
                 AND COALESCE(json_extract(x.snapshot_json, '$.pending'), 0) = 0
                 AND json_type(x.snapshot_json, '$.assessment.issues') = 'array'
                 AND json_array_length(x.snapshot_json, '$.assessment.issues') > 0""",
            (run_id, user_id),
        ).fetchone()[0]
        progress['execution_outcome'] = 'stopped' if progress.get('stop_reason') or status == 'cancelled' else 'completed'
        store.progress(run_id, progress)
        delivery = None
        if run.get("retry_delivery_id"):
            row = store.db.execute("SELECT * FROM deliveries WHERE id=? AND user_id=?", (run["retry_delivery_id"], user_id)).fetchone()
            if row:
                send_delivery(store, vault, dict(row), telegram_client, active_run_id=run_id)
                delivery = dict(store.db.execute("SELECT * FROM deliveries WHERE id=? AND user_id=?", (row["id"], user_id)).fetchone())
        if store.db.execute("SELECT status FROM app_runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone()[0] == "cancel_requested":
            status, error = "cancelled", None
        elif delivery and delivery["status"] != "sent":
            status, error = "partial", "Telegram delivery did not finish. Review its status before retrying in Runs & delivery."
    except RateLimitedError as exc:
        if int(run.get('defer_count') or 0) < rate_limits.MAX_DEFERRALS and progress['evaluated'] == 0:
            deferred_until = time.time() + min(rate_limits.MAX_COOLDOWN_SECONDS, max(5.0, float(exc.retry_after)))
            progress['execution_outcome'] = 'deferred'
            progress['stop_reason'] = 'rate_limit'
        else:
            status, error = "partial", "Some collection segments failed; available jobs were retained."
            failure_code = 'collection_error'
            progress['stop_reason'] = 'provider'
            progress['execution_outcome'] = 'stopped'
    except SystemicRateLimitError as exc:
        if int(run.get('defer_count') or 0) < rate_limits.MAX_DEFERRALS and progress['evaluated'] == 0:
            wait = min(rate_limits.MAX_COOLDOWN_SECONDS, max(5.0, float(exc.retry_after or rate_limits.DEFAULT_COOLDOWN_SECONDS)))
            deferred_until = time.time() + wait
            progress['execution_outcome'] = 'deferred'
            progress['stop_reason'] = 'rate_limit'
        else:
            status, error = "partial", str(exc)
            failure_code = exc.code
            progress.setdefault('stop_reason', 'provider')
            progress['execution_outcome'] = 'stopped'
    except ProviderError as exc:
        status,error="partial",str(exc)
        failure_code = exc.code
        progress.setdefault('stop_reason','provider')
        progress['execution_outcome'] = 'stopped'
    except CollectionCancelled:
        status,error='cancelled',None
        progress['execution_outcome'] = 'stopped'
    except Exception as exc:
        # Error types only: third-party exceptions can contain credentials and request URLs.
        status, error = "failed", f"Run stopped ({type(exc).__name__}). Check settings and service health."
        failure_code = 'run_error'
        progress['execution_outcome'] = 'stopped'
        progress['stop_reason'] = 'unexpected'
        telemetry.emit('worker', 'run.unexpected_error', level='error', db_path=getattr(store, 'path', None),
                       store=store, code='run_error', run_id=run_id, user_id=user_id, vault=vault, exc=exc,
                       meta={'mode': run['mode']})
    finally:
        evaluator.close()
        if cancelled():
            status, error, deferred_until = 'cancelled', None, None
        if deferred_until is not None:
            with store.transaction():
                store.db.execute(
                    "UPDATE app_runs SET status='queued',started_at=NULL,ended_at=NULL,heartbeat=NULL,"
                    "not_before=?,defer_count=defer_count+1,progress_json=?,error=NULL WHERE id=?",
                    (deferred_until, json.dumps(progress), run_id),
                )
            telemetry.emit(
                'worker', 'run.deferred', level='info', db_path=getattr(store, 'path', None),
                store=store, code='rate_limit', run_id=run_id, user_id=user_id, vault=vault,
                meta={'mode': run['mode'], 'defer_count': int(run.get('defer_count') or 0) + 1,
                      'delay_seconds': max(1, int(deferred_until - time.time()))},
            )
            return 'deferred'
        bot_requested=bool(store.db.execute('SELECT 1 FROM telegram_command_updates WHERE user_id=? AND run_id=?',(user_id,run_id)).fetchone())
        if failure_code and status != 'cancelled':
            progress['failure_code'] = failure_code
        if status!='cancelled' and settings.telegram_enabled and (store.settings(user_id).telegram_enabled or bot_requested) and not run.get('retry_delivery_id') and (run['mode']!='collect' or failure_code):
            try:
                delivery=notify(store,vault,user_id,run_id,settings,progress,status,telegram_client)
                if delivery and delivery['status']!='sent':
                    if status=='complete':status='partial'
                    delivery_code = json.loads(delivery['payload_json']).get('failure_code', 'telegram_error')
                    failure_code = failure_code or delivery_code
                    if delivery_code in run_alerts.MESSAGES:
                        error=(error+' ' if error else '')+run_alerts.message(delivery_code)
                    error=(error+' ' if error else '')+'Telegram delivery did not finish. Review its status before retrying in Runs & delivery.'
            except Exception:
                if status=='complete':status='partial'
                failure_code = failure_code or 'telegram_error'
                error=(error+' ' if error else '')+'Telegram delivery could not finish. Review its status in Runs & delivery.'
        email_selected = None
        if settings.email_enabled and not run.get('retry_delivery_id') and (run['mode']!='collect' or failure_code) and status!='cancelled' and email_digests.eligible(store, user_id):
            try:
                from job_radar.platform.notifications import select_notifications
                email_selected = select_notifications(store, user_id, settings, channel='email')
            except (ValueError, TypeError, KeyError, sqlite3.Error):
                email_selected = None
        with store.transaction():
            if cancelled():status,error='cancelled',None
            if failure_code and status != 'cancelled':
                progress['failure_code'] = failure_code
            else:
                progress.pop('failure_code', None)
            if settings.email_enabled and not run.get('retry_delivery_id') and (run['mode']!='collect' or failure_code) and status!='cancelled':
                store.db.execute('SAVEPOINT email_digest')
                try:
                    email_digests.enqueue(store,user_id,run_id,settings,progress,status,selected=email_selected)
                    store.db.execute('RELEASE email_digest')
                except (ValueError,TypeError,KeyError,sqlite3.Error):
                    store.db.execute('ROLLBACK TO email_digest')
                    store.db.execute('RELEASE email_digest')
                    if status=='complete':status='partial'
                    progress['failure_code'] = failure_code or 'email_error'
                    error=(error+' ' if error else '')+'Email digest could not be queued. Results are retained.'
            store.db.execute("UPDATE app_runs SET status=?,ended_at=?,heartbeat=?,progress_json=?,error=? WHERE id=?", (status, now(), time.time(), json.dumps(progress), error, run_id))
    return status
