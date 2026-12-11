import smtplib
import ssl
import time
from email import policy
from email.parser import BytesParser

import pytest
from fastapi.testclient import TestClient

from job_radar.platform import mail
from job_radar.platform.store import Store
from job_radar.web.app import create_app
from test_dashboard import platform,sign_in
from test_email_verification import verified_pending


@pytest.fixture
def config():
    return mail.Config('smtp.example.test',587,'test-user','private-smtp-password','sender@example.test','https://jobs.example.test')


def approve(client,uid,csrf):
    return client.post('/admin/users/'+uid,data={'csrf':csrf,'action':'approve','expected':'pending'})


def pending(db):
    return verified_pending(db,db.parent/'master.key')


def test_signup_approval_and_mail_are_atomic_idempotent_and_private(platform,config):
    db,key,alice,bob=platform
    uid=pending(db)
    with TestClient(create_app(db,key)) as client:
        csrf=sign_in(client)
        assert 'SMTP' not in client.get('/register').text
        assert 'email worker is not ready' in client.get('/admin').text
        assert approve(client,uid,csrf).status_code==200
        assert approve(client,uid,csrf).status_code==409
        with Store(db) as store:
            email=store.db.execute('SELECT * FROM approval_emails').fetchone()
            assert email['user_id']==uid and email['recipient']=='new@example.test' and email['status']=='queued'
            assert store.db.execute('SELECT count(*) FROM approval_emails').fetchone()[0]==1
        page=client.get('/admin?view=approved')
        assert 'Approval email: queued' in page.text
        assert 'private-smtp-password' not in page.text
        csrf=sign_in(client,'bob@example.test')
        assert client.post('/admin/users/'+uid+'/email',data={'csrf':csrf,'expected':'failed'}).status_code==403
        assert client.get('/admin').status_code==403
    with Store(db) as store:
        assert mail.process_one(store,None) is False
        assert mail.process_one(store,config,lambda *_:('sent',None)) is True
        assert mail.process_one(store,config,lambda *_:pytest.fail('Duplicate send')) is False
        assert store.db.execute('SELECT status,attempts FROM approval_emails').fetchone()[:]==('sent',1)


def test_failed_approval_transaction_cannot_activate_without_notification(platform,monkeypatch):
    uid=pending(platform[0])
    def fail(*_):raise RuntimeError('simulated database failure')
    monkeypatch.setattr(mail,'enqueue',fail)
    with TestClient(create_app(*platform[:2])) as client:
        csrf=sign_in(client)
        with pytest.raises(RuntimeError):approve(client,uid,csrf)
    with Store(platform[0]) as store:
        assert store.db.execute('SELECT active,approval_status FROM users WHERE id=?',(uid,)).fetchone()[:]==(0,'pending')
        assert not store.db.execute('SELECT 1 FROM approval_emails').fetchone()


def test_recovery_does_not_replay_ambiguous_send_and_admin_can_acknowledge_retry(platform,config):
    uid=pending(platform[0])
    with TestClient(create_app(*platform[:2])) as client:
        csrf=sign_in(client);approve(client,uid,csrf)
        with Store(platform[0]) as store,store.db:
            store.db.execute("UPDATE approval_emails SET status='sending',attempts=1")
        with Store(platform[0]) as store:
            mail.recover(store)
            assert mail.process_one(store,config,lambda *_:pytest.fail('Must not replay')) is False
            assert store.db.execute('SELECT status FROM approval_emails').fetchone()[0]=='uncertain'
        path='/admin/users/'+uid+'/email'
        assert client.post(path,data={'expected':'uncertain','accept_duplicate':'on'}).status_code==403
        assert client.post(path,data={'csrf':csrf,'expected':'uncertain'}).status_code==400
        response=client.post(path,data={'csrf':csrf,'expected':'uncertain','accept_duplicate':'on'})
        assert response.status_code==200 and 'Approval email: queued' in response.text
        assert client.post(path,data={'csrf':csrf,'expected':'uncertain','accept_duplicate':'on'}).status_code==409
        with Store(platform[0]) as store,store.db:
            store.db.execute('UPDATE session_devices SET authenticated_at=0 WHERE user_id=?',(platform[2],))
            store.db.execute("UPDATE approval_emails SET status='failed'")
        assert client.post(path,data={'csrf':csrf,'expected':'failed'}).status_code==428


def test_disable_cancels_queued_notice_without_sending(platform,config):
    uid=pending(platform[0])
    with TestClient(create_app(*platform[:2])) as client:
        csrf=sign_in(client);approve(client,uid,csrf)
        client.post('/admin/users/'+uid,data={'csrf':csrf,'action':'disable','expected':'approved'})
    with Store(platform[0]) as store:
        assert not mail.process_one(store,config,lambda *_:pytest.fail('Disabled account'))
        assert store.db.execute('SELECT status FROM approval_emails').fetchone()[0]=='cancelled'


def test_transient_failures_retry_boundedly_and_survive_reopen(platform,config):
    uid=pending(platform[0])
    with Store(platform[0]) as store,store.db:
        store.db.execute("UPDATE users SET active=1,approval_status='approved' WHERE id=?",(uid,))
        mail.enqueue(store,uid,'new@example.test')
    for attempt in range(3):
        with Store(platform[0]) as store:
            assert mail.process_one(store,config,lambda *_:('retry','connection_failed'))
            row=store.db.execute('SELECT * FROM approval_emails').fetchone()
            assert row['attempts']==attempt+1
            assert row['status']==('queued' if attempt<2 else 'failed')
            assert row['next_attempt_at']>time.time()
            assert not mail.process_one(store,config,lambda *_:pytest.fail('Backoff/exhausted'))
            with store.db:store.db.execute('UPDATE approval_emails SET next_attempt_at=0')


@pytest.mark.parametrize('phase,error,outcome',[
    ('connect',TimeoutError('private-response'),'retry'),
    ('starttls',smtplib.SMTPNotSupportedError('private-response'),'failed'),
    ('starttls',ssl.SSLCertVerificationError('private-response'),'failed'),
    ('login',smtplib.SMTPAuthenticationError(535,b'private-response'),'failed'),
    ('rcpt',smtplib.SMTPResponseException(451,b'private-response'),'retry'),
    ('rcpt',smtplib.SMTPResponseException(550,b'private-response'),'failed'),
    ('data',TimeoutError('private-response'),'uncertain'),
    ('data',smtplib.SMTPServerDisconnected('private-response'),'uncertain'),
    ('data',smtplib.SMTPDataError(451,b'private-response'),'retry'),
    ('data',smtplib.SMTPDataError(554,b'private-response'),'failed'),
    ('none',None,'sent'),
])
def test_smtp_tls_failure_classification_closure_and_no_upstream_text(monkeypatch,config,phase,error,outcome):
    calls=[]
    class FakeSMTP:
        def __init__(self,**options):
            assert options['timeout']==10 and options['local_hostname']=='job-radar'
        def connect(self,host,port):
            calls.append('connect');assert host==config.host and port==config.port and self._host==host
            if phase=='connect':raise error
            return 220,b'ok'
        def ehlo_or_helo_if_needed(self):calls.append('ehlo')
        def starttls(self,context):
            calls.append('starttls');assert context.verify_mode==ssl.CERT_REQUIRED and context.check_hostname
            if phase=='starttls':raise error
        def login(self,user,password):
            calls.append('login');assert user==config.username and password==config.password
            assert calls.index('starttls')<calls.index('login')
            if phase=='login':raise error
        def mail(self,sender):calls.append('mail');return 250,b'ok'
        def rcpt(self,email):
            calls.append('rcpt');assert email=='new@example.test'
            if phase=='rcpt':raise error
            return 250,b'ok'
        def data(self,payload):
            calls.append('data');assert b'private-smtp-password' not in payload
            if phase=='data':raise error
            return 250,b'ok'
        def close(self):calls.append('close')
    monkeypatch.setattr(smtplib,'SMTP',FakeSMTP)
    result=mail.send(config,{'user_id':'test-user-id','recipient':'new@example.test'})
    assert result[0]==outcome and 'private-response' not in str(result) and calls[-1]=='close'
    assert calls.count('connect')==1


def test_email_contains_login_and_own_keys_in_text_and_html_without_access_token(config):
    raw=mail.message(config,{'user_id':'synthetic-id','recipient':'new@example.test'})
    parsed=BytesParser(policy=policy.default).parsebytes(raw)
    assert parsed['To']=='new@example.test' and parsed['From']=='Job Radar <sender@example.test>'
    for part in [parsed.get_body(preferencelist=('plain',)),parsed.get_body(preferencelist=('html',))]:
        text=part.get_content()
        assert 'https://jobs.example.test/login' in text and 'Anthropic API key' in text and 'Telegram is optional' in text
        assert '/join/' not in text and 'password' not in text
    assert 'private-smtp-password' not in raw.decode() and 'private-smtp-password' not in repr(config)


@pytest.mark.parametrize('row',[
    {'id':'v1','purpose':'verification','recipient':'new@example.test','token':'a'*43},
    {'id':'r1','purpose':'password-reset','recipient':'new@example.test','token':'b'*43},
    {'user_id':'u1','recipient':'new@example.test'},
])
def test_transactional_html_emails_embed_inline_brand_icon(config,row):
    parsed=BytesParser(policy=policy.default).parsebytes(mail.message(config,row))
    again=BytesParser(policy=policy.default).parsebytes(mail.message(config,row))
    assert parsed['X-Entity-Ref-ID'] and parsed['X-Entity-Ref-ID']!=again['X-Entity-Ref-ID']
    html=parsed.get_body(preferencelist=('html',)).get_content()
    assert f'src="{config.origin}{mail.BRAND_ICON_STATIC_PATH}"' in html and 'job radar_' in html
    assert 'cid:' not in html
    assert f'<a href="{config.origin}" style="color:#666666;text-decoration:none">jobs.example.test</a>' in html


@pytest.mark.parametrize('bad',[
    {'SMTP_HOST':'smtp.example.test'},
    {'SMTP_HOST':'smtp.example.test','SMTP_FROM':'sender@example.test','SMTP_PORT':'invalid'},
    {'SMTP_HOST':'smtp.example.test','SMTP_FROM':'sender@example.test','SMTP_USERNAME':'username'},
    {'SMTP_HOST':'smtp.example.test','SMTP_FROM':'sender@example.test','JOB_RADAR_PUBLIC_ORIGIN':'http://public.example.test'},
    {'SMTP_HOST':'smtp.example.test:25','SMTP_FROM':'sender@example.test'},
    {'SMTP_HOST':'smtp.example.test','SMTP_FROM':'sender@example.test\nBcc:other@example.test'},
])
def test_invalid_or_missing_mail_configuration_fails_closed(platform,monkeypatch,bad):
    for key in ['SMTP_HOST','SMTP_FROM','SMTP_PORT','SMTP_USERNAME','SMTP_PASSWORD']:monkeypatch.delenv(key,raising=False)
    monkeypatch.setenv('JOB_RADAR_PUBLIC_ORIGIN','https://jobs.example.test')
    with Store(platform[0]) as store:
        assert mail.configuration(store) is None
        assert store.db.execute('SELECT status FROM mail_state').fetchone()[0]=='unconfigured'
        for key,value in bad.items():monkeypatch.setenv(key,value)
        assert mail.configuration(store) is None
        assert store.db.execute('SELECT status FROM mail_state').fetchone()[0]=='invalid'


def test_smtps_verifies_hostname_without_starttls_or_plaintext_credentials(monkeypatch,config):
    from dataclasses import replace
    config=replace(config,port=465)
    calls=[]
    class FakeSSL:
        def __init__(self,**options):
            assert options['context'].verify_mode==ssl.CERT_REQUIRED
            assert options['context'].check_hostname
        def connect(self,host,port):assert self._host==host==config.host and port==465;return 220,b'ok'
        def ehlo_or_helo_if_needed(self):pass
        def login(self,*args):calls.append('login')
        def mail(self,*args):return 250,b'ok'
        def rcpt(self,*args):return 250,b'ok'
        def data(self,*args):return 250,b'ok'
        def close(self):calls.append('close')
    monkeypatch.setattr(smtplib,'SMTP_SSL',FakeSSL)
    monkeypatch.setattr(smtplib,'SMTP',lambda **_:pytest.fail('No plaintext connection'))
    assert mail.send(config,{'user_id':'synthetic','recipient':'new@example.test'})==('sent',None)
    assert calls==['login','close']


def test_worker_once_publishes_mail_configuration_and_delivers_durable_notice(platform,monkeypatch):
    from job_radar.platform.worker import worker
    config=mail.Config('smtp.example.test',465,'user','secret','sender@example.test','https://jobs.example.test')
    uid=pending(platform[0])
    with Store(platform[0]) as store,store.db:
        store.db.execute("UPDATE users SET active=1,approval_status='approved' WHERE id=?",(uid,))
        mail.enqueue(store,uid,'new@example.test')
    monkeypatch.setattr(mail.Config,'environment',classmethod(lambda cls:config))
    process=mail.process_one
    monkeypatch.setattr(mail,'process_one',lambda store,config,**kwargs:process(store,config,lambda *_:('sent',None)))
    worker(*platform[:2],once=True)
    with Store(platform[0]) as store:
        assert store.db.execute('SELECT status FROM mail_state').fetchone()[0]=='ready'
        assert store.db.execute('SELECT status FROM approval_emails').fetchone()[0]=='sent'


def test_real_smtp_starttls_handshake_and_message_submission(tmp_path,monkeypatch):
    """Exercise smtplib and TLS together against a local, strictly checked server."""
    import ipaddress
    import socket
    import threading
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from datetime import datetime,timedelta,timezone
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'127.0.0.1')])
    stamp=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(stamp-timedelta(minutes=1))
          .not_valid_after(stamp+timedelta(hours=1))
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
          .sign(key,hashes.SHA256()))
    certfile=tmp_path/'smtp-cert.pem';keyfile=tmp_path/'smtp-key.pem'
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(certfile,keyfile)
    verified=ssl.create_default_context(cafile=str(certfile))
    monkeypatch.setattr(ssl,'create_default_context',lambda:verified)
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1);listener.settimeout(5)
    messages=[];failures=[]
    def server():
        try:
            conn,_=listener.accept();conn.settimeout(5)
            stream=conn.makefile('rb')
            conn.sendall(b'220 local SMTP\r\n')
            tls=False
            while True:
                line=stream.readline()
                if not line:break
                command=line.upper()
                if command.startswith(b'EHLO '):
                    conn.sendall(b'250-local\r\n250 STARTTLS\r\n' if not tls else b'250 local\r\n')
                elif command==b'STARTTLS\r\n':
                    conn.sendall(b'220 Ready for TLS\r\n');stream.close()
                    conn=context.wrap_socket(conn,server_side=True);stream=conn.makefile('rb');tls=True
                elif command.startswith((b'MAIL FROM:',b'RCPT TO:')):
                    assert tls;conn.sendall(b'250 OK\r\n')
                elif command==b'DATA\r\n':
                    assert tls;conn.sendall(b'354 Send data\r\n')
                    body=[]
                    while (part:=stream.readline())!=b'.\r\n':
                        assert part;body.append(part)
                    messages.append(b''.join(body));conn.sendall(b'250 Accepted\r\n')
                else:raise AssertionError('Unexpected SMTP command')
            stream.close();conn.close()
        except Exception as error:failures.append(type(error).__name__+': '+str(error))
        finally:listener.close()
    thread=threading.Thread(target=server,daemon=True);thread.start()
    config=mail.Config('127.0.0.1',listener.getsockname()[1],'','','sender@example.test','https://jobs.example.test')
    result=mail.send(config,{'user_id':'local-test','recipient':'new@example.test'})
    thread.join(10)
    assert not failures,failures
    assert result==('sent',None) and not thread.is_alive()
    assert len(messages)==1 and b'Your Job Radar account is ready' in messages[0]
