#!/usr/bin/env python3
"""Late-secret SSH handoff of exact missing SHA256 files, with durable resume ACKs."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import stat
import subprocess
import tempfile
import time
import phase_log

import ssh_chunks as chunk_transport
import ssh_auth as auth

AUTH_SHA='33769c45572080228ae7e6f3bba924bb8bea02c1c3b1a3f025f1c646310ac880'
HEX = re.compile(r'[0-9a-f]{64}\Z')


def require(ok):
    if not ok:
        raise ValueError('sealed SSH handoff input rejected')


def read(path, limit=None):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (limit is None or info.st_size <= limit))
    return path.read_bytes()


def file_sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while body := stream.read(1024 * 1024): digest.update(body)
    return digest.hexdigest()


def prepare_plan(plan_path, expected_sha, data_root):
    raw = read(plan_path, 2 * 1024 * 1024)
    require(HEX.fullmatch(expected_sha) and hashlib.sha256(raw).hexdigest() == expected_sha)
    value = json.loads(raw)
    require(isinstance(value, dict) and set(value) == {'schema_version', 'files'}
            and type(value['schema_version']) is int and value['schema_version'] == 1
            and isinstance(value['files'], list) and 0 < len(value['files']) <= 1024)
    root = Path(data_root).absolute()
    require(root.is_dir() and not any(p.is_symlink() for p in (root, *root.parents)))
    seen, rows = set(), []
    for entry in value['files']:
        require(isinstance(entry, dict) and set(entry) == {'path', 'sha256', 'size'})
        name, digest, size = entry['path'], entry['sha256'], entry['size']
        require(isinstance(name, str) and str(PurePosixPath(name)) == name and not name.startswith('/')
                and '\\' not in name and '..' not in PurePosixPath(name).parts
                and isinstance(digest, str) and HEX.fullmatch(digest) and digest not in seen
                and type(size) is int and 0 <= size <= 16 * 1024**3)
        source = root / name
        require(not any(p.is_symlink() for p in (source, *source.parents)))
        info = source.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == size and file_sha(source) == digest)
        rows.append({'path': source, 'sha256': digest, 'size': size}); seen.add(digest)
    return rows


def command(credentials, endpoint, known_hosts, receiver_source, reservation=None):
    return ['sshpass', '-e', 'ssh', '-F', '/dev/null', '-T', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'UserKnownHostsFile=' + str(known_hosts), '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', 'HostKeyAlias=' + endpoint, '-o', 'UpdateHostKeys=no', '-o', 'VerifyHostKeyDNS=no',
            '-o', 'CheckHostIP=no', '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no',
            '-o', 'ForwardX11=no', '-o', 'PermitLocalCommand=no', '-o', 'IdentityAgent=none',
            '-o', 'PubkeyAuthentication=no', '-o', 'GSSAPIAuthentication=no',
            '-o', 'KbdInteractiveAuthentication=no', '-o', 'PreferredAuthentications=password',
            '-o', 'NumberOfPasswordPrompts=1', '-o', 'ConnectTimeout=15', '-o', 'ConnectionAttempts=1',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2', '-o', 'Compression=no',
            '-o', 'IPQoS=none', '-p', credentials['PORT'], '-l', credentials['USER'], '--', credentials['HOST'],
            'python3 -I -B -c ' + shlex.quote(receiver_source) + (' --reservation ' + shlex.quote(reservation) if reservation else '')]


def stop(process):
    if process.poll() is None:
        try: os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    process.wait(timeout=5)


@contextmanager
def connection(environment):
    require(hashlib.sha256(read(Path(auth.__file__), 128 * 1024)).hexdigest() == AUTH_SHA)
    value, endpoint, key = auth.credentials(environment)
    child = {k: environment[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in environment}
    child['LC_ALL'] = 'C'
    with tempfile.TemporaryDirectory(prefix='cnb-ssh-handoff-') as temporary:
        root = Path(temporary); root.chmod(0o700); known = root / 'known_hosts'
        fd = os.open(known, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream: stream.write(endpoint + ' ' + key + '\n')
        lookup = subprocess.run(['ssh-keygen', '-F', endpoint, '-f', str(known)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child, timeout=10)
        require(lookup.returncode == 0 and bool(lookup.stdout))
        child['SSHPASS'] = value['PASSWORD']
        yield value, endpoint, known, child


def transfer(plan_path, plan_sha, data_root, receiver_path, receiver_sha, environment, progress=None, timeout=120, reservation=None, maximum_parallel=1, budget=None, timing_context=None, event_sink=None):
    # Finish all local source/size/hash checks before introducing SSH credentials.
    rows = prepare_plan(plan_path, plan_sha, data_root)
    source = read(receiver_path, 128 * 1024)
    require(HEX.fullmatch(receiver_sha) and hashlib.sha256(source).hexdigest() == receiver_sha
            and hashlib.sha256(read(Path(auth.__file__), 128 * 1024)).hexdigest() == AUTH_SHA)
    receiver_source = source.decode('utf-8')
    require(type(maximum_parallel) is int and 1 <= maximum_parallel <= 4)
    if maximum_parallel > 1:
        require(isinstance(reservation,str) and HEX.fullmatch(reservation) and isinstance(budget,dict)
                and budget.get('reservation_id') == reservation and budget.get('files') == {row['sha256']:row['size'] for row in rows}
                and budget.get('maximum_parallel_files') == 4
                and type(budget.get('available_bytes')) is int and budget['available_bytes'] >= budget['required_transfer_live_bytes']
                and budget['available_bytes'] >= budget['required_package_live_bytes'])
    receipts = []
    with connection(environment) as (value, endpoint, known, child):
        def one(row):
            process = subprocess.Popen(command(value, endpoint, known, receiver_source, reservation),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       env=child, start_new_session=True, bufsize=0)
            last = {'bytes': 0, 'time': time.monotonic()}
            def observe(state):
                now = time.monotonic()
                if progress and (state['bytes'] == state['expected_bytes'] or state['bytes'] - last['bytes'] >= 8 * 1024**2 or now - last['time'] >= 20):
                    progress({**state, 'stage': 'ssh_remote_durable_bytes', 'sha256': row['sha256']})
                    last.update(bytes=state['bytes'], time=now)
            try:
                timing=phase_log.Log(timing_context[0],timing_context[1],emit=event_sink) if timing_context is not None else None
                record = chunk_transport.send_file(process, row['path'], row['sha256'], row['size'], timeout=timeout, progress=observe,timing=timing)
                process.stdin.close()
                require(process.wait(timeout=30) == 0)
                require(process.stdout.read(4097) == b'')
                return record
            finally:
                if process.poll() is None: stop(process)
                if not process.stdin.closed: process.stdin.close()
                if not process.stdout.closed: process.stdout.close()
        if maximum_parallel == 1:
            receipts = [one(row) for row in rows]
        else:
            from concurrent.futures import ThreadPoolExecutor
            # Exiting the executor waits for every in-flight file to exit before
            # the caller can send complete/Put to the common lease owner.
            with ThreadPoolExecutor(max_workers=maximum_parallel) as executor:
                receipts = list(executor.map(one, rows))
    return {'schema_version': 1, 'verified': True, 'plan_sha256': plan_sha, 'receiver_sha256': receiver_sha,
            'files': receipts, 'uploaded_bytes': sum(r['uploaded_bytes'] for r in receipts),
            'reused_prefix_bytes': sum(r['resume_bytes'] for r in receipts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('plan', 'plan-sha256', 'data-root', 'receiver', 'receiver-sha256', 'output'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        result = transfer(args.plan, args.plan_sha256, args.data_root, args.receiver, args.receiver_sha256,
                          dict(os.environ), progress=lambda value: print(json.dumps(value, sort_keys=True), flush=True))
        output = Path(args.output)
        require(not output.is_symlink() and not output.exists() and output.parent.is_dir()
                and not any(p.is_symlink() for p in output.parents))
        output.write_text(json.dumps(result, sort_keys=True, separators=(',', ':')) + '\n')
        print(json.dumps({'stage': 'ssh_handoff_complete', 'verified': True,
                          'uploaded_bytes': result['uploaded_bytes'], 'reused_prefix_bytes': result['reused_prefix_bytes']}, sort_keys=True))
        return 0
    except auth.ProbeDiagnostic as error:
        print(json.dumps(error.record(), sort_keys=True)); return 2
    except TimeoutError:
        print('{"stage":"ssh_ack_timeout","exit_code":124}'); return 124
    except BaseException:
        print('{"stage":"ssh_handoff_failed","exit_code":2}'); return 2


if __name__ == '__main__': raise SystemExit(main())
