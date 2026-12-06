#!/usr/bin/env python3
"""Only official 6.12 installation preflight on two disposable public hosted VMs."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

CODE = Path(__file__).resolve().parent
ROOT = CODE
UPSTREAM_SHA256 = 'abd9c229e885fe1b4cdcb34b18e485ca71a05dfda96be8e463a1ace305f184eb'
BRANCH = 'refs/heads/codex/cnb-612-public-baseline-preflight'
BASE = 'docker.io/rainbond/rainbond:v6.12.0-release-k3s@sha256:9fabaab5f3d8dbf11df049d96b346c12530dbaf3e39ce219d809b520a6c6f433'
FLAGS = {'scope': 'official-6.12-standalone-install-only', 'actual_upgrade': False,
         'production_ready': False, 'upgrade_gate_eligible': False}
UPSTREAM_OUTPUTS = {'resources.json', 'baseline-install.json', 'pod-status.json', 'diagnostics-unavailable.json'}


class BaselineRecorded(Exception):
    pass


def boundary():
    if (os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
        os.environ.get('GITHUB_REPOSITORY') != 'goodrain/rainbond' or
        os.environ.get('BASELINE_REPOSITORY_PUBLIC') != 'true' or
        os.environ.get('GITHUB_REF') != BRANCH or
        os.environ.get('GITHUB_EVENT_NAME') not in ('push', 'workflow_dispatch')):
        raise RuntimeError('dedicated public hosted test branch required')
    run = os.environ.get('GITHUB_RUN_ID', '') + '-' + os.environ.get('GITHUB_RUN_ATTEMPT', '')
    if not re.fullmatch(r'[1-9][0-9]*-[1-9][0-9]*', run):
        raise RuntimeError('actual run and attempt required')
    native = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    if platform.system() != 'Linux' or native not in ('amd64', 'arm64') or native != os.environ.get('EXPECTED_ARCH'):
        raise RuntimeError('native Linux matrix architecture required')
    return {'run_id': os.environ['GITHUB_RUN_ID'], 'run_attempt': os.environ['GITHUB_RUN_ATTEMPT'],
            'architecture': native, 'ref': BRANCH, 'repository': 'goodrain/rainbond',
            'commit': os.environ.get('GITHUB_SHA'), 'container': 'cnb-upgrade-' + run}


def save(name, value):
    out = ROOT / 'evidence'
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def load_upstream():
    path = CODE / 'upstream_runner.py'
    if hashlib.sha256(path.read_bytes()).hexdigest() != UPSTREAM_SHA256:
        raise RuntimeError('reviewed upstream source hash differs')
    spec = importlib.util.spec_from_file_location('baseline_612_upstream', path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    if runner.BASE != BASE:
        raise RuntimeError('official fixed baseline reference differs')
    runner.ROOT, runner.OUT = ROOT, ROOT / 'evidence'
    return runner


def call_upstream(runner, phase):
    original_argv = sys.argv
    sys.argv = ['upstream_runner.py', phase]
    try:
        return runner.main()
    finally:
        sys.argv = original_argv


def standalone_metadata(runner, architecture):
    # Request selected image metadata only. Image env/config and docker logs are never returned.
    fmt = '{"image_id":{{json .Id}},"architecture":{{json .Architecture}},"os":{{json .Os}},"repo_digests":{{json .RepoDigests}}}'
    data = json.loads(runner.command(['docker', 'image', 'inspect', BASE, '--format', fmt]))
    if data.get('architecture') != architecture or data.get('os') != 'linux':
        raise RuntimeError('installed standalone native architecture differs')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', data.get('image_id', '')):
        raise RuntimeError('installed standalone config identity absent')
    pinned = BASE.rsplit('@', 1)[1]
    accepted = {'docker.io/rainbond/rainbond@' + pinned, 'rainbond/rainbond@' + pinned}
    if not accepted.intersection(data.get('repo_digests') or []):
        raise RuntimeError('installed standalone pinned repo digest absent')
    save('standalone-metadata.json', {**FLAGS, **data, 'requested_reference': BASE})


def execute(phase):
    context = boundary()
    if phase == 'guard':
        return {**FLAGS, **context, 'boundary_passed': True}
    runner = load_upstream()
    if phase == 'start':
        # Upstream rejects existing evidence, so the first write remains its own resource snapshot.
        upstream_save = runner.save
        def bounded_save(name, value):
            if name not in UPSTREAM_OUTPUTS:
                raise RuntimeError('unreviewed upstream artifact denied')
            upstream_save(name, {**value, **FLAGS} if isinstance(value, dict) else value)
            if name == 'baseline-install.json':
                # The actual upstream snapshot was written after Console version, all five
                # role rollouts, chart hash and namespace UID. Stop before any source server.
                raise BaselineRecorded()
        runner.save = bounded_save
        try:
            try:
                call_upstream(runner, 'start')
                raise RuntimeError('baseline snapshot was not reached')
            except BaselineRecorded:
                pass
            standalone_metadata(runner, context['architecture'])
        except BaseException as error:
            category = 'blocked_resources' if isinstance(error, SystemExit) and str(error).startswith('blocked_resources:') else 'baseline_install_failed'
            save('phase-start.json', {**FLAGS, **context, 'passed': False, 'category': category,
                                      'error_type': type(error).__name__})
            raise RuntimeError(category) from None
        result = {**FLAGS, **context, 'passed': True, 'baseline_install_passed': True}
        save('phase-start.json', result)
        return result
    if phase == 'diagnose':
        call_upstream(runner, 'diagnose')
        available = (ROOT / 'evidence/pod-status.json').is_file()
        result = {**FLAGS, **context, 'passed': available, 'bounded_diagnostics_available': available}
        save('phase-diagnose.json', result)
        if not available:
            raise RuntimeError('bounded cluster diagnostics unavailable')
        return result
    if phase == 'cleanup':
        call_upstream(runner, 'cleanup')
        remaining = runner.command(['docker', 'ps', '-a', '--filter', 'name=^/' + context['container'] + '$', '--format', '{{.Names}}'])
        result = {**FLAGS, **context, 'passed': not remaining, 'container_removed': not remaining}
        save('phase-cleanup.json', result)
        if remaining:
            raise RuntimeError('current isolated container remains')
        return result
    if phase == 'report':
        phases = {}
        for name in ('start', 'diagnose', 'cleanup'):
            path = ROOT / 'evidence' / ('phase-' + name + '.json')
            phases[name] = json.loads(path.read_text()) if path.is_file() else {'passed': False, 'category': 'phase_not_completed'}
        result = {**FLAGS, **context, 'baseline_preflight_passed': all(v.get('passed') is True for v in phases.values()),
                  'phase_results': phases, 'standalone_reference': BASE,
                  'upstream_source_sha256': UPSTREAM_SHA256}
        save('baseline-preflight.json', result)
        summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary_path:
            with Path(summary_path).open('a') as output:
                output.write('6.12 baseline installation preflight: ' + ('passed' if result['baseline_preflight_passed'] else 'failed') + '\n\n')
                output.write('actual_upgrade=false; production_ready=false; upgrade_gate_eligible=false\n')
        return result
    raise RuntimeError('phase outside baseline-only allowlist')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['guard', 'start', 'diagnose', 'cleanup', 'report'])
    args = parser.parse_args()
    try:
        result = execute(args.phase)
        print(json.dumps({**FLAGS, 'phase': args.phase,
                          'passed': result.get('passed', result.get('baseline_preflight_passed'))}))
        return 0 if result.get('passed', result.get('baseline_preflight_passed', True)) else 1
    except BaseException as error:
        # Neither raw Console nor docker output, request bodies, env nor exception text is emitted.
        print(json.dumps({**FLAGS, 'phase': args.phase, 'passed': False, 'error_type': type(error).__name__}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
