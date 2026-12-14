import json
import time
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from job_radar.platform.provider_protocol import (
    CODES as PROVIDER_CODES, ERROR_REASONS as PROVIDER_ERROR_REASONS,
    LIMIT_SOURCES as PROVIDER_LIMIT_SOURCES, PARSE_ERRORS as PROVIDER_PARSE_ERRORS,
    SCOPES as PROVIDER_SCOPES)
from job_radar.platform.run_execution import estimate_work
from job_radar.platform.store import Store
from job_radar.platform.job_states import DECIDED_JOB_MESSAGE
from job_radar.platform import accounts, email_digests, discovery, exports
from job_radar.platform import run_information
from job_radar.storage.repository import now
from job_radar.web.navigation import destination


def install(app, auth, db_path, forms, read_page, render):
    @read_page("/runs")
    def runs_page(request: Request):
        user = auth(request)
        from job_radar.platform import history
        try:selection=history.filters(request.query_params)
        except ValueError as error:raise HTTPException(400,str(error)) from None
        page_value=request.query_params.get('page','1')
        page=int(page_value) if page_value.isascii() and page_value.isdigit() and len(page_value)<10 else 1
        with Store(db_path) as store:
            settings=store.settings(user['id'])
            histories={kind:history.browse(store,user['id'],kind,selection,page) for kind in ('runs','email','telegram','usage') if selection['view'] in {'all',kind}}
            search_initialized=store.search_initialized(user['id'])
            heartbeat=store.db.execute('SELECT heartbeat FROM worker_state WHERE id=1').fetchone()
            from job_radar.platform.workspace import Inputs
            from job_radar.platform.queue import load_queue_rows
            shared_inputs = Inputs(store, user['id']) if app.state.baselines is not None else None
            shared_rows = load_queue_rows(store, user['id'])
            estimate=estimate_work(store,user['id'],settings,baselines=app.state.baselines,inputs=shared_inputs,rows=shared_rows)
            old_settings_estimate=estimate_work(store,user['id'],settings,baselines=app.state.baselines,refresh_scope='old_settings',inputs=shared_inputs,rows=shared_rows)
            posting_updated_estimate=estimate_work(store,user['id'],settings,baselines=app.state.baselines,refresh_scope='posting_updated',inputs=shared_inputs,rows=shared_rows)
            from job_radar.platform.profile import needs_cv as profile_needs_cv
            missing_profile=profile_needs_cv(settings)
            notifications_enabled=bool(settings.email_enabled or settings.telegram_enabled)
        return render(request,'runs.html',runs=histories.get('runs',{}).get('rows',[]),
            search_initialized=search_initialized,missing_profile=missing_profile,notifications_enabled=notifications_enabled,
            deliveries=histories.get('telegram',{}).get('rows',[]),email_deliveries=histories.get('email',{}).get('rows',[]),
            usage=histories.get('usage',{}).get('rows',[]),histories=histories,selection=selection,
            history_views=history.VIEWS,history_statuses=history.STATUSES.get(selection['view'],()),
            email_errors=email_digests.ERRORS,emailing=any(d['status'] in {'queued','sending'} for d in histories.get('email',{}).get('rows',[])),
            delivering=any(d['status'] in {'queued','sending'} for d in histories.get('telegram',{}).get('rows',[])),
            estimate=estimate,old_settings_estimate=old_settings_estimate,posting_updated_estimate=posting_updated_estimate,
            worker_online=bool(heartbeat and time.time()-heartbeat[0]<180),
            running=any(r['status'] in {'queued','running','cancel_requested'} for r in histories.get('runs',{}).get('rows',[])))

    @app.post("/runs")
    def start_run(request: Request, data=Depends(forms.authenticated)):
        user = auth(request)
        target_text=str(data.get('job_id',''))
        if target_text and (not target_text.isascii() or not target_text.isdigit() or len(target_text)>10):
            raise HTTPException(400,'Invalid vacancy')
        target=int(target_text) if target_text else None
        refresh_scope=str(data.get('refresh_scope','')).strip() or None
        if refresh_scope is not None:
            if refresh_scope not in {'old_settings','posting_updated'} or str(data.get('mode','evaluate'))!='evaluate' or target is not None:
                raise HTTPException(400,'Invalid refresh scope')
        if data.get('retry_ai')=='on' and (not target or data.get('mode')!='evaluate'):
            raise HTTPException(400,'Confirm retries for a single vacancy')
        sweep=data.get('sweep')=='on'
        if sweep and (target or data.get('mode')!='collect'):
            raise HTTPException(400,'A collection sweep is a collect-only run')
        with Store(db_path) as store:
            setup=store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?',(user['id'],)).fetchone()
            if setup and not setup[0]:
                return RedirectResponse('/overview',303)
            if target and not discovery.in_scope(store, user["id"], target):
                raise HTTPException(404, "Vacancy not found")
            try:
                run_id=store.enqueue(user["id"], str(data.get("mode", "evaluate")), target, retry_ai=data.get("retry_ai")=="on", refresh_scope=refresh_scope, sweep=sweep)
            except ValueError as exc:
                if str(exc)==DECIDED_JOB_MESSAGE:
                    raise HTTPException(400,DECIDED_JOB_MESSAGE) from None
                if str(exc)==discovery.SEARCH_REQUIRED:
                    return RedirectResponse('/searches#search-start',303)
                if str(exc)!='An active run is already queued for your account':
                    raise
                active=store.db.execute("SELECT id FROM app_runs WHERE user_id=? AND status IN ('queued','running','cancel_requested') ORDER BY created_at DESC LIMIT 1",(user['id'],)).fetchone()
                if not active:
                    raise
                run_id=active[0]
        fallback = f'/jobs/{target}' if target else '/overview'
        return RedirectResponse(destination(str(data.get('return_to', '')), fallback), 303)

    @read_page("/runs/{run_id}")
    def run_detail(request: Request, run_id: str):
        user = auth(request)
        with Store(db_path) as store:
            raw = store.db.execute("SELECT * FROM app_runs WHERE id=? AND user_id=?", (run_id, user["id"])).fetchone()
            if not raw:
                raise HTTPException(404, "Run not found")
            if raw['mode']=='suggest_searches':
                return RedirectResponse('/searches?suggestion='+run_id,303)
            run = dict(raw)
            run["progress"] = json.loads(run["progress_json"])
            results = store.run_results(user["id"], run_id)
            provider_requests = store.provider_diagnostics(user['id'], run_id)
            assessment_events = run_information.assessment_events(results, provider_requests,
                active=run['status'] in {'queued','running','cancel_requested'})
            if any(event['unresolved'] for event in assessment_events):
                from job_radar.platform.inbox import inbox
                current = {j['id']: j for j in inbox(store,user['id'],baselines=app.state.baselines,full=False)}
                for event in assessment_events:
                    if event['unresolved']:
                        event['current'] = run_information.current_status(current.get(event['id']))
            for job in results:
                job['recovery_message'] = run_information.RECOVERY_MESSAGES.get(job.get('queue',{}).get('recovery_status'))
            results.sort(key=lambda j: (not j["pending"], j["match"] if j["match"] is not None else -1), reverse=True)
            deliveries = []
            for raw in store.db.execute("SELECT id,status,payload_json FROM deliveries WHERE run_id=? AND user_id=? ORDER BY id", (run_id, user["id"])):
                payload = json.loads(raw["payload_json"])
                deliveries.append({"id": raw["id"], "status": raw["status"], "sent": payload.get("sent_count", 1 if raw["status"] == "sent" else 0), "total": len(payload.get("messages") or [None])})
            email_deliveries=[dict(r) for r in store.db.execute('SELECT d.*,r.status AS run_status FROM email_deliveries d JOIN app_runs r ON r.id=d.run_id AND r.user_id=d.user_id WHERE d.user_id=? AND d.run_id=? ORDER BY d.created_at',(user['id'],run_id))]
            collection=[dict(r) for r in store.db.execute("SELECT i.search_id,json_extract(i.config_json,'$.search.name') AS name,i.status,i.new_records,i.updated_records,i.duplicate_records,i.records_retrieved,i.coverage_json,i.errors FROM ingestion_runs i JOIN searches s ON s.id=i.search_id JOIN app_runs a ON a.id=i.app_run_id WHERE a.id=? AND a.user_id=? ORDER BY i.started_at,i.id",(run_id,user['id']))]
            segment_stats = discovery.segment_usefulness(store, user['id'], store.settings(user['id'])) if collection else {}
            for segment in collection:
                segment['coverage']=json.loads(segment['coverage_json'])
                segment['issues']=run_information.discovery_errors(segment['errors'],segment['status'])
                segment['usefulness']=segment_stats.get(segment['search_id'])
            original_run = None
            if run["retry_delivery_id"]:
                row = store.db.execute("SELECT run_id FROM deliveries WHERE id=? AND user_id=?", (run["retry_delivery_id"], user["id"])).fetchone()
                original_run = row[0] if row else None
        page_param = request.query_params.get("page", "1")
        page = max(1, min(int(page_param) if page_param.isdigit() and len(page_param) < 6 else 1, max(1, (len(results)+23)//24)))
        target = request.query_params.get("job", "")
        if target.isdigit() and len(target) <= 10:
            position = next((i for i, j in enumerate(results) if j["id"] == int(target)), None)
            if position is not None:
                page = position // 24 + 1
        historical = json.loads(run["settings_json"])
        return render(request, "run_detail.html", run=run, results=results[(page-1)*24:page*24], total=len(results), page=page,
                      pages=max(1, (len(results)+23)//24), deliveries=deliveries,email_deliveries=email_deliveries,email_errors=email_digests.ERRORS,emailing=any(d["status"] in {"queued","sending"} for d in email_deliveries), original_run=original_run,
                      collection=collection, provider_requests=provider_requests, provider_codes=PROVIDER_CODES, provider_scopes=PROVIDER_SCOPES,
                      assessment_events=assessment_events, unresolved_assessments=sum(e['unresolved'] for e in assessment_events),
                      provider_limit_sources=PROVIDER_LIMIT_SOURCES, provider_error_reasons=PROVIDER_ERROR_REASONS,
                      provider_parse_errors=PROVIDER_PARSE_ERRORS,
                      criteria={c["id"]: c for c in historical.get("criteria", []) if isinstance(c, dict) and isinstance(c.get("id"), str)})

    @read_page("/runs/{run_id}/export")
    def export_run(request: Request, run_id: str):
        user = auth(request)
        with Store(db_path) as store:
            store.db.execute('BEGIN')
            payload = exports.run_debug(store, user["id"], run_id)
        if payload is None:
            raise HTTPException(404, "Run not found")
        safe_id = "".join(ch for ch in run_id[:12] if ch.isalnum() or ch == "-") or "run"
        return JSONResponse(payload, headers={"Content-Disposition": f'attachment; filename="job-radar-run-{safe_id}.json"'})

    @app.post("/runs/{run_id}/cancel")
    def cancel_run(request: Request, run_id: str, data=Depends(forms.authenticated)):
        user = auth(request)
        with Store(db_path) as store, store.transaction():
            store.db.execute("UPDATE app_runs SET status=CASE WHEN status='queued' THEN 'cancelled' ELSE 'cancel_requested' END,ended_at=CASE WHEN status='queued' THEN ? ELSE ended_at END WHERE id=? AND user_id=? AND status IN ('queued','running')", (now(),run_id,user["id"]))
        return RedirectResponse(destination(str(data.get('return_to', '')), '/runs'), 303)

    @app.post("/deliveries/{delivery_id}/retry")
    def retry_delivery(request: Request, delivery_id: int, data=Depends(forms.authenticated)):
        user = auth(request)
        with Store(db_path) as store:
            allowed = ["failed", "queued", "uncertain"] if data.get("accept_duplicate") == "on" else ["failed", "queued"]
            row = store.db.execute("SELECT d.status,r.status AS run_status FROM deliveries d JOIN app_runs r ON r.id=d.run_id WHERE d.id=? AND d.user_id=?", (delivery_id, user["id"])).fetchone()
            if not row or row["status"] not in allowed or row["run_status"] in {"queued", "running", "cancel_requested"}:
                raise HTTPException(400, "For an uncertain delivery, acknowledge that retrying may send a duplicate.")
            store.enqueue(user["id"], "notify", retry_delivery_id=delivery_id, accept_duplicate=data.get("accept_duplicate") == "on")
        return RedirectResponse("/runs", 303)

    @app.post('/email-deliveries/{identity}/retry')
    def retry_digest_email(request:Request,identity:str, data=Depends(forms.authenticated)):
        user=auth(request)
        with Store(db_path) as store:
            row=store.db.execute('SELECT run_id FROM email_deliveries WHERE id=? AND user_id=?',(identity,user['id'])).fetchone()
            if not row:raise HTTPException(404,'Email delivery not found')
            accounts.throttle(store,[(f'digest-retry:{user["id"]}',5)])
            email_digests.retry(store,user['id'],identity,data.get('expected'),data.get('accept_duplicate')=='on')
        return RedirectResponse(destination(str(data.get('return_to', '')), '/runs?view=email'), 303)
