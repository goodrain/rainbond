#!/usr/bin/env python3
"""Forced SSH command for copying pinned Rainbond images with temporary auth.

Install alongside root-owned sync-image.sh and retry.sh. The dedicated SSH key
must use restrict,command="/usr/bin/python3 /trusted/registry_sync_server.py".
The client may request only rainbond-registry-sync-v1; it cannot supply code.
"""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import select
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

COMMAND = 'rainbond-registry-sync-v1'
MAX_INPUT = 1024 * 1024
TOTAL_SECONDS = 80 * 60
SCRIPTS = ('sync-image.sh', 'retry.sh')
ACR = 'registry.cn-hangzhou.aliyuncs.com'
AUTH_HOSTS = {'docker.io', 'index.docker.io', 'registry-1.docker.io',
              'https://index.docker.io/v1/', ACR}
SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGALRM)


class Rejected(Exception):
    """A fixed, safe diagnostic; never include external text."""


class Interrupted(Exception):
    def __init__(self, code, reason):
        self.code, self.reason = code, reason


def require(condition, reason='invalid_request'):
    if not condition:
        raise Rejected(reason)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value)
        value[key] = item
    return value


def read_request(stream):
    raw = stream.read(MAX_INPUT + 1)
    require(isinstance(raw, bytes) and len(raw) <= MAX_INPUT, 'request_size')
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError):
        raise Rejected('invalid_request') from None


def timeout_value(value):
    require(isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,3}[sm]', value), 'invalid_timeout')
    seconds = int(value[:-1]) * (60 if value[-1] == 'm' else 1)
    require(seconds <= 1200, 'invalid_timeout')
    return value


def validate_request(value, script_dir):
    required = {'protocol', 'source', 'target', 'index_only', 'auths', 'script_sha256'}
    require(isinstance(value, dict) and required <= value.keys()
            and value.keys() <= required | {'retry_timeout', 'upload_timeout'})
    require(type(value['protocol']) is int and value['protocol'] == 1)
    require(type(value['index_only']) is bool)
    image = r'([a-z0-9]+(?:[._-][a-z0-9]+)*)'
    source = value['source']
    require(isinstance(source, str))
    matched = re.fullmatch(r'docker\.io/rainbond/' + image + r'@sha256:([0-9a-f]{64})', source)
    require(matched is not None, 'invalid_image')
    target = value['target']
    require(isinstance(target, str) and re.fullmatch(
        re.escape(ACR + '/goodrain/' + matched[1]) + r':[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', target), 'invalid_image')
    auths = value['auths']
    require(isinstance(auths, dict) and 1 <= len(auths) <= len(AUTH_HOSTS)
            and auths.keys() <= AUTH_HOSTS and ACR in auths, 'invalid_auth')
    for row in auths.values():
        require(isinstance(row, dict) and set(row) == {'auth'} and isinstance(row['auth'], str)
                and 0 < len(row['auth']) <= 65536, 'invalid_auth')
        try:
            decoded = base64.b64decode(row['auth'], validate=True)
        except (ValueError, UnicodeError):
            raise Rejected('invalid_auth') from None
        user, separator, password = decoded.partition(b':')
        require(user and separator and password and all(byte >= 32 and byte != 127 for byte in decoded), 'invalid_auth')
    pins = value['script_sha256']
    require(isinstance(pins, dict) and set(pins) == set(SCRIPTS), 'script_mismatch')
    for name in SCRIPTS:
        path = script_dir / name
        try:
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_INPUT, 'script_mismatch')
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            raise Rejected('script_mismatch') from None
        require(isinstance(pins[name], str) and re.fullmatch('[0-9a-f]{64}', pins[name])
                and pins[name] == actual, 'script_mismatch')
    retry = timeout_value(value.get('retry_timeout', '5m'))
    upload = timeout_value(value.get('upload_timeout', '20m'))
    return {**value, 'retry_timeout': retry, 'upload_timeout': retry if value['index_only'] else upload}


def emit(output, started, stage, **fields):
    try:
        output.write(json.dumps({'stage': stage, 'elapsed_seconds': round(time.monotonic() - started, 3), **fields}, sort_keys=True) + '\n')
        output.flush()
    except (BrokenPipeError, OSError):
        raise Interrupted(141, 'disconnected') from None


@contextmanager
def interrupt_handlers(seconds):
    old_handlers = {number: signal.getsignal(number) for number in SIGNALS}
    old_timer = signal.getitimer(signal.ITIMER_REAL)

    def interrupted(number, _frame):
        raise Interrupted(124 if number == signal.SIGALRM else 128 + number,
                          'deadline' if number == signal.SIGALRM else 'interrupted')

    try:
        for number in SIGNALS:
            signal.signal(number, interrupted)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for number, handler in old_handlers.items():
            signal.signal(number, handler)
        signal.setitimer(signal.ITIMER_REAL, *old_timer)


def disconnect_watch(output):
    try:
        descriptor = output.fileno()
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            return None
        watch = select.poll()
        watch.register(descriptor, select.POLLERR | select.POLLHUP | select.POLLNVAL)
        return watch
    except (AttributeError, OSError, ValueError):
        return None


def stop_group(process):
    # Give the trusted Docker wrapper's TERM/EXIT traps time to remove its
    # container. Keep the leader unreaped during grace so its process group
    # remains addressable even if the shell exits before its descendants.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    except PermissionError:
        if process.returncode is None:
            raise
        return
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            # macOS can report EPERM for a group containing only zombies.
            if process.poll() is None:
                raise
            break
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process.returncode is None:
            raise
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def run_sync(request, script_dir, output, started, deadline):
    with tempfile.TemporaryDirectory(prefix='rainbond-registry-sync-') as temporary:
        work = Path(temporary)
        work.chmod(0o700)
        auth_dir = work / 'docker'
        auth_dir.mkdir(mode=0o700)
        descriptor = os.open(auth_dir / 'config.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump({'auths': request['auths']}, stream)
        environment = {'PATH': str(script_dir / 'bin') + ':/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                       'HOME': temporary, 'LANG': 'C', 'LC_ALL': 'C', 'RUNNER_TEMP': temporary,
                       'DOCKER_CONFIG': str(auth_dir), 'RETRY_TIMEOUT': request['retry_timeout'],
                       'SYNC_UPLOAD_TIMEOUT': request['upload_timeout']}
        argv = ['/bin/bash', str(script_dir / 'sync-image.sh')]
        if request['index_only']:
            argv.append('--index-only')
        argv.extend((request['source'], request['target']))
        messages = {
            'Downloading ' + request['source'] + ' to the runner': 'download',
            'Uploading cached layers to ' + request['target']: 'upload',
            'Verified ' + request['target'] + '@' + request['source'].rsplit('@', 1)[1]: 'verified',
        }
        watch = disconnect_watch(output)
        process = None
        try:
            # Defer delivery until the child is recorded. Blocking these signals
            # would also block them in the child and prevent group cancellation.
            pending = []
            handlers = {number: signal.getsignal(number) for number in SIGNALS}
            try:
                for number in SIGNALS:
                    signal.signal(number, lambda received, _frame: pending.append(received))
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, cwd=work, env=environment, start_new_session=True)
            finally:
                for number, handler in handlers.items():
                    signal.signal(number, handler)
            if pending:
                handlers[pending[0]](pending[0], None)
            emit(output, started, 'started')
            buffer = b''
            verified = False
            os.set_blocking(process.stdout.fileno(), False)
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    if time.monotonic() >= deadline:
                        raise Interrupted(124, 'deadline')
                    if watch is not None and watch.poll(0):
                        raise Interrupted(141, 'disconnected')
                    for key, _ in selector.select(0.2):
                        chunk = os.read(key.fd, 8192)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        buffer += chunk
                        while b'\n' in buffer:
                            line, buffer = buffer.split(b'\n', 1)
                            message = line.decode('utf-8', errors='replace')
                            stage = messages.get(message)
                            if stage:
                                emit(output, started, stage)
                                verified = verified or stage == 'verified'
                            else:
                                retry = re.fullmatch(r'::warning::Registry command failed \(exit ([0-9]{1,3}), attempt ([123])/3\)', message)
                                if retry and 1 <= int(retry[1]) <= 255:
                                    emit(output, started, 'retry', exit_code=int(retry[1]), attempt=int(retry[2]))
                        # Ignore arbitrary client diagnostics, including auth errors.
                        buffer = buffer[-8192:]
                    status = process.poll()
                    if status is not None:
                        break
            status = status if status >= 0 else 128 - status
            if status == 0 and not verified:
                emit(output, started, 'verified')
            elif status:
                emit(output, started, 'failed', reason='registry_command_failed', exit_code=status)
            return status
        finally:
            if process is not None:
                stop_group(process)
                process.stdout.close()


def serve(input_stream, output, environment, *, script_dir=None, total_timeout=TOTAL_SECONDS):
    started = time.monotonic()
    script_dir = Path(script_dir) if script_dir is not None else Path(__file__).resolve().parent
    try:
        with interrupt_handlers(min(total_timeout, TOTAL_SECONDS)):
            require(environment.get('SSH_ORIGINAL_COMMAND') == COMMAND, 'invalid_command')
            request = validate_request(read_request(input_stream), script_dir)
            return run_sync(request, script_dir, output, started, started + min(total_timeout, TOTAL_SECONDS))
    except Rejected as error:
        status, reason = 2, str(error)
    except Interrupted as error:
        status, reason = error.code, error.reason
    except Exception:
        status, reason = 2, 'server_failed'
    try:
        emit(output, started, 'failed', reason=reason, exit_code=status)
    except Interrupted:
        pass
    return status


def main():
    status = serve(sys.stdin.buffer, sys.stdout, os.environ)
    if status == 141:
        # Avoid a second broken-pipe flush changing the intended exit status.
        descriptor = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(descriptor, sys.stdout.fileno())
        finally:
            os.close(descriptor)
    return status


if __name__ == '__main__':
    sys.exit(main())
