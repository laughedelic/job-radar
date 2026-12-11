import re
import secrets
import time
from fastapi import Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from job_radar.platform.bot import controller
from job_radar.platform.models import Settings
from job_radar.platform.providers import OPENROUTER_MODELS, OPENROUTER_JEV_MODELS, UNAVAILABLE_TEXT_MODELS
from job_radar.platform.security import SECRET_KINDS, digest, is_safe_secret_value, is_valid_telegram_token
from job_radar.platform import accounts, shared_telegram
from job_radar.platform.store import Store
from job_radar.platform import mail, scheduling
from job_radar.platform import connections as connection_api
from job_radar.storage.repository import now


def install(app, auth, db_path, forms, read_page, recent_auth, render, vault):
    inflight_checks = set()
    inflight_links = set()

    def link_completion(store, user_id):
        # A completed /start is already durably recorded; no additional receipt table is needed.
        row = store.db.execute(
            "SELECT bot_key,update_id FROM telegram_command_updates WHERE user_id=? AND command='link' ORDER BY received_at DESC,update_id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return (digest(f"{row['bot_key']}:{row['update_id']}"), row['bot_key']) if row else ('', None)

    def render_telegram_link(request, code, username):
        user = auth(request)
        with Store(db_path) as store, store.transaction(write=False):
            baseline, _ = link_completion(store, user['id'])
            row = store.db.execute('SELECT expires_at FROM telegram_links WHERE user_id=? AND code_hash=?',
                                   (user['id'], digest(code))).fetchone()
        return render(request, 'telegram_link.html', telegram_url='https://t.me/' + username + '?start=' + code,
                      bot_username=username, link_attempt=digest(code), link_baseline=baseline,
                      link_expires=row['expires_at'] if row else time.time())

    @read_page('/connections/telegram/link-status')
    def telegram_link_status(request: Request):
        if not request.state.user:
            return JSONResponse({'status': 'unauthenticated'}, status_code=401)
        user = auth(request)
        attempt = request.headers.get('x-job-radar-link-attempt', '')
        baseline = request.headers.get('x-job-radar-link-baseline', '')
        if not re.fullmatch(r'[a-f0-9]{64}', attempt) or (baseline and not re.fullmatch(r'[a-f0-9]{64}', baseline)):
            raise HTTPException(400, 'Invalid Telegram linking check.')
        with Store(db_path) as store, store.transaction(write=False):
            pending = store.db.execute('SELECT code_hash,expires_at,error FROM telegram_links WHERE user_id=?', (user['id'],)).fetchone()
            if pending:
                status = ('replaced' if pending['code_hash'] != attempt else 'expired' if pending['expires_at'] <= time.time()
                          else 'conflict' if pending['error'] == 'chat_already_linked' else 'pending')
            else:
                completed, bot_key = link_completion(store, user['id'])
                settings = store.settings(user['id'])
                current = shared_telegram.resolve_bot(store, vault, user['id'])
                binding = store.db.execute('SELECT bot_key,controller_id,error FROM telegram_command_accounts WHERE user_id=?', (user['id'],)).fetchone()
                connected = bool(completed and completed != baseline and current and current['bot_key'] == bot_key
                                 and binding and binding['bot_key'] == bot_key and not binding['error']
                                 and binding['controller_id'] == controller(settings) and settings.telegram_commands_enabled)
                status = 'connected' if connected else 'inactive'
        return JSONResponse({'owner': user['id'], 'status': status})

    def draft_values(settings, draft, section):
        values = settings.model_dump()
        allowed = {'openrouter_model', 'openrouter_jev_model', 'screening', 'summaries', 'auto_reject', 'run_budget', 'monthly_budget', 'max_jobs', 'collection_limit', 'redistribute_collection_quota', 'location_prefilter', 'reject_threshold', 'queue_fresh_days', 'queue_max_age_days', 'queue_backlog_percent', 'telegram_chat', 'telegram_command_user', 'telegram_enabled', 'telegram_commands_enabled', 'notification_min', 'notification_limit', 'notify_review', 'email_enabled'}
        for key in allowed:
            if key in draft:
                values[key] = draft[key] == 'on' if isinstance(values[key], bool) else draft[key]
            elif draft and isinstance(values[key], bool) and (key in {'summaries', 'auto_reject'} and section == 'ai' or key in {'redistribute_collection_quota', 'location_prefilter'} and section in {'queue', 'collection'} and draft.get('collection_options_present') == '1' or key == 'telegram_commands_enabled' and section == 'telegram' or key in {'email_enabled', 'telegram_enabled', 'notify_review'} and section == 'notifications'):
                values[key] = False
        if section == 'notifications' and draft.get('telegram_commands_present') == '1':
            values['telegram_commands_enabled'] = draft.get('telegram_commands_enabled') == 'on'
        return values

    @read_page("/connections")
    def connections(request: Request):
        user = auth(request)
        if request.method == 'GET':
            requested = request.query_params.get('section', 'keys')
            if requested == 'schedule':
                return RedirectResponse('/schedule', 302)
            if requested == 'queue':
                return RedirectResponse('/evaluation', 302)
            if requested == 'ai':
                return RedirectResponse('/evaluation?section=ai', 302)
            if requested == 'telegram':
                return RedirectResponse('/connections?section=notifications#telegram', 302)
        with Store(db_path) as store:
            settings, credentials = store.settings(user["id"]), store.secret_status(user["id"])
            checks={r['kind']:r['status'] for r in store.db.execute('SELECT * FROM connection_checks WHERE user_id=?',(user['id'],)) if credentials.get(r['kind'])==r['secret_updated_at']}
            shared_bot_configured = shared_telegram.is_configured(store)
            shared_meta = shared_telegram.get_meta(store) if shared_bot_configured else {}
            shared_rev = store.app_secret_status(shared_telegram.SECRET_KIND) if shared_bot_configured else None
            shared_bot_status = shared_meta.get('check_status') if shared_rev and shared_meta.get('secret_updated_at') == shared_rev else ('unverified' if shared_bot_configured else 'not_configured')
            shared_bot_username = shared_meta.get('username') or ''
            telegram_mode = shared_telegram.effective_mode(store, user['id'], settings, credentials=credentials, shared_configured=shared_bot_configured)
            telegram_usable = shared_telegram.is_usable(store, user['id'], settings, credentials=credentials, checks=checks)
            telegram_linked = bool(
                shared_telegram.is_private_chat_id(settings.telegram_command_user) or shared_telegram.is_private_chat_id(settings.telegram_chat)
            ) if telegram_mode == 'managed' else bool(settings.telegram_command_user or settings.telegram_chat)
            link_row=store.db.execute('SELECT error FROM telegram_links WHERE user_id=? AND expires_at>?',(user['id'],time.time())).fetchone()
            pending_link=bool(link_row)
            pending_link_error=link_row['error'] if link_row else None
            binding = store.db.execute("SELECT a.error AS account_error,b.error,b.last_poll FROM telegram_command_accounts a JOIN telegram_bot_state b ON b.bot_key=a.bot_key WHERE a.user_id=?", (user["id"],)).fetchone()
            if pending_link and not binding:
                binding=store.db.execute('SELECT NULL AS account_error,b.error,b.last_poll FROM telegram_links l JOIN telegram_bot_state b ON b.bot_key=l.bot_key WHERE l.user_id=? AND l.expires_at>?',(user['id'],time.time())).fetchone()
            command_status = "Disabled"
            if settings.telegram_commands_enabled or pending_link:
                if telegram_mode == 'managed':
                    if not shared_bot_configured:
                        command_status = "Shared Telegram bot is not configured"
                    elif pending_link_error == 'chat_already_linked':
                        command_status = "This Telegram account is already connected to another Job Radar account. Send /settings in Telegram to disconnect it, then click Connect Telegram again."
                    elif not pending_link and not controller(settings):
                        command_status = "Connect your private Telegram chat to enable commands"
                    elif binding and binding["account_error"]:
                        command_status = "This Telegram chat is already linked to another account"
                    elif binding and binding["error"]:
                        command_status = {"webhook_active": "An existing webhook prevents polling; ask an administrator to remove it", "polling_conflict": "Another listener is using this bot", "unauthorized": "Shared bot token needs administrator attention"}.get(binding["error"], "Telegram unavailable; the listener will reconnect")
                    elif pending_link:
                        command_status = 'Waiting for Start in Telegram. Open the bot link and press Start, or generate a fresh link below.'
                    elif binding and binding["last_poll"] and time.time() - binding["last_poll"] < 90:
                        command_status = "Listening · /run /track /links /history /settings /help"
                    else:
                        command_status = "Waiting for the web listener"
                else:
                    if pending_link_error == 'chat_already_linked':
                        command_status = "This Telegram account is already connected to another Job Radar account. Send /settings in Telegram to disconnect it, then click Connect Telegram chat again."
                    elif "telegram" not in credentials or not pending_link and not controller(settings):
                        command_status = "Needs a saved bot token and a positive private controller ID"
                    elif binding and binding["account_error"]:
                        command_status = "This bot and controller belong to multiple accounts; use distinct private controller IDs"
                    elif binding and binding["error"]:
                        command_status = {"webhook_active": "An existing webhook prevents polling; it was left unchanged", "polling_conflict": "Another listener is using this bot; keep only one active deployment", "unauthorized": "Telegram rejected the saved bot token"}.get(binding["error"], "Telegram unavailable; the listener will reconnect")
                    elif pending_link:
                        command_status = 'Waiting for Start in Telegram. Open your bot link and press Start, or generate a fresh link below.'
                    elif binding and binding["last_poll"] and time.time()-binding["last_poll"] < 90:
                        command_status = "Listening · /run /track /links /history /settings /help"
                    else:
                        command_status = "Waiting for the web listener"
            owner=store.db.execute('SELECT email_verified_at FROM users WHERE id=?',(user['id'],)).fetchone()
            email_verified=bool(owner and owner['email_verified_at'])
            state=store.db.execute('SELECT status,heartbeat FROM mail_state WHERE id=1').fetchone()
            email_configured=bool(state and state['status']=='ready')
            email_available=bool(email_configured and time.time()-state['heartbeat']<180)
            notifications_configured=bool(
                settings.notifications_configured
                or settings.email_enabled
                or settings.telegram_enabled
                or settings.telegram_commands_enabled
                or store.db.execute('SELECT 1 FROM app_runs WHERE user_id=? LIMIT 1',(user['id'],)).fetchone()
            )
        section=request.query_params.get('section','keys')
        if request.method=='POST':
            tail=str(request.url.path.rsplit('/',1)[-1])
            if '/telegram/' in request.url.path or tail in {'telegram','notifications'}:
                section='notifications'
            else:
                section='keys'
        if section not in {'keys','notifications'}:
            section='keys'
        values=draft_values(settings, getattr(request.state,'safe_form',{}), section)
        return render(
            request,
            "connections.html",
            settings=values,
            credentials=credentials,
            checks=checks,
            pending_link=pending_link,
            pending_link_error=pending_link_error,
            telegram_linked=telegram_linked,
            telegram_mode=telegram_mode,
            telegram_usable=telegram_usable,
            shared_bot_configured=shared_bot_configured,
            shared_bot_username=shared_bot_username,
            shared_bot_status=shared_bot_status,
            section=section,
            command_status=command_status,
            telegram_command_problem=bool(settings.telegram_commands_enabled and binding and (binding['account_error'] or binding['error'])),
            email_verified=email_verified,
            email_configured=email_configured,
            email_available=email_available,
            notifications_configured=notifications_configured,
        )

    @read_page("/schedule")
    def schedule_page(request: Request):
        user = auth(request)
        with Store(db_path) as store:
            schedule = scheduling.get(store, user['id'])
        draft = getattr(request.state, 'safe_form', {})
        if draft:
            schedule['draft_mode'] = draft.get('mode', 'automatic' if draft.get('enabled') == 'on' else 'manual')
            schedule['interval_value'] = draft.get('interval_value', draft.get('interval_days', schedule['interval_value']))
            schedule['interval_unit'] = draft.get('interval_unit', 'days')
        return render(request, "schedule.html", schedule=schedule, schedule_reasons=scheduling.REASONS)

    @read_page("/evaluation")
    def evaluation_page(request: Request):
        user = auth(request)
        with Store(db_path) as store:
            settings = store.settings(user["id"])
        section = request.query_params.get('section', 'collection')
        if request.method == 'POST':
            tail = str(request.url.path.rsplit('/', 1)[-1])
            section = 'ai' if tail == 'ai' else 'collection'
        if section not in {'collection', 'ai'}:
            section = 'collection'
        values = draft_values(settings, getattr(request.state, 'safe_form', {}), section)
        return render(request, "evaluation.html", settings=values, section=section, openrouter_models=OPENROUTER_MODELS, openrouter_jev_models=OPENROUTER_JEV_MODELS, unavailable_text_models=UNAVAILABLE_TEXT_MODELS)

    @read_page("/budget")
    def budget_page(request: Request):
        user = auth(request)
        from job_radar.storage.repository import month_bounds
        month_start, month_end = month_bounds()
        with Store(db_path) as store:
            settings = store.settings(user["id"])
            costs = dict(store.db.execute('''SELECT COALESCE(SUM(charged_usd),0) AS charged,
                COALESCE(SUM(CASE WHEN charged_usd IS NULL THEN reserved_usd ELSE 0 END),0) AS held
                FROM usage_ledger WHERE user_id=? AND created_at>=? AND created_at<?''', (user['id'], month_start, month_end)).fetchone())
        spending = costs['charged'] + costs['held']
        values = draft_values(settings, getattr(request.state, 'safe_form', {}), 'budget')
        return render(request, "budget.html", settings=values, costs=costs, spending=spending, monthly_limit=settings.monthly_budget, run_limit=settings.run_budget)

    @app.post("/connections/credentials/{kind}")
    async def credential(request: Request, kind: str, data=Depends(forms.authenticated)):
        user = auth(request)
        if kind not in SECRET_KINDS:
            raise HTTPException(404, "Connection not found")
        token = str(data.get("token", "")).strip()
        deleting = data.get("action") == "delete"
        if not deleting and token:
            if kind == "telegram" and not is_valid_telegram_token(token):
                raise HTTPException(400, "Enter a valid Telegram bot token from @BotFather.")
            if not is_safe_secret_value(kind, token):
                raise HTTPException(400, "Credential contains invalid characters.")
        async with forms.password_slot():
            await run_in_threadpool(recent_auth, request, data)
        def save_credential():
            with Store(db_path) as store:
                if deleting:
                    with store.transaction():
                        prev_mode = shared_telegram.effective_mode(store, user["id"]) if kind == "telegram" else None
                        store.db.execute("DELETE FROM user_secrets WHERE user_id=? AND kind=?", (user["id"], kind))
                        store.db.execute('DELETE FROM connection_checks WHERE user_id=? AND kind=?', (user['id'], kind))
                        if kind == 'telegram':
                            store.db.execute('DELETE FROM telegram_links WHERE user_id=?', (user['id'],))
                            if prev_mode == 'custom':
                                shared_telegram.clear_user_telegram_binding(
                                    store,
                                    user['id'],
                                    new_mode='managed' if shared_telegram.is_configured(store) else None,
                                )
                                if not shared_telegram.is_configured(store):
                                    cur = store.settings(user['id'])
                                    store.save_settings(user['id'], cur.model_copy(update={'telegram_mode': None}))
                elif token:
                    with store.transaction():
                        if kind == 'telegram':
                            prev_mode = shared_telegram.effective_mode(store, user["id"])
                            if prev_mode == 'managed':
                                shared_telegram.clear_user_telegram_binding(store, user['id'], new_mode='custom')
                            else:
                                cur = store.settings(user['id'])
                                if cur.telegram_mode != 'custom':
                                    store.save_settings(user['id'], cur.model_copy(update={'telegram_mode': 'custom'}))
                        store.save_secret(user["id"], kind, token, vault)
                        store.db.execute('DELETE FROM connection_checks WHERE user_id=? AND kind=?', (user['id'], kind))
                        if kind == 'telegram':
                            store.db.execute('DELETE FROM telegram_links WHERE user_id=?', (user['id'],))
                return store.secret_status(user['id']).get(kind)
        updated = await run_in_threadpool(save_credential)
        if kind == 'telegram' and not deleting and token:
            result = await connection_api.check('telegram', token, app.state.connection_transport)
            code = secrets.token_urlsafe(32) if result['status'] == 'valid' else None
            stamp = time.time()
            def finish_telegram():
                with Store(db_path) as store, store.transaction():
                    if store.secret_status(user['id']).get('telegram') != updated:
                        return False
                    store.db.execute(
                        'INSERT INTO connection_checks VALUES (?,?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET secret_updated_at=excluded.secret_updated_at,status=excluded.status,checked_at=excluded.checked_at',
                        (user['id'], 'telegram', updated, result['status'], now()),
                    )
                    if code:
                        store.db.execute(
                            'INSERT INTO telegram_links (user_id,bot_key,code_hash,created_at,expires_at,error) VALUES (?,?,?,?,?,NULL) ON CONFLICT(user_id) DO UPDATE SET bot_key=excluded.bot_key,code_hash=excluded.code_hash,created_at=excluded.created_at,expires_at=excluded.expires_at,error=NULL',
                            (user['id'], digest(token), digest(code), stamp, stamp + 600),
                        )
                        return True
                    return False
            if await run_in_threadpool(finish_telegram):
                return await run_in_threadpool(render_telegram_link, request, code, result['username'])
        return RedirectResponse("/connections?section=" + ("notifications" if kind == "telegram" else "keys") + "&saved=1", 303)

    @app.post('/connections/check/{kind}')
    async def check_connection(request:Request,kind:str, data=Depends(forms.authenticated)):
        user=auth(request)
        if kind not in {'openrouter','telegram'}:
            raise HTTPException(404,'Connection not found')
        key = (user['id'], kind)
        if key in inflight_checks:
            raise HTTPException(429, 'Connection check already in progress. Try again shortly.')
        inflight_checks.add(key)
        try:
            def load():
                with Store(db_path) as store:
                    try:
                        accounts.throttle(store, [(f'conn-check:{user["id"]}', 20)], 900)
                    except ValueError as exc:
                        raise HTTPException(429, str(exc)) from None
                    token=store.secret(user['id'],kind,vault)
                    updated=store.secret_status(user['id']).get(kind)
                return token,updated
            token,updated=await run_in_threadpool(load)
            if not token:
                raise HTTPException(400,'Save your credential before checking it.')
            result=await connection_api.check(kind,token,app.state.connection_transport)
            def save():
                with Store(db_path) as store,store.transaction():
                    if store.secret_status(user['id']).get(kind)==updated:
                        store.db.execute('INSERT INTO connection_checks VALUES (?,?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET secret_updated_at=excluded.secret_updated_at,status=excluded.status,checked_at=excluded.checked_at',(user['id'],kind,updated,result['status'],now()))
            await run_in_threadpool(save)
        finally:
            inflight_checks.discard(key)
        return RedirectResponse('/connections?section=' + ('notifications' if kind == 'telegram' else 'keys') + '&checked=1',303)

    @app.post('/connections/telegram/link')
    async def link_telegram(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        if user['id'] in inflight_links:
            raise HTTPException(429, 'Telegram link request already in progress. Try again shortly.')
        inflight_links.add(user['id'])
        try:
            def load():
                with Store(db_path) as store:
                    try:
                        accounts.throttle(store, [(f'tg-link:{user["id"]}', 15)], 900)
                    except ValueError as exc:
                        raise HTTPException(429, str(exc)) from None
                    bot_info = shared_telegram.resolve_bot(store, vault, user['id'])
                    mode = shared_telegram.effective_mode(store, user['id'])
                    return bot_info, mode
            bot_info, mode = await run_in_threadpool(load)
            if not bot_info or not bot_info.get('token'):
                if mode == 'managed':
                    raise HTTPException(400, 'The shared Telegram bot is not configured yet. Ask an administrator or use your own bot.')
                raise HTTPException(400, 'Save your Telegram bot token first.')
            token = bot_info['token']
            result=await connection_api.check('telegram',token,app.state.connection_transport)
            if result['status']!='valid':
                if bot_info['mode'] == 'managed':
                    if result['status'] == 'invalid':
                        def mark_shared_invalid():
                            with Store(db_path) as store:
                                shared_telegram.mark_check_status(store, bot_info['revision'], 'invalid')
                        await run_in_threadpool(mark_shared_invalid)
                    raise HTTPException(400, 'The Job Radar Telegram bot could not be verified right now. Ask an administrator to check it, or use your own bot.')
                raise HTTPException(400,'Telegram could not verify this bot. Check its saved token and try again.')
            code=secrets.token_urlsafe(32)
            stamp=time.time()
            def save():
                with Store(db_path) as store,store.transaction():
                    current = shared_telegram.resolve_bot(store, vault, user['id'])
                    if not current or current['token'] != token or current['mode'] != bot_info['mode']:
                        raise HTTPException(409,'The bot configuration changed. Start linking again.')
                    if current['mode'] == 'managed':
                        settings = store.settings(user['id'])
                        if settings.telegram_mode != 'managed':
                            store.save_settings(user['id'], settings.model_copy(update={'telegram_mode': 'managed'}))
                        meta = shared_telegram.get_meta(store)
                        meta['check_status'] = 'valid'
                        meta['checked_at'] = now()
                        meta['secret_updated_at'] = current['revision']
                        if result.get('username'):
                            meta['username'] = result['username']
                        if result.get('bot_id'):
                            meta['bot_id'] = result['bot_id']
                        shared_telegram.save_meta(store, meta)
                    else:
                        updated=store.secret_status(user['id']).get('telegram')
                        if updated:
                            store.db.execute('INSERT INTO connection_checks VALUES (?,?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET secret_updated_at=excluded.secret_updated_at,status=excluded.status,checked_at=excluded.checked_at',(user['id'],'telegram',updated,'valid',now()))
                    store.db.execute('INSERT INTO telegram_links (user_id,bot_key,code_hash,created_at,expires_at,error) VALUES (?,?,?,?,?,NULL) ON CONFLICT(user_id) DO UPDATE SET bot_key=excluded.bot_key,code_hash=excluded.code_hash,created_at=excluded.created_at,expires_at=excluded.expires_at,error=NULL',(user['id'],digest(token),digest(code),stamp,stamp+600))
            await run_in_threadpool(save)
            return await run_in_threadpool(render_telegram_link, request, code, result['username'])
        finally:
            inflight_links.discard(user['id'])

    @app.post('/connections/telegram/link/cancel')
    def cancel_telegram_link(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        with Store(db_path) as store,store.transaction():
            store.db.execute('DELETE FROM telegram_links WHERE user_id=?',(user['id'],))
        return RedirectResponse('/connections?section=notifications&saved=1',303)

    @app.post('/connections/telegram/disconnect')
    def disconnect_telegram(request: Request, data=Depends(forms.authenticated)):
        user = auth(request)
        with Store(db_path) as store, store.transaction():
            shared_telegram.clear_user_telegram_binding(store, user['id'])
        return RedirectResponse('/connections?section=notifications&saved=1', 303)

    @app.post('/connections/telegram/mode')
    def switch_telegram_mode(request: Request, data=Depends(forms.authenticated)):
        user = auth(request)
        mode = str(data.get('mode', '')).strip()
        if mode not in {'managed', 'custom'}:
            raise HTTPException(400, 'Choose a valid Telegram bot mode.')
        with Store(db_path) as store, store.transaction():
            if mode == 'managed' and not shared_telegram.is_configured(store):
                raise HTTPException(400, 'The shared Telegram bot is not configured.')
            current_mode = shared_telegram.effective_mode(store, user['id'])
            if current_mode != mode:
                shared_telegram.clear_user_telegram_binding(store, user['id'], new_mode=mode)
            else:
                settings = store.settings(user['id'])
                if settings.telegram_mode != mode:
                    store.save_settings(user['id'], settings.model_copy(update={'telegram_mode': mode}))
        return RedirectResponse('/connections?section=notifications&saved=1', 303)

    @app.post('/schedule')
    @app.post('/connections/schedule')
    def save_schedule(request:Request, data=Depends(forms.authenticated)):
        user=auth(request)
        legacy='mode' not in data and 'schedule_editor' not in data and 'interval_days' in data
        mode=('automatic' if data.get('enabled')=='on' else 'manual') if legacy else data.get('mode')
        if mode not in {'automatic','manual'}:
            raise HTTPException(400,'Choose manual or automatic execution.')
        enabled=mode=='automatic'
        with Store(db_path) as store, store.transaction():
            previous=scheduling.get(store,user['id'])
            unit='days' if legacy else str(data.get('interval_unit',previous['interval_unit']))
            raw=str(data.get('interval_days' if legacy else 'interval_value',previous['interval_value']))
            if not enabled and not legacy:
                value,unit=previous['interval_value'],previous['interval_unit']
            else:
                if not raw.isascii() or not raw.isdigit() or len(raw)>4:
                    raise HTTPException(400,'Choose a whole number of hours or days.')
                value=int(raw)
            scheduling.interval_seconds(value,unit)
            scheduling.save(store,user['id'],enabled,value,unit=unit,start_when_ready=not legacy)
        return RedirectResponse('/schedule?saved=1',303)

    def _save_settings_group(user, section, data):
        groups={
            'budget':{'run_budget','monthly_budget'},
            'ai':{'screening','openrouter_model','openrouter_jev_model','summaries','auto_reject','run_budget','monthly_budget','max_jobs','reject_threshold'},
            'evaluation_ai':{'screening','openrouter_model','openrouter_jev_model','summaries','auto_reject','reject_threshold'},
            'queue':{'max_jobs','collection_limit','redistribute_collection_quota','location_prefilter','queue_backlog_percent'},
            'telegram':{'telegram_chat','telegram_command_user','telegram_commands_enabled'},
            'notifications':{'email_enabled','telegram_enabled','telegram_commands_enabled','notification_min','notification_limit','notify_review'},
        }
        if section not in {*groups,'all'}:
            raise HTTPException(404,'Settings section not found')
        allowed=set().union(*groups.values()) if section=='all' else groups[section].copy()
        if section=='telegram':
            allowed |= (groups['notifications']-{'email_enabled'}) if 'notification_min' in data else (groups['notifications']-{'email_enabled'}) & set(data)

        def merge(current, *, mode='custom'):
            before=current.model_dump()
            values=dict(before)
            website_only = section == 'notifications' and data.get('website_only') == 'on'
            digest_enabled = not website_only and any(data.get(key) == 'on' for key in ('email_enabled', 'telegram_enabled'))
            for key in allowed:
                if section == 'notifications' and not digest_enabled and key in {'notification_min', 'notification_limit', 'notify_review'}: continue
                if key == 'auto_reject' and key not in data: continue
                if key in {'redistribute_collection_quota', 'location_prefilter'} and key not in data and data.get('collection_options_present') != '1': continue
                if key=='email_enabled' and section!='notifications' and key not in data:continue
                if key=='telegram_commands_enabled' and section=='notifications' and key not in data and data.get('telegram_commands_present')!='1':continue
                if section=='telegram' and key in {'telegram_chat','telegram_command_user'} and data.get('update_destination')!='on':continue
                if mode == 'managed' and key in {'telegram_chat', 'telegram_command_user'}:
                    continue
                values[key]=data.get(key)=='on' if isinstance(before[key],bool) else data.get(key,values[key])
            if website_only:
                values['email_enabled'] = False
                values['telegram_enabled'] = False
                values['telegram_commands_enabled'] = False
            if section in {'notifications', 'telegram'} or (section == 'all' and any(k in data for k in ('email_enabled', 'telegram_enabled', 'telegram_commands_enabled', 'notification_min'))):
                values['notifications_configured'] = True
            return Settings.model_validate(values)

        def _reject_manual_destination(store, mode):
            wants_manual = (
                (section == 'telegram' and data.get('update_destination') == 'on')
                or (section == 'all' and any(k in data and str(data.get(k, '')).strip() != getattr(store.settings(user['id']), k) for k in ('telegram_chat', 'telegram_command_user')))
            )
            if not wants_manual:
                return
            has_own_bot = 'telegram' in store.secret_status(user['id'])
            if mode == 'managed' or not has_own_bot:
                raise HTTPException(400, 'Manual chat or group IDs require your own Telegram bot. Connect your private chat with the Start link instead.')

        with Store(db_path) as store:
            mode = shared_telegram.effective_mode(store, user['id'])
            _reject_manual_destination(store, mode)
            merge(store.settings(user['id']), mode=mode)
        with Store(db_path) as store,store.transaction():
            mode = shared_telegram.effective_mode(store, user['id'])
            _reject_manual_destination(store, mode)
            settings=merge(store.settings(user['id']), mode=mode)
            if 'telegram' in store.secret_status(user['id']) and settings.telegram_mode is None and (settings.telegram_chat or settings.telegram_command_user):
                settings = settings.model_copy(update={'telegram_mode': 'custom'})
            if settings.email_enabled:
                owner=store.db.execute('SELECT email,email_verified_at FROM users WHERE id=?',(user['id'],)).fetchone()
                if not owner or not owner['email_verified_at']:
                    raise HTTPException(400,'Verify your sign-in email before enabling email notifications.')
                mail.mailbox(owner['email'])
            store.save_settings(user['id'],settings)
            if section == 'notifications' and data.get('website_only') == 'on':
                store.db.execute('DELETE FROM telegram_links WHERE user_id=?', (user['id'],))
            if settings.email_enabled and section in {'all','notifications'} and data.get('email_enabled')=='on':
                store.db.execute('DELETE FROM email_opt_outs WHERE user_id=?',(user['id'],))
            if not settings.email_enabled:
                store.db.execute("UPDATE email_deliveries SET status='cancelled',updated_at=? WHERE user_id=? AND status='queued'",(now(),user['id']))
        return groups

    @app.post('/budget')
    def save_budget(request: Request, data=Depends(forms.authenticated)):
        _save_settings_group(auth(request), 'budget', data)
        return RedirectResponse('/budget?saved=1', 303)

    @app.post('/evaluation/collection')
    def save_evaluation_collection(request: Request, data=Depends(forms.authenticated)):
        _save_settings_group(auth(request), 'queue', data)
        return RedirectResponse('/evaluation?section=collection&saved=1', 303)

    @app.post('/evaluation/ai')
    def save_evaluation_ai(request: Request, data=Depends(forms.authenticated)):
        _save_settings_group(auth(request), 'evaluation_ai', data)
        return RedirectResponse('/evaluation?section=ai&saved=1', 303)

    @app.post("/connections")
    @app.post('/connections/{section}')
    def save_connections(request: Request,section:str='all', data=Depends(forms.authenticated)):
        user = auth(request)
        if section not in {'ai','queue','telegram','notifications','all'}:
            raise HTTPException(404,'Settings section not found')
        groups = _save_settings_group(user, section, data)
        if section == 'queue':
            return RedirectResponse('/evaluation?section=collection&saved=1', 303)
        if section == 'ai':
            if any(k in data for k in ('run_budget', 'monthly_budget')) and not any(k in data for k in ('screening', 'openrouter_model', 'openrouter_jev_model', 'summaries', 'reject_threshold')):
                return RedirectResponse('/budget?saved=1', 303)
            return RedirectResponse('/evaluation?section=ai&saved=1', 303)
        target_section=('notifications' if any(key in data for key in groups['notifications'] | groups['telegram']) else 'keys') if section=='all' else ('notifications' if section=='telegram' else section)
        return RedirectResponse('/connections?section='+target_section+'&saved=1',303)

    return connections, schedule_page, evaluation_page, budget_page
