"""Explicit execution choice, setup-ready startup and exact interval authority."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from job_radar.platform import operations, scheduling
from job_radar.platform.evaluation import evaluation_key
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from job_radar.web.setup import configuration_checklist
from test_dashboard import platform, sign_in
from test_scheduling_and_unsubscribe import CLOCK, ready
from test_setup import checked


def test_unselected_mode_is_visible_and_get_never_activates_suggested_daily_default(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        ready(store,alice)
        before=store.settings(alice).model_dump_json()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        for _ in range(2):
            page=client.get('/overview')
            assert not checked(page.text,'schedule')
            assert 'Choose manual or automatic' in page.text
            assert not page.context['configuration']['ready']
            form=client.get('/connections?section=schedule')
            assert 'name="mode" value="automatic" required checked' in form.text
            assert 'name="interval_value" min="1" max="8760" step="1" required value="1"' in form.text
            assert 'value="days" selected' in form.text
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM pipeline_schedules').fetchone()
            assert not scheduling.tick(store)
        assert client.post('/connections/schedule',data={'csrf':csrf,'schedule_editor':'2'}).status_code==400
        result=client.post('/connections/schedule',data={'csrf':csrf,'schedule_editor':'2','mode':'manual','user_id':bob})
        assert result.status_code==200
        page=client.get('/overview')
        assert page.context['configuration']['ready'] and 'overview-configuration-heading' not in page.text
        assert 'Run pipeline' in page.text and 'data-pipeline-state="manual"' in page.text and 'Manual runs only' in page.text
    with Store(db) as store:
        assert scheduling.get(store,alice)['mode_selected']
        assert not scheduling.get(store,alice)['enabled']
        assert not scheduling.get(store,bob)['mode_selected']
        assert store.settings(alice).model_dump_json()==before
        for table in ['app_runs','usage_ledger','deliveries','email_deliveries']:
            assert not store.db.execute('SELECT 1 FROM '+table).fetchone()


@pytest.mark.parametrize('block,reason',[
    ('profile','setup'),('search','search'),('key','credential'),('key_check','credential'),
    ('budget','budget'),('email','notifications'),('telegram','notifications'),('commands','telegram-commands'),
])
def test_first_run_waits_for_the_same_saved_setup_as_overview_and_starts_once(platform,block,reason):
    db,key,alice,_=platform
    with Store(db) as store:
        original=ready(store,alice).model_copy(deep=True)
        settings=original.model_copy(deep=True)
        if block=='profile': settings.target_roles=''
        if block in {'key','key_check','budget'}:settings.summaries=True
        if block=='budget':settings.run_budget=0
        if block=='email':settings.email_enabled=True
        if block=='telegram':settings.telegram_enabled=True
        if block=='commands':settings.telegram_commands_enabled=True
        store.save_settings(alice,settings)
        with store.transaction():
            if block=='search':store.db.execute('UPDATE workspace_state SET search_initialized=0 WHERE user_id=?',(alice,))
            if block=='email':store.db.execute('UPDATE users SET email_verified_at=NULL WHERE id=?',(alice,))
        if block in {'key_check','budget'}:
            store.save_secret(alice,'anthropic','synthetic-key',Vault(key))
        if block=='key_check':
            with store.transaction():
                store.db.execute("INSERT INTO connection_checks VALUES (?,'anthropic',?,'invalid','now')",(alice,store.secret_status(alice)['anthropic']))
        scheduling.save(store,alice,True,4,CLOCK,unit='hours',start_when_ready=True)
        assert scheduling.get(store,alice)['first_run_pending']
        assert scheduling.get(store,alice)['next_run_at'] is None
        assert not configuration_checklist(store,alice,store.settings(alice))['ready']
        assert not scheduling.tick(store,CLOCK)
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
        store.save_settings(alice,original)
        with store.transaction():store.initialize_search(alice)
        assert configuration_checklist(store,alice,store.settings(alice))['ready']
        # Even once setup is ready, the worker waits for explicit confirmation on Overview.
        assert not scheduling.tick(store,CLOCK+11)
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
    with TestClient(create_app(db,key)) as web:
        csrf=sign_in(web)
        overview=web.get('/overview').text
        assert 'Ready to start your first pipeline' in overview
        assert 'Start first pipeline &amp; activate schedule' in overview
        started=web.post('/runs',data={'csrf':csrf,'mode':'pipeline','return_to':'/overview'},follow_redirects=False)
        assert started.status_code==303 and started.headers['location']=='/overview'
    with Store(db) as store:
        schedule=scheduling.get(store,alice)
        assert not schedule['first_run_pending']
        assert schedule['next_run_at'] is not None and schedule['next_run_at'] > time.time()+3*3600
        assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0]==1
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_hourly_cadence_equivalent_units_admin_hold_and_manual_cancellation(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        ready(store,bob)
        scheduling.save(store,bob,True,24,CLOCK,unit='hours')
        scheduling.save(store,bob,True,1,CLOCK+100,unit='days')
        assert scheduling.get(store,bob)['next_run_at']==CLOCK+86400
        scheduling.save(store,bob,True,2,CLOCK+200,unit='hours')
        assert scheduling.get(store,bob)['next_run_at']==CLOCK+200+7200
        with store.transaction():operations.pause(store,alice,bob,True)
        scheduling.save(store,bob,True,1,CLOCK+300,unit='hours',start_when_ready=True)
        assert scheduling.get(store,bob)['next_run_at'] is None
        assert not scheduling.tick(store,CLOCK+999999)
        with store.transaction():operations.pause(store,alice,bob,False)
        assert time.time()+3590 < scheduling.get(store,bob)['next_run_at'] < time.time()+3610
        # Releasing an administrative hold keeps the one-interval restart policy.
        due=scheduling.get(store,bob)['next_run_at']
        identity=scheduling.tick(store,due)
        assert identity
        scheduling.save(store,bob,False,1,due+1,unit='hours')
        assert store.db.execute('SELECT status FROM app_runs WHERE id=?',(identity,)).fetchone()[0]=='cancelled'
        assert scheduling.get(store,bob)['mode_selected'] and not scheduling.get(store,bob)['enabled']


@pytest.mark.parametrize('unit,value',[('hours',0),('hours',8761),('days',366),('weeks',1),('hours',True),('days',1.5)])
def test_interval_bounds_are_enforced_below_the_form(platform,unit,value):
    with Store(platform[0]) as store:
        with pytest.raises(ValueError):scheduling.save(store,platform[2],True,value,unit=unit)
        assert not store.db.execute('SELECT 1 FROM pipeline_schedules').fetchone()


def test_new_form_exact_units_owner_auth_and_semantic_keys(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        data={'csrf':csrf,'schedule_editor':'2','mode':'automatic','interval_value':'12','interval_unit':'hours'}
        with Store(db) as store:
            settings=store.settings(alice)
            job=dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
            semantic=evaluation_key(job,settings)
        assert client.post('/connections/schedule',data=data|{'csrf':'wrong'}).status_code==403
        assert client.post('/connections/schedule',data=data,headers={'origin':'https://elsewhere.test'}).status_code==403
        for update in [{'mode':'bad'},{'interval_value':'1.2'},{'interval_value':'0'},{'interval_value':'8761'},
                       {'interval_unit':'weeks'},{'interval_value':'366','interval_unit':'days'}]:
            assert client.post('/connections/schedule',data=data|update).status_code==400
        assert client.post('/connections/schedule',data=data|{'user_id':bob}).status_code==200
        with Store(db) as store:
            assert scheduling.get(store,alice)['interval_unit']=='hours'
            assert scheduling.get(store,alice)['first_run_pending']
            assert not scheduling.get(store,bob)['mode_selected']
            assert evaluation_key(job,store.settings(alice))==semantic
            with store.transaction():store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?',(alice,))
        # Routine schedule cadence edits no longer require password re-auth.
        assert client.post('/connections/schedule',data=data|{'interval_value':'6'}).status_code==200
        assert client.post('/connections/schedule',data=data|{'interval_value':'1','interval_unit':'days'}).status_code==200
        assert client.post('/connections/schedule',data={'csrf':csrf,'schedule_editor':'2','mode':'manual'}).status_code==200
        assert client.post('/connections/schedule',data=data).status_code==200
        with Store(db) as store:
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()


def test_forward_migration_preserves_enabled_cadence_and_never_opts_in_manual_accounts(tmp_path):
    source=Path(__file__).parents[1]/'src/job_radar/storage/migrations'
    path=tmp_path/'upgrade.sqlite3'
    # Construct the immediately previous supported schema, then let Store apply 005.
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('CREATE TABLE schema_migrations(version TEXT PRIMARY KEY,applied_at TEXT NOT NULL)')
        for migration in sorted(source.glob('*.sql')):
            if migration.name >= '005_':break
            db.executescript(migration.read_text())
            db.execute('INSERT INTO schema_migrations VALUES (?,?)',(migration.name,'before'))
        for owner,enabled in [('automatic',1),('manual',0),('held',1)]:
            db.execute("INSERT INTO users(id,email,password_hash,is_admin,created_at) VALUES (?,?,?,0,'before')",(owner,owner+'@example.test','synthetic'))
            db.execute("INSERT INTO pipeline_schedules(user_id,enabled,interval_days,next_run_at,admin_paused,updated_at) VALUES (?,?,3,?,?,'before')",(owner,enabled,None if owner=='held' else CLOCK,owner=='held'))
    with Store(path) as store:
        automatic=scheduling.get(store,'automatic')
        assert automatic['enabled'] and automatic['mode_selected'] and not automatic['first_run_pending']
        assert automatic['interval_value']==3 and automatic['interval_unit']=='days' and automatic['next_run_at']==CLOCK
        assert not scheduling.get(store,'manual')['mode_selected']
        held=scheduling.get(store,'held')
        assert held['admin_paused'] and held['next_run_at'] is None and held['mode_selected']
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()


def test_schedule_save_does_not_require_recent_auth_and_starts_no_implicit_run(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        with Store(db) as store:
            scheduling.save(store,alice,False,1)
            with store.transaction():store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?',(alice,))
        response=client.post('/connections/schedule',data={
            'csrf':csrf,'schedule_editor':'2','mode':'automatic','interval_value':'2','interval_unit':'days'})
        assert response.status_code==200
        with Store(db) as store:
            assert scheduling.get(store,alice)['enabled']
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()


def test_first_run_worker_waits_for_setup_and_does_not_replay_a_failed_run(platform,monkeypatch):
    from job_radar.platform import worker
    db,key,alice,_=platform
    with Store(db) as store:
        settings=ready(store,alice)
        settings.target_roles=''
        store.save_settings(alice,settings)
        scheduling.save(store,alice,True,1,start_when_ready=True)
    called=[]
    def execute(store,vault,run,*_):
        called.append(run['id'])
        with store.transaction():store.db.execute("UPDATE app_runs SET status='failed' WHERE id=?",(run['id'],))
    monkeypatch.setattr(worker,'execute_run',execute)
    worker.worker(db,key,once=True)
    assert not called
    with Store(db) as store:
        settings=store.settings(alice)
        settings.target_roles='Backend engineer'
        store.save_settings(alice,settings)
    # Setup is ready, but first run stays paused until explicit user confirmation.
    worker.worker(db,key,once=True)
    assert not called
    with Store(db) as store:
        store.enqueue(alice,'pipeline')
    worker.worker(db,key,once=True)
    worker.worker(db,key,once=True)
    assert len(called)==1
    with Store(db) as store:
        assert not scheduling.get(store,alice)['first_run_pending']
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


@pytest.mark.parametrize('choose_before_manual',[True,False])
def test_manual_pipeline_consumes_first_run_intent_without_an_immediate_duplicate(platform,choose_before_manual):
    db,key,alice,_=platform
    stamp=time.time()
    with Store(db) as store:
        ready(store,alice)
        if choose_before_manual:
            scheduling.save(store,alice,True,2,unit='hours',start_when_ready=True)
        manual=store.enqueue(alice,'pipeline')
        if not choose_before_manual:
            scheduling.save(store,alice,True,2,unit='hours',start_when_ready=True)
        schedule=scheduling.get(store,alice)
        assert not schedule['first_run_pending']
        assert schedule['last_run_id'] is None  # Disabling must not cancel this manual run.
        assert stamp+7190 < schedule['next_run_at'] < time.time()+7210
        with store.transaction():store.db.execute("UPDATE app_runs SET status='complete' WHERE id=?",(manual,))
        assert not scheduling.tick(store,stamp+60)
        assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0]==1
        assert scheduling.tick(store,schedule['next_run_at'])


def test_manual_start_intent_rolls_back_with_its_run(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        ready(store,alice)
        scheduling.save(store,alice,True,1,start_when_ready=True)
        before=scheduling.get(store,alice)
        with pytest.raises(RuntimeError):
            with store.transaction():
                store.enqueue(alice,'pipeline')
                raise RuntimeError('Abort outer operation')
        assert scheduling.get(store,alice)==before
        assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()


@pytest.mark.parametrize('fail_reply',[False,True])
def test_private_bot_pipeline_also_satisfies_initial_startup(platform,fail_reply):
    from job_radar.platform import bot
    from test_bot import enable,sync,update,KEY,CLOCK,ORIGIN
    db,key,alice,_=platform
    with Store(db) as store:
        ready(store,alice)
        vault=Vault(key)
        enable(store,vault,alice)
        sync(store,vault)
        scheduling.save(store,alice,True,1,start_when_ready=True)
        before=scheduling.get(store,alice)
        if fail_reply:
            with store.transaction():
                store.db.execute("CREATE TRIGGER fail_reply BEFORE INSERT ON telegram_command_updates BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
            with pytest.raises(sqlite3.IntegrityError):bot.accept_update(store,vault,KEY,update(),ORIGIN,CLOCK)
            assert scheduling.get(store,alice)==before
            assert not store.db.execute('SELECT 1 FROM app_runs').fetchone()
            return
        bot.accept_update(store,vault,KEY,update(),ORIGIN,CLOCK)
        schedule=scheduling.get(store,alice)
        assert not schedule['first_run_pending']
        assert schedule['next_run_at']>time.time()+86390
        assert schedule['last_run_id'] is None
        assert store.db.execute('SELECT count(*) FROM app_runs').fetchone()[0]==1
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()
