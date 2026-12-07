#!/usr/bin/env python3
"""Read five pinned private E2E helpers into RUNNER_TEMP, never public source.

The existing repository read token is consumed only by the exact GitHub HTTPS
fetch. No credential is persisted, printed or passed in command-line arguments.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT.parent/'release'))
from private_e2e_access import read_credential


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'cleanup'])
    args = parser.parse_args()
    if os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.environ.get('GITHUB_REPOSITORY') != 'goodrain/rainbond':
        raise SystemExit('private helper preparation requires the dedicated official hosted job')
    run = os.environ.get('GITHUB_RUN_ID', '') + '-' + os.environ.get('GITHUB_RUN_ATTEMPT', '')
    if not re.fullmatch('[1-9][0-9]*-[1-9][0-9]*', run):
        raise SystemExit('actual run and attempt required')
    destination = Path(os.environ['RUNNER_TEMP']).resolve() / ('cnb-upgrade-private-' + run)
    link = ROOT / 'harness/api'
    if args.phase == 'cleanup':
        if link.is_symlink() and link.resolve() == destination / 'api':
            link.unlink()
        if destination.exists() and not destination.is_symlink():
            shutil.rmtree(destination)
        return
    try:_,token=read_credential(os.environ)
    except ValueError as failure:raise SystemExit(str(failure))from None
    pins = json.loads((ROOT / 'private-helper-pins.json').read_text())
    if pins['repository'] != 'goodrain/rainbond-e2e-tests' or pins['commit'] != '64a5ed668df78fc027fe71fc5e0d21c2bf9baf46':
        raise SystemExit('private source scope differs')
    allowed = {'client.ts', 'apps.api.ts', 'components.api.ts', 'source-build.api.ts', 'lifecycle.api.ts'}
    if set(pins['files']) != allowed or link.exists() or link.is_symlink():
        raise SystemExit('private helper allowlist or destination differs')
    destination.mkdir(mode=0o700, exist_ok=False)
    repo = destination / 'checkout'
    environment = {k: v for k, v in os.environ.items() if k in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR')}
    environment.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
                       GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',
                       GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + base64.b64encode(('x-access-token:' + token).encode()).decode())
    def git(*values):
        result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'credential.helper=',
                                 '-c', 'http.followRedirects=false', *values], env=environment,
                                capture_output=True, timeout=180)
        if result.returncode:
            raise SystemExit('private pinned E2E fetch/read failed; check configured token repository scope and access')
        return result.stdout
    try:
        git('init', str(repo))
        git('-C', str(repo), 'fetch', '--depth=1', 'https://github.com/goodrain/rainbond-e2e-tests.git', pins['commit'])
        if git('-C', str(repo), 'rev-parse', 'FETCH_HEAD').decode().strip() != pins['commit']:
            raise SystemExit('private E2E fetched commit differs')
        # The symlink resolves outside the public package's ESM scope. Keep the
        # five pinned TS files loadable there without copying a private package.
        module_scope = destination / 'package.json'
        module_scope.write_text('{"type":"module"}\n')
        module_scope.chmod(0o600)
        api = destination / 'api'
        api.mkdir(mode=0o700)
        for name, expected in pins['files'].items():
            value = git('-C', str(repo), 'show', pins['commit'] + ':tests/api/' + name)
            if len(value) > 256 * 1024 or hashlib.sha256(value).hexdigest() != expected:
                raise SystemExit('private E2E helper checksum differs: ' + name)
            file = api / name
            file.write_bytes(value)
            file.chmod(0o600)
        link.symlink_to(api, target_is_directory=True)
        # Compact identities only. Never copy source into public artifacts.
        print('Pinned private E2E helpers prepared in the isolated runner temporary directory')
    except BaseException:
        shutil.rmtree(destination)
        raise


if __name__ == '__main__':
    main()
