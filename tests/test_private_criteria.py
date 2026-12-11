"""Private default copies, server-owned identities and criterion automation effects."""
import json

from fastapi.testclient import TestClient

from job_radar.platform.evaluation import Evaluator, context, evaluation_key
from job_radar.platform.models import Assessment, Criterion, Finding, score
from job_radar.platform.security import Vault
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform, sign_in, fake_text
from anthropic_fakes import client as fake_client


def custom_form(csrf, **updates):
    return {'csrf':csrf,'name':'Private on-call fit','kind':'rating','instructions':'Rate the explicitly described on-call burden.',
            'low':'Frequent overnight pages','middle':'Shared rotation','high':'No required on-call','enabled':'on',**updates}


def test_enhanced_toggle_confirms_only_the_current_owners_committed_state(platform):
    db,key,alice,bob=platform
    headers={'accept':'application/json'}
    with Store(db) as store:
        other=store.settings(bob).model_dump_json()
        run=store.enqueue(alice,'evaluate')
        frozen=store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run,)).fetchone()[0]
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        for state in ('off','off','on'):
            response=client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':state,'user_id':bob},headers=headers)
            assert response.status_code==200 and response.headers['cache-control']=='no-store'
            result=response.json()
            assert result=={'owner':alice,'ui':result['ui'],'criterion':'technical_fit','enabled':state=='on'}
            assert len(result['ui'])==16
            with Store(db) as store:assert next(c for c in store.settings(alice).criteria if c.id=='technical_fit').enabled==(state=='on')
        for data,extra,status in [({'enabled':'off'},{},403),({'csrf':csrf,'enabled':'off'},{'origin':'https://other.test'},403),({'csrf':csrf,'enabled':'wrong'},{},400)]:
            assert client.post('/criteria/technical_fit/toggle',data=data,headers=headers|extra).status_code==status
        assert client.post('/criteria/not_owned/toggle',data={'csrf':csrf,'enabled':'on'},headers=headers).status_code==404
        # A new session/account cannot use a form from the previous workspace.
        sign_in(client,'bob@example.test')
        assert client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':'off'},headers=headers).status_code==403
        client.cookies.clear()
        assert client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':'off'},headers=headers,follow_redirects=False).status_code==303
    with Store(db) as store:
        assert store.settings(bob).model_dump_json()==other
        assert store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(run,)).fetchone()[0]==frozen
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_rule_editor_preserves_the_live_switch_state_and_private_snapshots(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        other=store.settings(bob).model_dump_json()
        ident=store.enqueue(alice,'evaluate')
        frozen=store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(ident,)).fetchone()[0]
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        for state in ('off','on'):
            assert client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':state}).status_code==200
            # A previously opened editor cannot undo the separate switch.
            response=client.post('/criteria/technical_fit',data=custom_form(csrf,name='My technical priorities',
                criterion_state_from_switch='1',enabled='on' if state=='off' else 'off'))
            assert response.status_code==200
            with Store(db) as store:
                criterion=next(c for c in store.settings(alice).criteria if c.id=='technical_fit')
                assert criterion.enabled==(state=='on') and criterion.name=='My technical priorities'
        # Editing a missing default does not silently enable it.
        with Store(db) as store:
            current=store.settings(alice);current.criteria=[c for c in current.criteria if c.id!='education_fit']
            store.save_settings(alice,current)
        assert client.post('/criteria/education_fit',data=custom_form(csrf,kind='requirement',
            name='Education requirements',criterion_state_from_switch='1')).status_code==200
    with Store(db) as store:
        assert not next(c for c in store.settings(alice).criteria if c.id=='education_fit').enabled
        assert store.settings(bob).model_dump_json()==other
        assert store.db.execute('SELECT settings_json FROM app_runs WHERE id=?',(ident,)).fetchone()[0]==frozen
        assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_custom_rule_card_uses_its_actual_text_with_safe_preview_and_full_editor(platform):
    from job_radar.web.criterion_cards import description
    db,key,alice,_=platform
    instructions='<script>alert("private")</script> '+('Long custom rubric without a period '*20)
    with Store(db) as store:
        settings=store.settings(alice)
        criterion=next(c for c in settings.criteria if c.id=='technical_fit')
        criterion.instructions=instructions
        assert len(description(criterion))<=220 and description(criterion).endswith('…')
        store.save_settings(alice,settings)
    with TestClient(create_app(db,key)) as client:
        sign_in(client);page=client.get('/criteria')
        assert '<script>alert' not in page.text and '&lt;script&gt;alert' in page.text
        assert 'Compares advertised technologies and responsibilities with your experience.' not in page.text
        assert instructions.replace('<','&lt;').replace('>','&gt;').replace('"','&#34;') in page.text


def test_default_toggle_is_private_and_preserves_customized_rubric_and_history(platform):
    db,key,alice,bob=platform
    with Store(db) as store:
        settings=store.settings(alice)
        settings.criteria[2].name='My private technical priorities';settings.criteria[2].weight=9
        store.save_settings(alice,settings)
        old_run=store.enqueue(alice,'evaluate')
        before=dict(store.db.execute('SELECT * FROM app_runs WHERE id=?',(old_run,)).fetchone())
        bob_before=store.settings(bob).model_dump()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        page=client.get('/criteria')
        assert 'Default criteria' in page.text and 'Your custom criteria' in page.text
        assert 'private to your account' in page.text and 'new runs' in page.text
        assert 'stable identifier' not in page.text.lower() and 'name="id"' not in page.text
        assert client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':'off'}).status_code==200
        with Store(db) as store:
            changed=store.settings(alice)
            rule=next(c for c in changed.criteria if c.id=='technical_fit')
            assert not rule.enabled and rule.weight==9 and rule.name=='My private technical priorities'
            assert 'technical_fit' not in {c['id'] for c in changed.evaluation_config()['criteria']}
            assert store.settings(bob).model_dump()==bob_before
            assert dict(store.db.execute('SELECT * FROM app_runs WHERE id=?',(old_run,)).fetchone())==before
        assert client.post('/criteria/technical_fit/toggle',data={'csrf':csrf,'enabled':'on'}).status_code==200
        with Store(db) as store:
            assert next(c for c in store.settings(alice).criteria if c.id=='technical_fit').weight==9
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_missing_defaults_are_read_only_disabled_choices_until_explicitly_enabled(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        settings=store.settings(alice);settings.criteria=[c for c in settings.criteria if c.id!='engineering_role']
        store.save_settings(alice,settings);before=store.settings(alice).model_dump()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        page=client.get('/criteria')
        assert 'Enable Role fit' in page.text
        with Store(db) as store:assert store.settings(alice).model_dump()==before
        assert client.post('/criteria/engineering_role/toggle',data={'csrf':csrf,'enabled':'on'}).status_code==200
        with Store(db) as store:
            rule=next(c for c in store.settings(alice).criteria if c.id=='engineering_role')
            assert rule.enabled and rule.name=='Role fit' and 'target_roles' in rule.instructions
        assert client.post('/criteria/engineering_role',data={'csrf':csrf,'action':'delete'}).status_code==400
        with Store(db) as store:assert any(c.id=='engineering_role' for c in store.settings(alice).criteria)


def test_custom_criteria_are_owner_only_and_renames_keep_identity(platform):
    db,key,alice,bob=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/criteria/new',data=custom_form(csrf)).status_code==200
        with Store(db) as store:
            cid=store.settings(alice).criteria[-1].id
            assert cid.startswith('custom_') and len(cid)<=40
        assert client.post('/criteria/'+cid,data=custom_form(csrf,name='My private renamed rating')).status_code==200
        with Store(db) as store:assert store.settings(alice).criteria[-1].id==cid
        csrf=sign_in(client,'bob@example.test')
        assert 'My private renamed rating' not in client.get('/criteria').text
        assert client.post('/criteria/'+cid+'/toggle',data={'csrf':csrf,'enabled':'off'}).status_code==404
        assert client.post('/criteria/'+cid,data=custom_form(csrf)).status_code==404
        assert client.post('/criteria/'+cid,data={'csrf':csrf,'action':'delete'}).status_code==404
        assert client.post('/criteria/new',data=custom_form(csrf)).status_code==200
        with Store(db) as store:
            assert store.settings(bob).criteria[-1].id!=cid
            assert store.settings(alice).criteria[-1].name=='My private renamed rating'
        csrf=sign_in(client)
        assert client.post('/criteria/'+cid,data={'csrf':csrf,'action':'delete'}).status_code==200
        assert client.post('/criteria/new',data=custom_form(csrf)).status_code==200
        with Store(db) as store:
            assert store.settings(alice).criteria[-1].id!=cid  # Do not inherit old manual corrections by name.
            assert not store.db.execute('SELECT 1 FROM evaluations').fetchone()
            assert not store.db.execute('SELECT 1 FROM usage_ledger').fetchone()


def test_identifier_injection_invalid_labels_and_csrf_cannot_change_settings(platform):
    db,key,alice,_=platform
    with Store(db) as store:before=store.settings(alice).model_dump()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/criteria/new',data=custom_form(csrf,id='technical_fit')).status_code==400
        assert client.post('/criteria/new',data=custom_form(csrf,kind='label',options='one, one')).status_code==400
        assert client.post('/criteria/location/toggle',data={'enabled':'off'}).status_code==403
        assert client.post('/criteria/location/toggle',data={'csrf':csrf,'enabled':'off'},headers={'origin':'https://untrusted.example'}).status_code==403
        assert client.post('/criteria/location/toggle',data={'csrf':csrf,'enabled':'invalid'}).status_code==400
        with Store(db) as store:assert store.settings(alice).model_dump()==before


def test_legacy_custom_ids_and_manual_corrections_survive_editing(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        settings=store.settings(alice)
        settings.criteria.append(Criterion(id='on_call',name='Legacy on-call fit',kind='rating',instructions='Rate the stated on-call expectations.'))
        store.save_settings(alice,settings)
        with store.db:
            store.db.execute("INSERT INTO user_jobs(user_id,job_id,overrides_json,updated_at) VALUES(?,1,'{\"on_call\":9}','now')",(alice,))
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/criteria/on_call',data=custom_form(csrf,name='Renamed legacy fit')).status_code==200
        with Store(db) as store:
            assert store.settings(alice).criteria[-1].id=='on_call'
            assert json.loads(store.db.execute('SELECT overrides_json FROM user_jobs WHERE user_id=?',(alice,)).fetchone()[0])=={'on_call':9}


def test_enabling_a_missing_default_respects_settings_capacity_atomically(platform):
    db,key,alice,_=platform
    with Store(db) as store:
        settings=store.settings(alice)
        settings.criteria=[Criterion(id='old_custom_'+str(i),name='Custom '+str(i),kind='requirement',instructions='A private bounded requirement.') for i in range(30)]
        store.save_settings(alice,settings);before=store.settings(alice).model_dump()
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert client.post('/criteria/location/toggle',data={'csrf':csrf,'enabled':'on'}).status_code==400
        with Store(db) as store:assert store.settings(alice).model_dump()==before


def test_type_meanings_match_scoring_and_disabled_criteria_do_not_enter_ai(platform):
    db,key,alice,_=platform
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        for kind,extra in [('requirement',{}),('rating',{}),('label',{'options':'small, large'})]:
            assert client.post('/criteria/new',data=custom_form(csrf,name='Private '+kind,kind=kind,**extra)).status_code==200
        with Store(db) as store:
            settings=store.settings(alice);custom=settings.criteria[-3:]
            settings.criteria=custom
            store.save_settings(alice,settings)
            req,rating,label=custom
            result=Assessment(findings=[Finding(criterion_id=req.id,value='met',confidence=.8),Finding(criterion_id=rating.id,value=8,confidence=.8),Finding(criterion_id=label.id,value='small',confidence=.8)]).model_dump()
            assert score(result,settings)['match']==8 and score(result,settings)['status']=='match'
            result['findings'][2]['value']='large'
            assert score(result,settings)['match']==8
            result['findings'][0]['value']='unmet'
            assert score(result,settings)['status']=='review'
            result['findings'][1]['value']=None
            assert score(result,settings)['match'] is None
            job=dict(store.db.execute('SELECT * FROM jobs').fetchone())
            old_key=evaluation_key(job,settings)
        assert client.post('/criteria/'+rating.id+'/toggle',data={'csrf':csrf,'enabled':'off'}).status_code==200
        with Store(db) as store:
            settings=store.settings(alice)
            assert evaluation_key(job,settings)!=old_key
            assert rating.id not in {c['id'] for c in settings.evaluation_config()['criteria']}
            called=[]
            def inspect(request):
                body=json.loads(request.content)
                prompt=json.loads(body['messages'][-1]['content'])
                assert rating.id not in {c['id'] for c in prompt['criteria']}
                assert {req.id,label.id}=={c['id'] for c in prompt['criteria']}
                called.append(1);return fake_text(request)
            settings.screening='llm';store.save_settings(alice,settings)
            store.save_secret(alice,'anthropic','synthetic-only',Vault(key))
            run=store.enqueue(alice,'evaluate');store.claim()
            with fake_client(inspect) as transport:
                Evaluator(store,Vault(key),alice,run,settings,client=transport).text(context(job,settings))
            assert called==[1]
