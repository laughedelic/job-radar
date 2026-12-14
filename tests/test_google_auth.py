import asyncio
import json
import re
import time
from urllib.parse import parse_qs,urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from job_radar.platform import accounts,google_auth,sessions
from job_radar.platform.security import digest,password_matches
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import PASSWORD,platform,sign_in

CLIENT='offline-test.apps.googleusercontent.com'
SECRET='fake-google-client-secret'


@pytest.fixture
def google_app(platform,monkeypatch):
    monkeypatch.setenv('GOOGLE_CLIENT_ID',CLIENT)
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET',SECRET)
    monkeypatch.setenv('JOB_RADAR_PUBLIC_ORIGIN','https://testserver')
    app=create_app(platform[0],platform[1],secure_cookies=True)
    private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))|{'kid':'offline-key','use':'sig','alg':'RS256'}
    fixture={'email':'new@gmail.com','sub':'123456789','nonce':'','calls':[],'changes':{},'key':private,'jwk':jwk}
    def provider(request):
        fixture['calls'].append((request.method,request.url.host,request.url.path))
        if request.url.path=='/token':
            data=parse_qs(request.content.decode())
            assert 'password' not in data and 'email' not in data
            assert data['client_secret']==[SECRET] and data['redirect_uri']==['https://testserver/auth/google/callback']
            assert 'code_verifier' in data
            stamp=int(time.time())
            claims={'iss':'https://accounts.google.com','aud':CLIENT,'sub':fixture['sub'],'email':fixture['email'],'email_verified':True,'iat':stamp,'exp':stamp+3600,'nonce':fixture['nonce']}|fixture['changes']
            token=jwt.encode(claims,private,algorithm='RS256',headers={'kid':'offline-key'})
            fixture['token']=token
            return httpx.Response(200,json={'id_token':token,'access_token':'fake-access-token-not-stored'})
        assert request.url.host=='www.googleapis.com' and request.url.path=='/oauth2/v3/certs'
        return httpx.Response(200,json={'keys':[jwk]},headers={'cache-control':'public, max-age=300'})
    app.state.google.transport=httpx.MockTransport(provider)
    return app,fixture


def begin(client,fixture,csrf=None,**values):
    if csrf is None:
        csrf=re.search(r'name="csrf" value="([^"]+)"',client.get('/login').text)[1]
    response=client.post('/auth/google/start',data={'csrf':csrf,'action':'signin',**values},follow_redirects=False)
    assert response.status_code==303
    parameters=parse_qs(urlsplit(response.headers['location']).query)
    assert parameters['scope']==['openid email'] and parameters['code_challenge_method']==['S256']
    assert 'access_type' not in parameters and 'client_secret' not in parameters
    fixture['nonce']=parameters['nonce'][0]
    return parameters['state'][0]


def finish(client,state):
    return client.get('/auth/google/callback',params={'state':state,'code':'fake-code'})


def test_google_absent_or_partial_configuration_hides_button_and_routes(platform,monkeypatch):
    for key in ['GOOGLE_CLIENT_ID','GOOGLE_CLIENT_SECRET']:monkeypatch.delenv(key,raising=False)
    for partial in [False,True]:
        if partial:monkeypatch.setenv('GOOGLE_CLIENT_SECRET',SECRET)
        with TestClient(create_app(*platform[:2])) as client:
            page=client.get('/login')
            assert 'Continue with Google' not in page.text and 'Sign up' in page.text
            assert client.get('/register').status_code==200
            assert client.post('/auth/google/start').status_code==404



def approved_google(store,fixture):
    uid,_=accounts.google_signin(store,{'email':fixture['email'],'sub':fixture['sub'],'authoritative':True})
    with store.db:store.db.execute("UPDATE users SET active=1,approval_status='approved' WHERE id=?",(uid,))
    return uid


def test_local_registration_requires_approval_and_cannot_claim_invited_email(platform):
    db,key,alice,_=platform
    token='unsupported-invitation'
    with TestClient(create_app(db,key)) as client:
        page=client.get('/register');csrf=client.cookies['jr_login_csrf']
        assert 'Everyone can sign up' in page.text and 'admin approval' in page.text
        response=client.post('/register',data={'csrf':csrf,'email':'new@example.test','password':PASSWORD,'is_admin':'1','active':'1'})
        assert response.status_code==200 and 'Check your email' in response.text
        assert not client.cookies.get('jr_session')
        assert client.get('/export',follow_redirects=False).status_code==303
        with Store(db) as store:
            row=store.db.execute("SELECT * FROM users WHERE email='new@example.test'").fetchone()
            assert not row['active'] and not row['is_admin'] and row['approval_status']=='pending'
        assert client.get('/join/'+token).status_code==404
        assert client.post('/join/'+token,data={'csrf':csrf,'password':'different-owner-password'}).status_code==404


def test_google_archived_invitation_cannot_bypass_admin_approval(google_app,platform):
    app,fixture=google_app
    invite='unsupported-invitation'
    with TestClient(app,base_url='https://testserver') as client:
        assert 'Continue with Google' in client.get('/login').text
        state=begin(client,fixture,remember='on')
        response=finish(client,state)
        assert response.status_code==200 and 'Waiting for approval' in response.text
        assert not client.cookies.get('jr_session')
        assert 'fake-access-token-not-stored' not in response.text and SECRET not in response.text
        with Store(platform[0]) as store:
            row=store.db.execute('SELECT * FROM users WHERE email=?',(fixture['email'],)).fetchone()
            assert not row['active'] and not row['password_enabled'] and row['email_verified_at'] and not row['is_admin']
            assert not store.db.execute('SELECT 1 FROM oauth_transactions').fetchone()
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert finish(client,state).status_code==400
    assert fixture['calls']==[('POST','oauth2.googleapis.com','/token'),('GET','www.googleapis.com','/oauth2/v3/certs')]


def test_uninvited_google_is_pending_and_admin_can_approve_without_private_data(google_app,platform):
    app,fixture=google_app
    with TestClient(app,base_url='https://testserver') as client:
        state=begin(client,fixture)
        assert 'Waiting for approval' in finish(client,state).text
        assert not client.cookies.get('jr_session')
        with Store(platform[0]) as store:
            row=store.db.execute('SELECT * FROM users WHERE email=?',(fixture['email'],)).fetchone()
            uid=row['id']
            assert row['approval_status']=='pending' and not row['active']
        csrf=sign_in(client)
        page=client.get('/admin')
        assert fixture['email'] in page.text and '>Verified<' in page.text and 'Email ownership verified' not in page.text
        assert client.post('/admin/users/'+uid,data={'csrf':csrf,'action':'approve','expected':'pending'}).status_code==200
        assert client.post('/admin/users/'+uid,data={'csrf':csrf,'action':'approve','expected':'pending'}).status_code==409
        client.post('/logout',data={'csrf':csrf})
        state=begin(client,fixture)
        assert finish(client,state).url.path=='/how-it-works'
        assert client.get('/admin').status_code==403
        with Store(platform[0]) as store:
            assert store.session(client.cookies['jr_session'])['id']==uid
            user_csrf=store.session(client.cookies['jr_session'])['csrf']
        client.post('/logout',data={'csrf':user_csrf})
        state=begin(client,fixture)
        assert finish(client,state).url.path=='/overview'


@pytest.mark.parametrize('change',[
    {'iss':'https://attacker.example'}, {'aud':'other-client'}, {'exp':1}, {'iat':1},
    {'nonce':'wrong'}, {'email_verified':False}, {'email_verified':'true'}, {'sub':123}, {'azp':'other-client'}
])
def test_invalid_google_claims_never_create_account_or_session(google_app,platform,change):
    app,fixture=google_app;fixture['changes']=change
    with TestClient(app,base_url='https://testserver') as client:
        state=begin(client,fixture)
        response=finish(client,state)
        assert response.status_code==400 and not client.cookies.get('jr_session')
        assert fixture['token'] not in response.text and SECRET not in response.text
    with Store(platform[0]) as store:
        assert store.db.execute('SELECT count(*) FROM users').fetchone()[0]==2


def test_callback_is_browser_bound_one_time_and_denial_does_not_call_provider(google_app,platform):
    app,fixture=google_app
    with TestClient(app,base_url='https://testserver') as client:
        state=begin(client,fixture)
        with TestClient(app,base_url='https://testserver') as other:
            assert finish(other,state).status_code==400
        assert not fixture['calls']
        response=client.get('/auth/google/callback',params={'state':state,'error':'access_denied','error_description':'private-untrusted-error'})
        assert response.status_code==400 and 'private-untrusted-error' not in response.text
        assert finish(client,state).status_code==400 and not fixture['calls']
        with Store(platform[0]) as store:assert not store.db.execute('SELECT 1 FROM oauth_transactions').fetchone()


def test_unverified_password_account_requires_explicit_authenticated_link(google_app,platform):
    app,fixture=google_app;fixture['email']='alice@example.test'
    fixture['changes']={'hd':'example.test'}
    with TestClient(app,base_url='https://testserver') as client:
        state=begin(client,fixture)
        assert 'connect Google in Account' in finish(client,state).text
        assert not client.cookies.get('jr_session')
        csrf=sign_in(client)
        state=begin(client,fixture,csrf,action='link',next='/account')
        response=finish(client,state)
        assert response.url.path=='/account' and 'Google account is connected' in response.text
        with Store(platform[0]) as store:
            assert store.db.execute('SELECT user_id FROM google_identities').fetchone()[0]==platform[2]
            assert store.db.execute('SELECT email_verified_at FROM users WHERE id=?',(platform[2],)).fetchone()[0]
        client.post('/logout',data={'csrf':csrf})
        state=begin(client,fixture)
        assert finish(client,state).url.path=='/overview'
        with Store(platform[0]) as store:assert store.session(client.cookies['jr_session'])['id']==platform[2]


def test_google_only_security_confirmation_checks_linked_identity_and_rotates(google_app,platform):
    app,fixture=google_app
    with Store(platform[0]) as store:approved_google(store,fixture)
    with TestClient(app,base_url='https://testserver') as client:
        finish(client,begin(client,fixture))
        with Store(platform[0]) as store,store.db:
            user=store.session(client.cookies['jr_session']);uid=user['id'];csrf=user['csrf']
            store.db.execute('UPDATE session_devices SET authenticated_at=? WHERE user_id=?',(time.time()-1000,uid))
        response=client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':'fake-secret'})
        assert response.status_code==428 and 'Confirm with Google' in response.text and 'name="current_password"' not in response.text
        old=client.cookies['jr_session']
        state=begin(client,fixture,csrf,action='confirm',next='/connections')
        response=finish(client,state)
        assert response.url.path=='/connections' and client.cookies['jr_session']!=old
        assert client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':'fake-secret'}).status_code==200
        assert client.post('/account/password',data={'csrf':csrf,'password':PASSWORD}).url.path=='/login'
        csrf=sign_in(client,fixture['email'])
        assert client.post('/account/google/unlink',data={'csrf':csrf}).url.path=='/login'
        with Store(platform[0]) as store:
            assert not store.db.execute('SELECT 1 FROM google_identities WHERE user_id=?',(uid,)).fetchone()


def test_non_authoritative_google_email_requires_mailbox_proof_before_approval(google_app,platform):
    app,fixture=google_app;fixture['email']='new@example.test'
    token='unsupported-invitation'
    with TestClient(app,base_url='https://testserver') as client:
        assert 'Check your email' in finish(client,begin(client,fixture)).text
        assert not client.cookies.get('jr_session')
        with Store(platform[0]) as store:
            user=store.db.execute('SELECT * FROM users WHERE email=?',(fixture['email'],)).fetchone()
            assert not user['email_verified_at'] and not user['password_enabled'] and not user['active']
            assert not store.db.execute('SELECT 1 FROM google_identities WHERE user_id=?',(user['id'],)).fetchone()
            assert store.db.execute('SELECT count(*) FROM email_verifications WHERE user_id=?',(user['id'],)).fetchone()[0]==1
        csrf=client.cookies['jr_login_csrf']
        assert client.post('/auth/google/start',data={'csrf':csrf,'invite_token':token}).status_code==400


def test_disabled_google_account_cannot_reactivate(google_app,platform):
    app,fixture=google_app
    with Store(platform[0]) as store:uid=approved_google(store,fixture)
    with TestClient(app,base_url='https://testserver') as client:
        assert finish(client,begin(client,fixture)).url.path=='/how-it-works'
        with Store(platform[0]) as store,store.db:
            store.db.execute("UPDATE users SET active=0,approval_status='disabled' WHERE id=?",(uid,))
        client.cookies.clear()
        assert finish(client,begin(client,fixture)).status_code==400
        assert not client.cookies.get('jr_session')


def test_pending_registration_does_not_block_first_admin_invitation(tmp_path):
    with Store(tmp_path/'fresh.sqlite3') as store:
        with store.db:accounts.create(store,'uninvited@example.test')
        token=store.bootstrap_invite('owner@example.test')
        invite=accounts.invitation(store,token_hash=digest(token))
        assert invite and invite['admin']


@pytest.mark.parametrize('failure',['expired','rotated_config','revoked_session','wrong_confirmation_identity','bad_signature','bad_key','redirect','oversize','malformed'])
def test_oauth_failures_are_closed_and_do_not_leak_provider_data(google_app,platform,failure):
    app,fixture=google_app
    with TestClient(app,base_url='https://testserver') as client:
        if failure in {'revoked_session','wrong_confirmation_identity'}:
            fixture['email']='alice@example.test'
            csrf=sign_in(client)
            state=begin(client,fixture,csrf,action='link')
            finish(client,state)
            with Store(platform[0]) as store:csrf=store.session(client.cookies['jr_session'])['csrf']
            state=begin(client,fixture,csrf,action='confirm')
            if failure=='revoked_session':
                with Store(platform[0]) as store:sessions.revoke(store,platform[2])
            else:fixture['sub']='wrong-subject'
        else:
            state=begin(client,fixture)
            if failure in {'expired','rotated_config'}:
                with Store(platform[0]) as store,store.db:
                    if failure=='expired':store.db.execute('UPDATE oauth_transactions SET expires_at=0')
                    else:store.db.execute("UPDATE oauth_transactions SET client_hash='different'")
            elif failure in {'bad_signature','bad_key'}:
                if failure=='bad_signature':
                    fixture['jwk'].update(json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa.generate_private_key(public_exponent=65537,key_size=2048).public_key())))
                else:fixture['jwk']['kid']='other-key'
            else:
                def failure_response(request):
                    fixture['calls'].append((request.method,request.url.host,request.url.path))
                    if failure=='redirect':return httpx.Response(302,headers={'Location':'https://attacker.example/secret'})
                    if failure=='oversize':return httpx.Response(200,content=b'x'*65537)
                    return httpx.Response(200,content=b'{"id_token":"private-upstream-text","id_token":"duplicate"}')
                app.state.google.transport=httpx.MockTransport(failure_response)
        response=finish(client,state)
        assert response.status_code==400
        assert SECRET not in response.text and 'private-upstream-text' not in response.text
        assert response.headers['referrer-policy']=='no-referrer'
        with Store(platform[0]) as store:
            assert not store.db.execute("SELECT 1 FROM users WHERE email='new@gmail.com'").fetchone()
        if failure in {'redirect','oversize','malformed'}:assert len(fixture['calls'])==1


def test_google_total_timeout_closes_stream_without_retry(google_app,monkeypatch):
    app,fixture=google_app;closed=[]
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{'
            await asyncio.sleep(1)
        async def aclose(self):closed.append(True)
    app.state.google.transport=httpx.MockTransport(lambda request:httpx.Response(200,stream=Slow()))
    monkeypatch.setattr(google_auth,'TOTAL_TIMEOUT',.01)
    with TestClient(app,base_url='https://testserver') as client:
        response=finish(client,begin(client,fixture))
        assert response.status_code==400 and not client.cookies.get('jr_session')
    assert closed==[True]


def test_admin_mutations_require_role_csrf_recent_auth_and_expected_state(google_app,platform):
    app,_=google_app
    with TestClient(app,base_url='https://testserver') as client:
        csrf=sign_in(client,'bob@example.test')
        assert client.get('/admin').status_code==403
        assert client.post('/admin/users/'+platform[2],data={'csrf':csrf,'action':'disable','expected':'approved'}).status_code==403
        csrf=sign_in(client)
        with Store(platform[0]) as store,store.db:
            store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?',(platform[2],))
        path='/admin/users/'+platform[3]
        assert client.post(path,data={'action':'disable','expected':'approved'}).status_code==403
        response=client.post(path,data={'csrf':csrf,'action':'disable','expected':'approved'})
        assert response.status_code==428 and 'Confirm current password' in response.text
        response=client.post(path,data={'csrf':csrf,'action':'disable','expected':'approved','current_password':PASSWORD})
        assert response.status_code==200
        with Store(platform[0]) as store:
            assert store.db.execute('SELECT approval_status FROM users WHERE id=?',(platform[3],)).fetchone()[0]=='disabled'
            with store.db:store.db.execute("UPDATE users SET email_verified_at='verified test mailbox' WHERE id=?",(platform[3],))
        assert client.post(path,data={'csrf':csrf,'action':'approve','expected':'disabled'}).status_code==409
        assert client.post(path,data={'csrf':csrf,'action':'enable','expected':'disabled'}).status_code==200
        assert client.post('/admin/users/'+platform[2],data={'csrf':csrf,'action':'disable','expected':'approved'}).status_code==400


def test_pending_google_reclaims_unverified_local_password_safely(google_app,platform):
    app,fixture=google_app
    with Store(platform[0]) as store,store.db:
        from job_radar.platform.security import password_hash
        uid=accounts.create(store,fixture['email'],password_hash(PASSWORD),password_enabled=True)

    with TestClient(app,base_url='https://testserver') as client:
        assert 'Waiting for approval' in finish(client,begin(client,fixture)).text
        with Store(platform[0]) as store:
            user=store.db.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            assert user['id']==uid and not user['password_enabled'] and not user['active']
            assert not password_matches(store.db.execute('SELECT password_hash FROM users WHERE id=?',(uid,)).fetchone()[0],PASSWORD)


def test_google_bootstrap_accepts_only_the_invited_email(tmp_path,monkeypatch):
    with Store(tmp_path/'bootstrap.sqlite3') as store:
        token=store.bootstrap_invite('owner@gmail.com')
        with pytest.raises(ValueError):accounts.google_signin(store,{'email':'other@gmail.com','sub':'wrong','authoritative':True},digest(token))
        uid,active=accounts.google_signin(store,{'email':'owner@gmail.com','sub':'owner','authoritative':True},digest(token))
        assert active and store.db.execute('SELECT is_admin FROM users WHERE id=?',(uid,)).fetchone()[0]==1
        with pytest.raises(ValueError):store.bootstrap_invite('other@gmail.com')


def test_registration_duplicate_response_does_not_enumerate_or_change_password(platform):
    with TestClient(create_app(*platform[:2])) as client:
        client.get('/register');csrf=client.cookies['jr_login_csrf']
        existing=client.post('/register',data={'csrf':csrf,'email':'alice@example.test','password':'different-fake-password'})
        new=client.post('/register',data={'csrf':csrf,'email':'new@example.test','password':'different-fake-password'})
        assert existing.status_code==new.status_code==200
        assert existing.text.replace('alice@example.test','submitted@example.test')==new.text.replace('new@example.test','submitted@example.test')
        with Store(platform[0]) as store:
            assert password_matches(store.db.execute('SELECT password_hash FROM users WHERE id=?',(platform[2],)).fetchone()[0],PASSWORD)


def test_registration_rate_limit_precedes_verification_enqueue(platform,monkeypatch):
    from job_radar.web import auth_routes
    with TestClient(create_app(*platform[:2])) as client:
        client.get('/register');csrf=client.cookies['jr_login_csrf']
        with Store(platform[0]) as store,store.db:
            store.db.execute('INSERT INTO login_attempts VALUES (?,?,?)',(digest('registration:testclient'),10,time.time()+900))
        monkeypatch.setattr(auth_routes.verification,'request',lambda *_:pytest.fail('Rate limit must run before enqueue'))
        response=client.post('/register',data={'csrf':csrf,'email':'new@example.test','password':PASSWORD})
        assert response.status_code==429


def test_normal_invitation_and_legacy_toggle_routes_are_retired(platform):
    with TestClient(create_app(*platform[:2])) as client:
        csrf=sign_in(client)
        assert 'Invitations' not in client.get('/admin').text
        for path in ['/admin/invitations','/account/invite','/admin/invitations/hash/revoke','/account/users/'+platform[3]+'/toggle']:
            assert client.post(path,data={'csrf':csrf,'email':'new@example.test'}).status_code==404


@pytest.mark.parametrize('email,claims',[('alice@gmail.com',{}),('alice@example.test',{'hd':'example.test'})])
def test_verified_password_user_can_sign_in_directly_with_google(google_app,platform,email,claims):
    app,fixture=google_app
    db,key,alice,bob=platform
    fixture['email'],fixture['changes']=email,claims
    with Store(db) as store:
        with store.db:store.db.execute('UPDATE users SET email=?,email_verified_at=? WHERE id=?',(email,'original-proof',alice))
        before=dict(store.db.execute('SELECT * FROM users WHERE id=?',(alice,)).fetchone())
        settings=store.settings(alice).model_dump_json()
        store.save_secret(alice,'anthropic','synthetic-preserved-credential',app.state.vault)
        old_session=sessions.issue(store,alice,True)
    with TestClient(app,base_url='https://testserver') as client:
        state=begin(client,fixture,next='/searches',remember='on')
        response=finish(client,state)
        assert response.url.path=='/searches' and response.status_code==200
        with Store(db) as store:
            assert store.session(client.cookies['jr_session'])['id']==alice
            assert store.session(old_session)['id']==alice
            assert dict(store.db.execute('SELECT * FROM users WHERE id=?',(alice,)).fetchone())==before
            assert store.db.execute('SELECT count(*) FROM users').fetchone()[0]==2
            assert store.settings(alice).model_dump_json()==settings
            assert store.secret(alice,'anthropic',app.state.vault)=='synthetic-preserved-credential'
            assert store.db.execute('SELECT subject FROM google_identities WHERE user_id=?',(alice,)).fetchone()[0]==fixture['sub']
            assert password_matches(before['password_hash'],PASSWORD)
        csrf=client.get('/account').text.split('name="csrf" value="')[1].split('"')[0]
        client.post('/logout',data={'csrf':csrf})
        # Password login remains usable, and subsequent Google login uses sub.
        sign_in(client,email)
        client.cookies.clear()
        state=begin(client,fixture)
        assert finish(client,state).status_code==200
        with Store(db) as store:assert store.session(client.cookies['jr_session'])['id']==alice


@pytest.mark.parametrize('approval,active',[('pending',0),('disabled',0),('approved',0)])
def test_google_matching_password_account_never_changes_admission(google_app,platform,approval,active):
    app,fixture=google_app
    db,key,alice,bob=platform
    fixture['email']='alice@gmail.com'
    with Store(db) as store,store.db:
        store.db.execute('UPDATE users SET email=?,email_verified_at=?,is_admin=0,approval_status=?,active=? WHERE id=?',
                         (fixture['email'],'original-proof',approval,active,alice))
        before=dict(store.db.execute('SELECT * FROM users WHERE id=?',(alice,)).fetchone())
    with TestClient(app,base_url='https://testserver') as client:
        response=finish(client,begin(client,fixture))
        assert not client.cookies.get('jr_session')
        if approval=='pending':assert 'Waiting for approval' in response.text
        else:assert response.status_code==400 and 'disabled' in response.text
    with Store(db) as store:
        assert dict(store.db.execute('SELECT * FROM users WHERE id=?',(alice,)).fetchone())==before
        assert store.db.execute('SELECT count(*) FROM google_identities WHERE user_id=?',(alice,)).fetchone()[0]==(1 if approval=='pending' else 0)


def test_google_email_match_cannot_replace_existing_subject_or_cross_tenants(google_app,platform):
    app,fixture=google_app
    db,key,alice,bob=platform
    fixture['email']='alice@gmail.com'
    with Store(db) as store,store.db:
        store.db.execute('UPDATE users SET email=?,email_verified_at=? WHERE id=?',(fixture['email'],'original-proof',alice))
        store.db.execute('INSERT INTO google_identities VALUES (?,?,?,?)',('original-subject',alice,fixture['email'],'original-time'))
    with TestClient(app,base_url='https://testserver') as client:
        response=finish(client,begin(client,fixture))
        assert response.status_code==400 and 'different Google connection' in response.text
        assert not client.cookies.get('jr_session')
        fixture['sub']='original-subject'
        fixture['email']='bob@example.test';fixture['changes']={'hd':'example.test'}
        response=finish(client,begin(client,fixture))
        assert response.status_code==200
        with Store(db) as store:
            assert store.session(client.cookies['jr_session'])['id']==alice
            assert not store.db.execute('SELECT 1 FROM google_identities WHERE user_id=?',(bob,)).fetchone()
            assert store.db.execute('SELECT subject FROM google_identities WHERE user_id=?',(alice,)).fetchone()[0]=='original-subject'


def test_non_authoritative_existing_password_user_gets_link_guidance(google_app,platform):
    app,fixture=google_app
    fixture['email']='alice@example.test'
    with Store(platform[0]) as store,store.db:
        store.db.execute('UPDATE users SET email_verified_at=? WHERE id=?',('original-proof',platform[2]))
    with TestClient(app,base_url='https://testserver') as client:
        response=finish(client,begin(client,fixture))
        assert response.status_code==400 and 'password once, then connect Google in Account' in response.text
        assert not client.cookies.get('jr_session')
    with Store(platform[0]) as store:
        assert not store.db.execute('SELECT 1 FROM google_identities').fetchone()
        assert not store.db.execute('SELECT 1 FROM email_verifications').fetchone()


@pytest.mark.parametrize('claims',[{'email_verified':False},{'aud':'another-client'},{'nonce':'another-browser'}])
def test_matching_email_with_invalid_google_proof_cannot_link_existing_account(google_app,platform,claims):
    app,fixture=google_app
    fixture['email']='alice@gmail.com';fixture['changes']=claims
    with Store(platform[0]) as store,store.db:
        store.db.execute('UPDATE users SET email=?,email_verified_at=? WHERE id=?',(fixture['email'],'original-proof',platform[2]))
    with TestClient(app,base_url='https://testserver') as client:
        assert finish(client,begin(client,fixture)).status_code==400
        assert not client.cookies.get('jr_session')
    with Store(platform[0]) as store:
        assert not store.db.execute('SELECT 1 FROM google_identities').fetchone()
        assert store.db.execute('SELECT count(*) FROM users').fetchone()[0]==2


def test_competing_google_subjects_cannot_both_link_one_password_account(platform):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    db,key,alice,bob=platform
    with Store(db) as store,store.db:
        store.db.execute('UPDATE users SET email=?,email_verified_at=? WHERE id=?',('alice@gmail.com','original-proof',alice))
    barrier=threading.Barrier(2)
    def connect(subject):
        with Store(db) as store:
            barrier.wait()
            try:
                uid,active=accounts.google_signin(store,{'email':'alice@gmail.com','sub':subject,'authoritative':True})
                return uid,active
            except ValueError:
                return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(connect,['subject-one','subject-two']))
    assert sum(r==(alice,True) for r in results)==1 and results.count(None)==1
    with Store(db) as store:
        assert store.db.execute('SELECT count(*) FROM google_identities WHERE user_id=?',(alice,)).fetchone()[0]==1
        assert store.db.execute('SELECT count(*) FROM users').fetchone()[0]==2
        assert not store.db.execute('PRAGMA foreign_key_check').fetchone()
