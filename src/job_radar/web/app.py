import hashlib
import os
import re
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from job_radar.platform.profile import PREFERENCE_PATHS
from job_radar.platform.security import Vault, digest, password_matches
from job_radar.platform.inbox import inbox
from job_radar.platform.queue import QUEUE_REASONS
from job_radar.platform.job_states import JOB_STATES, QUEUE_LANES
from job_radar.platform import cv, maintenance, telemetry
from job_radar.platform.store import Store
from job_radar.platform import sessions
from job_radar.platform import applications, google_auth
from job_radar.web.navigation import destination, inbox_url, list_destination, job_url, application_url
from job_radar.web.opportunities import RESULT_LABELS

ROOT = Path(__file__).parent
# Only these content-addressed, public files may outlive a deployment in cache.
FONT_PATHS = frozenset({
    "/static/fonts/JetBrainsMono-Regular.f1a7a03672cd.woff2",
    "/static/fonts/JetBrainsMono-SemiBold.8f20245500c3.woff2",
})
BROWSER_ICON_PATHS = frozenset({
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
})


def login_destination(value):
    return destination(value)


def create_app(db_path=None, key_path=None, secure_cookies=None):
    db_path = str(db_path or os.getenv("JOB_RADAR_DB", "data/job-radar.sqlite3"))
    key_path = key_path or os.getenv("JOB_RADAR_MASTER_KEY_FILE", "data/master.key")
    secure_cookies = secure_cookies if secure_cookies is not None else os.getenv("JOB_RADAR_SECURE_COOKIES", "false").lower() == "true"
    public_origin = os.getenv("JOB_RADAR_PUBLIC_ORIGIN", "").rstrip("/")
    with Store(db_path) as initial:
        if not Path(key_path).exists() and (initial.db.execute("SELECT 1 FROM user_secrets LIMIT 1").fetchone()
                or initial.db.execute("SELECT 1 FROM app_secrets LIMIT 1").fetchone()
                or initial.db.execute('SELECT 1 FROM email_verifications WHERE token_ciphertext IS NOT NULL LIMIT 1').fetchone()
                or initial.db.execute('SELECT 1 FROM password_resets WHERE token_ciphertext IS NOT NULL LIMIT 1').fetchone()
                or cv.key_required(initial)):
            raise ValueError("Master key is missing for existing credentials; restore it from backup")
        vault = Vault(key_path)
        telemetry.touch_heartbeat("web", store=initial, status="ok")
    from job_radar.platform import mcp_oauth
    remote_mcp_env = mcp_oauth.enabled()
    mcp_eligible = public_origin.startswith('https://') and bool(secure_cookies)
    if remote_mcp_env and not mcp_eligible:
        raise ValueError('JOB_RADAR_REMOTE_MCP requires an https:// JOB_RADAR_PUBLIC_ORIGIN and Secure cookies')
    app = FastAPI(title="Job Radar", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db_path, app.state.vault = db_path, vault
    from job_radar.platform.workspace import Baselines
    app.state.baselines = Baselines()
    from job_radar.web.rate_limit import RequestRateLimiter
    app.state.rate_limiter = RequestRateLimiter()

    def read_page(path):
        """Run SQLite/render work in a thread with request-owned connections."""
        def decorate(function):
            @wraps(function)
            async def page(*args, **kwargs):
                return await run_in_threadpool(function, *args, **kwargs)
            app.get(path)(page)
            return page
        return decorate

    def workspace_inbox(store, user_id, settings=None, *, full=False, target_job_id=None):
        return inbox(store, user_id, settings, baselines=app.state.baselines, full=full, target_job_id=target_job_id)

    def lookup_session(token):
        with Store(db_path) as store:
            return store.session(token)

    def lookup_mcp_token(raw_token):
        return mcp_oauth.verify_access_token(db_path, raw_token)

    def renew_session(token, force):
        with Store(db_path) as store:
            return sessions.renew(store, token, force=force)
    app.state.secure_cookies=secure_cookies
    app.state.connection_transport=None
    # Anthropic key checks use the SDK's own HTTP stack; tests inject a transport here.
    app.state.anthropic_transport=None
    google_config=google_auth.Config.environment(public_origin)
    if google_config and google_config.origin.startswith('https:') and not secure_cookies:
        raise ValueError('Google sign-in on HTTPS requires Secure cookies')
    app.state.google=google_auth.GoogleClient(google_config) if google_config else None
    allowed_hosts = [h.strip() for h in os.getenv("JOB_RADAR_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",") if h.strip()]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    templates = Jinja2Templates(directory=ROOT / "templates")
    templates.env.globals['ui_version'] = hashlib.sha256(b''.join(
        path.read_bytes() for path in [*sorted((ROOT / 'static').glob('*.js')), ROOT / 'static/app.css', ROOT / 'static/theme.css', ROOT / 'templates/base.html']
    )).hexdigest()[:16]
    templates.env.filters['datetime']=lambda stamp:datetime.fromtimestamp(stamp,UTC).strftime('%d %b %Y %H:%M UTC')
    templates.env.globals["queue_reasons"] = QUEUE_REASONS
    from job_radar.platform.run_alerts import status_label
    templates.env.globals['run_status_label'] = status_label
    from job_radar.platform.assessment_components import component_notice
    templates.env.globals['component_notice'] = component_notice
    templates.env.globals.update(job_states=JOB_STATES, queue_lanes=QUEUE_LANES, job_url=job_url, application_url=application_url, result_labels=RESULT_LABELS)
    from job_radar.platform.compensation import EUR_PER_UNIT
    templates.env.globals.update(application_stages=applications.STAGES, application_outcomes=applications.OUTCOMES, application_events=applications.EVENTS, application_record_key=applications.record_key, supported_currencies=tuple(EUR_PER_UNIT))
    from job_radar.web.criterion_cards import description as criterion_description
    templates.env.globals['criterion_description']=criterion_description

    def apply_security_headers(response, request=None):
        csp = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        if google_config:
            csp = csp.replace("form-action 'self'", "form-action 'self' https://accounts.google.com")
        consent_origin = getattr(request.state, 'form_action_origin', None) if request is not None else None
        if consent_origin:
            # Only the MCP consent page, for the request's validated redirect origin (ADR 0133).
            csp = csp.replace("form-action 'self'", "form-action 'self' " + consent_origin, 1)
        response.headers.update({
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": csp,
            "Cache-Control": "no-store",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        })
        if secure_cookies:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request is not None and (
            request.url.path in {google_auth.CALLBACK, '/verify-email', '/reset-password'}
            or (request.url.path.startswith(('/join/', '/oauth/', '/.well-known/oauth-')) and request.url.path != '/oauth/consent')
            or (request.url.path == '/email/unsubscribe' and 'token' in request.query_params)
        ):
            response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.middleware("http")
    async def security(request, call_next):
        request.state.user = None
        request.state.force_rotation = False
        req_id = secrets.token_hex(6)
        request.state.request_id = req_id
        started = time.monotonic()
        is_static = request.url.path.startswith("/static/")
        is_browser_icon = request.url.path in BROWSER_ICON_PATHS
        token = request.cookies.get("jr_session", "")
        if token and not is_static and not is_browser_icon and request.url.path != "/healthz":
            request.state.user = await run_in_threadpool(lookup_session, token)
        if not is_static and request.url.path != "/healthz":
            client_ip = request.client.host if request.client else "unknown"
            uid = request.state.user["id"] if request.state.user else None
            mcp_grant_id = None
            if mcp_eligible and request.url.path == '/mcp' and getattr(getattr(app.state, 'mcp_config', None), 'endpoint_mode', 'disabled') in {'active', 'read_only'}:
                auth_header = request.headers.get('authorization', '')
                if auth_header.lower().startswith('bearer ') and 8 <= len(auth_header) <= 512 and not app.state.rate_limiter.is_anon_limited(client_ip):
                    access_token = await run_in_threadpool(lookup_mcp_token, auth_header[7:])
                    if access_token is not None:
                        request.scope['_mcp_access_token'] = access_token
                        mcp_grant_id, uid = access_token.grant_id, access_token.subject
            decision = app.state.rate_limiter.check(request.method, request.url.path, client_ip=client_ip, user_id=uid,
                                                    mcp_grant_id=mcp_grant_id)
            if not decision.allowed:
                safe_route = request.url.path if len(request.url.path) <= 80 and request.url.path.count("/") <= 4 else "<rate_limited>"
                ip_tag = telemetry.user_hash(f"ip:{client_ip}", vault=vault) if client_ip else None
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "http.rate_limit", level="warning", code=decision.bucket,
                    db_path=db_path, request_id=req_id, user_id=uid, vault=vault,
                    route=safe_route, status_code=429,
                    meta={"method": request.method, "bucket": decision.bucket, "ip_hash": ip_tag},
                    persist=decision.should_persist_event,
                )
                msg = "Too many requests. Please slow down and try again shortly."
                if request.headers.get("accept") == "application/json":
                    resp = JSONResponse({"detail": msg}, status_code=429)
                else:
                    resp = HTMLResponse(msg, status_code=429)
                resp.headers["Retry-After"] = str(decision.retry_after)
                resp.headers["X-Request-Id"] = req_id
                return apply_security_headers(resp, request)
        length=request.headers.get('content-length','0')
        body_limit = (
            5 * 1024 * 1024 + 16000 if request.url.path == '/preferences/cv/upload'
            else 2 * 1024 * 1024 + 16000 if request.url.path == '/admin/telegram-bot/icon'
            else 256 * 1024 if request.url.path == '/mcp'
            else 128000
        )
        if request.method == "POST" and (not length.isascii() or not length.isdigit() or len(length)>10 or int(length) > body_limit):
            safe_oversized = request.url.path if request.url.path in {'/preferences/cv/upload', '/admin/telegram-bot/icon'} else '<oversized>'
            uid = request.state.user["id"] if request.state.user else None
            await run_in_threadpool(
                telemetry.emit,
                "web", "http.4xx", level="warning", db_path=db_path, request_id=req_id,
                user_id=uid, vault=vault, route=safe_oversized, status_code=413,
                meta={"method": "POST"}, persist=bool(uid),
            )
            resp = HTMLResponse("Request too large", status_code=413)
            resp.headers["X-Request-Id"] = req_id
            return apply_security_headers(resp, request)
        try:
            response = await call_next(request)
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            route_obj = request.scope.get("route")
            route_path = getattr(route_obj, "path", None) or "<unmatched>"
            if isinstance(exc, sqlite3.Error):
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "sqlite.error", level="error", db_path=db_path, request_id=req_id,
                    route=route_path, status_code=500, duration_ms=duration_ms, exc=exc,
                    meta={"method": request.method}, persist=False,
                )
            await run_in_threadpool(
                telemetry.emit,
                "web", "http.5xx", level="error", db_path=db_path, request_id=req_id,
                user_id=request.state.user["id"] if request.state.user else None, vault=vault,
                route=route_path, status_code=500, duration_ms=duration_ms, exc=exc,
                meta={"method": request.method},
            )
            raise
        else:
            duration_ms = int((time.monotonic() - started) * 1000)
            route_obj = request.scope.get("route")
            route_path = getattr(route_obj, "path", None) or ("<static>" if is_static else "<unmatched>")
            uid = request.state.user["id"] if request.state.user else None
            if response.status_code >= 500:
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "http.5xx", level="error", db_path=db_path, request_id=req_id, user_id=uid, vault=vault,
                    route=route_path, status_code=response.status_code, duration_ms=duration_ms, meta={"method": request.method},
                )
            elif response.status_code in {403, 413, 429}:
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "http.4xx", level="warning", db_path=db_path, request_id=req_id, user_id=uid, vault=vault,
                    route=route_path, status_code=response.status_code, duration_ms=duration_ms, meta={"method": request.method},
                    persist=bool(uid),
                )
            elif duration_ms >= 1500 and not is_static:
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "http.slow", level="warning", db_path=db_path, request_id=req_id, user_id=uid, vault=vault,
                    route=route_path, status_code=response.status_code, duration_ms=duration_ms, meta={"method": request.method},
                )
            elif request.method != "GET" and not is_static:
                await run_in_threadpool(
                    telemetry.emit,
                    "web", "http.request", level="info", db_path=db_path, request_id=req_id, user_id=uid, vault=vault,
                    route=route_path, status_code=response.status_code, duration_ms=duration_ms, meta={"method": request.method}, persist=False,
                )
        if response.status_code >= 400:
            response.headers["X-Request-Id"] = req_id
        cookie_written=any(k.lower()==b'set-cookie' and v.startswith(b'jr_session=') for k,v in response.raw_headers)
        if request.state.user and not cookie_written and not is_static and request.url.path!='/healthz' and not request.headers.get('x-job-radar-refresh') and not request.headers.get('x-job-radar-prefetch'):
            renewed=await run_in_threadpool(renew_session,token,request.state.force_rotation)
            if renewed and renewed['token']!=token:
                response.set_cookie('jr_session',renewed['token'],httponly=True,secure=secure_cookies,samesite='lax',max_age=renewed['max_age'])
        apply_security_headers(response, request)
        if (request.method in {"GET", "HEAD"} and request.url.path in FONT_PATHS
                and response.status_code in {200, 206, 304} and "set-cookie" not in response.headers):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            if response.status_code != 304:
                response.headers["Content-Type"] = "font/woff2"
        elif (request.method in {"GET", "HEAD"} and is_browser_icon
                and response.status_code == 404 and "set-cookie" not in response.headers):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    def render(request, name, **context):
        user=request.state.user
        workspace,active_run,active_run_status,deploy_draining={},None,None,False
        if user:
            with Store(db_path) as store:
                workspace=dict(store.db.execute('SELECT * FROM workspace_state WHERE user_id=?',(user['id'],)).fetchone() or {})
                row=store.db.execute("SELECT id,status FROM app_runs WHERE user_id=? AND status IN ('queued','running','cancel_requested') ORDER BY created_at DESC LIMIT 1",(user['id'],)).fetchone()
                active_run=row['id'] if row else None
                active_run_status=row['status'] if row else None
                deploy_draining=maintenance.is_draining(store)
        path=request.url.path
        confirm_return='/connections?section='+('telegram' if '/telegram' in path else 'schedule' if path.endswith('/schedule') else 'ai' if path.endswith('/ai') else 'keys') if path.startswith('/connections') else '/account' if path.startswith('/account') else '/companies/'+path.split('/')[2] if re.match(r'/companies/[0-9]+',path) else destination(path)
        if path.startswith('/admin'):
            default_view = 'telegram' if path.startswith('/admin/telegram-bot') else 'mcp' if path.startswith('/admin/mcp') else 'health' if path.startswith('/admin/maintenance/') else 'operations' if path.startswith('/admin/operations/') else 'pending'
            confirm_return='/admin?view='+request.query_params.get('view',default_view)
            confirm_return=destination(confirm_return,'/admin')
        active='evaluation_ai' if name=='evaluation.html' and context.get('section')=='ai' else 'runs' if name=='run_detail.html' else 'detail' if name=='assessment.html' else name.split('.')[0]
        origin=list_destination(context.get('back_to'), '')
        if name=='detail.html':
            if origin.startswith(('/matches','/tracking','/applications')):
                active='matches' if origin.startswith('/matches') else 'tracking'
            elif origin.startswith('/position-notes'): active='position_notes'
            elif origin.startswith('/companies'): active='companies'
        notice={}
        query=request.query_params
        if query.get('notice')=='status' and query.get('job','').isdigit() and query.get('before_state') in JOB_STATES and query.get('after_state') in JOB_STATES:
            notice={'job':int(query['job']),'before':query['before_state'],'after':query['after_state'],'return_to':destination(request.url.path) if request.url.path!='/' else inbox_url(request.url.query),
                    'application_revision':query.get('application_revision') if query.get('application_revision','').isdigit() else None}
        remote_mcp_active = bool(mcp_eligible and getattr(getattr(app.state, 'mcp_config', None), 'endpoint_mode', 'disabled') != 'disabled')
        return templates.TemplateResponse(request=request, name=name, context={"user": user, "csrf": user["csrf"] if user else request.cookies.get("jr_login_csrf", ""), "active": active, "public_origin": public_origin or str(request.base_url).rstrip("/"), "remote_mcp": remote_mcp_active,
            'recent_auth_needed':bool(user and time.time()-(user.get('authenticated_at') or 0)>sessions.RECENT_AUTH),'reauth_prompt':bool(getattr(request.state,'reauth_prompt',False)),'workspace_state':workspace,'active_run':active_run,'active_run_status':active_run_status,'deploy_draining':deploy_draining,
            'google_enabled':bool(google_config),'google_reauth':bool(user and not user.get('password_enabled',1)),'google_confirm_available':bool(google_config and user and user.get('google_linked')),'confirm_return':confirm_return,
            'notice':notice,'errors':getattr(request.state,'errors',{}),'draft':getattr(request.state,'safe_form',{}),**context})

    def session_response(request,store,user_id,trusted=False,next_url='/'):
        target=destination(next_url)
        first_signin=sessions.claim_first_signin(store,user_id)
        if first_signin and target=='/overview':
            settings=store.settings(user_id)
            if settings.cv_context is None and not store.search_initialized(user_id):
                target='/how-it-works'
        token=sessions.issue(store,user_id,trusted,request.headers.get('user-agent','Browser'))
        response=RedirectResponse(target,303)
        response.set_cookie('jr_session',token,httponly=True,secure=secure_cookies,samesite='lax',max_age=sessions.TRUSTED_IDLE if trusted else None)
        response.delete_cookie('jr_login_csrf')
        return response

    def auth(request, admin=False):
        user = request.state.user
        if not user:
            raise HTTPException(401, "Sign in to continue")
        if admin and not user["is_admin"]:
            raise HTTPException(403, "Administrator access required")
        return user

    async def form(request, authenticated=True, *, uploads=False):
        if request.url.path.startswith('/preferences/') and request.url.path not in {*PREFERENCE_PATHS, '/preferences/cv/upload', '/preferences/cv/remove'}:
            raise HTTPException(404, 'Preferences section not found')
        from job_radar.web.requests import read_form
        data = await read_form(request, uploads=uploads)
        if authenticated:
            expected = auth(request)["csrf"]
        else:
            expected = request.cookies.get("jr_login_csrf", "")
        origin = request.headers.get("origin")
        if origin and origin != (public_origin or str(request.base_url).rstrip("/")):
            raise HTTPException(403, "Origin check failed")
        if not expected or not secrets.compare_digest(str(data.get("csrf", "")), expected):
            raise HTTPException(403, "Form expired. Reload the page and try again.")
        request.state.safe_form={k:str(v) for k,v in data.items() if k not in {'csrf','token','password','password_confirmation','current','current_password','invite_token','cv_file','icon_file'}}
        return data

    from job_radar.web.requests import Forms
    forms = Forms(form)

    def recent_auth(request,data):
        user=auth(request)
        if time.time()-(user.get('authenticated_at') or 0)<=sessions.RECENT_AUTH:
            return
        if not user.get('password_enabled',1):
            raise HTTPException(428,'Confirm with Google before saving this security change. Return here and submit it again after confirmation.')
        if not data.get('current_password'):
            raise HTTPException(428,'Confirm your current password to save this security change.')
        with Store(db_path) as store:
            key=digest('confirm:'+user['id'])
            attempt=store.db.execute('SELECT * FROM login_attempts WHERE key=?',(key,)).fetchone()
            stamp=time.time()
            if attempt and attempt['reset_at']>stamp and attempt['failures']>=5:
                raise HTTPException(429,'Too many confirmation attempts. Try again in 15 minutes.')
            row=store.db.execute('SELECT password_hash,active FROM users WHERE id=?',(user['id'],)).fetchone()
            if not row or not row['active'] or not password_matches(row['password_hash'],str(data.get('current_password',''))):
                with store.transaction():
                    store.db.execute('INSERT INTO login_attempts VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET failures=CASE WHEN reset_at<? THEN 1 ELSE failures+1 END,reset_at=CASE WHEN reset_at<? THEN excluded.reset_at ELSE reset_at END',(key,stamp+900,stamp,stamp))
                raise HTTPException(400,'Current password was not accepted')
            with store.transaction():
                store.db.execute('UPDATE session_devices SET authenticated_at=? WHERE id=? AND user_id=?',(stamp,user['session_id'],user['id']))
                store.db.execute('DELETE FROM login_attempts WHERE key=?',(key,))
        request.state.user['authenticated_at']=stamp
        request.state.force_rotation=True

    async def redisplay(request,errors,status=400):
        request.state.errors=errors
        request.state.reauth_prompt=(status==428)
        path=request.url.path
        if request.method=='POST' and request.state.user:
            draft=getattr(request.state,'safe_form',{})
            if path in {'/schedule','/connections/schedule'}:
                response=await schedule_page(request)
            elif path=='/budget' or (path=='/connections/ai' and any(k in draft for k in ('run_budget','monthly_budget')) and not any(k in draft for k in ('screening','ai_model','screening_model','ai_effort','summaries','reject_threshold'))):
                response=await budget_page(request)
            elif path.startswith('/evaluation') or path in {'/connections/ai','/connections/queue'}:
                response=await evaluation_page(request)
            elif path.startswith('/connections'):
                response=await connections(request)
            elif path in PREFERENCE_PATHS:
                response=await preferences(request)
            elif path.startswith('/criteria/'):
                response=await criteria_page(request)
            elif path.startswith('/admin/'):
                response=await admin_page(request)
            elif path.startswith('/account/') or path=='/auth/google/start':
                response=await account(request)
            elif re.fullmatch(r'/companies/[0-9]+/notes(?:/[0-9]+)?',path):
                response=await company_detail(request,int(path.split('/')[2]))
            else:
                response=await run_in_threadpool(render,request,'error.html',error=' '.join(errors.values()),code=status)
            response.status_code=status
            return response
        response=await run_in_threadpool(render,request,'error.html',error=' '.join(errors.values()),code=status)
        response.status_code=status
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if exc.status_code == 401:
            next_url = login_destination(request.url.path + ("?" + request.url.query if request.url.query else ""))
            if request.method == "GET" and next_url != "/":
                return RedirectResponse("/login?" + urlencode({"next": next_url}), status_code=303)
            return RedirectResponse("/login", status_code=303)
        if exc.status_code in {400,428,429} and request.url.path=='/login':
            response=await run_in_threadpool(render,request,'login.html',email=getattr(request.state,'safe_form',{}).get('email',''),destination=destination(getattr(request.state,'safe_form',{}).get('next')),errors={'form':exc.detail})
            response.status_code=exc.status_code
            return response
        if exc.status_code in {400,428,429}:
            return await redisplay(request,{'form':str(exc.detail)},exc.status_code)
        if exc.status_code==409 and request.url.path.startswith('/admin/operations/'):
            return await redisplay(request,{'form':str(exc.detail)},409)
        response=await run_in_threadpool(render,request,'error.html',error=exc.detail,code=exc.status_code)
        response.status_code=exc.status_code
        return response

    @app.exception_handler(ValidationError)
    async def invalid(request, exc):
        errors={}
        safe_messages={'Maximum salary must be at least the minimum','Fresh window must not exceed the automatic age limit','Choose a supported Claude model','Labels need distinct options','Invalid label option'}
        for error in exc.errors(include_input=False,include_url=False):
            field='.'.join(str(part) for part in error['loc']) or 'form'
            reason=error.get('msg','Check this value.')
            if error['type']=='value_error':
                reason=str(error.get('ctx',{}).get('error',''))
                if reason not in safe_messages:
                    reason='Check this value and its allowed range.'
            errors[field]=reason
        return await redisplay(request,errors)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        allowed = {"An active run is already queued for your account", "Invalid credential", "Credential could not be unlocked", "Enter a valid email", "Enter a valid email address", "Use a password of 12–256 characters", "An account already exists for this email", "Describe your experience and skills.", "Describe the roles or work you want next."}
        message = str(exc) if str(exc) in allowed else "Check the submitted values and allowed ranges, then try again."
        return await redisplay(request,{'form':message})

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        return HTMLResponse("Invalid request", status_code=400)

    @app.exception_handler(Exception)
    async def server_error(request, exc):
        req_id = getattr(request.state, "request_id", None) or secrets.token_hex(6)
        try:
            response = await run_in_threadpool(
                render, request, "error.html",
                error="An unexpected server error occurred. Please try again later.",
                code=500, request_id=req_id,
            )
            response.status_code = 500
        except Exception:
            response = HTMLResponse(f"Internal server error (reference: {req_id})", status_code=500)
        response.headers["X-Request-Id"] = req_id
        return apply_security_headers(response, request)

    @app.post('/navigation/context')
    def navigation_context(request: Request, data=Depends(forms.authenticated)):
        user = auth(request)
        target = destination(str(data.get('destination', '')), '')
        if not target:
            raise HTTPException(400, 'Invalid destination')
        if target == '/' or target.startswith('/?'):
            query = inbox_url(target.partition('?')[2].partition('#')[0]).partition('?')[2]
            sort_value = dict(parse_qsl(query)).get('sort')
            with Store(db_path) as store, store.transaction():
                if sort_value:
                    store.db.execute(
                        'INSERT INTO workspace_state (user_id,inbox_query,inbox_sort) VALUES (?,?,?) '
                        'ON CONFLICT(user_id) DO UPDATE SET inbox_query=excluded.inbox_query,inbox_sort=excluded.inbox_sort',
                        (user['id'], query, sort_value[:40]),
                    )
                else:
                    store.db.execute('INSERT INTO workspace_state (user_id,inbox_query) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET inbox_query=excluded.inbox_query', (user['id'], query))
        return JSONResponse({'owner': user['id'], 'ui': templates.env.globals['ui_version']})

    @read_page("/healthz")
    def health():
        with Store(db_path) as store:
            store.db.execute("SELECT 1").fetchone()
        return {"status": "ok"}

    for icon_path in sorted(BROWSER_ICON_PATHS):
        @app.api_route(icon_path, methods=["GET", "HEAD"], include_in_schema=False)
        async def _missing_browser_icon():
            return Response(status_code=404)







    from job_radar.web.login_routes import install as install_login_routes
    install_login_routes(app, auth, db_path, forms, read_page, render, secure_cookies, session_response, vault)
    from job_radar.web.opportunity_routes import install as install_opportunity_routes
    detail, company_detail = install_opportunity_routes(app, auth, db_path, forms, read_page, render, workspace_inbox)
    from job_radar.web.preference_routes import install as install_preference_routes
    preferences, setup_page, criteria_page = install_preference_routes(app, auth, db_path, form, forms, public_origin, read_page, render, templates, vault)
    from job_radar.web.connection_routes import install as install_connection_routes
    connections, schedule_page, evaluation_page, budget_page = install_connection_routes(app, auth, db_path, forms, read_page, recent_auth, render, vault)
    from job_radar.web.run_routes import install as install_run_routes
    install_run_routes(app, auth, db_path, forms, read_page, render)
    from job_radar.web.account_routes import install as install_account_routes
    account = install_account_routes(app, auth, db_path, forms, read_page, recent_auth, render)
    from job_radar.web.export_routes import install as install_exports
    install_exports(auth, db_path, read_page, render, workspace_inbox)

    from job_radar.web.workspace_routes import install as install_workspace
    install_workspace(app,forms,db_path,vault,render,auth,recent_auth,read_page)
    from job_radar.web.application_routes import install as install_applications
    install_applications(app,db_path,render,form,auth,read_page)
    from job_radar.web.auth_routes import install
    admin_page=install(app,forms,db_path,vault,google_config,render,auth,recent_auth,session_response,read_page)
    from job_radar.web.admin_telegram_routes import install as install_admin_telegram
    install_admin_telegram(app,auth,db_path,forms,recent_auth,vault)
    from job_radar.web.mcp_oauth_routes import install as install_mcp_oauth
    install_mcp_oauth(app, auth, db_path, forms, read_page, recent_auth, render, vault, public_origin, eligible=mcp_eligible)
    return app
