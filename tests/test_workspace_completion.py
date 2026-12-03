from settings_helpers import saved_searches
from settings_helpers import configured as settings_for
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from fastapi.testclient import TestClient

from job_radar.api.client import FreehireClient
from job_radar.platform import account_deletion, applications, discovery, history, mail, password_recovery, scheduling, sessions
from job_radar.platform.evaluation import evaluation_key, rule_assessment, screening_key
from job_radar.platform.models import Settings
from job_radar.platform.queue import plan_queue
from job_radar.platform.security import Vault, password_hash, password_matches
from job_radar.platform.inbox import inbox
from job_radar.platform.store import Store
from job_radar.storage.repository import now
from job_radar.web.app import create_app
from job_radar.web.navigation import destination
from test_dashboard import PASSWORD, platform, sign_in


def search_form(csrf,**updates):
    return {'csrf':csrf,'action':'save','count':'1','0_name':'My private query','0_query':'junior frontend',
        '0_fields':'title','0_geography':'country','0_country':'NL','0_region':'eu',
        '0_seniority':['junior'],'0_work_mode':['remote'],'0_include_unspecified':'on','0_categories':'frontend'}|updates


def reset_token(store,key,user_id):
    with store.db:store.db.execute('UPDATE users SET email_verified_at=? WHERE id=?',(now(),user_id))
    email=store.db.execute('SELECT email FROM users WHERE id=?',(user_id,)).fetchone()[0]
    assert password_recovery.request(store,Vault(key),email)
    row=store.db.execute('SELECT * FROM password_resets WHERE user_id=? ORDER BY requested_at DESC',(user_id,)).fetchone()
    return json.loads(Vault(key).fernet.decrypt(row['token_ciphertext'].encode()))[3]


def test_search_presets_preview_customization_validation_snapshot_and_tenant_boundary(platform,row):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.get('/searches').status_code==200
        page=client.post('/searches',data={'csrf':csrf,'action':'preset','preset':'frontend'})
        assert 'Frontend engineering' in page.text and 'Preview — review this draft' in page.text
        with Store(db) as store:assert store.settings(alice).searches == saved_searches()
        result=client.post('/searches',data=search_form(csrf))
        assert result.status_code==200 and 'Changes saved' in result.text
        result=client.post('/searches',data=search_form(csrf,**{'0_query':' OR '.join(['private']*6)}))
        assert result.status_code==400 and 'My private query' in result.text
        with Store(db) as store:
            saved=store.settings(alice)
            assert saved.searches[0].country=='DE' and saved.searches[0].seniority==['junior']
            assert store.settings(bob).searches == saved_searches()
            assert store.db.execute('SELECT count(*) FROM user_discoveries WHERE user_id=?',(alice,)).fetchone()[0]==1
            run_id=store.enqueue(alice,'collect')
            updated=Settings.model_validate(saved.model_dump()|{'searches':[discovery.DiscoverySearch(name='Changed',query='staff platform').model_dump()]})
            store.save_settings(alice,updated)
            frozen=Settings.model_validate_json(store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run_id,)).fetchone()[0])
            assert frozen.searches[0].query=='junior frontend'
            assert evaluation_key(row,saved)==evaluation_key(row,updated)
            assert screening_key(row,saved)==screening_key(row,updated)
        sign_in(client,'bob@example.test')
        assert 'My private query' not in client.get('/searches').text


def test_personal_collection_scopes_membership_and_preserves_cli_pool(platform,payload):
    db,key,alice,bob=platform
    settings=Settings(searches=discovery.preset('frontend','NL'),summaries=False,location_setup={'destinations':[{'country':'NL','modes':['hybrid']}]})
    calls=[]
    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200,json={'data':[payload|{'public_slug':'frontend-only','title':'Junior Frontend Developer'}],
            'meta':{'total':1,'limit':int(request.url.params['limit']),'offset':0}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(handler),interval=0) as client:
        with store.transaction():store.db.execute('DELETE FROM user_discoveries')
        store.save_settings(alice,settings)
        results=discovery.collect(store,client,settings,alice,lambda:False)
        assert all(r['status']=='complete' for r in results)
        assert calls[0]['countries']=='NL' and 'regions' not in calls[0]
        assert len(calls)==1 and calls[0]['work_mode']=='hybrid'
        assert store.db.execute('SELECT count(*) FROM searches WHERE owner_id=?',(alice,)).fetchone()[0]==1
        assert store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]==2
        assert [j['public_slug'] for j in inbox(store,alice)]==['frontend-only']
        assert len(plan_queue(store,alice,settings).items)==1
        store.save_settings(bob,settings_for(store, bob, searches=discovery.preset('data')))
        assert inbox(store,bob)==[] and plan_queue(store,bob,store.settings(bob)).items==[]
        assessment=rule_assessment(dict(store.db.execute("SELECT * FROM jobs WHERE public_slug='frontend-only'").fetchone()),settings)
        assert next(f.value for f in assessment.findings if f.criterion_id=='engineering_role')=='unknown'
        assert 'Outside the target' not in assessment.summary
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()


def test_reset_get_scanner_proof_csrf_expiry_replay_and_session_revocation(platform):
    db,key,alice,bob=platform
    app=create_app(db,key,secure_cookies=True)
    with Store(db) as store:
        token=reset_token(store,key,alice)
        old=sessions.issue(store,alice,True)
        other=sessions.issue(store,bob,True)
    with TestClient(app,base_url='https://testserver') as client:
        response=client.get('/reset-password',params={'token':token},follow_redirects=False)
        assert response.status_code==303 and response.headers['location']=='/password/complete'
        assert response.headers['referrer-policy']=='no-referrer'
        assert all(x in response.headers['set-cookie'] for x in ['Secure','HttpOnly','SameSite=lax','Path=/password/complete'])
        page=client.get('/password/complete')
        assert token not in page.text
        with Store(db) as store:assert not password_recovery.proof(store,token)['used_at']
        data={'password':'updated-password-synthetic','password_confirmation':'updated-password-synthetic'}
        assert client.post('/password/complete',data=data).status_code==403
        data['csrf']=client.cookies['jr_login_csrf']
        assert client.post('/password/complete',data=data,headers={'origin':'https://attacker.test'}).status_code==403
        invalid=client.post('/password/complete',data=data|{'password_confirmation':'secret-mismatch'})
        assert invalid.status_code==400 and 'secret-mismatch' not in invalid.text
        result=client.post('/password/complete',data=data)
        assert result.status_code==200 and 'Password updated' in result.text and not client.cookies.get('jr_session')
        assert client.get('/reset-password',params={'token':token}).status_code==400
    with Store(db) as store:
        assert not store.session(old) and store.session(other)
        assert password_matches(store.db.execute('SELECT password_hash FROM users WHERE id=?',(alice,)).fetchone()[0],data['password'])
        assert not store.db.execute('SELECT 1 FROM password_resets WHERE token_ciphertext IS NOT NULL').fetchone()


def test_reset_requests_are_uniform_bounded_and_cannot_enable_accounts(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        client.get('/forgot-password')
        data={'csrf':client.cookies['jr_login_csrf']}
        a=client.post('/forgot-password',data=data|{'email':'missing@example.test'})
        b=client.post('/forgot-password',data=data|{'email':'alice@example.test'})
        assert a.text==b.text
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM password_resets').fetchone()
            token=reset_token(store,key,alice)
            assert not password_recovery.request(store,Vault(key),'alice@example.test')
            with store.db:store.db.execute('UPDATE users SET active=0 WHERE id=?',(alice,))
            with pytest.raises(ValueError):password_recovery.complete(store,token,password_hash(PASSWORD))
            with store.db:store.db.execute('UPDATE users SET active=1 WHERE id=?',(alice,));store.db.execute('UPDATE password_resets SET expires_at=0')
            with pytest.raises(ValueError):password_recovery.proof(store,token)
            with store.db:store.db.execute('UPDATE password_resets SET expires_at=?',(time.time()+1800,));store.db.execute('UPDATE users SET password_hash=? WHERE id=?',(password_hash(PASSWORD),alice))
            with pytest.raises(ValueError):password_recovery.proof(store,token)


def test_reset_outbox_erases_payload_never_replays_unknown_and_contains_unsubscribe(platform):
    db,key,alice,bob=platform
    config=mail.Config('smtp.example.test',587,'test-user','synthetic-password','sender@example.test','https://jobs.example.test')
    with Store(db) as store:
        token=reset_token(store,key,alice)
        captured=[]
        def accept(config,row):
            captured.append(row)
            content=BytesParser(policy=policy.default).parsebytes(mail.message(config,row|{'unsubscribe_url':'https://jobs.example.test/email/unsubscribe'}))
            assert 'Unsubscribe' in content.get_body(preferencelist=('html',)).get_content()
            assert '/reset-password?token='+token in content.get_body(preferencelist=('plain',)).get_content()
            return 'uncertain','acceptance_unknown'
        assert password_recovery.process_one(store,Vault(key),config,accept)
        row=store.db.execute('SELECT * FROM password_resets').fetchone()
        assert row['status']=='uncertain' and row['token_ciphertext'] is None
        password_recovery.recover(store)
        assert not password_recovery.process_one(store,Vault(key),config,accept) and len(captured)==1


def test_deletion_drains_worker_senders_and_purges_only_owner_private_data(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        token=reset_token(store,key,bob)
        store.save_secret(bob,'anthropic','synthetic-private-key',Vault(key))
        scheduling.save(store,bob,True,1)
        bid=store.enqueue(bob,'evaluate')
        store.claim()
        aid=store.enqueue(alice,'evaluate')
        with store.db:
            store.db.execute('INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,created_at) VALUES (?,?,?,?,?)',(bob,bid,'text',.1,now()))
            store.db.execute('INSERT INTO run_results VALUES (?,?,?)',(bid,1,'{}'))
            store.db.execute('INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,?,?,?)',(bob,1,'applied',now()))
            applications.sync_state(store,bob,1,'applied')
            store.db.execute("UPDATE password_resets SET status='sending' WHERE user_id=?",(bob,))
        other_session=sessions.issue(store,alice,True)
        own_session=sessions.issue(store,bob,True)
        account_deletion.request(store,bob)
        assert not store.session(own_session) and store.session(other_session)
        assert not scheduling.get(store,bob)['enabled']
        assert store.db.execute('SELECT status FROM app_runs WHERE id=?',(bid,)).fetchone()[0]=='cancel_requested'
        assert not account_deletion.purge_one(store)
        with store.db:store.db.execute("UPDATE app_runs SET status='cancelled' WHERE id=?",(bid,))
        assert not account_deletion.purge_one(store)
        with store.db:store.db.execute("UPDATE password_resets SET status='uncertain' WHERE user_id=?",(bob,))
        assert account_deletion.purge_one(store)
        assert not store.db.execute('SELECT 1 FROM users WHERE id=?',(bob,)).fetchone()
        for table in ['user_settings','user_secrets','app_runs','usage_ledger','applications','password_resets']:
            assert not store.db.execute(f'SELECT 1 FROM {table} WHERE user_id=?',(bob,)).fetchone()
        assert store.session(other_session) and store.db.execute('SELECT 1 FROM app_runs WHERE id=?',(aid,)).fetchone()
        assert store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]==1
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()


def test_deletion_requires_csrf_recent_auth_confirmation_and_protects_last_admin(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/account/delete',data={'confirmation':'alice@example.test'}).status_code==403
        response=client.post('/account/delete',data={'csrf':csrf,'confirmation':'alice@example.test'})
        assert response.status_code==400 and 'another active administrator' in response.text
        csrf=sign_in(client,'bob@example.test')
        with Store(db) as store,store.db:store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?',(bob,))
        data={'csrf':csrf,'confirmation':'bob@example.test'}
        assert client.post('/account/delete',data=data).status_code==428
        assert client.post('/account/delete',data=data|{'current_password':PASSWORD,'confirmation':'wrong@example.test'}).status_code==400
        response=client.post('/account/delete',data=data|{'current_password':PASSWORD})
        assert response.status_code==200 and 'Account deletion requested' in response.text
        assert not client.cookies.get('jr_session')
        csrf=sign_in(client)
        assert client.post('/admin/users/'+bob,data={'csrf':csrf,'expected':'disabled','action':'enable'}).status_code==409


def test_deletion_erases_private_search_audits_products_and_cyclic_delivery_history(platform,payload):
    from job_radar.platform import bot
    db,key,alice,bob=platform
    def handler(request):
        return httpx.Response(200,json={'data':[payload],'meta':{'total':1,'limit':int(request.url.params['limit']),'offset':0}})
    with Store(db) as store,FreehireClient(transport=httpx.MockTransport(handler),interval=0) as source:
        settings=Settings(searches=discovery.preset('data'))
        store.save_settings(bob,settings)
        assert all(r['status']=='complete' for r in discovery.collect(store,source,settings,bob,lambda:False))
        ident=seed_history(store,bob,1)[0]
        aid=seed_history(store,alice,1)[0]
        with store.db:
            company=store.db.execute('SELECT id FROM companies LIMIT 1').fetchone()[0]
            store.db.execute("INSERT INTO company_notes(user_id,company_id,text,created_at,updated_at) VALUES (?,?,'Private company note','before','before')",(bob,company))
            store.db.execute('UPDATE app_runs SET retry_delivery_id=(SELECT id FROM deliveries WHERE user_id=? LIMIT 1) WHERE id=?',(bob,ident))
            store.db.execute('INSERT INTO admin_operation_events(actor_id,user_id,action,run_id,created_at) VALUES (?,?,?,?,?)',(alice,bob,'pause_schedule',ident,now()))
        account_deletion.request(store,bob)
        assert account_deletion.purge_one(store)
        assert not store.db.execute('SELECT 1 FROM searches WHERE owner_id=?',(bob,)).fetchone()
        assert not store.db.execute('SELECT 1 FROM ingestion_pages').fetchone()
        assert not store.db.execute('SELECT 1 FROM company_notes WHERE user_id=?',(bob,)).fetchone()
        assert store.db.execute('SELECT count(*) FROM jobs').fetchone()[0]==1
        assert store.db.execute('SELECT id FROM app_runs').fetchone()[0]==aid
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()
        # A pre-deletion polling snapshot cannot recreate a binding/FK after purge.
        bot.synchronize(store,[{'user_id':bob,'bot_key':'old-bot','controller_id':'123'}],time.time())
        assert not store.db.execute('SELECT 1 FROM telegram_command_accounts WHERE user_id=?',(bob,)).fetchone()


def seed_history(store,user_id,count):
    identities=[]
    for i in range(count):
        ident=str(uuid.uuid4());identities.append(ident)
        stamp=(datetime(2026,1,1,tzinfo=UTC)+timedelta(days=i)).isoformat()
        store.db.execute("INSERT INTO app_runs (id,user_id,mode,status,settings_json,created_at) VALUES (?,?,?,'complete','{}',?)",(ident,user_id,'evaluate' if i%2 else 'pipeline',stamp))
        store.db.execute("INSERT INTO deliveries (user_id,run_id,fingerprint,payload_json,status,created_at,updated_at) VALUES (?,?,?,'{}','sent',?,?)",(user_id,ident,ident,stamp,stamp))
        store.db.execute("INSERT INTO email_deliveries (id,user_id,run_id,recipient,payload_json,status,created_at,updated_at) VALUES (?,?,?,'private@example.test','{}','sent',?,?)",(ident,user_id,ident,stamp,stamp))
        store.db.execute("INSERT INTO usage_ledger (user_id,run_id,provider,reserved_usd,status,created_at) VALUES (?,?,?,.1,'complete',?)",(user_id,ident,'provider-'+str(i),stamp))
    store.db.commit()
    return identities


def test_complete_history_beyond_old_caps_filters_dates_stable_pagination_and_owner_checks(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        own=seed_history(store,alice,65)
        other=seed_history(store,bob,2)
        for kind in ['runs','email','telegram','usage']:
            seen=[]
            selection=history.filters({'view':kind})
            for page in range(1,5):
                result=history.browse(store,alice,kind,selection,page)
                assert result['total']==65
                seen += [r['id'] for r in result['rows']]
            assert len(seen)==65 and len(set(seen))==65
            assert history.browse(store,alice,kind,selection,10**8)['page']==4
        selection=history.filters({'view':'runs','mode':'evaluate','status':'complete','after':'2026-01-10','before':'2026-01-20'})
        result=history.browse(store,alice,'runs',selection)
        assert result['total']==6
        assert all(r['mode']=='evaluate' for r in result['rows'])
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        for kind in ['runs','email','telegram','usage']:
            page=client.get('/runs',params={'view':kind,'page':4})
            assert page.status_code==200 and '65 records · Page 4 of 4' in page.text
            assert all(identity not in page.text for identity in other)
        assert 'provider-0' in client.get('/runs?view=usage&page=4').text
        assert client.get('/runs?after=not-a-date').status_code==400
        assert client.get('/runs?after=2026-02-01&before=2026-01-01').status_code==400
        assert destination('/runs?view=usage&page=4&status=complete')=='/runs?view=usage&page=4&status=complete'


def test_overview_counts_are_owner_scoped_schedule_and_costs_are_explicit(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        bid=seed_history(store,bob,1)[0]
        scheduling.save(store,alice,False,1)
        store.save_secret(alice,'anthropic','synthetic-overview-key',Vault(key))
        with store.db:
            store.initialize_search(alice)
            store.db.execute('INSERT INTO user_jobs(user_id,job_id,state,updated_at) VALUES (?,?,?,?)',(alice,1,'applied',now()))
            applications.sync_state(store,alice,1,'applied')
            store.db.execute('UPDATE applications SET follow_up_on=?,next_action=? WHERE user_id=?',(applications.today(),'Write recruiter',alice))
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        page=client.get('/overview')
        assert page.status_code==200 and 'data-pipeline-state="manual"' in page.text and 'Manual runs only' in page.text
        assert bid not in page.text and '$0.0000 held / uncertain' in page.text
        assert page.context['active_count']==1 and page.context['followup_count']==1
        assert 'Current applications. Closed applications excluded.' in page.text and '1 today' in page.text
        assert 'Write recruiter' in client.get('/tracking?view=followups').text
        assert 'Run pipeline' in page.text


def test_overview_month_matches_utc_budget_even_when_application_calendar_differs(platform,monkeypatch):
    db,key,alice,bob=platform
    with Store(db) as store:
        run_id=store.enqueue(alice,'evaluate')
        with store.db:
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(run_id,))
            store.db.execute("INSERT INTO usage_ledger(user_id,run_id,provider,reserved_usd,charged_usd,created_at) VALUES (?,?,'text',.1,.1234,?)",(alice,run_id,now()))
    monkeypatch.setattr(applications,'today',lambda *_args,**_kwargs:'2099-01-01')
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        assert '$0.1234 reported this month' in client.get('/overview').text


def test_reset_concurrent_completion_has_one_winner_and_missing_key_cannot_be_replaced(platform):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    db,key,alice,bob=platform
    with Store(db) as store:token=reset_token(store,key,alice)
    key.rename(key.with_suffix('.saved'))
    with pytest.raises(ValueError,match='Master key is missing'):create_app(db,key)
    assert not key.exists()
    key.with_suffix('.saved').rename(key)
    barrier=Barrier(2)
    encoded=password_hash('synthetic-concurrent-reset')
    def attempt():
        with Store(db) as store:
            barrier.wait(timeout=10)
            try:password_recovery.complete(store,token,encoded);return True
            except ValueError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:attempt(),range(2)))==[False,True]
