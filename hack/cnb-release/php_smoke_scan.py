#!/usr/bin/env python3
"""Scan an immutable local PHP app through a temporary anonymous loopback registry."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time
import urllib.request

import php_header_vex
import upstream_acceptance as upstream

DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
LOCAL_IMAGE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_./:@-]*')


def native_architecture():
    machine = platform.machine().lower()
    if platform.system() != 'Linux' or machine not in ('x86_64', 'aarch64', 'arm64'):
        raise ValueError('PHP app scan requires a native Linux amd64/arm64 runner')
    return 'amd64' if machine == 'x86_64' else 'arm64'


def checked(command, *, env=None):
    result = subprocess.run([str(x) for x in command], env=env, capture_output=True, text=True, timeout=1800)
    if result.returncode:
        raise RuntimeError(Path(str(command[0])).name + ' failed: ' + result.stderr[-8000:])
    return result.stdout


def _inspect(image, architecture, environment):
    images = json.loads(checked(['docker', 'image', 'inspect', image], env=environment))
    if (not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict)
            or not isinstance(images[0].get('Id'), str) or not DIGEST.fullmatch(images[0]['Id'])
            or images[0].get('Architecture') != architecture or images[0].get('Os') != 'linux'):
        raise ValueError('actual local PHP image does not match its native Linux architecture/config identity')
    return images[0]['Id']


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, newurl):
        raise ValueError('private registry readiness must not redirect outside its loopback URL')


def _ready(address):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open('http://' + address + '/v2/', timeout=10) as response:
        if response.status != 200:
            raise ValueError('private PHP registry protocol readiness failed')


def _remove_tag(tag, environment):
    try:
        subprocess.run(['docker', 'image', 'rm', tag], env=environment, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _stop_registry(process):
    if process is None:return
    try:process.terminate()
    except ProcessLookupError:return
    try:process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:process.kill()
        except ProcessLookupError:return
        process.wait(timeout=5)


def shared_noble(manifest):
    """Both legacy role aliases must identify the complete ordinary pair."""
    images = manifest.get('images', {})
    return (isinstance(images, dict) and all(isinstance(images.get(role), str) and images[role]
            for role in ('builder', 'run', 'php_builder', 'php_run'))
            and images['builder'] == images['php_builder'] and images['run'] == images['php_run'])


def scan_noble_image(scanner, image, architecture, output_dir):
    """Bind a fresh strict raw scan to a Noble child; inherit no VEX decisions."""
    if (not isinstance(scanner, str) or not upstream.PIN.fullmatch(scanner)
            or not isinstance(image, str) or not upstream.PIN.fullmatch(image)):
        raise ValueError('strict Noble scanner and image must be digest-pinned')
    if architecture not in ('amd64', 'arm64') or architecture != native_architecture():
        raise ValueError('Noble scan architecture must match the native Linux runner')
    work = upstream.evidence.no_links(output_dir)
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError('Noble scan evidence directory must be fresh and empty')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    auth = work / 'auth'; auth.mkdir(mode=0o700); (auth / 'config.json').write_text('{"auths":{}}\n')
    environment = {**{key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ},
                   'DOCKER_CONFIG': str(auth)}
    try:
        digest, child, config = upstream.remote_identity(image, architecture, environment)
        code, raw = upstream.scan_raw(scanner, child, architecture, work / 'trivy-raw.json',
                                      environment=environment, remote=True)
        report, blocking = upstream.raw_findings(raw, config, architecture, references=(image, child), remote=True)
        repos = report['Metadata'].get('RepoDigests')
        canonical = upstream.noble_header_vex.canonical_reference
        if (not isinstance(repos, list) or not any(canonical(ref) in (canonical(image), child) for ref in repos)
                or report['Metadata'].get('OS', {}).get('Family') != 'ubuntu'
                or report['Metadata'].get('OS', {}).get('Name') != '24.04'):
            raise ValueError('strict Noble scan image/OS/child binding differs')
        result = {'schema_version': 1, 'image': image, 'child_digest': digest, 'config_digest': config,
                  'architecture': architecture, 'strict_clean': code == 0 and not blocking,
                  'raw_file_sha256': upstream.sha(raw), 'dispositions': [], 'blocking': blocking,
                  'vex': {'statements': []}}
        (work / 'classification.json').write_bytes(upstream.canonical(result) + b'\n')
        if code != 0 or blocking:
            raise ValueError('shared Noble image has unclassified HIGH/CRITICAL findings')
        return result
    finally:
        shutil.rmtree(auth, ignore_errors=True)


def scan_application(scanner, image, architecture, output_dir, *, noble=False):
    if not isinstance(scanner, str) or not php_header_vex.PINNED.fullmatch(scanner):
        raise ValueError('application scanner must be digest-pinned')
    if not isinstance(image, str) or not LOCAL_IMAGE.fullmatch(image):
        raise ValueError('application scan requires an explicit local Docker image')
    if architecture not in ('amd64', 'arm64') or architecture != native_architecture():
        raise ValueError('application scan architecture must match the native Linux runner')
    work = Path(output_dir).resolve()
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError('application scan evidence directory must be fresh and empty')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime = work / '.runtime';runtime.mkdir(mode=0o700)
    auth = runtime / 'auth';auth.mkdir(mode=0o700);(auth / 'config.json').write_text('{"auths":{}}\n')
    environment = dict(os.environ, DOCKER_CONFIG=str(auth))
    registry = None; tag = None
    log_path = runtime / 'registry.log'
    try:
        original = _inspect(image, architecture, environment)
        with log_path.open('w') as log:
            # Official registry CLI binds localhost; all transfer/readiness addresses use IPv4 loopback explicitly.
            registry = subprocess.Popen(['registry', '-port=0'], env=environment, stdout=log, stderr=subprocess.STDOUT, text=True)
            port = None
            for _ in range(100):
                match = re.search(r'serving on port ([0-9]+)', log_path.read_text()[:65536])
                if match:
                    port = int(match.group(1));break
                if registry.poll() is not None:break
                time.sleep(0.1)
            if port is None or not 1 <= port <= 65535:
                raise ValueError('private loopback PHP registry failed to start')
            address = '127.0.0.1:' + str(port)
            _ready(address)
            tag = address + '/cnb/php:app'
            checked(['docker', 'tag', original, tag], env=environment)
            if _inspect(image, architecture, environment) != original or _inspect(tag, architecture, environment) != original:
                raise ValueError('local PHP image tag changed after immutable identity capture')
            checked(['docker', 'push', tag], env=environment)
            digest = checked(['crane', 'digest', tag], env=environment).strip()
            if not DIGEST.fullmatch(digest):raise ValueError('temporary PHP registry returned no immutable digest')
            pinned = address + '/cnb/php@' + digest
            manifest = json.loads(checked(['crane', 'manifest', '--platform', 'linux/' + architecture, pinned], env=environment))
            if manifest.get('config', {}).get('digest') != original:
                raise ValueError('temporary registry image differs from the original local PHP config identity')
            if noble:
                result = scan_noble_image(scanner, pinned, architecture, work / 'scan')
                if result['config_digest'] != original:
                    raise ValueError('strict PHP scan differs from the original local config identity')
            else:
                result = php_header_vex.scan_image(scanner, pinned, architecture, work / 'scan', allow_derived=True)
            result['application_binding'] = {'local_image': image, 'local_config_digest': original,
                                           'registry_image': pinned, 'architecture': architecture}
            (work / 'application-binding.json').write_text(json.dumps(result['application_binding'], indent=2) + '\n')
            return result
    finally:
        # Remove only this invocation's anonymous tag/process; preserve the original local app image.
        try:
            if tag:_remove_tag(tag, environment)
        finally:
            try:_stop_registry(registry)
            finally:
                shutil.rmtree(runtime, ignore_errors=True)
                shutil.rmtree(work / 'scan' / 'auth', ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('scanner', 'image', 'architecture', 'output-dir'):parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    result = scan_application(args.scanner, args.image, args.architecture, args.output_dir)
    raise SystemExit(1 if result['blocking'] else 0)


if __name__ == '__main__':main()
