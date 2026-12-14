"""AI decisions, private shortlists and submitted applications remain independent."""
import html
import re
from urllib.parse import urlencode, urlsplit

from fastapi.testclient import TestClient
import pytest

from job_radar.platform import applications as tracker, exports
from job_radar.platform.evaluation import evaluation_key
from job_radar.platform.models import Assessment, Finding
from job_radar.platform.results import save_evaluation
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.navigation import destination, job_url
from test_application_tracker import state, change
from test_dashboard import platform, sign_in


def add_job(store, row, name):
    store.upsert(row | {'public_slug': name, 'title': name, 'content_hash': name}, 'S01')
    store.db.commit()
    return store.db.execute('SELECT id FROM jobs WHERE public_slug=?', (name,)).fetchone()[0]


def evaluate(store, owner, job_id, requirement='met', stage='complete'):
    settings=store.settings(owner)
    job=dict(store.db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone())
    findings=[Finding(criterion_id=c.id,value=(requirement if c.id=='location' else 'met') if c.kind=='requirement' else 8 if c.kind=='rating' else c.options[0],confidence=.99,reason='Synthetic posting fixture.') for c in settings.active_criteria()]
    assessment=Assessment(provider='fixture',model='fixture',stage=stage,summary='The posting describes a synthetic engineering role.',findings=findings)
    save_evaluation(store,owner,job,evaluation_key(job,settings),assessment,settings)


def cards(response):
    return re.findall(r'class="job-title"[^>]*>([^<]+)</a>',response.text)


@pytest.fixture
def evaluated_pool(platform,row):
    db,_,alice,_=platform
    with Store(db) as store:
        settings=store.settings(alice);settings.auto_reject=True;store.save_settings(alice,settings)
        ids={name:add_job(store,row,name) for name in ['approved-role','review-role','mismatch-role','manual-role','stale-role','screened-role']}
        for name,requirement in [('approved-role','met'),('review-role','unknown'),('mismatch-role','unmet'),('stale-role','met')]:
            evaluate(store,alice,ids[name],requirement)
        evaluate(store,alice,ids['screened-role'],stage='screened')
        with store.db:store.db.execute('UPDATE jobs SET content_hash=? WHERE id=?',('changed-posting',ids['stale-role']))
        state(store,alice,ids['manual-role'],'want_to_apply')
        state(store,alice,ids['mismatch-role'],'ignore')
    return ids


def test_ai_tabs_use_current_results_and_processed_includes_all_position_activity(platform,evaluated_pool):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        match_page = client.get('/?view=match')
        assert set(cards(match_page))=={'approved-role','stale-role'}
        assert '>Posting has updates<' in match_page.text
        assert 'budget-pill' not in match_page.text and 'This month' not in match_page.text
        assert 'Run job radar' not in match_page.text
        assert 'card-arrow' not in match_page.text and 'Provisional' not in match_page.text
        assert 'class="match-evidence"' in match_page.text
        assert cards(client.get('/?view=review'))==['review-role']
        processed=client.get('/?view=processed')
        assert set(cards(processed))=={'approved-role','review-role','mismatch-role','manual-role','stale-role','screened-role'}
        assert all(label in processed.text for label in ['>AI match<','>Needs human review<','>Ignored<','>Want to apply<','>Pending AI<'])
        assert '>Approved<' not in processed.text
        assert 'data-position-state=' not in processed.text
        # Attribute tags never contain lifecycle states like New or Want to apply.
        tag_rows=re.findall(r'<div class="job-tags">(.*?)</div>',processed.text,re.S)
        assert all('>New<' not in row and '>Want to apply<' not in row and '>Applied<' not in row and '>Withdrawn<' not in row for row in tag_rows)
        assert 'stale-role' in cards(processed) and 'screened-role' in cards(processed)
        assert len(cards(client.get('/?view=all')))==7  # Includes ignored and unprocessed postings.
        shortlist_page = client.get('/matches')
        assert cards(shortlist_page)==['manual-role']
        assert 'Back to inbox' not in shortlist_page.text
        assert 'name="state" value="want_to_apply"' not in shortlist_page.text
        assert '>Mark applied</button>' in shortlist_page.text and 'data-remove-kind="shortlist"' in shortlist_page.text
        assert 'Return to Inbox' in shortlist_page.text and 'Move to Ignored' in shortlist_page.text
        assert 'Back to inbox' not in processed.text
        assert 'Back to inbox' in client.get(f'/jobs/{evaluated_pool["manual-role"]}').text
        nav=re.search(r'<nav class="tabs opportunity-tabs".*?</nav>',processed.text,re.S)[0]
        assert all('>'+label+'</a>' in nav for label in ['AI match','Needs human review','AI mismatch','Processed','Ignored','All positions'])
        assert all('>'+label+'</a>' not in nav for label in ['Hybrid','Excluded','Applied','Ignore','Want to apply','New'])
    with Store(db) as store:
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
        assert not store.db.execute('SELECT 1 FROM deliveries').fetchone()
        assert not store.db.execute('SELECT 1 FROM user_jobs WHERE user_id=? AND job_id=?',(alice,evaluated_pool['approved-role'])).fetchone()


def test_manual_selection_applied_and_ignore_are_owner_scoped_and_preserve_tracker_history(platform,evaluated_pool):
    db,key,alice,bob=platform;job=evaluated_pool['approved-role']
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post(f'/jobs/{job}/state',data={'state':'want_to_apply','expected':'new'}).status_code==403
        data={'csrf':csrf,'state':'want_to_apply','expected':'new','return_to':'/matches?view=want_to_apply','user_id':bob}
        assert client.post(f'/jobs/{job}/state',data=data).status_code==200
        assert 'approved-role' in cards(client.get('/matches'))
        data.update(state='applied',expected='want_to_apply',return_to='/matches?view=applied')
        assert client.post(f'/jobs/{job}/state',data=data).status_code==200
        assert re.findall(r'class="application-title"[^>]*>([^<]+)</a>',client.get('/tracking?view=applied').text)==['approved-role']
        assert str(job) in client.get('/tracking').text
        with Store(db) as store:
            record=dict(store.db.execute('SELECT * FROM applications WHERE user_id=? AND job_id=?',(alice,job)).fetchone())
        data.update(state='ignore',expected='applied',application_revision=record['revision'],return_to='/matches?view=ignore')
        assert client.post(f'/jobs/{job}/state',data=data).status_code==200
        assert 'approved-role' in cards(client.get('/matches?view=ignore'))
        assert 'approved-role' not in re.findall(r'class="application-title"[^>]*>([^<]+)</a>',client.get('/tracking?view=applied').text)
        assert f'data-application-job="{job}"' not in client.get('/tracking').text
        with Store(db) as store:
            record=store.db.execute('SELECT * FROM applications WHERE user_id=? AND job_id=?',(alice,job)).fetchone()
            assert not record['tracked'] and store.db.execute('SELECT 1 FROM application_events WHERE user_id=? AND application_id=?',(alice,record['id'])).fetchone()
        # Default AI tabs show only undecided positions; decision=all reveals previously decided AI results.
        assert set(cards(client.get('/?view=match')))=={'stale-role'}
        assert set(cards(client.get('/?view=match&decision=all')))=={'approved-role','stale-role'}  # Manual decisions do not rewrite AI results.
        review_job=evaluated_pool['review-role']
        assert client.post(f'/jobs/{review_job}/state',data={'csrf':csrf,'state':'want_to_apply','expected':'new','return_to':'/?view=review'}).status_code==200
        assert cards(client.get('/?view=review'))==[]
        assert cards(client.get('/?view=review&decision=all'))==['review-role']
        sign_in(client,'bob@example.test')
        for view in ['want_to_apply','applied','ignore']:
            assert cards(client.get('/matches?view='+view))==[]
        assert f'data-application-job="{job}"' not in client.get('/tracking').text


def test_detail_context_survives_notes_and_application_progress_without_open_redirects(platform,evaluated_pool):
    db,key,alice,_=platform;job=evaluated_pool['manual-role'];origin='/matches?view=want_to_apply&q=manual&sort=newest'
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        target=job_url(job,origin)
        page=client.get(target)
        assert html.unescape(re.search(r'class="back-link" href="([^"]+)"',page.text)[1])==origin
        assert re.search(r'href="/matches" class="selected"',page.text)
        page=client.post(f'/jobs/{job}',data={'csrf':csrf,'state':'want_to_apply','expected':'want_to_apply','notes':'Private preserved context','return_to':target})
        assert page.status_code==200 and html.unescape(re.search(r'class="back-link" href="([^"]+)"',page.text)[1])==origin
        state_data={'csrf':csrf,'state':'applied','expected':'want_to_apply','return_to':target}
        client.post(f'/jobs/{job}/state',data=state_data)
        with Store(db) as store:revision=store.db.execute('SELECT revision FROM applications WHERE user_id=? AND job_id=?',(alice,job)).fetchone()[0]
        track_target=job_url(job,'/tracking?view=active')
        result=client.post(f'/jobs/{job}/application',data={'csrf':csrf,'revision':revision,'action':'progress','stage':'screening','return_to':track_target})
        assert result.status_code==200
        assert html.unescape(re.search(r'class="back-link" href="([^"]+)"',result.text)[1])=='/tracking?view=active'
        for unsafe in ['https://evil.example/','//evil.example/','/jobs/999?from=/matches','/matches?user_id=other']:
            assert destination('/jobs/'+str(job)+'?'+urlencode({'from':unsafe}),'')==''
        redirected=client.post(f'/jobs/{job}',data={'csrf':csrf,'state':'applied','notes':'kept','return_to':'https://evil.example/'},follow_redirects=False)
        assert urlsplit(redirected.headers['location']).path==f'/jobs/{job}'


def test_legacy_personal_views_redirect_without_overwriting_inbox_context(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.get('/?view=processed&q=backend').status_code==200
        with Store(db) as store:
            assert store.db.execute('SELECT inbox_query FROM workspace_state WHERE user_id=?',(alice,)).fetchone()[0]==''
        assert client.post('/navigation/context',data={'csrf':csrf,'destination':'/?view=processed&q=backend'}).status_code==200
        for old,current in [('saved','want_to_apply'),('applied','applied'),('dismissed','ignore')]:
            response=client.get('/?view='+old+'&q=backend',headers={'X-Job-Radar-Prefetch':'1'},follow_redirects=False)
            if current=='ignore':
                assert response.status_code==200 and '<h1>Inbox' in response.text
            else:
                assert response.status_code==303 and response.headers['location']==('/tracking?view=applied&q=backend' if current=='applied' else '/matches?view='+current+'&q=backend')
        client.get('/matches?view=applied')
        assert client.post('/navigation/context',data={'csrf':csrf,'destination':'/matches?view=ignore'}).status_code==200
        with Store(db) as store:
            assert store.db.execute('SELECT inbox_query FROM workspace_state WHERE user_id=?',(alice,)).fetchone()[0]=='view=processed&q=backend'
        with Store(db) as store,store.db:store.db.execute('UPDATE workspace_state SET inbox_query=? WHERE user_id=?',('view=want_to_apply',alice))
        response=client.get('/')
        assert urlsplit(str(response.url)).path=='/' and '<h1>Inbox' in response.text


def test_tracking_separates_outcomes_and_keeps_offer_decisions_and_other_closed_history(platform,row):
    db,key,alice,_=platform
    with Store(db) as store:
        ids={name:add_job(store,row,name) for name in ['progress-role','rejected-role','ghosted-role','offer-role','accepted-role','withdrawn-role']}
        for job in ids.values():state(store,alice,job)
        change(store,alice,'close',job=ids['rejected-role'],outcome='rejected',closed_on=tracker.today(),stage='applied')
        change(store,alice,'close',job=ids['ghosted-role'],outcome='ghosted',closed_on=tracker.today(),stage='applied')
        change(store,alice,'progress',job=ids['offer-role'],stage='offer')
        change(store,alice,'close',job=ids['accepted-role'],outcome='offer_accepted',closed_on=tracker.today(),stage='offer')
        change(store,alice,'close',job=ids['withdrawn-role'],outcome='withdrawn',closed_on=tracker.today(),stage='applied')
    with TestClient(create_app(db,key)) as client:
        sign_in(client)
        expected={'active':['progress-role'],'rejected':['rejected-role'],'ghosted':['ghosted-role'],'offer':['offer-role','accepted-role'],'closed':['rejected-role','ghosted-role','accepted-role','withdrawn-role']}
        for view,names in expected.items():
            response=client.get('/tracking?view='+view)
            assert response.status_code==200
            assert set(re.findall(r'class="application-title"[^>]*>([^<]+)',response.text))==set(names)
        assert 'Offer accepted' in client.get('/tracking?view=offer').text
        assert 'Application funnel' in client.get('/tracking?view=insights').text
        assert '<h1>Tracking' in client.get('/applications').text
        sign_in(client,'bob@example.test')
        assert 'data-application-job=' not in client.get('/tracking?view=closed').text


def test_position_summary_and_fit_summary_render_across_cards_detail_runs_and_digests(platform):
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import record_result, save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    from job_radar.platform.telegram import digest_messages
    from job_radar.platform import email_digests
    from job_radar.storage.repository import now
    db, key, alice, _ = platform
    pos_text = 'Backend Python/Go services for real-time payments settlement and ledger APIs with PostgreSQL and Kafka, remote in Germany.'
    fit_text = 'Strong overlap with your distributed-systems background; verify on-call expectations.'
    with Store(db) as store:
        settings = store.settings(alice)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        result = Assessment(
            position_summary=pos_text,
            fit_summary=fit_text,
            summary=pos_text,
            findings=[Finding(criterion_id=c.id, value='met' if c.kind == 'requirement' else 8 if c.kind == 'rating' else None, confidence=.9) for c in settings.active_criteria()],
        )
        save_evaluation(store, alice, job, evaluation_key(job, settings), result, settings)
        eval_id = store.latest_evaluation(alice, 1)['id']
        run_id = store.enqueue(alice, 'evaluate')
        snapshot = record_result(store, alice, run_id, job, result, settings)
        with store.db:
            store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?", (run_id,))
        tg = digest_messages([snapshot], url='https://jobs.example.test/runs/'+run_id, status='complete', progress={}, mode='evaluate', created_at=now())
        assert pos_text in tg[0]['text'] and f'Fit: {fit_text}' in tg[0]['text']
        _, plain, html_body = email_digests.content({'version': 1, 'run_id': run_id, 'created_at': now(), 'mode': 'evaluate', 'status': 'complete', 'progress': {}, 'jobs': [snapshot]}, 'https://jobs.example.test')
        assert pos_text in plain and f'Posting fit: {fit_text}' in plain
        assert f'Posting fit:</strong> {fit_text}' in html_body
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        inbox_page = client.get('/?view=all').text
        assert pos_text in inbox_page and '…' not in inbox_page.split(pos_text, 1)[1][:5]
        detail_page = client.get('/jobs/1').text
        assert '<h2>Posting summary</h2>' in detail_page and 'What the posting says' not in detail_page
        assert pos_text in detail_page and '<h3>Posting fit</h3>' in detail_page and fit_text in detail_page
        run_page = client.get('/runs/' + run_id).text
        assert pos_text in run_page and '<h3>Posting fit</h3>' in run_page and fit_text in run_page
        hist_page = client.get(f'/jobs/1/evaluations/{eval_id}/view').text
        assert '<h2>Posting summary</h2>' in hist_page and '<h3>Posting fit</h3>' in hist_page and fit_text in hist_page


def test_single_effective_state_supersedes_ai_triage_and_separates_attribute_tags(platform, evaluated_pool):
    from test_application_tracker import change, state
    db, key, alice, _ = platform
    review_id = evaluated_pool['review-role']
    stale_id = evaluated_pool['stale-role']
    with Store(db) as store:
        # Mark a review-assessed job as applied + withdrawn, and another as want_to_apply.
        state(store, alice, review_id, 'applied')
        change(store, alice, 'close', review_id, stage='applied', outcome='withdrawn')
        state(store, alice, stale_id, 'want_to_apply')
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        page = client.get('/?view=processed').text
        card_map = {re.search(r'class="job-title"[^>]*>([^<]+)</a>', c)[1]: c for c in re.findall(r'<article class="job-card">(.*?)</article>', page, re.S)}

        withdrawn_card = card_map['review-role']
        top = re.search(r'<div class="card-top"[^>]*>(.*?)</div>', withdrawn_card, re.S)[1]
        assert '>Withdrawn<' in top and 'Needs human review' not in top
        assert 'Already applied' not in withdrawn_card
        tags = re.search(r'<div class="job-tags">(.*?)</div>', withdrawn_card, re.S)[1]
        assert '>Withdrawn<' not in tags and '>Applied<' not in tags
        footer = re.search(r'<div class="quick-status">(.*?)</div>', withdrawn_card, re.S)[1]
        assert 'Update application' in footer and '<span class="tag' not in footer

        wta_card = card_map['stale-role']
        wta_top = re.search(r'<div class="card-top"[^>]*>(.*?)</div>', wta_card, re.S)[1]
        assert '>Want to apply<' in wta_top and 'AI match' not in wta_top
        assert 'Want to Apply · your decision is saved' not in wta_card
        wta_tags = re.search(r'<div class="job-tags">(.*?)</div>', wta_card, re.S)[1]
        assert '>Want to apply<' not in wta_tags

        detail = client.get(f'/jobs/{review_id}').text
        detail_tags = re.search(r'<div class="detail-tags"[^>]*>(.*?)</div>', detail, re.S)[1]
        assert '>Withdrawn<' in detail_tags and 'Needs human review' not in detail_tags
        assert 'AI assessment: Needs human review' in detail


def test_ai_mismatch_tab_triage_explanations_and_dormant_product_interest(platform, row):
    from job_radar.platform.models import Assessment, BenefitFlag, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.auto_reject = False  # Legacy saved flag must not suppress AI mismatch.
        settings.product_interests = ''
        settings.product_anti_interests = 'Government services, insurances'
        store.save_settings(alice, settings)
        mismatch_id = add_job(store, row, 'onsite-mismatch')
        caution_id = add_job(store, row, 'insurance-review')
        for jid, loc_val, loc_reason, caution in [
            (mismatch_id, 'unmet', 'Requires on-site presence in London.', BenefitFlag()),
            (caution_id, 'met', 'Remote in Germany.', BenefitFlag(value='yes', confidence=0.9, evidence=['[p1] Insurance platform'], reason='Builds insurance software.')),
        ]:
            job_row = dict(store.db.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone())
            findings = [
                Finding(criterion_id='location', value=loc_val, confidence=0.95, evidence=['[p1] Location'], reason=loc_reason),
                Finding(criterion_id='engineering_role', value='met', confidence=0.95, evidence=['[p1] Role'], reason='Hands-on backend engineering.'),
                Finding(criterion_id='language_fit', value='not_applicable', confidence=0.95, evidence=['[p1] English'], reason='No extra language required.'),
                Finding(criterion_id='technical_fit', value=8.5, confidence=0.9, evidence=['[p1] Stack'], reason='Strong stack fit.'),
                Finding(criterion_id='product_interest', value=None, confidence=0, evidence=[], reason='Add your product interests in Preferences to enable this rating.'),
            ]
            assessment = Assessment(findings=findings, summary='Backend role.', position_summary='Backend role.', product_caution=caution, provider='anthropic', model='openai/gpt-6-luna', stage='complete')
            save_evaluation(store, alice, job_row, evaluation_key(job_row, settings), assessment, settings)

    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        # Overview does not show an AI mismatch row.
        overview_html = client.get('/overview').text
        assert 'AI mismatch' not in overview_html

        # AI mismatch tab shows undecided mismatch with red tag, preserved muted score, and explanation.
        mismatch_tab = client.get('/?view=excluded')
        assert cards(mismatch_tab) == ['onsite-mismatch']
        assert 'class="tag tone-negative">AI mismatch</span>' in mismatch_tab.text
        assert 'match-number score tone-neutral">8.5' in mismatch_tab.text
        assert 'data-triage-note' in mismatch_tab.text and 'Requires on-site presence in London.' in mismatch_tab.text

        # Product anti-interest overlap stays in Needs human review (not AI mismatch) with explanation.
        review_tab = client.get('/?view=review')
        assert cards(review_tab) == ['insurance-review']
        assert 'class="tag tone-review">Needs human review</span>' in review_tab.text
        assert 'data-triage-note' in review_tab.text and 'Product anti-interests' in review_tab.text and 'Builds insurance software.' in review_tab.text

        # Job detail shows explanation when undecided and omits dormant Product interest row when blank.
        detail_html = client.get(f'/jobs/{mismatch_id}').text
        assert 'Why this is an AI mismatch' in detail_html and 'Requires on-site presence in London.' in detail_html
        assert '<strong class="score tone-neutral">8.5</strong>' in detail_html
        assert 'Add your product interests in Preferences to enable this rating.' not in detail_html
        ratings_section = re.search(r'id="ratings-evidence">(.*?)</details>\s*<details class="panel spacing-top detail-disclosure"><summary><strong>Assessment history</strong>', detail_html, re.S)[1]
        assert 'Product interest' not in ratings_section

        # Preferences products page shows Product anti-interests only (Product interest rating is retired).
        prefs_html = client.get('/preferences/products').text
        assert 'Product anti-interests' in prefs_html
        assert 'name="product_interests"' not in prefs_html

        # Marking Want to apply hides triage explanation on both Inbox and Detail and clears default AI mismatch tab.
        assert client.post(f'/jobs/{mismatch_id}/state', data={'csrf': csrf, 'state': 'want_to_apply', 'expected': 'new', 'return_to': '/?view=excluded'}).status_code == 200
        assert cards(client.get('/?view=excluded')) == []
        excluded_all = client.get('/?view=excluded&decision=all')
        assert cards(excluded_all) == ['onsite-mismatch']
        assert 'data-triage-note' not in excluded_all.text
        detail_after_wta = client.get(f'/jobs/{mismatch_id}').text
        assert 'data-triage-note' not in detail_after_wta and 'Why this is an AI mismatch' not in detail_after_wta

        # Marking Applied (in Tracking) hides triage explanation on Needs human review job too.
        assert client.post(f'/jobs/{caution_id}/state', data={'csrf': csrf, 'state': 'applied', 'expected': 'new', 'return_to': '/?view=review'}).status_code == 200
        assert cards(client.get('/?view=review')) == []
        review_all = client.get('/?view=review&decision=all')
        assert cards(review_all) == ['insurance-review']
        assert 'data-triage-note' not in review_all.text
        assert 'data-triage-note' not in client.get(f'/jobs/{caution_id}').text


def test_triage_reasons_truncate_on_cards_but_show_full_text_on_detail_page(platform, row):
    from job_radar.platform.models import Assessment, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    db, key, alice, _ = platform
    long_reason = (
        'The posting mentions hybrid collaboration in Berlin two days per week for core platform engineers, '
        'but another section mentions EU-wide remote flexibility for senior staff, leaving the actual mandatory '
        'attendance requirement unclear without asking the hiring manager directly.'
    )
    assert len(long_reason) > 160
    with Store(db) as store:
        settings = store.settings(alice)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        assessment = Assessment(
            findings=[
                Finding(criterion_id='location', value='unknown', confidence=0.5, evidence=['p1'], reason=long_reason),
                Finding(criterion_id='engineering_role', value='met', confidence=0.9, evidence=['p1'], reason='Backend fit.'),
                Finding(criterion_id='technical_fit', value=8.0, confidence=0.9, evidence=['p1'], reason='Strong stack fit.'),
                Finding(criterion_id='language_fit', value='not_applicable', confidence=0.9, evidence=['p1'], reason='No mandatory language.'),
            ],
            position_summary='Backend engineer role.',
            stage='complete',
        )
        save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        inbox_html = client.get('/?view=review').text
        assert 'asking the hiring manager directly.' not in inbox_html
        assert '…' in inbox_html
        detail_html = client.get('/jobs/1').text
        assert 'Why this needs human review' in detail_html
        assert long_reason in detail_html


def test_label_filter_matches_visible_card_tags_case_insensitively_and_exposes_catalog(platform):
    from job_radar.platform.models import Assessment, BenefitFlag, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        assessment = Assessment(
            position_summary='Distributed backend role with equity.',
            equity=BenefitFlag(value='yes', confidence=0.95, evidence=['p1'], reason='Equity mentioned.'),
            bonus=BenefitFlag(value='no', confidence=0.9, evidence=[], reason='No bonus.'),
            findings=[
                Finding(
                    criterion_id=c.id,
                    value='met' if c.kind == 'requirement' else 8.0 if c.kind == 'rating' else ('hybrid' if c.id == 'work_mode' else 'distributed systems' if c.id == 'specialization' else None),
                    confidence=0.9,
                    evidence=['p1'],
                )
                for c in settings.active_criteria()
            ],
            stage='complete',
        )
        save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        page = client.get('/?view=all')
        assert ['Equity', 1] in page.context['label_catalog']
        assert ['hybrid', 1] in page.context['label_catalog']
        # Matches Equity and hybrid case-insensitively
        assert 'Senior Backend Engineer' in client.get('/?view=all&label=Equity').text
        assert 'Senior Backend Engineer' in client.get('/?view=all&label=equity').text
        assert 'Senior Backend Engineer' in client.get('/?view=all&label=HYBRID').text
        # Never accidentally matches internal requirement status strings like 'met'
        assert 'Senior Backend Engineer' not in client.get('/?view=all&label=met').text


def test_multiple_triage_reasons_render_as_list_items_on_cards(platform):
    from job_radar.platform.models import Assessment, BenefitFlag, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.product_anti_interests = 'old-school banks'
        store.save_settings(alice, settings)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        assessment = Assessment(
            findings=[
                Finding(criterion_id='location', value='unknown', confidence=0.5, evidence=['p1'], reason='Remote eligibility for Germany is unclear.'),
                Finding(criterion_id='engineering_role', value='met', confidence=0.9, evidence=['p1'], reason='Backend fit.'),
                Finding(criterion_id='technical_fit', value=8.0, confidence=0.9, evidence=['p1'], reason='Strong stack fit.'),
                Finding(criterion_id='language_fit', value='not_applicable', confidence=0.9, evidence=['p1'], reason='No mandatory language.'),
            ],
            position_summary='Backend services for financial trading.',
            product_caution=BenefitFlag(value='yes', confidence=0.9, evidence=['p1'], reason='Provides financial advice and trades.'),
            stage='complete',
        )
        save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)
    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        inbox_html = client.get('/?view=review').text
        triage_block = re.search(r'<div class="triage-note[^"]*" data-triage-note>(.*?)</div>', inbox_html, re.S)
        assert triage_block is not None
        items = re.findall(r'<li>(.*?)</li>', triage_block[1], re.S)
        assert len(items) == 2
        assert '<strong>Location fit:</strong>' in items[0]
        assert '<strong>Product anti-interests:</strong>' in items[1]
        assert ' · ' not in triage_block[1]


def test_detail_labels_panel_shows_all_labels_and_inline_overrides_work_independently(platform):
    from job_radar.platform.models import Assessment, BenefitFlag, Finding
    from job_radar.platform.results import save_evaluation
    from job_radar.platform.evaluation import evaluation_key
    db, key, alice, _ = platform
    with Store(db) as store:
        settings = store.settings(alice)
        settings.product_anti_interests = 'insurances'
        store.save_settings(alice, settings)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        assessment = Assessment(
            position_summary='Backend systems role with equity.',
            equity=BenefitFlag(value='yes', confidence=0.9, evidence=['p1'], reason='Equity offered.'),
            product_caution=BenefitFlag(value='yes', confidence=0.9, evidence=['p1'], reason='Insurance platform.'),
            findings=[
                Finding(criterion_id='location', value='met', confidence=0.9, evidence=['p1'], reason='Remote in Germany.'),
                Finding(criterion_id='engineering_role', value='met', confidence=0.9, evidence=['p1'], reason='Backend engineering.'),
                Finding(criterion_id='language_fit', value='not_applicable', confidence=0.9, evidence=['p1'], reason='English only.'),
                Finding(criterion_id='technical_fit', value=6.0, confidence=0.9, evidence=['p1'], reason='Good match.'),
                Finding(criterion_id='specialization', value='backend', confidence=0.9, evidence=['p1'], reason='Backend focus.'),
                Finding(criterion_id='work_mode', value='remote', confidence=0.9, evidence=['p1'], reason='Remote role.'),
            ],
            stage='complete',
        )
        save_evaluation(store, alice, job, evaluation_key(job, settings), assessment, settings)

    with TestClient(create_app(db, key)) as client:
        csrf = sign_in(client)
        # Detail page omits sidebar Status select, collapses secondary disclosures, and places Assessment history below Ratings.
        initial = client.get('/jobs/1').text
        assert 'aria-label="Status"' not in initial
        assert 'data-manual-override-badge' not in initial
        assert 'Company page →' in initial
        assert '<details class="panel spacing-top detail-disclosure"><summary><strong>Bonuses &amp; equity</strong></summary>' in initial
        assert '<details class="panel spacing-top detail-disclosure" id="ratings-evidence">' in initial
        assert initial.index('id="ratings-evidence"') < initial.index('<strong>Assessment history</strong>') < initial.index('<strong>Original stored description</strong>')
        # Evaluated undecided job omits the .assessment-meta footer on Posting summary (provider/coverage moved into Assessment history).
        assert 'class="assessment-meta"' not in initial
        labels_block = re.search(r'id="position-details".*?</section>', initial, re.S)[0]
        for expected in ('Equity', 'Product review', 'backend', 'remote'):
            assert f'>{expected}<' in labels_block

        # Inline JSON label save returns normalized labels without clobbering status or overrides.
        json_res = client.post('/jobs/1', data={'csrf': csrf, 'labels': 'team-lead, follow-up'}, headers={'accept': 'application/json'})
        assert json_res.status_code == 200 and json_res.json() == {'labels': ['team-lead', 'follow-up']}
        # Native form fallback also still works.
        res = client.post('/jobs/1', data={'csrf': csrf, 'return_to': '/jobs/1', 'labels': 'team-lead, follow-up'}, follow_redirects=False)
        assert res.status_code == 303 and res.headers['location'].endswith('#position-details')
        after_labels = client.get('/jobs/1').text
        labels_block = re.search(r'id="position-details".*?</section>', after_labels, re.S)[0]
        for expected in ('Equity', 'Product review', 'backend', 'remote', 'team-lead', 'follow-up'):
            assert f'>{expected}<' in labels_block

        # Apply an inline per-criterion override inside Ratings & supporting evidence.
        res = client.post('/jobs/1', data={
            'csrf': csrf, 'return_to': '/jobs/1',
            'override_criterion': 'technical_fit', 'override_technical_fit': '9.5',
        }, follow_redirects=False)
        assert res.status_code == 303 and res.headers['location'].endswith('#finding-technical_fit')
        after_override = client.get('/jobs/1').text
        assert 'data-manual-override-badge' in after_override
        assert 'Manually adjusted' in after_override
        assert '9.5' in after_override
        # Personal labels were preserved when saving an override.
        assert 'team-lead, follow-up' in after_override

        # Reset that criterion back to the model result.
        res = client.post('/jobs/1', data={
            'csrf': csrf, 'return_to': '/jobs/1',
            'override_criterion': 'technical_fit', 'clear_override': '1',
        }, follow_redirects=False)
        assert res.status_code == 303
        after_reset = client.get('/jobs/1').text
        assert 'data-manual-override-badge' not in after_reset
        assert 'team-lead, follow-up' in after_reset


def test_detail_and_tracking_recover_freehire_posting_link_and_show_link_in_original_description(platform):
    db, key, alice, _ = platform
    long_description = '\n\n'.join(f'Paragraph {i}: detailed engineering scope and requirements.' for i in range(45))
    with Store(db) as store:
        slug = store.db.execute('SELECT public_slug FROM jobs WHERE id=1').fetchone()[0]
        with store.transaction():
            store.db.execute("UPDATE jobs SET original_url='', description=? WHERE id=1", (long_description,))
            store.db.execute(
                "INSERT INTO user_jobs (user_id,job_id,state,notes,labels_json,overrides_json,updated_at) VALUES (?,1,'applied','Keep note','[]','{}','2026-11-01T00:00:00+00:00') "
                "ON CONFLICT(user_id,job_id) DO UPDATE SET state='applied', notes='Keep note'",
                (alice,),
            )
            tracker.sync_state(store, alice, 1, 'applied')
        app_record = tracker.get(store, alice, 1)
        note_exports = exports.note_records(store, alice)['position_notes']
        expected_url = f'https://freehire.me/api/v1/go/{slug}?src=web'
        assert note_exports[0]['url'] == expected_url

    with TestClient(create_app(db, key)) as client:
        sign_in(client)
        detail_html = client.get('/jobs/1').text
        assert f'<div class="detail-actions"><a class="button primary" href="{expected_url}" target="_blank" rel="noopener noreferrer">Original posting ↗</a></div>' in detail_html
        desc_block = re.search(r'id="original-description".*?</details>', detail_html, re.S)[0]
        assert f'href="{expected_url}"' in desc_block
        assert 'Open original posting ↗' in desc_block
        assert 'Paragraph 44: detailed engineering scope and requirements.' in desc_block

        tracking_html = client.get(f"/tracking/{app_record['id']}").text
        assert f'href="{expected_url}"' in tracking_html
        assert 'Original posting ↗' in tracking_html





