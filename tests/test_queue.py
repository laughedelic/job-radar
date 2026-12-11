from job_radar.platform import notifications
"""Offline queue policy: age is a scheduling signal, never evidence of closure."""
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from job_radar.config import Search
from job_radar.ingestion.normalize import normalize
from job_radar.models import WireJob
from job_radar.platform.evaluation import evaluation_key, rule_assessment, screening_config, screening_key
from job_radar.platform.models import Assessment, Finding, Settings
from job_radar.platform.queue import QUEUE_REASONS, plan_queue, queue_metadata
from job_radar.platform.security import Vault
from job_radar.platform.run_execution import estimate_work, execute_run
from job_radar.platform.results import save_evaluation
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import sign_in

AT = datetime.now(UTC)


@pytest.fixture
def queue_store(tmp_path):
    with Store(tmp_path / 'queue.sqlite3') as store:
        alice = store.create_user('alice@example.test', 'a-long-test-password-only', True)
        bob = store.create_user('bob@example.test', 'a-long-test-password-only')
        store.search(Search(id='S01', name='Backend', geography='germany', seniority='senior', category=['backend'], queries=['title:"senior backend"']))
        from job_radar.platform import cv
        for owner in (alice,bob):
            options=store.settings(owner);options.target_roles='Backend engineering'
            store.save_settings(owner,options)
            cv.replace(store,Vault(tmp_path/'master.key'),owner,'none','cv.pdf',b'private-file','Built Python backend systems.')
        store.db.commit()
        yield store, alice, bob


def vacancy(store, payload, slug, days, **updates):
    data = payload | {'public_slug': slug, 'posted_at': (AT-timedelta(days=days)).isoformat()} | updates
    row = normalize(WireJob.model_validate(data), data)
    identity, _ = store.upsert(row, 'S01')
    for owner in store.db.execute('SELECT id FROM users').fetchall():
        store.db.execute("INSERT OR IGNORE INTO user_discoveries VALUES (?,?,'fixture')",(owner[0],identity))
    store.db.commit()
    return dict(store.db.execute('SELECT * FROM jobs WHERE id=?', (identity,)).fetchone())


def state(store, user, job, value, until=None, overrides=None):
    with store.db:
        store.db.execute('INSERT INTO user_jobs VALUES (?,?,?,?,?,?,?,?)', (user, job['id'], value, '', '[]', json.dumps(overrides or {}), until, AT.isoformat()))


def settings(store=None,owner=None,**kwargs):
    base=store.settings(owner) if store is not None else Settings()
    # Queue execution tests use offline rules unless a test selects a paid stage.
    return Settings.model_validate(base.model_dump() | {'screening':'rules','summaries':False} | kwargs)


def ids(plan):
    return [item.job['public_slug'] for item in plan.selected]


def test_fresh_posts_precede_recently_discovered_old_posts(queue_store, payload):
    store, alice, _ = queue_store
    vacancy(store, payload, 'newest', 1)
    vacancy(store, payload, 'second', 3)
    vacancy(store, payload, 'just-imported-old', 40)
    plan = plan_queue(store, alice, settings(store, alice, max_jobs=2), at=AT)
    assert ids(plan) == ['newest', 'second']
    assert plan.pending == 3 and plan.deferred == 0


def test_reserved_backlog_slots_and_borrowing(queue_store, payload):
    store, alice, _ = queue_store
    for day in range(1, 8):
        vacancy(store, payload, f'fresh-{day}', day)
    vacancy(store, payload, 'older', 40)
    assert ids(plan_queue(store, alice, settings(store, alice, max_jobs=5), at=AT)) == ['fresh-1', 'fresh-2', 'fresh-3', 'fresh-4', 'older']
    assert len(plan_queue(store, alice, settings(store, alice, max_jobs=20), at=AT).selected) == 8


def test_small_runs_carry_share_without_other_users_or_manual_runs(queue_store, payload):
    store, alice, bob = queue_store
    vacancy(store, payload, 'fresh', 1)
    old = vacancy(store, payload, 'older', 40)
    store.save_settings(alice, Settings.model_validate(store.settings(alice).model_dump() | settings(store, alice, max_jobs=1).model_dump(exclude={'cv_context','target_roles'})))
    for user, target, count in [(bob, None, 99), (alice, old['id'], 99), (alice, None, 3)]:
        run_id = store.enqueue(user, 'evaluate', target)
        with store.db:
            store.db.execute("UPDATE app_runs SET status='complete',ended_at=?,progress_json=? WHERE id=?", (AT.isoformat(), json.dumps({'evaluated': count}), run_id))
    assert ids(plan_queue(store, alice, store.settings(alice), at=AT)) == ['fresh']
    with store.db:
        store.db.execute("UPDATE app_runs SET progress_json=? WHERE user_id=? AND target_job_id IS NULL", (json.dumps({'evaluated': 4}), alice))
    assert ids(plan_queue(store, alice, store.settings(alice), at=AT)) == ['older']


def test_backlog_uses_owned_current_screening_and_age_decay(queue_store, payload):
    store, alice, bob = queue_store
    older = vacancy(store, payload, 'strong-older', 40)
    newer = vacancy(store, payload, 'weak-newer', 30)
    options = settings(store, alice, screening='jev', queue_backlog_percent=100, max_jobs=1)
    for user, job, rating in [(alice, older, 10), (alice, newer, 2), (bob, newer, 10)]:
        assessment = Assessment(stage='screened', findings=[Finding(criterion_id='technical_fit', value=rating, confidence=.9)])
        save_evaluation(store, user, job, screening_key(job, options), assessment, config=screening_config(options))
    assert ids(plan_queue(store, alice, options, at=AT)) == ['strong-older']
    changed = options.model_copy(update={'background': 'Different candidate'})
    assert ids(plan_queue(store, alice, changed, at=AT)) == ['weak-newer']
    # Extremely old high-fit roles lose to similarly promising recent roles.
    with store.db:
        store.db.execute('UPDATE jobs SET posted_at=? WHERE id=?', ((AT-timedelta(days=59)).isoformat(), older['id']))
    state(store, alice, newer, 'new', overrides={'technical_fit': 9})
    assert ids(plan_queue(store, alice, options, at=AT)) == ['weak-newer']


def test_age_limit_and_decided_jobs_remain_separate_from_explicit_old_job_review(queue_store, payload):
    store, alice, bob = queue_store
    edge = vacancy(store, payload, 'sixty', 60)
    old = vacancy(store, payload, 'sixty-one', 61)
    ancient = vacancy(store, payload, 'saved-old', 100)
    state(store, alice, ancient, 'want_to_apply')
    plan = plan_queue(store, alice, settings(store, alice), at=AT)
    assert set(ids(plan)) == {edge['public_slug']}
    assert plan.pending == 1 and plan.deferred == 2
    assert plan_queue(store, bob, settings(store, alice), at=AT).deferred == 2
    assert ids(plan_queue(store, alice, settings(store, alice), old['id'], at=AT)) == ['sixty-one']
    assert len(plan_queue(store, alice, settings(store, alice, queue_max_age_days=90), at=AT).selected) == 2
    assert not plan_queue(store,alice,settings(store,alice),ancient['id'],at=AT).selected
    assert store.db.execute('SELECT closed_at FROM jobs WHERE id=?', (old['id'],)).fetchone()[0] is None


@pytest.mark.parametrize('value,until,reason', [('ignore', None, 'ignore'), ('applied', None, 'applied'), ('new', '2999-01-01', None), ('want_to_apply', '2999-01-01', 'want_to_apply')])
def test_private_shortlist_controls_automatic_work(queue_store, payload, value, until, reason):
    store, alice, bob = queue_store
    job = vacancy(store, payload, 'job', 1)
    state(store, alice, job, value, until)
    plan = plan_queue(store, alice, settings(store, alice), at=AT)
    assert plan.items[0].queue['deferred'] == reason
    assert len(plan.selected) == (not reason)
    assert len(plan_queue(store, bob, settings(store, alice), at=AT).selected) == 1
    assert len(plan_queue(store, alice, settings(store, alice), job['id'], at=AT).selected) == (value=='new')


def test_closed_source_deferred_even_if_saved(queue_store, payload):
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'closed', 1, closed_at=(AT-timedelta(hours=1)).isoformat())
    state(store, alice, job, 'want_to_apply')
    plan = plan_queue(store, alice, settings(store, alice), at=AT)
    assert not plan.selected and plan.items[0].queue['deferred'] == 'source_closed'


@pytest.mark.parametrize('posted', [None, 'bad date', '9999-12-31T00:00:00+00:00'])
def test_unknown_dates_use_discovery_not_source_creation_or_last_seen(posted):
    job = {'posted_at': posted, 'first_seen_at': (AT-timedelta(days=61)).isoformat(),
           'source_created_at': AT.isoformat(), 'last_seen_at': AT.isoformat(), 'last_updated_at': AT.isoformat()}
    meta = queue_metadata(job, settings(), AT)
    assert meta['age_days'] == 61 and meta['age_basis'] == 'first_seen_at' and meta['deferred'] == 'age_limit'
    job['first_seen_at'] = 'bad date'
    assert queue_metadata(job, settings(), AT)['age_days'] is None


def test_date_offsets_naive_dates_and_rediscovery_preserve_posting_age(queue_store, payload):
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'rediscovered', 61)
    vacancy(store, payload, 'rediscovered', 61, description='Material update today')
    updated = dict(store.db.execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone())
    assert queue_metadata(updated, settings(store, alice), AT)['deferred'] == 'age_limit'
    assert updated['first_seen_at'] == job['first_seen_at']
    for value in [(AT-timedelta(days=15)).replace(tzinfo=None).isoformat(), (AT-timedelta(days=15)).astimezone(timezone(timedelta(hours=5))).isoformat()]:
        assert queue_metadata({'posted_at': value}, settings(store, alice), AT)['age_days'] == 15


def test_queue_controls_do_not_invalidate_either_cache(queue_store, payload):
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'cached', 100)
    before = settings(store, alice, screening='jev')
    after = settings(store, alice, screening='jev', queue_fresh_days=7, queue_max_age_days=90, queue_backlog_percent=50)
    assert evaluation_key(job, before) == evaluation_key(job, after)
    assert screening_key(job, before) == screening_key(job, after)
    save_evaluation(store, alice, job, evaluation_key(job, before), rule_assessment(job, before), before)
    plan = plan_queue(store, alice, after, at=AT)
    assert not plan.selected and plan.pending == plan.deferred == 0 and plan.items[0].complete


def test_estimate_and_execution_use_same_selection_and_snapshot_deferrals(queue_store, payload, tmp_path, monkeypatch):
    from job_radar.platform import run_execution as service
    store, alice, _ = queue_store
    for day in [1, 2, 3, 4, 5, 40, 61]:
        vacancy(store, payload, f'job-{day}', day)
    options = settings(store, alice, max_jobs=5)
    store.save_settings(alice, options)
    selected = ids(plan_queue(store, alice, options))
    estimate = estimate_work(store, alice, options)
    assert estimate['planned_jobs'] == 5 and estimate['pending'] == 6 and estimate['deferred'] == 1
    processed = []
    original = service.save_evaluation
    def capture(store, user_id, job, *args, **kwargs):
        processed.append(job['public_slug'])
        return original(store, user_id, job, *args, **kwargs)
    monkeypatch.setattr(service, 'save_evaluation', capture)
    run_id = store.enqueue(alice, 'evaluate')
    assert execute_run(store, Vault(tmp_path / 'master.key'), store.claim()) == 'partial'
    assert processed == selected
    snapshots = store.run_results(alice, run_id)
    old = next(j for j in snapshots if j['queue']['deferred'])
    assert old['queue']['deferred'] == 'age_limit' and old['pending']
    progress = json.loads(store.db.execute('SELECT progress_json FROM app_runs WHERE id=?', (run_id,)).fetchone()[0])
    assert progress['evaluated'] == 5 and progress['pending'] == 1 and progress['deferred'] == 1
    store.save_settings(alice, settings(store, alice, queue_max_age_days=90))
    assert next(j for j in store.run_results(alice, run_id) if j['id'] == old['id'])['queue']['deferred'] == 'age_limit'
    assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_only_deferred_work_completes_without_spending_and_manual_run_works(queue_store, payload, tmp_path):
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'very-old', 100)
    store.save_settings(alice, settings(store, alice))
    vault = Vault(tmp_path / 'master.key')
    run_id = store.enqueue(alice, 'evaluate')
    assert execute_run(store, vault, store.claim()) == 'complete'
    assert store.run_results(alice, run_id)[0]['queue']['deferred'] == 'age_limit'
    assert not store.db.execute('SELECT 1 FROM evaluations').fetchone()
    run_id = store.enqueue(alice, 'evaluate', job['id'])
    assert execute_run(store, vault, store.claim()) == 'complete'
    assert store.run_results(alice, run_id)[0]['pending'] is False


def test_age_deferred_cached_jobs_remain_unannounced_after_a_personal_decision(queue_store, payload, tmp_path, monkeypatch):
    from job_radar.platform import run_execution as service
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'old-match', 100)
    options = settings(store, alice, telegram_enabled=True, telegram_chat='123', notify_review=True)
    assessment = Assessment(findings=[Finding(criterion_id=c.id, value='met' if c.kind == 'requirement' else 9 if c.kind == 'rating' else c.options[0]) for c in options.criteria])
    save_evaluation(store, alice, job, evaluation_key(job, options), assessment, options)
    store.save_settings(alice, options)
    run_id = store.enqueue(alice, 'notify')
    # Persist an intent without making any Telegram request.
    monkeypatch.setattr(notifications, 'send_delivery', lambda *a, **k: None)
    vault = Vault(tmp_path / 'master.key')
    quiet=notifications.notify(store,vault,alice,run_id,options,{},'complete')
    assert not json.loads(quiet['payload_json'])['jobs']
    with store.db:store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(run_id,))
    state(store, alice, job, 'want_to_apply')
    run_id=store.enqueue(alice,'notify')
    result=notifications.notify(store,vault,alice,run_id,options,{},'complete')
    assert result['status']=='queued' and not json.loads(result['payload_json'])['jobs']


@pytest.mark.parametrize('new_state', ['ignore', 'applied', 'want_to_apply'])
def test_status_change_during_run_prevents_later_processing(queue_store, payload, tmp_path, monkeypatch, new_state):
    from job_radar.platform import run_execution as service
    store, alice, _ = queue_store
    later = vacancy(store, payload, 'later', 2)
    vacancy(store, payload, 'first', 1)
    store.save_settings(alice, settings(store, alice))
    original = service.save_evaluation
    processed = []
    def capture(store, user_id, job, *args, **kwargs):
        processed.append(job['public_slug'])
        state(store, alice, later, new_state)
        return original(store, user_id, job, *args, **kwargs)
    monkeypatch.setattr(service, 'save_evaluation', capture)
    run_id = store.enqueue(alice, 'evaluate')
    assert execute_run(store, Vault(tmp_path / 'master.key'), store.claim()) == 'complete'
    assert processed == ['first']
    result = next(j for j in store.run_results(alice, run_id) if j['id'] == later['id'])
    assert result['queue']['deferred'] == new_state and result['pending']


@pytest.mark.parametrize('share,expected', [(0, 'fresh'), (100, 'older-lane-newer')])
def test_extreme_shares_only_select_unreviewed_inbox_jobs(queue_store, payload, share, expected):
    store, alice, _ = queue_store
    vacancy(store, payload, 'fresh', 1)
    saved = vacancy(store, payload, 'old', 50)
    vacancy(store, payload, 'older-lane-newer', 20)
    state(store, alice, saved, 'want_to_apply')
    assert ids(plan_queue(store, alice, settings(store, alice, max_jobs=1, queue_backlog_percent=share), at=AT)) == [expected]


def test_collection_uses_snapshotted_personal_age_window(queue_store, tmp_path, monkeypatch):
    from job_radar.platform import run_execution as service
    from job_radar.platform.discovery import preset
    store, alice, _ = queue_store
    with store.transaction():
        store.save_settings(alice, settings(store, alice, searches=preset('backend'), queue_max_age_days=90))
        store.initialize_search(alice)
    observed = []
    monkeypatch.setattr(service.discovery, 'collect', lambda store, source, frozen, *a, **kw: observed.append(frozen.queue_max_age_days) or [])
    store.enqueue(alice, 'collect')
    run = store.claim()
    store.save_settings(alice, settings(store, alice, queue_max_age_days=30))
    assert execute_run(store, Vault(tmp_path / 'master.key'), run) == 'complete'
    assert observed == [90]


def test_dashboard_config_validation_and_tenant_ownership(queue_store, payload, tmp_path):
    store, alice, bob = queue_store
    vacancy(store, payload, 'old-job', 100)
    with TestClient(create_app(tmp_path / 'queue.sqlite3', tmp_path / 'master.key')) as client:
        csrf = sign_in(client)
        data = {'csrf': csrf, 'screening': 'rules', 'queue_fresh_days': '7', 'queue_max_age_days': '90', 'queue_backlog_percent': '30'}
        assert client.post('/connections', data=data).status_code == 200
        assert client.post('/preferences/search', data=data).status_code == 200
        assert store.settings(alice).queue_max_age_days == 90
        assert store.settings(bob).queue_max_age_days == 60
        assert client.post('/preferences/search', data=data | {'queue_fresh_days': '100'}).status_code == 400
        assert store.settings(alice).queue_fresh_days == 7
        assert '1 deferred' in client.get('/runs').text
        assert 'Beyond your automatic age limit' in client.get('/jobs/1').text
        assert client.post('/runs', data={'csrf': csrf, 'mode': 'evaluate'}).status_code == 200
        run = store.claim()
        assert execute_run(store, Vault(tmp_path / 'master.key'), run) == 'complete'
        assert 'Beyond your automatic age limit' in client.get('/runs/' + run['id']).text


@pytest.mark.parametrize('changes', [{'queue_fresh_days': 0}, {'queue_max_age_days': 366}, {'queue_backlog_percent': -1}, {'queue_backlog_percent': 101}, {'queue_fresh_days': 61}])
def test_settings_boundaries(changes):
    with pytest.raises(ValidationError):
        Settings(**changes)


def test_location_prefilter_skips_only_postings_tagged_outside_every_destination(queue_store, payload):
    store, alice, bob = queue_store
    oslo = settings(store, alice, location_setup={'base_city': 'Oslo', 'destinations': [{'country': 'NO', 'city': 'Oslo', 'modes': ['hybrid', 'remote']}]})
    tagged = lambda slug, countries, regions: vacancy(store, payload, slug, 3, countries=countries, regions=regions)
    us_only, apac = tagged('us-only', ['us'], ['north_america']), tagged('apac', ['in', 'sg'], ['apac'])
    kept = [tagged('europe', ['de', 'es'], ['eu']),  # a source region containing Norway
            tagged('norway', ['no', 'us'], ['eu', 'north_america']),
            tagged('untagged', [], []),
            tagged('worldwide', ['us'], ['global', 'north_america']),
            tagged('us-or-europe', ['us'], ['eu', 'north_america']),
            tagged('unknown-region', ['us'], ['north_america', 'europe'])]  # unrecognized tags may cover
    deferred = lambda job, options=oslo: queue_metadata(job, options, AT)['deferred']
    assert deferred(us_only) == deferred(apac) == 'outside_destinations'
    assert QUEUE_REASONS['outside_destinations'] == 'Source location tags list only places outside your destinations'
    assert [deferred(job) for job in kept] == [None] * len(kept)
    # Explicit review, the owner's opt-out and destinations without a known source region bypass it.
    assert queue_metadata(us_only, oslo, AT, explicit=True)['deferred'] is None
    assert deferred(us_only, oslo.model_copy(update={'location_prefilter': False})) is None
    assert deferred(us_only, settings(store, alice, location_setup={'destinations': [{'country': 'TR', 'modes': ['remote']}]})) is None
    assert deferred(us_only, settings(store, alice, location_setup={'destinations': [{'country': 'US', 'modes': ['remote']}]})) is None
    assert deferred(us_only, settings(store, alice, location_setup={'destinations': [{'country': 'CU', 'modes': ['remote']}]})) is None
    # Plain "Europe" maps to the source's `eu` region, which may still include the UK.
    london = settings(store, alice, location_setup={'destinations': [{'country': 'GB', 'modes': ['remote']}]})
    assert deferred(kept[0], london) is None and deferred(us_only, london) == 'outside_destinations'
    plan = plan_queue(store, alice, oslo, at=AT)
    selected = {item.job['id'] for item in plan.selected}
    assert {us_only['id'], apac['id']}.isdisjoint(selected) and {job['id'] for job in kept} <= selected
    assert plan.deferred == 2 and plan.pending == len(kept)
    # Another owner's defaults (Germany, remote) keep their own scope.
    assert deferred(us_only, settings(store, bob)) == 'outside_destinations' and deferred(kept[0], settings(store, bob)) is None


def test_runs_queued_before_the_location_prefilter_keep_it_off():
    from job_radar.platform.run_execution import run_settings
    historical = Settings().model_dump(mode='json')
    historical.pop('location_prefilter')
    assert run_settings(json.dumps(historical)).location_prefilter is False
    assert run_settings(Settings().model_dump_json()).location_prefilter is True


def test_age_from_discovery_treats_long_open_postings_as_new_when_first_found(queue_store, payload):
    store, alice, _ = queue_store
    job = vacancy(store, payload, 'long-open', 392)
    job['first_seen_at'] = (AT - timedelta(days=2)).isoformat()
    by_posting = settings(store, alice)
    assert queue_metadata(job, by_posting, AT)['deferred'] == 'age_limit'
    fresh = queue_metadata(job, by_posting.model_copy(update={'queue_age_basis': 'discovered'}), AT)
    assert fresh == {'age_days': 2, 'age_basis': 'first_seen_at', 'posting_dated': True, 'deferred': None, 'lane': 'fresh'}
    # Discovery time never moves a posting into the future, and other signals still apply.
    job['first_seen_at'] = (AT + timedelta(days=1)).isoformat()
    assert queue_metadata(job, by_posting.model_copy(update={'queue_age_basis': 'discovered'}), AT)['age_basis'] == 'posted_at'


def test_search_draft_samples_follow_the_effective_source_window():
    from job_radar.platform import search_suggestions
    base = Settings()
    assert search_suggestions.profile_hash(base) == search_suggestions.profile_hash(base.model_copy(update={'source_window_days': base.queue_max_age_days}))
    assert search_suggestions.profile_hash(base) != search_suggestions.profile_hash(base.model_copy(update={'source_window_days': 365}))
