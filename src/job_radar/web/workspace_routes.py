"""Personal searches, daily overview, password recovery and account erasure."""
import json
import re
import secrets
import time

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from job_radar.platform import accounts, applications, account_deletion, discovery, password_recovery, scheduling, search_presets, search_suggestions
from job_radar.platform.models import Settings
from job_radar.platform import search_preferences
from job_radar.platform.security import password_hash
from job_radar.platform.inbox import inbox
from job_radar.platform.store import Store
from job_radar.web.search_setup import current_search, customization_checklist
from job_radar.web.setup import configuration_checklist
from job_radar.web.opportunities import awaiting_decision, processing_result


def install(app, forms,db_path,vault,render,auth,recent_auth,read_page):
    def search_page(request,store,user_id,**context):
        settings=store.settings(user_id)
        view=context.pop('search_view',None)
        if view is None:
            view={'/searches/from-profile':'profile','/searches/presets':'presets','/searches/advanced':'advanced'}.get(request.url.path)
            if view is None:
                view=('profile' if request.url.path.startswith('/searches/suggestions') or request.query_params.get('suggestion')
                      else 'advanced' if request.query_params.get('advanced')=='1' or request.method=='POST' else 'home')
        if 'entries' in context and all(isinstance(e,discovery.DiscoverySearch) for e in context['entries']):
            context['entries']=discovery.role_searches(context['entries'])
        ident=request.query_params.get('suggestion')
        suggestion=search_suggestions.get(store,user_id,ident)
        if ident and not suggestion:raise HTTPException(404,'Suggestions not found')
        setup=store.db.execute('SELECT setup_complete FROM workspace_state WHERE user_id=?',(user_id,)).fetchone()
        checklist=customization_checklist(settings,search_suggestions.get(store,user_id,generated=True),
            has_key='anthropic' in store.secret_status(user_id),
            budget_available=settings.run_budget>0 and store.spending(user_id)<settings.monthly_budget,
            setup_complete=not setup or bool(setup[0]))
        initialized=store.search_initialized(user_id)
        source=store.search_source(user_id)
        if not initialized and request.method=='GET':
            context['entries']=[]
        if not context.get('entries'):
            context['entries']=[discovery.preset('custom',settings.country)[0].model_dump() | {'query':''}]
        selected=context.pop('starter_selected',[])
        usefulness = discovery.role_usefulness(store, user_id, settings) if initialized else {}
        return render(request,'searches.html',library=search_presets.listing(store,user_id),
            search_initialized=initialized,search_source=source,customization=checklist,
            starters=discovery.STARTERS,starter_selected=selected,
            starter_version=search_presets.starter_version(selected),
            starter_preview=context.pop('starter_preview',False),
            current_search=current_search(settings, usefulness=usefulness),search_view=view,
            collection_limit=context.pop('collection_limit',settings.collection_limit),
            collection_previous=settings.collection_limit,
            max_jobs=settings.max_jobs,
            redistribute_collection_quota=settings.redistribute_collection_quota,
            choose_search=request.query_params.get('choose')=='1',
            plan_version=context.pop('draft_version',None) or search_presets.plan_version(settings),
            suggestion=search_suggestions.present(suggestion,settings,initialized=initialized),suggestion_token=secrets.token_urlsafe(24),
            suggestion_profile=search_suggestions.profile_hash(settings),
            employment_types=search_preferences.EMPLOYMENT,posting_languages=search_preferences.LANGUAGES,
            presets=discovery.PRESETS,levels=discovery.LEVELS,**context)

    def searches(request:Request):
        user=auth(request)
        with Store(db_path) as store, store.transaction(write=False):
            settings=store.settings(user['id'])
            entries=settings.searches
            return search_page(request,store,user['id'],entries=entries)

    for path in ('/searches','/searches/from-profile','/searches/presets','/searches/advanced'):
        read_page(path)(searches)

    from job_radar.web.search_suggestion_routes import install as install_suggestions
    install_suggestions(app,forms,db_path,auth,search_page)

    @app.post('/searches/clear')
    def clear_search(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        with Store(db_path) as store:
            with store.transaction():
                current=store.settings(user['id'])
                version=str(data.get('plan_version',''))
                if version and version!=search_presets.plan_version(current):
                    response=search_page(request,store,user['id'],entries=current.searches,
                        search_view='home',errors={'form':'Active searches changed. Reload before removing.'})
                    response.status_code=409
                    return response
                store.clear_search(user['id'])
        return RedirectResponse('/searches?saved=1',303)

    @app.post('/searches/collection')
    def save_collection_limit(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        raw=str(data.get('collection_limit',''))
        with Store(db_path) as store:
            error=None
            status=400
            if not raw.isascii() or not raw.isdigit() or len(raw)>3 or not 1<=int(raw)<=100:
                error='Enter a whole number from 1 to 100.'
            else:
                with store.transaction():
                    current=store.settings(user['id'])
                    if str(data.get('collection_previous',''))!=str(current.collection_limit):
                        error=f'The fetch limit changed to {current.collection_limit}. Review and save again.'
                        status=409
                    else:
                        updated=Settings.model_validate(current.model_dump()|{'collection_limit':int(raw)})
                        store.save_settings(user['id'],updated)
            if error:
                response=search_page(request,store,user['id'],entries=store.settings(user['id']).searches,
                    search_view='advanced',collection_limit=raw,errors={'collection_limit':error})
                response.status_code=status
                return response
        return RedirectResponse('/searches/advanced?saved=1#collection-limit',303)

    @app.post('/searches/presets/{ident}')
    def change_preset(request:Request,ident:str, data=Depends(forms.authenticated)):
        user=auth(request)
        with Store(db_path) as store:
            try:
                with store.transaction():

                    search_presets.mutate(store,user['id'],ident,str(data.get('revision','')),str(data.get('action','')),
                        name=str(data.get('name','')),version=str(data.get('plan_version','')))
            except LookupError:
                raise HTTPException(404,'Preset not found')
            except ValueError as exc:
                response=search_page(request,store,user['id'],entries=store.settings(user['id']).searches,errors={'form':str(exc)})
                response.status_code=409
                return response
        return RedirectResponse('/searches/advanced?saved=1#search-advanced',303)

    @app.post('/searches')
    def save_searches(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        action=data.get('action','save')
        with Store(db_path) as store:
            settings=store.settings(user['id'])
            entries=settings.searches
            count=0
            try:
                if action in {'starter','use_starters','edit_starters'}:
                    selected=[str(value) for value in data.getlist('starter')]
                    entries=discovery.starter_searches(selected,settings.country)
                    if action=='use_starters':
                        if str(data.get('starter_version',''))!=search_presets.starter_version(selected):
                            raise ValueError('Starter presets changed. Preview your selection again before using it.')
                        with store.transaction():
                            current=store.settings(user['id'])
                            if str(data.get('plan_version',''))!=search_presets.plan_version(current):
                                raise ValueError('Active searches changed. Preview your selection again before using it.')
                            entries=discovery.starter_searches(selected,current.country)
                            updated=Settings.model_validate(current.model_dump()|{'searches':[e.model_dump() for e in entries]})
                            store.save_settings(user['id'],updated)
                            starter_label=', '.join(discovery.STARTERS[k][0] for k in selected if k in discovery.STARTERS)
                            store.initialize_search(user['id'], source='starter', label=starter_label)
                        return RedirectResponse('/searches?saved=1',303)
                    if action=='edit_starters':
                        return search_page(request,store,user['id'],entries=entries,preview=True,search_view='advanced')
                    return search_page(request,store,user['id'],entries=entries,
                        starter_preview=True,starter_selected=selected,search_view='review',review_kind='starters')
                elif action=='preset':
                    entries=discovery.preset(str(data.get('preset','')),settings.country)
                    # Preview only: the explicit Save searches commits the replacement.
                else:
                    count_text=str(data.get('count','0'))
                    count=int(count_text) if count_text.isascii() and count_text.isdigit() and len(count_text)<=2 else 0
                    if not 1<=count<=10:raise ValueError('Keep between 1 and 10 searches.')
                    entries=[]
                    for i in range(count):
                        def val(key,default=''):return str(data.get(f'{i}_{key}',default)).strip()
                        submitted_employment = data.getlist(f'{i}_employment_types')
                        if not set(submitted_employment) <= search_preferences.EMPLOYMENT.keys():
                            raise ValueError('Choose available employment types.')
                        entries.append(discovery.DiscoverySearch(name=val('name'),enabled=val('enabled')=='on' if val('enabled_present') else True,query=val('query'),fields=val('fields','title'),
                            geography=val('geography','country'),country=val('country','DE').upper(),region=val('region','eu'),
                            seniority=data.getlist(f'{i}_seniority'),include_unspecified=val('include_unspecified')=='on',
                            work_mode=data.getlist(f'{i}_work_mode'),categories=search_preferences.split_values(val('categories')),
                            countries=search_preferences.split_values(val('countries')),cities=search_preferences.split_values(val('cities')),
                            employment_types=settings.search_preferences.employment_types,posting_languages=settings.search_preferences.languages))
                    if action=='add':
                        if count>=10:raise ValueError('Keep between 1 and 10 searches.')
                        entries=discovery.role_searches(entries)
                        entries.append(discovery.preset('custom',settings.country)[0])
                    elif action.startswith('remove:'):
                        index=int(action.split(':')[1])
                        if not 0<=index<count or count<=1:raise ValueError('Keep at least one search.')
                        entries.pop(index)
                        entries=discovery.role_searches(entries)
                    elif action=='review':
                        entries=discovery.role_searches(entries)
                        version=str(data.get('plan_version',''))
                        if version and version!=search_presets.plan_version(settings):
                            raise ValueError('Active searches changed. Reload before reviewing.')
                        return search_page(request,store,user['id'],entries=entries,search_view='review',
                            review_kind='manual',draft_version=version)
                    elif action=='edit_review':
                        entries=discovery.role_searches(entries)  # Return the validated draft to Advanced without saving.
                    elif action in {'save','save_preset','update_preset'}:
                        entries=discovery.role_searches(entries)
                        updated=Settings.model_validate(settings.model_dump()|{'searches':[e.model_dump() for e in entries]})
                        with store.transaction():

                            if action=='save_preset':
                                search_presets.insert(store,user['id'],str(data.get('preset_name','')),entries)
                            elif action=='update_preset':
                                search_presets.replace(store,user['id'],str(data.get('preset_target','')),entries)
                            else:
                                current=store.settings(user['id'])
                                version=str(data.get('plan_version',''))
                                if version and version!=search_presets.plan_version(current):
                                    raise ValueError('Active searches changed. Reload before saving.')
                                updated=Settings.model_validate(current.model_dump()|{'searches':[e.model_dump() for e in entries]})
                                store.save_settings(user['id'],updated)
                                store.initialize_search(user['id'], source='manual', label='')
                        if action=='save':return RedirectResponse('/searches?saved=1',303)
                        return search_page(request,store,user['id'],entries=entries,preview=True,preset_saved=True,
                            draft_version=str(data.get('plan_version','')))
                    else:raise ValueError('Choose a valid action.')
            except (ValueError,ValidationError) as exc:
                if action in {'starter','use_starters','edit_starters'}:
                    response=search_page(request,store,user['id'],entries=[],
                        search_view='presets',
                        starter_selected=[value for value in data.getlist('starter') if value in discovery.STARTERS],
                        errors={'form':str(exc)})
                    response.status_code=409 if action=='use_starters' else 400
                    return response
                # Re-render raw drafts so one invalid field cannot discard other edits.
                drafts=[]
                for i in range(min(10,max(1,count))):
                    raw={k:str(data.get(f'{i}_{k}','')) for k in ('name','query','fields','geography','country','region')}
                    raw.update(enabled=data.get(f'{i}_enabled')=='on' if data.get(f'{i}_enabled_present') else True,categories=[c.strip() for c in str(data.get(f'{i}_categories','')).split(',') if c.strip()],
                               seniority=data.getlist(f'{i}_seniority'),work_mode=data.getlist(f'{i}_work_mode'),include_unspecified=data.get(f'{i}_include_unspecified')=='on')
                    raw.update(countries=search_preferences.split_values(data.get(f'{i}_countries','')),
                        cities=search_preferences.split_values(data.get(f'{i}_cities','')),
                        employment_types=data.getlist(f'{i}_employment_types'),posting_languages=settings.search_preferences.languages)
                    drafts.append(raw)
                response=search_page(request,store,user['id'],entries=drafts,
                    search_view='advanced',draft_version=str(data.get('plan_version','')),
                    preset_name=str(data.get('preset_name','')),
                    errors={'form':str(exc) if isinstance(exc,ValueError) and not isinstance(exc,ValidationError) else 'Check your search fields: names, queries, valid filters and at most five OR alternatives.'})
                response.status_code=400
                return response
            return search_page(request,store,user['id'],entries=entries,preview=True,search_view='advanced',
                draft_version=str(data.get('plan_version','')))

    @read_page('/overview')
    def overview(request:Request):
        user=auth(request)
        today=time.strftime('%Y-%m-%d',time.gmtime())
        with Store(db_path) as store:
            settings=store.settings(user['id'])
            application_day=applications.today(settings.timezone)
            search_initialized=store.search_initialized(user['id'])
            jobs=inbox(store,user['id'],settings,baselines=app.state.baselines,full=False)
            waiting=[j for j in jobs if awaiting_decision(j)]
            match_count=sum(processing_result(j)=='match' for j in waiting)
            review_count=sum(processing_result(j)=='review' for j in waiting)
            active_eval_run=store.db.execute("SELECT id,progress_json,target_job_id,refresh_scope FROM app_runs WHERE user_id=? AND mode IN ('pipeline','evaluate') AND status IN ('queued','running','cancel_requested') ORDER BY created_at DESC LIMIT 1",(user['id'],)).fetchone()
            processing_now_count=0
            processing_now_url='/?view=pending'
            if active_eval_run:
                progress=json.loads(active_eval_run['progress_json'])
                processing_now_count=int(progress.get('pending',0))
                if not processing_now_count and not store.db.execute('SELECT 1 FROM run_results WHERE run_id=? LIMIT 1',(active_eval_run['id'],)).fetchone():
                    target_id=active_eval_run['target_job_id']
                    scope=active_eval_run['refresh_scope']
                    if target_id is not None:
                        processing_now_count=sum(j['id']==target_id and (j['pending'] or j['stale']) and not j['review_stopped'] for j in jobs)
                    elif scope=='old_settings':
                        processing_now_count=sum(j['old_settings'] and not j['queue']['deferred'] for j in jobs)
                    elif scope=='posting_updated':
                        processing_now_count=sum(j['posting_updated'] and not j['queue']['deferred'] for j in jobs)
                    else:
                        processing_now_count=sum(j['pending'] and not j['queue']['deferred'] for j in jobs)
            active=[a for a in applications.records(store,user['id'],tz=settings.timezone) if not a['outcome']]
            followups=applications.followups_due(active,application_day)
            stages=[{'id':ident, 'label':label, 'count':sum(a['stage']==ident for a in active)}
                    for ident,label in applications.STAGES.items()]
            runs=[dict(r) for r in store.db.execute('SELECT id,mode,status,created_at,progress_json,error FROM app_runs WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT 5',(user['id'],))]
            for row in runs:row['progress'] = json.loads(row['progress_json'])
            from job_radar.platform.run_alerts import message as failure_message, failure_code, action as failure_action
            latest = store.db.execute("SELECT id,status,ended_at,created_at,progress_json FROM app_runs WHERE user_id=? AND mode IN ('pipeline','evaluate','collect') AND status IN ('complete','partial','failed','cancelled','interrupted') ORDER BY COALESCE(ended_at,created_at) DESC,created_at DESC,id DESC LIMIT 1",(user['id'],)).fetchone()
            dismissed_row = store.db.execute('SELECT dismissed_failure_run_id FROM workspace_state WHERE user_id=?', (user['id'],)).fetchone()
            dismissed_run_id = dismissed_row[0] if dismissed_row else None
            failure_alert = None
            if latest and latest['status'] in {'partial', 'failed'} and latest['id'] != dismissed_run_id:
                code = failure_code(json.loads(latest['progress_json']))
                if code:
                    stamp = (latest['ended_at'] or latest['created_at'] or '')[:16].replace('T', ' ')
                    failure_alert = {'run_id':latest['id'], 'message':failure_message(code), 'at': stamp, 'action':failure_action(code)}
            from job_radar.storage.repository import day_bounds, month_bounds
            month_start, month_end = month_bounds()
            day_start, day_end = day_bounds()
            costs=dict(store.db.execute('''SELECT COALESCE(SUM(charged_usd),0) AS charged,
                COALESCE(SUM(CASE WHEN charged_usd IS NULL THEN reserved_usd ELSE 0 END),0) AS held
                FROM usage_ledger WHERE user_id=? AND created_at>=? AND created_at<?''',(user['id'],month_start,month_end)).fetchone())
            spending=costs['charged']+costs['held']
            day=store.db.execute('SELECT count(*) FROM app_runs WHERE user_id=? AND created_at>=? AND created_at<?',(user['id'],day_start,day_end)).fetchone()[0]
            schedule=scheduling.get(store,user['id'])
            configuration=configuration_checklist(store,user['id'],settings)
        return render(request,'overview.html',today=today,match_count=match_count,review_count=review_count,
            processing_now_count=processing_now_count,processing_now_url=processing_now_url,
            search_initialized=search_initialized,failure_alert=failure_alert,configuration=configuration,
            active_count=len(active),application_stages_summary=stages,followup_count=len(followups),
            overdue_count=sum(a['follow_up_on']<application_day for a in followups),
            due_today_count=sum(a['follow_up_on']==application_day for a in followups),
            shortlist_count=sum(j['state']=='want_to_apply' for j in jobs),runs=runs,costs=costs,spending=spending,settings=settings,
            today_runs=day,schedule=schedule,schedule_reasons=scheduling.REASONS)

    @app.post('/overview/dismiss-alert')
    def dismiss_overview_alert(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        run_id=str(data.get('run_id','')).strip()
        if not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', run_id):
            raise HTTPException(400, 'Choose a valid run to dismiss.')
        with Store(db_path) as store, store.transaction():
            owned=store.db.execute('SELECT 1 FROM app_runs WHERE id=? AND user_id=?', (run_id, user['id'])).fetchone()
            if not owned:
                raise HTTPException(404, 'Run not found')
            store.db.execute(
                'INSERT INTO workspace_state (user_id,dismissed_failure_run_id) VALUES (?,?) '
                'ON CONFLICT(user_id) DO UPDATE SET dismissed_failure_run_id=excluded.dismissed_failure_run_id',
                (user['id'], run_id),
            )
        return RedirectResponse('/overview', 303)

    def recovery_page(request,**context):
        token=request.cookies.get('jr_login_csrf','')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}',token):token=secrets.token_urlsafe(32)
        response=render(request,'password_recovery.html',user=None,csrf=token,**context)
        response.set_cookie('jr_login_csrf',token,httponly=True,secure=app.state.secure_cookies,samesite='strict',max_age=3600)
        return response

    def limit(request,store):
        ip=request.client.host if request.client else 'unknown'
        try:accounts.throttle(store,[('password-recovery:'+ip,10),('password-recovery:global',100)])
        except ValueError:raise HTTPException(429,'Too many attempts. Try again in 15 minutes.') from None

    @read_page('/forgot-password')
    def forgot_password(request:Request):
        return recovery_page(request)

    @app.post('/forgot-password')
    def request_reset(request:Request, data=Depends(forms.anonymous)):
        with Store(db_path) as store:
            limit(request,store)
            try:email=accounts.email_address(data.get('email',''))
            except ValueError:email=''
            if email:password_recovery.request(store,vault,email)
        return recovery_page(request,sent=True)

    def invalid_reset(request):
        response=recovery_page(request,invalid=True)
        response.status_code=400
        response.delete_cookie('jr_password_reset',path='/password/complete')
        return response

    @read_page('/reset-password')
    def reset_link(request:Request):
        if len(request.url.query)>128 or set(request.query_params)!={'token'} or len(request.query_params.getlist('token'))!=1:return invalid_reset(request)
        token=request.query_params['token']
        try:
            with Store(db_path) as store:password_recovery.proof(store,token)
        except ValueError:return invalid_reset(request)
        response=RedirectResponse('/password/complete',303)
        response.set_cookie('jr_password_reset',token,httponly=True,secure=app.state.secure_cookies,samesite='lax',max_age=1800,path='/password/complete')
        return response

    @read_page('/password/complete')
    def reset_form(request:Request):
        try:
            with Store(db_path) as store:password_recovery.proof(store,request.cookies.get('jr_password_reset',''))
        except ValueError:return invalid_reset(request)
        return recovery_page(request,complete=True)

    @app.post('/password/complete')
    def complete_reset(request:Request, data=Depends(forms.anonymous_password)):
        try:
            with Store(db_path) as store:
                limit(request,store)
                password_recovery.proof(store,request.cookies.get('jr_password_reset',''))
        except ValueError:return invalid_reset(request)
        try:
            if data.get('password')!=data.get('password_confirmation'):raise ValueError('Passwords do not match.')
            encoded=password_hash(str(data.get('password','')))
        except ValueError as error:
            response=recovery_page(request,complete=True,errors={'form':str(error)})
            response.status_code=400
            return response
        try:
            with Store(db_path) as store:password_recovery.complete(store,request.cookies.get('jr_password_reset',''),encoded)
        except ValueError:return invalid_reset(request)
        response=recovery_page(request,done=True)
        response.delete_cookie('jr_password_reset',path='/password/complete')
        response.delete_cookie('jr_session')
        return response

    @app.post('/account/delete')
    def delete_account(request:Request, data=Depends(forms.authenticated_password)):
        user=auth(request)
        recent_auth(request,data)
        if str(data.get('confirmation','')).strip().lower()!=user['email'].lower():
            raise HTTPException(400,'Type your account email to confirm deletion.')
        try:
            with Store(db_path) as store:account_deletion.request(store,user['id'])
        except ValueError as error:raise HTTPException(400,str(error)) from None
        app.state.baselines.clear_owner(user['id'])
        response=render(request,'auth_result.html',user=None,heading='Account deletion requested',
            message='Your access and scheduled runs are stopped. Private data and saved keys will be erased after in-flight work finishes.')
        response.delete_cookie('jr_session')
        return response
