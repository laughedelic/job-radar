"""Operator-owned SMTP for registration, approval notices and opt-in job digests."""
import os
import re
import smtplib
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.errors import MessageError
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
from html import escape
from urllib.parse import urlsplit

from job_radar.storage.repository import now
from job_radar.platform.accounts import email_address
from job_radar.platform.unsubscribe import footer

BRAND_ICON_STATIC_PATH = '/static/bot-icon-default.jpg'
EMAIL_MONO = "'JetBrains Mono',ui-monospace,'SFMono-Regular',Consolas,'Liberation Mono',monospace"
EMAIL_SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def brand_header_html(origin=''):
    icon_cell = ''
    root = origin.rstrip('/') if origin else ''
    if root:
        icon_url = escape(root + BRAND_ICON_STATIC_PATH, quote=True)
        icon_cell = f'<td style="padding-right:10px;vertical-align:middle"><img src="{icon_url}" alt="" width="24" height="24" style="display:block;border:0;border-radius:5px"></td>'
    return (
        '<tr><td style="padding:18px 28px;background:#111111;border-bottom:1px solid #262626">'
        '<table role="presentation" cellspacing="0" cellpadding="0"><tr>'
        + icon_cell
        + f'<td style="vertical-align:middle;color:#f5f5f5;font:600 17px/1.2 {EMAIL_MONO};letter-spacing:-0.02em">job radar_</td>'
        + '</tr></table></td></tr>'
    )


def email_shell(body_html, footer_html, origin=''):
    root = origin.rstrip('/') if origin else ''
    host = urlsplit(root).netloc if root else ''
    host_note = (
        f' &nbsp;·&nbsp; <a href="{escape(root, quote=True)}" style="color:#666666;text-decoration:none">{escape(host)}</a>'
        if host else ''
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="dark light"><meta name="supported-color-schemes" content="dark light">'
        '<title>Job Radar</title></head>'
        f'<body style="margin:0;padding:24px 16px;background:#101010;color:#f5f5f5;font:400 15px/1.65 {EMAIL_SANS}">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;margin:0 auto;background:#141414;border:1px solid #2e2e2e;border-radius:8px;border-collapse:separate;overflow:hidden">'
        + brand_header_html(root)
        + '<tr><td style="padding:28px">'
        + body_html
        + '</td></tr>'
        + f'<tr><td style="padding:16px 28px;background:#111111;border-top:1px solid #262626;font:400 12px/1.6 {EMAIL_SANS};color:#8a8a8a">'
        + footer_html + host_note
        + '</td></tr></table></body></html>'
    )


def cta_button(url, label):
    return (
        '<p style="margin:0 0 24px">'
        f'<a href="{escape(url, quote=True)}" style="display:inline-block;background:#f5f5f5;color:#111111;padding:13px 22px;border-radius:5px;text-decoration:none;font:500 14px/1.2 {EMAIL_MONO}">{label}</a>'
        '</p>'
    )


def _attach_html(msg, html):
    msg.add_alternative(html, subtype='html')


def mailbox(value):
    try:
        if not value or not value.isascii():raise ValueError('Invalid mail address')
        return Address(addr_spec=email_address(value))
    except (ValueError,IndexError,MessageError):
        raise ValueError('Invalid mail address') from None


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    sender: str = ''
    origin: str = ''

    @classmethod
    def environment(cls):
        host=os.getenv('SMTP_HOST','').strip()
        sender=os.getenv('SMTP_FROM','').strip()
        username=os.getenv('SMTP_USERNAME','')
        password=os.getenv('SMTP_PASSWORD','')
        if not any((host,sender,username,password)):
            return None
        port=int(os.getenv('SMTP_PORT','587'))
        origin=os.getenv('JOB_RADAR_PUBLIC_ORIGIN','').rstrip('/')
        parsed=urlsplit(origin)
        if (not re.fullmatch(r'[a-zA-Z0-9.-]{1,253}',host) or not 1<=port<=65535
                or bool(username)!=bool(password) or len(username)>320 or len(password)>4096
                or parsed.scheme not in {'http','https'} or not parsed.hostname
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                or (parsed.scheme=='http' and parsed.hostname not in {'localhost','127.0.0.1'})):
            raise ValueError('Invalid mail configuration')
        mailbox(sender)
        return cls(host,port,username,password,sender,origin)


def enqueue(store,user_id,email):
    """Call inside the approval transaction; duplicate approvals cannot duplicate mail."""
    store.db.execute('INSERT OR IGNORE INTO approval_emails (user_id,recipient,created_at,updated_at) VALUES (?,?,?,?)',
                     (user_id,email,now(),now()))


def recover(store):
    with store.transaction():
        store.db.execute("UPDATE approval_emails SET status='uncertain',error_code='worker_restarted',updated_at=? WHERE status='sending'",(now(),))


_LAST_SEND_DIAG = threading.local()


def last_send_diagnostic():
    return getattr(_LAST_SEND_DIAG, 'value', None)


def message(config,row):
    row=dict(row)
    msg=EmailMessage(policy=SMTP)
    msg['From']=Address('Job Radar',addr_spec=mailbox(config.sender).addr_spec)
    msg['To']=mailbox(row['recipient'])
    msg['Date']=formatdate(localtime=False)
    # Prevent Gmail from grouping separate transactional emails into one thread
    # and collapsing repeated body sections behind its quote trimmer.
    msg['X-Entity-Ref-ID']=str(uuid.uuid4())
    if row.get('purpose')=='admin-alert':
        msg['Subject']=str(row['subject'])[:200]
        safe_id=re.sub(r'[^a-zA-Z0-9._-]','-',str(row.get('id','alert')))[:80] or 'alert'
        msg['Message-ID']=f"<{safe_id}@{config.sender.rsplit('@',1)[1]}>"
        plain=str(row.get('plain','')).rstrip()+'\n\n--\nOperator system alert for '+(config.origin or 'Job Radar')+'. Configure or disable via ADMIN_ALERT_EMAIL on the host.\n'
        msg.set_content(plain)
        return msg.as_bytes()
    unsubscribe_url=row.get('unsubscribe_url') or config.origin+'/email/unsubscribe'
    optout_plain,optout_html=footer(unsubscribe_url)
    if row.get('purpose')=='digest':
        from job_radar.platform.email_digests import content
        subject,plain,html=content(row['payload'],config.origin,unsubscribe_url)
        msg['Subject']=subject
        msg['Message-ID']=f"<digest-{row['id']}@{config.sender.rsplit('@',1)[1]}>"
        msg.set_content(plain)
        _attach_html(msg,html)
        return msg.as_bytes()
    if row.get('purpose')=='verification':
        msg['Subject']='Verify your email for Job Radar'
        msg['Message-ID']=f"<verification-{row['id']}@{config.sender.rsplit('@',1)[1]}>"
        link=config.origin+'/verify-email?token='+row['token']
        approval_required=row.get('approval_required',True)
        approval_plain='\nAfter choosing a password, wait for administrator approval. We will email you when access is ready.' if approval_required else ''
        approval_html='<p style="margin:6px 0 0;font:400 13px/1.55 '+EMAIL_SANS+';color:#b8b8b8">Administrator approval follows password setup. We will email you when access is ready.</p>' if approval_required else ''
        msg.set_content('Verify your email to create your Job Radar account.\n\n'
            'Open this link to choose your password: '+link+
            '\n\nThe link expires 24 hours after your request and can complete registration only once.'
            +approval_plain+
            '\n\nIf you did not request this, ignore this email. Your account will not be activated.\n'+optout_plain)
        _attach_html(msg,email_shell(
            f'<p style="margin:0 0 8px;font:500 12px/1.4 {EMAIL_MONO};letter-spacing:0.06em;text-transform:uppercase;color:#8a8a8a">Account setup</p>'
            f'<h1 style="margin:0 0 14px;font:600 26px/1.25 {EMAIL_SANS};letter-spacing:-0.025em;color:#f5f5f5">Verify your email.</h1>'
            f'<p style="margin:0 0 24px;font:400 15px/1.65 {EMAIL_SANS};color:#b8b8b8">Confirm your address and choose your Job Radar password.</p>'
            +cta_button(link,'Verify email &amp; set password →')
            +'<div style="padding:14px 16px;background:#1b1b1b;border:1px solid #262626;border-radius:5px;margin:0 0 20px">'
            f'<p style="margin:0;font:400 13px/1.55 {EMAIL_SANS};color:#b8b8b8">This link expires <strong style="color:#f5f5f5">24 hours</strong> after your request and can complete registration only once.</p>'
            +approval_html+'</div>'
            f'<p style="margin:0;font:400 13px/1.6 {EMAIL_SANS};color:#8a8a8a">If you did not request this, ignore this email. Your account will not be activated.</p>',
            optout_html,config.origin))
        return msg.as_bytes()
    if row.get('purpose')=='password-reset':
        msg['Subject']='Reset your Job Radar password'
        msg['Message-ID']=f"<reset-{row['id']}@{config.sender.rsplit('@',1)[1]}>"
        link=config.origin+'/reset-password?token='+row['token']
        msg.set_content('Reset your Job Radar password: '+link+
            '\n\nThis link expires in 30 minutes and can be used once. Resetting signs out all devices.'
            '\nIf you did not request this, ignore the email. Your password will stay unchanged.\n'+optout_plain)
        _attach_html(msg,email_shell(
            f'<p style="margin:0 0 8px;font:500 12px/1.4 {EMAIL_MONO};letter-spacing:0.06em;text-transform:uppercase;color:#e79c70">Security</p>'
            f'<h1 style="margin:0 0 14px;font:600 26px/1.25 {EMAIL_SANS};letter-spacing:-0.025em;color:#f5f5f5">Reset your password.</h1>'
            f'<p style="margin:0 0 24px;font:400 15px/1.65 {EMAIL_SANS};color:#b8b8b8">Use the link below to choose a new password for your Job Radar account.</p>'
            +cta_button(link,'Choose a new password →')
            +'<div style="padding:14px 16px;background:#1b1b1b;border:1px solid #262626;border-radius:5px;margin:0 0 20px">'
            f'<p style="margin:0;font:400 13px/1.55 {EMAIL_SANS};color:#b8b8b8">This link expires in <strong style="color:#f5f5f5">30 minutes</strong> and can be used once. Resetting signs out all devices.</p></div>'
            f'<p style="margin:0;font:400 13px/1.6 {EMAIL_SANS};color:#8a8a8a">If you did not request this, ignore the email. Your password will stay unchanged.</p>',
            optout_html,config.origin))
        return msg.as_bytes()
    msg['Subject']='Your Job Radar account is ready'
    # Stable across explicit retries. SMTP does not guarantee deduplication.
    msg['Message-ID']=f"<approval-{row['user_id']}@{config.sender.rsplit('@',1)[1]}>"
    link=config.origin+'/login'
    msg.set_content('Your Job Radar account has been approved.\n\nSign in: '+link+
        '\n\nSet your job preferences and add your own Anthropic API key. Telegram is optional.'
        '\n\nYour workspace and saved keys are private to your account.'
        '\n\nIf you did not register, you can ignore this email.\n'+optout_plain)
    _attach_html(msg,email_shell(
        f'<p style="margin:0 0 8px;font:500 12px/1.4 {EMAIL_MONO};letter-spacing:0.06em;text-transform:uppercase;color:#97c77b">Access approved</p>'
        f'<h1 style="margin:0 0 14px;font:600 26px/1.25 {EMAIL_SANS};letter-spacing:-0.025em;color:#f5f5f5">Your next move starts here.</h1>'
        f'<p style="margin:0 0 24px;font:400 15px/1.65 {EMAIL_SANS};color:#b8b8b8">Your Job Radar account has been approved. Set your job preferences and add your own Anthropic API key. Telegram is optional.</p>'
        +cta_button(link,'Sign in to Job Radar →')
        +'<div style="padding:14px 16px;background:#1b1b1b;border:1px solid #262626;border-radius:5px;margin:0 0 20px">'
        f'<p style="margin:0;font:400 13px/1.55 {EMAIL_SANS};color:#b8b8b8">Your workspace and saved keys are private to your account.</p></div>'
        f'<p style="margin:0;font:400 13px/1.6 {EMAIL_SANS};color:#8a8a8a">If you did not register, you can ignore this email.</p>',
        optout_html,config.origin))
    return msg.as_bytes()


def send(config,row):
    """Return fixed outcome/code, never upstream text. A lost DATA reply is ambiguous."""
    client=None
    data_started=False
    stage='prepare'
    _LAST_SEND_DIAG.value=None
    try:
        payload=message(config,row)
        context=ssl.create_default_context()
        # Construct without connecting so even connection/TLS failures close the socket.
        if config.port==465:
            client=smtplib.SMTP_SSL(timeout=10,context=context,local_hostname='job-radar')
        else:
            client=smtplib.SMTP(timeout=10,local_hostname='job-radar')
        # smtplib.connect() does not update the TLS hostname normally supplied
        # to __init__. Preserve SNI and certificate hostname verification when
        # connecting separately for reliable cleanup on failure.
        client._host=config.host
        stage='connect'
        code,_=client.connect(config.host,config.port)
        if code!=220:raise smtplib.SMTPConnectError(code,b'')
        client.ehlo_or_helo_if_needed()
        if config.port!=465:
            stage='starttls'
            client.starttls(context=context)
            client.ehlo_or_helo_if_needed()
        if config.username:
            stage='login'
            client.login(config.username,config.password)
        stage='mail'
        code,_=client.mail(config.sender)
        if code!=250:raise smtplib.SMTPResponseException(code,b'')
        stage='rcpt'
        code,_=client.rcpt(row['recipient'])
        if code not in (250,251):raise smtplib.SMTPResponseException(code,b'')
        stage='data'
        data_started=True
        code,_=client.data(payload)
        if code!=250:raise smtplib.SMTPDataError(code,b'')
        return 'sent',None
    except smtplib.SMTPResponseException as error:
        _LAST_SEND_DIAG.value={'stage':stage,'smtp_code':error.smtp_code,'exc_type':type(error).__name__}
        return ('retry' if 400<=error.smtp_code<500 else 'failed'),'smtp_rejected'
    except (smtplib.SMTPNotSupportedError,ssl.SSLCertVerificationError,ValueError,UnicodeError) as error:
        _LAST_SEND_DIAG.value={'stage':stage,'exc_type':type(error).__name__}
        return 'failed','configuration_or_address'
    except (OSError,smtplib.SMTPException) as error:
        _LAST_SEND_DIAG.value={'stage':stage,'exc_type':type(error).__name__}
        return ('uncertain','acceptance_unknown') if data_started else ('retry','connection_failed')
    finally:
        # No QUIT round trip after acceptance: its failure cannot change a sent result.
        if client:
            try:client.close()
            except OSError:pass


def process_one(store,config,send_mail=send):
    if not config:return False
    if not store.db.execute("SELECT 1 FROM approval_emails WHERE status='queued' AND next_attempt_at<=? LIMIT 1",(time.time(),)).fetchone():
        return False
    with store.transaction():

        row=store.db.execute("SELECT * FROM approval_emails WHERE status='queued' AND next_attempt_at<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
        if not row:return False
        owner=store.db.execute('SELECT active,approval_status,email FROM users WHERE id=?',(row['user_id'],)).fetchone()
        opted_out=store.db.execute('SELECT 1 FROM email_opt_outs WHERE user_id=? AND recipient=?',(row['user_id'],row['recipient'])).fetchone()
        if not owner or not owner['active'] or owner['approval_status']!='approved' or owner['email']!=row['recipient'] or opted_out:
            store.db.execute("UPDATE approval_emails SET status='cancelled',updated_at=? WHERE id=?",(now(),row['id']))
            return True
        store.db.execute("UPDATE approval_emails SET status='sending',attempts=attempts+1,updated_at=? WHERE id=?",(now(),row['id']))
    outcome,code=send_mail(config,row)
    if outcome=='retry':outcome='queued' if row['attempts']+1<3 else 'failed'
    with store.transaction():
        store.db.execute('UPDATE approval_emails SET status=?,error_code=?,next_attempt_at=?,updated_at=? WHERE id=?',
                         (outcome,code,time.time()+60*(2**min(row['attempts'],2)),now(),row['id']))
    return True


def configuration(store):
    try:
        config=Config.environment()
        status='ready' if config else 'unconfigured'
    except (ValueError,TypeError):
        config,status=None,'invalid'
    with store.transaction():
        store.db.execute('INSERT INTO mail_state VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,heartbeat=excluded.heartbeat',(status,time.time()))
    return config
