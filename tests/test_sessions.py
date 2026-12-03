import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from job_radar.platform import sessions
from job_radar.platform.security import digest
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform, PASSWORD, sign_in


def test_trusted_inactivity_absolute_cap_rotation_and_grace(platform):
    db,_,alice,_=platform
    start=time.time()
    with Store(db) as store:
        old=sessions.issue(store,alice,True,clock=start)
        assert sessions.lookup(store,old,start+29*sessions.DAY)
        renewed=sessions.renew(store,old,clock=start+29*sessions.DAY)
        token=renewed['token']
        assert token!=old
        assert sessions.lookup(store,old,start+29*sessions.DAY+59)
        assert sessions.renew(store,old,clock=start+29*sessions.DAY+59) is None
        assert sessions.lookup(store,old,start+29*sessions.DAY+61) is None
        for day in [58,87]:
            token=sessions.renew(store,token,clock=start+day*sessions.DAY)['token']
        assert sessions.lookup(store,token,start+90*sessions.DAY-1)
        assert sessions.lookup(store,token,start+90*sessions.DAY) is None
        idle=sessions.issue(store,alice,True,clock=start)
        assert sessions.lookup(store,idle,start+30*sessions.DAY) is None


def test_revocation_removes_entire_family_and_late_rotation_cannot_restore(platform):
    db,_,alice,bob=platform
    with Store(db) as store:
        token=sessions.issue(store,alice,True)
        device=sessions.lookup(store,token)['session_id']
        other=sessions.issue(store,alice,True)
        foreign=sessions.issue(store,bob,True)
        rotated=sessions.renew(store,token,force=True)['token']
        sessions.revoke(store,bob,device)
        assert sessions.lookup(store,rotated)
        sessions.revoke(store,alice,device)
        assert sessions.lookup(store,token) is None and sessions.lookup(store,rotated) is None
        assert sessions.renew(store,token,force=True) is None
        assert sessions.lookup(store,other) and sessions.lookup(store,foreign)
        current=sessions.lookup(store,other)['session_id']
        third=sessions.issue(store,alice,True)
        sessions.revoke(store,alice,except_device=current)
        assert sessions.lookup(store,third) is None
        assert sessions.lookup(store,other)
        with store.db:
            store.db.execute('DELETE FROM sessions WHERE user_id=?',(alice,))
        assert sessions.renew(store,other,force=True) is None


def test_shared_device_is_short_and_keeps_server_side_expiry(platform):
    db,key,alice,_=platform
    start=time.time()
    with Store(db) as store:
        token=sessions.issue(store,alice,False,clock=start)
        assert sessions.lookup(store,token,start+12*3600) is None
        token=sessions.issue(store,alice,False,clock=start)
        renewed=sessions.renew(store,token,clock=start+11*3600)
        assert renewed['max_age'] is None
        assert sessions.lookup(store,token,start+23*3600) is None
    with TestClient(create_app(db,key,secure_cookies=True),base_url='https://testserver') as client:
        sign_in(client)
        cookie=next(c for c in client.cookies.jar if c.name=='jr_session')
        assert cookie.secure and cookie.expires is None and 'HttpOnly' in cookie._rest


def test_stale_auth_blocks_security_changes_but_allows_normal_work(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store,store.db:
            store.db.execute('UPDATE session_devices SET authenticated_at=? WHERE user_id=?',(time.time()-1000,alice))
        assert client.get('/').status_code==200
        response=client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':'fake-secret-never-echo'})
        assert response.status_code==428 and 'fake-secret-never-echo' not in response.text
        with Store(db) as store:
            assert not store.secret_status(alice)
        response=client.post('/connections/credentials/anthropic',data={'csrf':csrf,'token':'fake-key','current_password':PASSWORD})
        assert response.status_code==200
        assert 'fake-key' not in response.text and PASSWORD not in response.text
        with Store(db) as store:
            assert store.secret(alice,'anthropic',client.app.state.vault)=='fake-key'
            assert store.session(client.cookies['jr_session'])['authenticated_at']>time.time()-10


def test_login_tabs_and_trusted_cookie_lifetime(platform):
    db,key,*_=platform
    with TestClient(create_app(db,key,secure_cookies=True),base_url='https://testserver') as client:
        first=client.get('/login')
        token=re.search(r'name="csrf" value="([^"]+)"',first.text)[1]
        second=client.get('/login')
        assert re.search(r'name="csrf" value="([^"]+)"',second.text)[1]==token
        response=client.post('/login',data={'csrf':token,'email':'alice@example.test','password':PASSWORD,'remember':'on'})
        assert response.status_code==200
        cookie=next(c for c in client.cookies.jar if c.name=='jr_session')
        assert cookie.secure and cookie.expires>time.time()+29*sessions.DAY
        assert 'SameSite=lax' in response.headers.get('set-cookie','') or cookie._rest['SameSite']=='lax'


def test_concurrent_rotation_has_one_successor_and_revocation_cannot_be_undone(platform):
    db,_,alice,_=platform
    with Store(db) as store:
        token=sessions.issue(store,alice,True)
        device=store.session(token)['session_id']
    barrier=Barrier(4)
    def rotate(_):
        with Store(db) as store:
            barrier.wait(timeout=10)
            return sessions.renew(store,token,force=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(rotate,range(4)))
    assert len([r for r in results if r])==1
    replacement=next(r['token'] for r in results if r)
    with Store(db) as store:
        assert store.db.execute('SELECT count(*) FROM sessions WHERE device_id=?',(device,)).fetchone()[0]==2
        sessions.revoke(store,alice,device)
        assert not sessions.lookup(store,token) and not sessions.lookup(store,replacement)
        assert sessions.renew(store,replacement,force=True) is None


def test_ordinary_response_does_not_overwrite_a_cookie_rotated_by_another_request(platform):
    db,key,*_=platform
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        response=client.get('/account')
        assert not any(value.startswith('jr_session=') for value in response.headers.get_list('set-cookie'))
