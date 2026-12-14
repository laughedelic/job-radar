import json
import re
import secrets
import sqlite3
import time
from pathlib import Path

import httpx
import asyncio
import pytest
from fastapi.testclient import TestClient

from job_radar.platform import bot, sessions
from job_radar.platform import connections
from job_radar.platform.security import Vault, digest
from job_radar.platform.store import Store
from job_radar.platform.models import Settings
from job_radar.storage import repository
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in, PASSWORD
from anthropic_fakes import API_KEY, error
import httpx2

FAKE_BOT='123456:'+('a'*35)


def test_quick_status_preserves_notes_ratings_filters_and_supports_guarded_undo(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        client.post('/jobs/1',data={'csrf':csrf,'state':'new','notes':'Keep this note','labels':'my-label','override_technical_fit':'0'})
        client.get('/?q=backend&sort=newest&view=all')
        assert client.post('/navigation/context',data={'csrf':csrf,'destination':'/?q=backend&sort=newest&view=all'}).status_code==200
        response=client.post('/jobs/1/state',data={'csrf':csrf,'state':'ignore','expected':'new','return_to':'/?q=backend&sort=newest&view=all'})
        assert response.status_code==200 and 'Undo' in response.text and 'Status updated: Ignored.' in response.text
        assert 'class="job-card"' in response.text and 'data-effective-state="ignore"' in response.text and '>Ignored</span>' in response.text
        assert client.get('/jobs/1').text.find('href="/?q=backend&amp;sort=newest&amp;view=all"')!=-1
        assert client.post('/jobs/1/state',data={'csrf':csrf,'state':'applied','expected':'new'}).status_code==409
        assert client.post('/jobs/1/state',data={'state':'applied','expected':'ignore'}).status_code==403
        response=client.post('/jobs/1/state',data={'csrf':csrf,'state':'new','expected':'ignore','return_to':'/?q=backend&sort=newest&view=all','user_id':bob})
        assert response.status_code==200
        data=client.get('/export').json()[0]
        assert data['state']=='new' and data['notes']=='Keep this note' and data['overrides']['technical_fit']==0
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            assert not store.db.execute('SELECT 1 FROM user_jobs WHERE user_id=?',(bob,)).fetchone()


def test_safe_inline_validation_and_section_saves_preserve_other_settings(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        response=client.post('/preferences/compensation',data={'csrf':csrf,'currency':'USD','salary_min':'-1'})
        assert response.status_code==400 and 'greater than or equal to 0' in response.text
        assert 'value="USD"' in response.text and 'value="-1"' in response.text
        assert 'name="salary_min"' in response.text
        with Store(db) as store:
            before=store.settings(alice)
        response=client.post('/preferences/search',data={'csrf':csrf,'queue_fresh_days':'7','queue_max_age_days':'90'})
        assert response.status_code==200
        response=client.post('/connections/queue',data={'csrf':csrf,'queue_backlog_percent':'30'})
        assert response.status_code==200
        with Store(db) as store:
            after=store.settings(alice)
            assert after.queue_max_age_days==90
            assert after.model_dump(exclude={'queue_fresh_days','queue_max_age_days','queue_backlog_percent'})==before.model_dump(exclude={'queue_fresh_days','queue_max_age_days','queue_backlog_percent'})
        response=client.post('/preferences/search',data={'csrf':csrf,'queue_fresh_days':'90','queue_max_age_days':'7'})
        assert response.status_code==400 and 'Fresh window must not exceed' in response.text and 'value="90"' in response.text


def test_explicit_key_checks_make_metadata_requests_only_and_discard_upstream_text(platform):
    db,key,alice,_=platform
    app=create_app(db,key)
    calls=[]
    def transport(request):
        calls.append((request.method,request.url.host,request.url.path))
        return httpx2.Response(200,json={'data':[{'type':'model','id':'claude-sonnet-5-5','display_name':'upstream-key-label-must-not-appear','created_at':'2026-01-01T00:00:00Z'}],
                                         'has_more':False,'first_id':None,'last_id':None})
    app.state.anthropic_transport=httpx2.MockTransport(transport)
    with TestClient(app) as client:
        csrf=sign_in(client)
        client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':API_KEY})
        assert not calls
        assert 'Saved · not verified' in client.get('/connections').text
        response=client.post('/connections/check/anthropic',data={'csrf':csrf})
        assert response.status_code==200 and 'Key checked' in response.text
        assert 'upstream-key-label-must-not-appear' not in response.text
        assert calls==[('GET','api.anthropic.com','/v1/models')]
        client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':''})
        assert 'Key checked' in client.get('/connections').text
        app.state.anthropic_transport=httpx2.MockTransport(lambda r:error(401,'authentication_error'))
        response=client.post('/connections/check/anthropic',data={'csrf':csrf})
        assert 'Key not accepted' in response.text and 'private-provider-error-text' not in response.text
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.parametrize('digest_enabled',[False,True])
def test_telegram_private_link_is_hashed_single_use_and_creates_no_run(platform,digest_enabled):
    db,key,alice,bob=platform
    with Store(db) as store:
        settings=store.settings(alice);settings.telegram_enabled=digest_enabled;store.save_settings(alice,settings)
    app=create_app(db,key)
    app.state.connection_transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'ok':True,'result':{'id':123456,'is_bot':True,'username':'ReviewBot'}}))
    with TestClient(app) as client:
        csrf=sign_in(client)
        saved=client.post('/connections/credentials/telegram',data={'csrf':csrf,'token':FAKE_BOT})
        assert saved.status_code==200 and 'https://t.me/ReviewBot?start=' in saved.text
        response=client.post('/connections/telegram/link',data={'csrf':csrf})
        assert response.status_code==200
        code=re.search(r'https://t.me/ReviewBot\?start=([A-Za-z0-9_-]+)',response.text)[1]
        assert FAKE_BOT not in response.text
    clock=time.time()
    incoming={'update_id':1,'message':{'date':int(clock),'from':{'id':123,'is_bot':False},'chat':{'id':123,'type':'private'},'text':'/start '+code,'entities':[{'type':'bot_command','offset':0,'length':6}]}}
    with Store(db) as store:
        row=store.db.execute('SELECT * FROM telegram_links').fetchone()
        assert row['code_hash']==digest(code) and code not in json.dumps(dict(row))
        accounts=bot.enabled_accounts(store,app.state.vault)
        assert len(accounts)==1 and accounts[0]['controller_id']==''
        bot.synchronize(store,accounts,clock)
        bot.accept_update(store,app.state.vault,digest(FAKE_BOT),incoming,'https://jobs.example.test',clock)
        settings=store.settings(alice)
        assert settings.telegram_chat=='123' and settings.telegram_command_user=='123' and settings.telegram_commands_enabled
        assert settings.telegram_enabled is True
        assert not store.settings(bob).telegram_chat
        assert not store.db.execute('SELECT 1 FROM telegram_links').fetchone()
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert store.db.execute('SELECT count(*) FROM telegram_command_updates').fetchone()[0]==1
        incoming['update_id']=2
        bot.accept_update(store,app.state.vault,digest(FAKE_BOT),incoming,'https://jobs.example.test',clock)
        assert store.db.execute('SELECT count(*) FROM telegram_command_updates').fetchone()[0]==1


def test_invitation_finishes_signup_and_bootstrap_is_single_use(tmp_path):
    db,key=tmp_path/'fresh.db',tmp_path/'master.key'
    with Store(db) as store:
        first=store.bootstrap_invite('first@example.test')
        token=store.bootstrap_invite('owner@example.test')
    with TestClient(create_app(db,key)) as client:
        assert client.get('/join/'+first).status_code==404
        page=client.get('/join/'+token)
        csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
        response=client.post('/join/'+token,data={'csrf':csrf,'password':PASSWORD,'remember':'on'})
        assert response.status_code==200 and response.url.path=='/how-it-works'
        assert 'How it works.' in response.text and client.cookies.get('jr_session')
        assert 'Go to Overview' in response.text
        from job_radar.platform import cv
        from test_cv_profiles import docx_bytes, CV_TEXT
        with Store(db) as store:
            owner=store.session(client.cookies['jr_session'])
            cv.replace(store,Vault(key),owner['id'],'none','cv.docx',docx_bytes(),CV_TEXT)
        assert client.get('/join/'+token).status_code==404
        csrf=re.search(r'name="csrf" value="([^"]+)"',response.text)[1]
        assert client.post('/setup',data={'csrf':csrf}).status_code==405
        response=client.post('/preferences/target-role',data={'csrf':csrf,'profile_version':'2','target_roles':'Hands-on platform ownership.'})
        assert response.status_code==200 and response.url.path=='/preferences/target-role'
        with Store(db) as store:
            user=store.session(client.cookies['jr_session'])
            assert user['is_admin'] and user['email']=='owner@example.test'
            assert store.db.execute('SELECT setup_complete FROM workspace_state').fetchone()[0]==1
            assert not store.secret_status(user['id'])


def test_web_run_goes_directly_to_one_active_run(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        response=client.post('/runs',data={'csrf':csrf,'mode':'evaluate'},follow_redirects=False)
        assert response.headers['location']=='/overview'
        duplicate=client.post('/runs',data={'csrf':csrf,'mode':'pipeline','return_to':'/runs'},follow_redirects=False)
        assert duplicate.headers['location']=='/runs'
        # Unsafe return_to falls back safely to /overview.
        unsafe=client.post('/runs',data={'csrf':csrf,'mode':'pipeline','return_to':'https://evil.example/'},follow_redirects=False)
        assert unsafe.headers['location']=='/overview'
        with Store(db) as store:
            assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0]==1




@pytest.mark.parametrize('body,headers',[
    (b'not json',{}),
    (b'{"data":{},"data":{}}',{}),
    (b'{"data":{"number":NaN}}',{}),
    (b'{"data":{"number":1e999}}',{}),
    ((b'{"data":'+b'['*65+b'0'+b']'*65+b'}'),{}),
    (b'x'*65537,{}),
    (b'{}',{'Content-Encoding':'br'}),
])
def test_metadata_checks_tolerate_malformed_bounded_responses_without_retry(body,headers):
    calls=[]
    def respond(request):
        calls.append(request)
        return httpx2.Response(200,content=body,headers=headers|{'Content-Type':'application/json'})
    result=asyncio.run(connections.check('anthropic',API_KEY,httpx2.MockTransport(respond)))
    assert result=={'status':'unavailable'} and len(calls)==1


@pytest.mark.parametrize('failure',['expired','wrong_nonce','changed_token','inactive','negative_sender','group','forwarded','collision'])
def test_private_telegram_link_rejects_invalid_or_ambiguous_claims(platform,failure):
    db,key,alice,bob=platform
    vault=Vault(key)
    code=secrets.token_urlsafe(32)
    clock=time.time()
    with Store(db) as store:
        store.save_secret(alice,'telegram',FAKE_BOT,vault)
        with store.db:
            store.db.execute('INSERT INTO telegram_links (user_id,bot_key,code_hash,created_at,expires_at) VALUES (?,?,?,?,?)',(alice,digest(FAKE_BOT),digest(code),clock-1,clock+600))
            store.db.execute('INSERT INTO telegram_bot_state (bot_key) VALUES (?)',(digest(FAKE_BOT),))
            if failure=='expired':store.db.execute('UPDATE telegram_links SET expires_at=?',(clock-1,))
            if failure=='inactive':store.db.execute('UPDATE users SET active=0 WHERE id=?',(alice,))
        if failure=='collision':
            settings=store.settings(bob)
            settings.telegram_commands_enabled=True;settings.telegram_chat='123'
            store.save_settings(bob,settings)
            store.save_secret(bob,'telegram',FAKE_BOT,vault)
        if failure=='changed_token':store.save_secret(alice,'telegram','another-current-token',vault)
        sender=-123 if failure=='negative_sender' else 123
        incoming={'update_id':1,'message':{'date':int(clock),'from':{'id':sender,'is_bot':False},'chat':{'id':sender,'type':'private'},'text':'/start '+('x'*43 if failure=='wrong_nonce' else code),'entities':[{'type':'bot_command','offset':0,'length':6}]}}
        if failure=='group':incoming['message']['chat']={'id':-99,'type':'group'}
        if failure=='forwarded':incoming['message']['forward_origin']={}
        bot.accept_update(store,vault,digest(FAKE_BOT),incoming,'https://jobs.example.test',clock)
        assert not store.settings(alice).telegram_commands_enabled
        assert not store.db.execute('SELECT 1 FROM telegram_command_updates').fetchone()
        assert store.db.execute('SELECT 1 FROM telegram_links').fetchone()
        assert store.db.execute('SELECT next_update FROM telegram_bot_state').fetchone()[0]==2


def test_telegram_link_rolls_back_binding_and_nonce_if_reply_intent_cannot_persist(platform):
    db,key,alice,_=platform
    vault=Vault(key)
    code=secrets.token_urlsafe(32);clock=time.time()
    with Store(db) as store:
        store.save_secret(alice,'telegram',FAKE_BOT,vault)
        with store.db:
            store.db.execute('INSERT INTO telegram_links (user_id,bot_key,code_hash,created_at,expires_at) VALUES (?,?,?,?,?)',(alice,digest(FAKE_BOT),digest(code),clock-1,clock+600))
            store.db.execute('INSERT INTO telegram_bot_state (bot_key) VALUES (?)',(digest(FAKE_BOT),))
            store.db.execute("CREATE TRIGGER fail_link_reply BEFORE INSERT ON telegram_command_updates BEGIN SELECT RAISE(ABORT,'synthetic disk error'); END")
        incoming={'update_id':1,'message':{'date':int(clock),'from':{'id':123,'is_bot':False},'chat':{'id':123,'type':'private'},'text':'/start '+code,'entities':[{'type':'bot_command','offset':0,'length':6}]}}
        with pytest.raises(sqlite3.IntegrityError):bot.accept_update(store,vault,digest(FAKE_BOT),incoming,'https://jobs.example.test',clock)
        assert not store.settings(alice).telegram_commands_enabled
        assert store.db.execute('SELECT 1 FROM telegram_links').fetchone()
        assert store.db.execute('SELECT next_update FROM telegram_bot_state').fetchone()[0]==0


def test_unedited_telegram_destination_survives_preference_save_from_an_older_page(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store:
            settings=store.settings(alice)
            settings.telegram_chat='123';settings.telegram_command_user='123';settings.telegram_commands_enabled=True
            store.save_settings(alice,settings)
        response=client.post('/connections/telegram',data={'csrf':csrf,'telegram_chat':'','telegram_command_user':'','telegram_commands_enabled':'on','notification_min':'8'})
        assert response.status_code==200
        with Store(db) as store:
            assert store.settings(alice).telegram_chat=='123'


@pytest.mark.parametrize('error,text',[('webhook_active','An existing webhook prevents polling'),('polling_conflict','Another listener is using this bot')])
def test_pending_link_reports_listener_errors_and_can_be_cancelled(platform,error,text):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store:
            store.save_secret(alice,'telegram',FAKE_BOT,client.app.state.vault)
            with store.db:
                store.db.execute('INSERT INTO telegram_links (user_id,bot_key,code_hash,created_at,expires_at) VALUES (?,?,?,?,?)',(alice,digest(FAKE_BOT),digest('synthetic-nonce'),time.time(),time.time()+600))
                store.db.execute('INSERT INTO telegram_bot_state (bot_key,error) VALUES (?,?)',(digest(FAKE_BOT),error))
        assert text in client.get('/connections?section=telegram').text
        assert client.post('/connections/telegram/link/cancel',data={'csrf':csrf}).status_code==200
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM telegram_links').fetchone()
            assert not store.settings(alice).telegram_commands_enabled


def test_metadata_check_has_total_deadline_and_closes_slow_stream(monkeypatch):
    closed=[]
    class SlowStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'{'
            await asyncio.sleep(1)
            yield b'}'
        async def aclose(self):
            closed.append(True)
    monkeypatch.setattr(connections,'TOTAL_TIMEOUT',.01)
    result=asyncio.run(connections.check('anthropic',API_KEY,httpx2.MockTransport(lambda request:httpx2.Response(200,stream=SlowStream()))))
    assert result=={'status':'unavailable'} and closed==[True]


def test_status_notice_preserves_fragment_and_valid_local_return(platform):
    db,key,*_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        response=client.post('/jobs/1/state',data={'csrf':csrf,'state':'applied','expected':'new','return_to':'/jobs/1#marks'},follow_redirects=False)
        assert response.headers['location'].endswith('after_state=applied#marks')
        assert 'Status updated: Applied.' in client.get(response.headers['location']).text


def test_bootstrap_cli_writes_private_file_and_never_overwrites_or_prints_link(tmp_path,capsys):
    from job_radar.cli import main
    db,output=tmp_path/'fresh.db',tmp_path/'private-setup.txt'
    args=['--db',str(db),'bootstrap-admin','owner@example.test','--origin','https://jobs.example.test','--output',str(output)]
    assert main(args)==0
    text=output.read_text()
    assert output.stat().st_mode&0o777==0o600
    link=text.splitlines()[-1]
    assert link.startswith('https://jobs.example.test/join/')
    assert link not in capsys.readouterr().out
    assert main(args)==1 and output.read_text()==text
    with Store(db) as store:
        assert store.db.execute('SELECT count(*) FROM bootstrap_invitations').fetchone()[0]==1
        assert store.db.execute('SELECT token_hash FROM bootstrap_invitations').fetchone()[0]==digest(link.rsplit('/',1)[1])


def test_criterion_auto_ids_do_not_reorder_or_reset_existing_weights(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store:
            settings=store.settings(alice)
            settings.criteria[0].weight=3
            store.save_settings(alice,settings)
            old_ids=[c.id for c in settings.criteria]
            criterion=settings.criteria[0].model_dump()
        criterion.update(csrf=csrf,enabled='on',options=', '.join(criterion['options']))
        criterion.pop('weight')
        assert client.post('/criteria/'+old_ids[0],data=criterion).status_code==200
        for _ in range(2):
            assert client.post('/criteria/new',data={'csrf':csrf,'name':'Learning opportunities','kind':'rating','instructions':'Assess the learning opportunities in this role.','enabled':'on'}).status_code==200
        with Store(db) as store:
            criteria=store.settings(alice).criteria
            assert [c.id for c in criteria[:len(old_ids)]]==old_ids and criteria[0].weight==3
            added=criteria[-2:]
            assert len({c.id for c in added})==2
            assert all(c.id.startswith('custom_') and len(c.id)<=40 for c in added)
            assert [c.name for c in added]==['Learning opportunities','Learning opportunities']


def test_inbox_sort_splits_postings_and_evaluations_and_remembers_last_choice(platform):
    db, key, alice, _ = platform
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import save_evaluation
    with Store(db) as store, store.transaction():
        settings = store.settings(alice)
        # Job 1 is an older posting (20 days ago) evaluated most recently.
        store.db.execute("UPDATE jobs SET title='Older Posting New Eval', posted_at='2026-11-01T10:00:00Z', first_seen_at='2026-11-01T10:00:00Z' WHERE id=1")
        base_job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        base_job.pop('id')
        for slug, title, stamp, chash in [
            ('slug-2', 'Newer Posting Old Eval', '2026-11-21T10:00:00Z', 'hash-2'),
            ('slug-3', 'Newest Posting Pending', '2026-11-22T10:00:00Z', 'hash-3'),
        ]:
            clone = base_job | {'source_job_id': slug, 'public_slug': slug, 'title': title,
                                'posted_at': stamp, 'first_seen_at': stamp, 'last_seen_at': stamp,
                                'last_updated_at': stamp, 'content_hash': chash}
            cols = ','.join(clone)
            store.db.execute(f"INSERT INTO jobs ({cols}) VALUES ({','.join('?' for _ in clone)})", tuple(clone.values()))
        store.db.execute("INSERT OR IGNORE INTO user_jobs (user_id,job_id,state,updated_at) VALUES (?,3,'new','2026-11-22T10:00:00Z')", (alice,))
        j1 = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        j2 = dict(store.db.execute('SELECT * FROM jobs WHERE id=2').fetchone())
        eval_obj = Assessment(findings=[Finding(criterion_id='technical_fit', value=8, confidence=0.9, evidence=['p1'])], position_summary='Backend role', stage='complete')
        save_evaluation(store, alice, j2, evaluation_key(j2, settings), eval_obj, settings)
        store.db.execute("UPDATE evaluations SET created_at='2026-11-20T09:00:00Z' WHERE user_id=? AND job_id=2", (alice,))
        save_evaluation(store, alice, j1, evaluation_key(j1, settings), eval_obj, settings)
        store.db.execute("UPDATE evaluations SET created_at='2026-11-22T18:00:00Z' WHERE user_id=? AND job_id=1", (alice,))

    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        page = client.get('/?view=all&sort=newest')
        assert 'Newest postings first' in page.text and 'Newest evaluations first' in page.text
        pos = lambda html, title: html.index(title)
        # Newest postings first: Job 3 -> Job 2 -> Job 1.
        assert pos(page.text, 'Newest Posting Pending') < pos(page.text, 'Newer Posting Old Eval') < pos(page.text, 'Older Posting New Eval')
        # Newest evaluations first: Job 1 (Nov 22) -> Job 2 (Nov 20) -> Job 3 (unevaluated).
        eval_page = client.get('/?view=all&sort=newest_evaluations')
        assert pos(eval_page.text, 'Older Posting New Eval') < pos(eval_page.text, 'Newer Posting Old Eval') < pos(eval_page.text, 'Newest Posting Pending')
        # Persist sort via /navigation/context; navigating to a view without ?sort= still remembers it.
        assert client.post('/navigation/context', data={'csrf': csrf, 'destination': '/?view=all&sort=newest_evaluations'}).status_code == 200
        assert client.post('/navigation/context', data={'csrf': csrf, 'destination': '/?view=all'}).status_code == 200
        reopened = client.get('/?view=all')
        assert 'value="newest_evaluations" selected' in reopened.text
        assert pos(reopened.text, 'Older Posting New Eval') < pos(reopened.text, 'Newer Posting Old Eval') < pos(reopened.text, 'Newest Posting Pending')


def test_age_basis_source_window_and_collection_sweep_from_the_dashboard(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        page=client.get('/preferences/search').text
        assert 'name="queue_age_basis"' in page and 'name="source_window_days"' in page
        response=client.post('/preferences/search',data={'csrf':csrf,'queue_fresh_days':'14','queue_max_age_days':'60',
                                                          'queue_age_basis':'discovered','source_window_days':'365'})
        assert response.status_code==200
        with Store(db) as store:
            saved=store.settings(alice)
            assert saved.queue_age_basis=='discovered' and saved.source_window_days==365 and not saved.collection_sweep
        assert client.post('/preferences/search',data={'csrf':csrf,'queue_age_basis':'updated'}).status_code==400
        assert 'id="collection-sweep"' in client.get('/evaluation').text and 'window (365 days)' in client.get('/evaluation').text
        assert client.post('/runs',data={'csrf':csrf,'mode':'evaluate','sweep':'on'}).status_code==400
        client.post('/runs',data={'csrf':csrf,'mode':'collect','sweep':'on'})
        with Store(db) as store:
            run=store.db.execute("SELECT mode,settings_json FROM app_runs WHERE user_id=? ORDER BY created_at DESC LIMIT 1",(alice,)).fetchone()
            assert run['mode']=='collect' and Settings.model_validate_json(run['settings_json']).collection_sweep
