#!/usr/bin/env python3
"""PID 1 of the Cloudflare container.

The container disk is wiped whenever Cloudflare stops the container, so every
start rebuilds the installation from deployment secrets and the R2 backup:

1. check the settings the Worker passed in;
2. write the master key and restore SQLite from R2 (Litestream);
3. apply migrations and provision the first administrator;
4. start the CV parser, backup replication, web and worker, each under its own
   account with only the environment it needs;
5. on SIGTERM stop web and worker first, then let Litestream make its final sync.

Only the standard library is used, so the file also runs in the test suite.
"""
import base64
import ctypes
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

APP_UID, APP_GID = 1000, 1000
PARSER_UID, SOCKET_GID = 1001, 1002
DATA = Path('/app/data')
DB = DATA / 'job-radar.sqlite3'
KEY = DATA / 'master.key'
SOCKET_DIR = Path('/run/job-radar-cv')
LITESTREAM = '/usr/local/bin/litestream'
LITESTREAM_CONFIG = '/app/cloudflare/litestream.yml'
BIN = '/app/.venv/bin'
PORT = 8805
# Requests reach the app only through the Durable Object, which overwrites
# X-Forwarded-For with the visitor address; the container has no public port.
DEFAULT_TRUSTED_PROXIES = '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,127.0.0.0/8,fc00::/7,::1/128'
APP_STOP_SECONDS = 95
BACKUP_STOP_SECONDS = 40

BASE_ENV = {'PATH': f'{BIN}:/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/tmp',
            'PYTHONUNBUFFERED': '1', 'MALLOC_ARENA_MAX': '2'}
# Optional settings forwarded unchanged, each only to the process that reads it.
WEB_OPTIONAL = ('GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET')
WORKER_OPTIONAL = ('SMTP_HOST', 'SMTP_PORT', 'SMTP_USERNAME', 'SMTP_PASSWORD', 'SMTP_FROM',
                   'ADMIN_ALERT_EMAIL', 'ADMIN_HEALTH_DIGEST_UTC_HOUR', 'JOB_RADAR_WORKER_CONCURRENCY')


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    master_key: str
    origin: str
    allowed_hosts: str
    trusted_proxies: str
    require_approval: str
    backup: dict | None
    admin: dict
    optional: dict


def log(message):
    print(f'[supervisor] {message}', flush=True)


def load_settings(env) -> Settings:
    """Validate the Worker-provided environment; messages never include values."""
    key = env.get('JOB_RADAR_MASTER_KEY', '').strip()
    try:
        valid_key = len(key) == 44 and len(base64.urlsafe_b64decode(key.encode())) == 32
    except (ValueError, TypeError):
        valid_key = False
    if not valid_key:
        raise SettingsError('JOB_RADAR_MASTER_KEY must be a Fernet key (44 URL-safe base64 characters)')
    origin = env.get('JOB_RADAR_PUBLIC_ORIGIN', '').strip().rstrip('/')
    parts = urlsplit(origin)
    if parts.scheme != 'https' or not parts.hostname or parts.path or parts.query or parts.username:
        raise SettingsError('JOB_RADAR_PUBLIC_ORIGIN must be an https origin such as https://jobs.example.com')
    backup = None
    mode = env.get('JOB_RADAR_BACKUP', 'r2').strip().lower()
    if mode == 'r2':
        names = ('R2_ACCOUNT_ID', 'R2_BUCKET', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY')
        missing = [name for name in names if not env.get(name, '').strip()]
        if missing:
            raise SettingsError('Backups to R2 need ' + ', '.join(missing) + ' (or JOB_RADAR_BACKUP=off for a throwaway trial)')
        account = env['R2_ACCOUNT_ID'].strip()
        if not account.isalnum():
            raise SettingsError('R2_ACCOUNT_ID must be the 32-character Cloudflare account ID')
        backup = {'R2_ENDPOINT': f'https://{account}.r2.cloudflarestorage.com',
                  'R2_BUCKET': env['R2_BUCKET'].strip(),
                  'LITESTREAM_ACCESS_KEY_ID': env['R2_ACCESS_KEY_ID'].strip(),
                  'LITESTREAM_SECRET_ACCESS_KEY': env['R2_SECRET_ACCESS_KEY'].strip()}
    elif mode != 'off':
        raise SettingsError('JOB_RADAR_BACKUP must be r2 or off')
    admin = {name: env[name] for name in ('JOB_RADAR_ADMIN_EMAIL', 'JOB_RADAR_ADMIN_PASSWORD', 'ANTHROPIC_API_KEY')
             if env.get(name, '').strip()}
    optional = {name: env[name] for name in WEB_OPTIONAL + WORKER_OPTIONAL if env.get(name, '').strip()}
    return Settings(
        master_key=key, origin=origin,
        allowed_hosts=env.get('JOB_RADAR_ALLOWED_HOSTS', '').strip() or parts.hostname,
        trusted_proxies=env.get('JOB_RADAR_TRUSTED_PROXIES', '').strip() or DEFAULT_TRUSTED_PROXIES,
        require_approval=env.get('JOB_RADAR_REQUIRE_ADMIN_APPROVAL', '').strip() or 'true',
        backup=backup, admin=admin, optional=optional)


def child_env(settings: Settings, role: str) -> dict:
    """The complete environment of one child: nothing is inherited from PID 1."""
    env = dict(BASE_ENV)
    if role == 'litestream':
        return env | (settings.backup or {})
    if role == 'cv-parser':
        return env | {'JOB_RADAR_CV_SANDBOX': '1', 'JOB_RADAR_CV_ISOLATION': 'account', 'JOB_RADAR_DATA_DIR': str(DATA)}
    env |= {'JOB_RADAR_DB': str(DB), 'JOB_RADAR_MASTER_KEY_FILE': str(KEY),
            'JOB_RADAR_PUBLIC_ORIGIN': settings.origin, 'JOB_RADAR_ALLOWED_HOSTS': settings.allowed_hosts,
            'JOB_RADAR_SECURE_COOKIES': 'true', 'JOB_RADAR_TRUSTED_PROXIES': settings.trusted_proxies,
            'JOB_RADAR_REQUIRE_ADMIN_APPROVAL': settings.require_approval}
    if role == 'web':
        env |= {k: v for k, v in settings.optional.items() if k in WEB_OPTIONAL}
    elif role == 'worker':
        env |= {k: v for k, v in settings.optional.items() if k in WORKER_OPTIONAL}
    elif role == 'provision':
        env |= settings.admin
    elif role != 'migrate':
        raise ValueError(role)
    return env


_libc = None


def _prctl(option, arg=0):
    return _libc.prctl(option, ctypes.c_ulong(arg), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0))


def demote(uid, gid, groups=()):
    """Run in the forked child: switch account and keep no capability at all."""
    def apply():
        global _libc
        _libc = _libc or ctypes.CDLL(None, use_errno=True)
        os.setgroups(list(groups))
        os.setresgid(gid, gid, gid)
        for capability in range(64):
            _prctl(24, capability)                   # PR_CAPBSET_DROP; EINVAL past the last one
        _prctl(47, 4)                                # PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL
        _prctl(8, 0)                                 # PR_SET_KEEPCAPS off
        os.setresuid(uid, uid, uid)
        header = (ctypes.c_uint32 * 2)(0x20080522, 0)  # _LINUX_CAPABILITY_VERSION_3, this process
        if _libc.capset(header, (ctypes.c_uint32 * 6)()) != 0:
            raise OSError(ctypes.get_errno(), 'capset')
        if _prctl(38, 1) != 0:                       # PR_SET_NO_NEW_PRIVS
            raise OSError(ctypes.get_errno(), 'no_new_privs')
        status = Path('/proc/self/status').read_text()
        for field in ('CapPrm', 'CapEff', 'CapAmb'):
            if f'{field}:\t0000000000000000' not in status:
                raise PermissionError(f'{field} is not empty after dropping privileges')
        os.umask(0o077)
    return apply


APP = (APP_UID, APP_GID, ())
WEB = (APP_UID, APP_GID, (SOCKET_GID,))
PARSER = (PARSER_UID, SOCKET_GID, ())


def run_once(args, env, account, what):
    result = subprocess.run(args, env=env, preexec_fn=demote(*account), cwd='/app', check=False)
    if result.returncode != 0:
        raise SystemExit(f'[supervisor] {what} failed with exit code {result.returncode}')


def spawn(args, env, account):
    return subprocess.Popen(args, env=env, preexec_fn=demote(*account), cwd='/app')


def prepare_filesystem(settings: Settings):
    DATA.mkdir(parents=True, exist_ok=True)
    os.chown(DATA, APP_UID, APP_GID)
    os.chmod(DATA, 0o700)
    SOCKET_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(SOCKET_DIR, PARSER_UID, SOCKET_GID)
    os.chmod(SOCKET_DIR, 0o750)
    data = settings.master_key.encode() + b'\n'
    if KEY.exists():
        if KEY.read_bytes().strip() != settings.master_key.encode():
            raise SystemExit('[supervisor] A different master key is already on disk; refusing to start')
        return
    fd = os.open(KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
    os.chown(KEY, APP_UID, APP_GID)


def wait_for_socket(path, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.2)
    return False


class Supervisor:
    def __init__(self):
        self.children: dict[str, subprocess.Popen] = {}
        self.stopping = False

    def request_stop(self, *_):
        self.stopping = True

    def start(self, settings: Settings):
        prepare_filesystem(settings)
        job_radar = f'{BIN}/job-radar'
        if settings.backup:
            log('restoring the database from R2')
            run_once([LITESTREAM, 'restore', '-config', LITESTREAM_CONFIG, '-if-db-not-exists', '-if-replica-exists', str(DB)],
                     child_env(settings, 'litestream'), APP, 'Restore from R2')
        else:
            log('JOB_RADAR_BACKUP=off: data is lost whenever the container stops')
        run_once([job_radar, '--db', str(DB), 'migrate'], child_env(settings, 'migrate'), APP, 'Migration')
        if 'JOB_RADAR_ADMIN_EMAIL' in settings.admin:
            run_once([job_radar, '--db', str(DB), '--master-key-file', str(KEY), 'provision-admin'],
                     child_env(settings, 'provision'), APP, 'Administrator provisioning')
        self.children['cv-parser'] = spawn([f'{BIN}/python', '-m', 'job_radar.platform.cv_parser'],
                                           child_env(settings, 'cv-parser'), PARSER)
        if not wait_for_socket(SOCKET_DIR / 'parser.sock'):
            log('CV parser did not open its socket; CV uploads will be unavailable')
        if settings.backup:
            self.children['litestream'] = spawn([LITESTREAM, 'replicate', '-config', LITESTREAM_CONFIG],
                                                child_env(settings, 'litestream'), APP)
        self.children['web'] = spawn([job_radar, 'serve', '--host', '0.0.0.0', '--port', str(PORT)],
                                     child_env(settings, 'web'), WEB)
        self.children['worker'] = spawn([job_radar, 'worker'], child_env(settings, 'worker'), APP)
        log('started ' + ', '.join(self.children))

    def reap(self):
        """Collect every exited process (PID 1 also adopts orphans); return a lost child's name."""
        lost = None
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return lost
            if pid == 0:
                return lost
            for name, process in self.children.items():
                if process.pid == pid:
                    # Record the status here: Popen can no longer wait for a reaped pid.
                    process.returncode = os.waitstatus_to_exitcode(status)
                    lost = lost or name

    def stop(self, names, seconds):
        alive = [self.children[n] for n in names if n in self.children and self.children[n].poll() is None]
        for process in alive:
            process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + seconds
        for process in alive:
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def shutdown(self):
        log('stopping web and worker')
        self.stop(['web', 'worker'], APP_STOP_SECONDS)
        self.stop(['cv-parser'], 5)
        if 'litestream' in self.children:
            log('final backup sync to R2')
        self.stop(['litestream'], BACKUP_STOP_SECONDS)
        log('stopped')

    def run(self, settings: Settings):
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        self.start(settings)
        failed = None
        while not self.stopping:
            failed = self.reap()
            if failed:
                log(f'{failed} exited unexpectedly; stopping the container')
                break
            time.sleep(1)
        self.shutdown()
        return 1 if failed else 0


def main():
    if os.getuid() != 0:
        raise SystemExit('[supervisor] must start as root to give each service its own account')
    try:
        settings = load_settings(os.environ)
    except SettingsError as exc:
        raise SystemExit(f'[supervisor] {exc}') from None
    return Supervisor().run(settings)


if __name__ == '__main__':
    sys.exit(main())
