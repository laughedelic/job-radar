"""Current-result selection, live corrections and first-start failure boundaries."""
import json
import stat
import subprocess
import sys
import threading

import httpx
import pytest

from job_radar.platform import applications, security
from job_radar.platform.evaluation import Evaluator, JobAssessmentError, context, evaluation_key, rule_assessment
from job_radar.platform.inbox import inbox
from job_radar.platform.models import Assessment, Criterion, Finding, Settings
from job_radar.platform.queue import plan_queue
from job_radar.platform.results import save_evaluation
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.platform.workspace import Baselines
from test_dashboard import platform, run_job
from anthropic_fakes import client as fake_client, content, envelope, is_screening, kind, replace_content, reply


def correct(store, owner, value):
    with store.transaction():
        store.db.execute('''INSERT INTO user_jobs(user_id,job_id,overrides_json,updated_at) VALUES (?,1,?,?)
            ON CONFLICT(user_id,job_id) DO UPDATE SET overrides_json=excluded.overrides_json''',
            (owner, json.dumps({'location': value}), '2026-11-17'))


def screening_failure(request):
    response = reply(request)
    if not is_screening(request):
        return response
    data = content(response)
    data['answers']['location'] = {'choice': 'unmet', 'confidence': .99}
    data['answers']['location__evidence'] = {'choice': 'p1', 'confidence': .99}
    return replace_content(response, data)


@pytest.mark.parametrize('value,requests,excluded', [('met', 2, 0), ('unknown', 2, 0), ('unmet', 1, 1)])
@pytest.mark.parametrize('during_screening', [False, True])
def test_live_corrections_govern_brief_selection_and_run_counters(platform, value, requests, excluded, during_screening):
    db, key, owner, _ = platform
    calls = []
    with Store(db) as store:
        settings = store.settings(owner)
        settings.screening, settings.auto_reject = 'jev', True
        store.save_settings(owner, settings)
        vault = Vault(key)
        store.save_secret(owner, 'anthropic', 'fake-anthropic-only-key', vault)
        if not during_screening:
            correct(store, owner, value)
        def transport(request):
            calls.append(kind(request))
            if during_screening and is_screening(request):
                with Store(db) as other:
                    correct(other, owner, value)
            return screening_failure(request)
        with fake_client(transport) as client:
            status, run = run_job(store, vault, owner, client)
        assert status == 'complete' and len(calls) == requests
        progress = json.loads(store.db.execute('SELECT progress_json FROM app_runs WHERE id=?', (run['id'],)).fetchone()[0])
        result = store.run_results(owner, run['id'])[0]
        assert progress['excluded'] == excluded
        assert (result['ranking']['status'] == 'excluded') == bool(excluded)
        assert not result['pending']


def test_correcting_a_skipped_brief_recovers_without_repeating_screening(platform):
    db, key, owner, _ = platform
    calls, baselines = [], Baselines()
    def transport(request):
        calls.append(kind(request))
        return screening_failure(request)
    with Store(db) as store, fake_client(transport) as client:
        correct(store, owner, 'unmet')  # Only explicit corrections can skip verification.
        settings = store.settings(owner)
        settings.screening = 'jev'
        store.save_settings(owner, settings)
        vault = Vault(key)
        store.save_secret(owner, 'anthropic', 'fake-anthropic-only-key', vault)
        assert run_job(store, vault, owner, client)[0] == 'complete'
        current = inbox(store, owner, baselines=baselines, full=False)[0]
        assert not current['pending'] and current['assessment']['stage'] == 'brief_skipped'
        correct(store, owner, 'met')
        current = inbox(store, owner, baselines=baselines, full=False)[0]
        assert current['pending'] and plan_queue(store, owner, settings).selected
        assert calls == ['screening']  # Reading/editing never starts work.
        assert run_job(store, vault, owner, client)[0] == 'complete'
        assert calls == ['screening', 'text']
        assert not inbox(store, owner, baselines=baselines, full=False)[0]['pending']
        assert run_job(store, vault, owner, client)[0] == 'complete'
        assert len(calls) == 2


@pytest.mark.parametrize('prepared', [False, True])
def test_reverted_settings_select_current_cache_and_fingerprint_its_actual_payload(platform, prepared):
    db, _, owner, other = platform
    with Store(db) as store:
        settings = store.settings(owner)
        job = dict(store.db.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        current_key = evaluation_key(job, settings)
        result = Assessment(findings=[Finding(criterion_id='technical_fit', value=8, confidence=.9)], summary='Cached A')
        save_evaluation(store, owner, job, current_key, result, settings)
        changed = settings.model_copy(update={'additional_skills':'Rust'})
        save_evaluation(store, owner, job, evaluation_key(job, changed), result.model_copy(update={'summary':'Cached B'}), changed)
        save_evaluation(store, other, job, current_key, result.model_copy(update={'summary':'Other owner private result'}), settings)
        reads = {'baselines':Baselines(), 'full':False} if prepared else {}
        current = inbox(store, owner, settings, **reads)[0]
        assert not current['stale'] and not current['pending']
        assert current['assessment']['summary'] == 'Cached A'
        assert current['evaluated_at'] == store.db.execute('SELECT created_at FROM evaluations WHERE user_id=? AND evaluation_key=?', (owner, current_key)).fetchone()[0]
        with store.transaction():
            store.db.execute('UPDATE evaluations SET result_json=? WHERE user_id=? AND evaluation_key=?',
                (result.model_copy(update={'summary':'Corrected A'}).model_dump_json(), owner, current_key))
        assert inbox(store, owner, settings, **reads)[0]['assessment']['summary'] == 'Corrected A'
        assert not plan_queue(store, owner, settings).selected
        with store.transaction():
            applications.sync_state(store, owner, 1, 'applied')
        assert applications.get(store, owner, 1)['match_at_apply'] == 8


@pytest.mark.parametrize('title', ['Designer', 'Principal Engineer', 'Consultant'])
@pytest.mark.parametrize('mode', ['hybrid', 'remote', 'onsite'])
def test_dashboard_attendance_is_independent_of_cli_geography_and_role(row, title, mode):
    job = row | {'title':title, 'location':'London, United Kingdom', 'countries':'["GB"]',
                 'work_mode':mode, 'description':'The supplied posting states its work arrangement.'}
    assessment = rule_assessment(job, Settings())
    assert next(f.value for f in assessment.findings if f.criterion_id == 'work_mode') == mode
    assert 'role_title' not in assessment.model_dump_json()


def test_explicit_attendance_overrides_remote_source_tags_without_cli_cache_coupling(row, monkeypatch):
    import job_radar.filtering.classifier as classifier
    settings = Settings()
    job = row | {'location':'London', 'countries':'["GB"]', 'description':'This hybrid role requires two days in the office per week.'}
    original = evaluation_key(job, settings)
    monkeypatch.setattr(classifier, 'VERSION', 'a-cli-only-change')
    assert evaluation_key(job, settings) == original
    result = rule_assessment(job, settings)
    assert next(f.value for f in result.findings if f.criterion_id == 'work_mode') == 'hybrid'
    assert 'requires some office attendance' in result.summary


@pytest.mark.parametrize('answer', ['fit', 'fit__evidence', '__benefit_bonus', '__benefit_equity__evidence', '__product_caution'])
# NaN and infinity cannot arrive: the JSON parser rejects non-finite numbers first.
@pytest.mark.parametrize('invalid', [-.1, 1.01, 2, 10**400])
def test_each_jev_confidence_is_bounded_before_combining(row, answer, invalid):
    settings = Settings(product_anti_interests='Gambling', criteria=[Criterion(id='fit', name='Fit', kind='rating', instructions='Compare explicit technical scope.')])
    answers = {'fit':{'score':1.6, 'confidence':.99}, 'fit__evidence':{'choice':'p1', 'confidence':.99}}
    answers.setdefault(answer, {})['confidence'] = invalid
    with fake_client(reply) as client:
        evaluator = Evaluator(None, None, 'owner', 'run', settings, client=client)
        evaluator.request = lambda *_: envelope({'answers':answers})
        if answer.startswith('__'):
            result = evaluator.jev(context(row, settings))
            field = 'product_caution' if answer.startswith('__product_') else 'equity' if 'equity' in answer else 'bonus'
            assert field in result.issues and getattr(result,field).value == 'unknown'
            assert result.findings[0].value == 8
        else:
            with pytest.raises(JobAssessmentError):evaluator.jev(context(row, settings))


@pytest.mark.parametrize('invalid', [-1, 2.01, 10**400])
def test_jev_rejects_invalid_score_scale_before_float_conversion(row, invalid):
    settings = Settings(criteria=[Criterion(id='fit', name='Fit', kind='rating', instructions='Compare explicit technical scope.')])
    with fake_client(reply) as client:
        evaluator = Evaluator(None, None, 'owner', 'run', settings, client=client)
        evaluator.request = lambda *_: envelope({'answers':{'fit':{'score':invalid}, 'fit__evidence':{'choice':'p1'}}})
        with pytest.raises(JobAssessmentError):
            evaluator.jev(context(row, settings))


def test_concurrent_key_creators_publish_only_complete_keys_and_use_one_winner(tmp_path, monkeypatch):
    path = tmp_path/'master.key'
    ready, release = threading.Event(), threading.Event()
    original = security.os.link
    def delayed(source, target):
        if threading.current_thread().name == 'first-key-creator':
            ready.set()
            assert release.wait(5)
        return original(source, target)
    monkeypatch.setattr(security.os, 'link', delayed)
    values, errors = [], []
    def first():
        try: values.append(Vault(path))
        except Exception as exc: errors.append(exc)
    thread = threading.Thread(target=first, name='first-key-creator')
    thread.start()
    try:
        assert ready.wait(5) and not path.exists()
        second = Vault(path)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and not errors and len(values) == 1
    encrypted = values[0].encrypt('owner', 'anthropic', 'private-test-key')
    assert second.decrypt('owner', 'anthropic', encrypted) == 'private-test-key'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob('.master.key.*'))


def test_crash_before_key_publication_leaves_startup_recoverable(tmp_path):
    path = tmp_path/'master.key'
    script = '''import os, sys
from job_radar.platform import security
security.os.link = lambda *args: os._exit(7)
security.Vault(sys.argv[1])
'''
    result = subprocess.run([sys.executable, '-c', script, str(path)], check=False, capture_output=True)
    assert result.returncode == 7 and not path.exists()
    vault = Vault(path)
    assert Vault(path).decrypt('owner', 'anthropic', vault.encrypt('owner', 'anthropic', 'test-key')) == 'test-key'


@pytest.mark.parametrize('symlink', [False, True])
def test_existing_invalid_keys_are_never_replaced(tmp_path, symlink):
    path, target = tmp_path/'master.key', tmp_path/'existing.key'
    target.write_bytes(b'partial-existing-key')
    target.chmod(0o600)
    if symlink:
        path.symlink_to(target)
    else:
        path = target
    with pytest.raises((ValueError, OSError)):
        Vault(path)
    assert target.read_bytes() == b'partial-existing-key'
