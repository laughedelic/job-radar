"""Processed is private position activity, distinct from untouched collection."""
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from job_radar.platform import applications, notes
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_application_tracker import state, change
from test_dashboard import platform, sign_in
from test_opportunity_workspaces import add_job, cards, evaluate, evaluated_pool


def test_processed_includes_private_attempts_feedback_and_run_activity_but_not_collection(platform,row,evaluated_pool):
    db,key,alice,bob=platform
    with Store(db) as store:
        ids={name:add_job(store,row,name) for name in ['attempt-only','run-only','feedback-only','other-users-activity','untouched-position']}
        store.db.execute("INSERT INTO user_discoveries VALUES (?,?,'fixture')",(alice,ids['untouched-position']))
        store.db.commit()
        settings=store.settings(alice)
        run=store.enqueue(alice,'evaluate')
        assert store.reserve(alice,run,'anthropic',.001,settings,attempt=(ids['attempt-only'],'text','synthetic-semantic-key'))
        store.save_run_result(alice,run,ids['run-only'],{'pending':True})
        with store.db:
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,state,notes,updated_at) VALUES (?,?,'new',?,?)",(alice,ids['feedback-only'],'Private position note','2026-11-15'))
        evaluate(store,bob,ids['other-users-activity'])
        notes.save(store,alice,1,'A company note does not process every position at that company.')
        before={t:store.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ['app_runs','usage_ledger','ai_attempts','run_results','user_jobs','evaluations']}
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        assert client.get('/jobs/'+str(ids['untouched-position'])).status_code==200
        response=client.get('/?view=processed')
        assert set(cards(response))==set(evaluated_pool)|{'attempt-only','run-only','feedback-only'}
        assert 'other-users-activity' not in cards(response) and 'untouched-position' not in cards(response)
        assert cards(client.get('/?view=processed&q=private+position+note'))==['feedback-only']
        # Fresh activity reads must also notice deletion, despite warmed prepared job reads.
        with Store(db) as store,store.db:
            store.db.execute('DELETE FROM evaluations WHERE user_id=? AND job_id=?',(alice,evaluated_pool['approved-role']))
        assert 'approved-role' not in cards(client.get('/?view=processed'))
        sign_in(client,'bob@example.test')
        assert cards(client.get('/?view=processed'))==['other-users-activity']
        assert 'Private position note' not in client.get('/?view=all').text
    with Store(db) as store:
        after={t:store.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in before}
        assert after==before|{'evaluations':before['evaluations']-1}


def test_processed_shows_current_application_states_and_want_to_apply_has_no_submenu(platform,row):
    db,key,alice,_=platform
    with Store(db) as store:
        ids={name:add_job(store,row,name) for name in ['selected-role','ignored-role','ghosted-role','offer-role','screening-role']}
        state(store,alice,ids['selected-role'],'want_to_apply')
        state(store,alice,ids['ignored-role'],'ignore')
        for name in ['ghosted-role','offer-role','screening-role']:state(store,alice,ids[name])
        change(store,alice,'close',job=ids['ghosted-role'],outcome='ghosted',stage='applied',closed_on=applications.today())
        change(store,alice,'progress',job=ids['offer-role'],stage='offer')
        change(store,alice,'progress',job=ids['screening-role'],stage='screening')
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        page=client.get('/?view=processed')
        blocks={re.search(r'class="job-title"[^>]*>([^<]+)',block)[1]:block for block in re.findall(r'<article class="job-card">(.*?)</article>',page.text,re.S)}
        for title,status,label in [('selected-role','want_to_apply','Want to apply'),('ignored-role','ignore','Ignored'),('ghosted-role','ghosted','Ghosted'),('offer-role','offer','Offer'),('screening-role','screening','Screening')]:
            assert f'data-effective-state="{status}"' in blocks[title] and f'>{label}</span>' in blocks[title]
        shortlist=client.get('/matches')
        assert '<h1>Want to Apply' in shortlist.text and cards(shortlist)==['selected-role']
        assert 'class="tabs opportunity-tabs"' not in shortlist.text and 'mobile-view-picker' not in shortlist.text
        assert cards(client.get('/?view=ignore'))==['ignored-role']
        for old in ['ignore','dismissed']:
            response=client.get('/matches?view='+old+'&q=ignored',follow_redirects=False)
            assert response.status_code==303
            target=urlsplit(response.headers['location'])
            assert target.path=='/' and parse_qs(target.query)=={'view':['ignore'],'q':['ignored']}
        nav=re.search(r'<nav class="tabs opportunity-tabs".*?</nav>',page.text,re.S)[0]
        assert nav.index('Processed')<nav.index('Ignored')<nav.index('All positions')
