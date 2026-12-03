"""Networkless, data-less Unix-socket parser service; fresh bounded child/request."""
import json
import logging
import os
from pathlib import Path
import resource
import select
import signal
import socket
import struct
import sys
import time

from .cv_contract import CVError, MAX_RESPONSE, MAX_UPLOAD, SOCKET

MAX_CHILDREN = 3
WIRE_KINDS = {b'P': 'pdf', b'D': 'docx', b'O': 'odt', b'T': 'txt'}


def receive(connection, count):
    result = bytearray()
    while len(result) < count:
        part = connection.recv(min(65536, count-len(result)))
        if not part: raise CVError('format')
        result.extend(part)
    return bytes(result)


def child(connection):
    os.setsid()
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_AS, (192*1024*1024, 192*1024*1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    signal.alarm(18)
    connection.settimeout(10)
    logging.disable(logging.CRITICAL)
    # Parser diagnostics can contain document text: discard, never log them.
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 1); os.dup2(sink.fileno(), 2)
    try:
        from .cv_sandbox import restrict
        restrict()
        kind, size = struct.unpack('!cI', receive(connection, 5))
        if kind == b'H' and size == 0:
            result = {'ready': True}
        else:
            if kind not in WIRE_KINDS or not 0 < size <= MAX_UPLOAD: raise CVError('size')
            from .cv_extract import extract
            text = extract(WIRE_KINDS[kind], receive(connection, size))
            result = {'text': text}
    except CVError as exc:
        result = {'error': str(exc) if str(exc) in {'format','size','unsafe','limits','encrypted','empty'} else 'format'}
    except BaseException:
        result = {'error': 'limits'}
    try:
        encoded = json.dumps(result, ensure_ascii=False).encode()
        if len(encoded) <= MAX_RESPONSE: connection.sendall(struct.pack('!I', len(encoded))+encoded)
    finally:
        connection.close()


def serve(path=SOCKET, mode=0o600):
    os.umask(0o077)
    Path(path).unlink(missing_ok=True)
    children: dict[int, float] = {}
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path); os.chmod(path, mode); listener.listen(32)
        listener.setblocking(False)
        try:
            while True:
                now_mono = time.monotonic()
                for pid, deadline in list(children.items()):
                    try:
                        waited, _ = os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        children.pop(pid, None)
                        continue
                    if waited != 0:
                        children.pop(pid, None)
                    elif now_mono >= deadline:
                        try:
                            os.killpg(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        try:
                            os.waitpid(pid, 0)
                        except ChildProcessError:
                            pass
                        children.pop(pid, None)
                if len(children) >= MAX_CHILDREN:
                    time.sleep(0.02)
                    continue
                timeout = 0.05 if children else 0.5
                readable, _, _ = select.select([listener], [], [], timeout)
                if not readable:
                    continue
                try:
                    connection, _ = listener.accept()
                except BlockingIOError:
                    continue
                connection.setblocking(True)
                pid = os.fork()
                if pid == 0:
                    listener.close()
                    try:
                        child(connection)
                    finally:
                        os._exit(0)
                connection.close()
                children[pid] = time.monotonic() + 20
        finally:
            for pid in list(children):
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass


def check():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5); connection.connect(SOCKET); connection.sendall(b'H'+struct.pack('!I', 0))
        size = struct.unpack('!I', receive(connection, 4))[0]
        if size > 128 or json.loads(receive(connection, size)) != {'ready': True}:
            raise RuntimeError('CV parser health check failed')


def isolation_problem(mode=None, status=None, data_dir=None):
    """Return why this process may not parse documents, or None when isolated.

    ``service`` (default) is the Compose container: no network interface but
    loopback, a read-only root and a separate volume. ``account`` is a single
    managed container (Cloudflare) that cannot drop the network namespace: the
    parser then runs as its own account that cannot read the application data,
    and every document child still loses socket/connect syscalls before parsing.
    """
    mode = mode or os.getenv('JOB_RADAR_CV_ISOLATION', 'service')
    status = Path('/proc/self/status').read_text() if status is None else status
    if os.getenv('JOB_RADAR_CV_SANDBOX') != '1' or os.getuid() == 0 or os.geteuid() == 0:
        return 'sandbox'
    if 'CapEff:\t0000000000000000' not in status:
        return 'capabilities'
    if mode == 'service':
        if set(os.listdir('/sys/class/net')) != {'lo'}: return 'network'
        if not os.statvfs('/').f_flag & os.ST_RDONLY: return 'filesystem'
        return None
    if mode == 'account':
        data_dir = data_dir if data_dir is not None else os.getenv('JOB_RADAR_DATA_DIR', '')
        try:
            owner = os.stat(data_dir).st_uid if data_dir else None
        except PermissionError:
            owner = -1
        except OSError:
            return 'data'
        if owner is None or owner == os.getuid() or os.access(data_dir, os.R_OK) or os.access(data_dir, os.X_OK):
            return 'data'
        return None
    return 'mode'


if __name__ == '__main__':
    if '--check' in sys.argv: check()
    else:
        # Refuse accidental use as an unsandboxed host/web-process parser.
        problem = isolation_problem()
        if problem:
            raise SystemExit(f'CV parser requires its restricted service ({problem}).')
        # In account mode the web account reaches the socket through a shared group.
        serve(mode=0o660 if os.getenv('JOB_RADAR_CV_ISOLATION') == 'account' else 0o600)
