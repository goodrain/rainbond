#!/usr/bin/env python3
"""Derive a static bootstrap blueprint from reviewed policy and original artifacts.

The assets owner supplies the sole canonical make/validate implementation. This
module observes no cluster state, never creates keys and never runs a package.
The producing job is in progress; downstream consumers check its final success.
"""
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

from dev_build_proof import canonical, require, sha
import platform_package_producer as platform
import release_entrypoints as entrypoints
from reviewed_policy import load_reviewed_json

sys.path.append(str(Path(__file__).resolve().parents[1] / 'cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire as wire

ROOT = Path(__file__).resolve().parents[2]
REPO = 'goodrain/rainbond'
CALLER = '.github/workflows/offline-platform-package.yml'
JOB = 'signed-offline-bundle'
FILE = 'bootstrap-blueprint.json'
MAX_META = 8 * 1024**2


def canonical_owner(source_root=ROOT):
    """Load the real owner API; missing or conflicting source fails closed."""
    directory = Path(source_root).absolute() / 'hack/offline-acceptance-assets'
    path = directory / 'bootstrap_blueprint.py'
    require(path.is_file() and not any(p.is_symlink() for p in (path, *path.parents)),
            'required canonical assets bootstrap blueprint source is missing')
    expected_assets = directory / 'assets.py'
    cached = sys.modules.get('assets')
    require(cached is None or Path(getattr(cached, '__file__', '')).resolve() == expected_assets.resolve(),
            'cached assets source differs from the canonical blueprint owner')
    sys.path.insert(0, str(directory))
    try:
        spec = importlib.util.spec_from_file_location('_rainbond_bootstrap_blueprint_owner', path)
        require(spec is not None and spec.loader is not None, 'canonical blueprint source is unavailable')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(directory))
    require(callable(getattr(module, 'make', None)) and callable(getattr(module, 'validate', None)),
            'canonical bootstrap blueprint make/validate API is unavailable')
    return module


def candidate_source(encoded, reader, source_root=ROOT):
    path = Path(source_root).absolute() / 'hack/upgrade-validation/acceptance_receipt.py'
    require(path.is_file() and not any(p.is_symlink() for p in (path, *path.parents)),
            'required original candidate loader source is missing')
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location('_rainbond_blueprint_original_candidate', path)
        require(spec is not None and spec.loader is not None, 'candidate loader source is unavailable')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    require(callable(getattr(module, 'load_candidate', None)), 'original candidate loader API is missing')
    return module.load_candidate(encoded, reader)


def context(environment):
    require(environment.get('GITHUB_REPOSITORY') == REPO
            and environment.get('GITHUB_REF') == 'refs/heads/main'
            and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and c.commit(environment.get('GITHUB_SHA'))
            and environment.get('GITHUB_WORKFLOW_SHA') == environment['GITHUB_SHA']
            and environment.get('GITHUB_WORKFLOW_REF') == REPO + '/' + CALLER + '@refs/heads/main'
            and environment.get('GITHUB_JOB') == JOB, 'official main platform job is required')
    allowed = {value.strip() for value in environment.get('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS', '').split(',') if value.strip()}
    require(CALLER in allowed, 'platform caller requires independent approval')
    require(c.digest(environment.get('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256')),
            'independently provisioned public trust SHA256 is required')


def artifact_name(environment):
    run = environment.get('GITHUB_RUN_ID', ''); attempt = environment.get('GITHUB_RUN_ATTEMPT', '')
    require(re.fullmatch('[1-9][0-9]*', run) and re.fullmatch('[1-9][0-9]*', attempt),
            'actual platform run and attempt are required')
    return 'offline-bootstrap-blueprint-' + run + '.' + attempt


def original_entrypoint_inputs(reference, proof, expected, reader):
    """Retain original Chart/entrypoint refs; never regenerate the accepted files."""
    identity = entrypoints.bound_producer(reference, proof, expected['version'])
    require(identity == expected['candidate_producer'], 'original candidate identity differs')
    require(expected.get('producer_file_sha256') == reference.get('file_sha256'),
            'original producer file bytes differ from the verified candidate')
    raw_archive = entrypoints.original_archive(identity, reader)
    files = entrypoints.unpack(raw_archive)
    raw = files.pop('entrypoints.json', None)
    require(isinstance(raw, bytes) and sha(raw) == expected.get('entrypoints_sha256'),
            'original entrypoint bytes differ from the verified candidate')
    manifest = json.loads(raw)
    require(isinstance(manifest, dict) and manifest == entrypoints.manifest(
        reference, proof, files, manifest.get('feed_base_sha256'), manifest.get('published_at')),
        'original entrypoint/source/file association differs')
    entrypoints.verify_upgrade_targets(files['upgrade-versions.json'], proof)
    name = 'release-entrypoints-' + str(identity['run_id']) + '.' + str(identity['attempt'])
    matches = []
    base = '/repos/' + REPO + '/actions/runs/' + str(identity['run_id'])
    for page in range(1, 11):
        rows = reader.api(base + '/artifacts?per_page=100&page=' + str(page))['artifacts']
        require(isinstance(rows, list) and len(rows) <= 100, 'bounded original artifact response is required')
        matches.extend(row for row in rows if row.get('name') == name)
        if len(rows) < 100: break
    require(len(matches) == 1, 'one unique original candidate entrypoint artifact is required')
    item = matches[0]
    require(type(item.get('id')) is int and item['id'] > 0 and item.get('expired') is False
            and item.get('workflow_run', {}).get('id') == identity['run_id']
            and item['workflow_run'].get('head_sha') == identity['source_sha']
            and type(item.get('size_in_bytes')) is int and item['size_in_bytes'] == len(raw_archive)
            and item.get('digest') == 'sha256:' + sha(raw_archive), 'original entrypoint artifact differs')
    def ref(filename, body):
        value = {'kind': 'github_artifact', 'repository': REPO, 'run_id': identity['run_id'],
            'attempt': identity['attempt'], 'artifact_id': item['id'], 'name': name,
            'file': filename, 'sha256': sha(body), 'size': len(body)}
        c.validate_ref(value, max_bytes=MAX_META)
        require(reader.read(value) == body, 'original artifact member bytes differ')
        return value
    entries = json.loads(files['upgrade-versions.json'])
    upgrade_images = next(row['images'] for row in entries if row['version'] == proof['tag'])
    chart = 'rainbond-' + entrypoints.release.chart_version(proof['tag']) + '.tgz'
    return ref('entrypoints.json', raw), ref(chart, files[chart]), copy.deepcopy(upgrade_images)


def build(encoded, policy_path, policy_sha256, environment, reader, *, source_root=ROOT,
          candidate_loader=None, owner=None):
    context(environment)
    loader = candidate_loader or (lambda value, original: candidate_source(value, original, source_root))
    reference, proof, expected = loader(encoded, reader)
    require(isinstance(expected, dict) and expected.get('source_commits', {}).get('rainbond') == environment['GITHUB_SHA'],
            'platform job source must equal the exact candidate Core source')
    policy, _, _ = load_reviewed_json(source_root, policy_path, policy_sha256, environment['GITHUB_SHA'])
    module = owner if owner is not None else canonical_owner(source_root)
    entrypoints_ref, chart_ref, upgrade_images = original_entrypoint_inputs(reference, proof, expected, reader)
    identity, job_id = platform.current_job(environment, CALLER, JOB, reader)
    body = module.make(expected, proof, policy, entrypoints_ref, chart_ref, upgrade_images,
                       public_trust_sha256=environment['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'])
    module.validate(body, expected, proof, public_trust_sha256=environment['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'],
                    entrypoints_ref=entrypoints_ref, chart_ref=chart_ref)
    require(isinstance(body, dict) and len(canonical(body)) <= MAX_META, 'bounded canonical blueprint is required')
    return body, identity, job_id


def _work_path(work):
    work = Path(work).absolute()
    require(not any(path.is_symlink() for path in (work, *work.parents)), 'independent blueprint work directory is required')
    return work


def prepare(encoded, policy_path, policy_sha256, work, *, environment=None, reader=None,
            candidate_loader=None, source_root=ROOT, owner=None):
    env = dict(os.environ) if environment is None else environment
    context(env); work = _work_path(work)
    require(not work.exists(), 'blueprint preparation needs a new work directory')
    work.mkdir(mode=0o700, parents=True)
    try:
        original = reader or offline_inputs.Resolver(work / 'metadata', env)
        body, _, _ = build(encoded, policy_path, policy_sha256, env, original, source_root=source_root,
                            candidate_loader=candidate_loader, owner=owner)
        with (work / FILE).open('xb') as output: output.write(canonical(body))
        return body
    except BaseException:
        shutil.rmtree(work); raise


def bind(encoded, policy_path, policy_sha256, work, artifact_id, name, *, environment=None,
         reader=None, candidate_loader=None, source_root=ROOT, owner=None):
    env = dict(os.environ) if environment is None else environment
    context(env); work = _work_path(work)
    path = platform.regular(work / FILE, MAX_META)
    raw = path.read_bytes()
    original = reader or offline_inputs.Resolver(work / 'bind-metadata', env)
    expected, identity, job_id = build(encoded, policy_path, policy_sha256, env, original, source_root=source_root,
                                     candidate_loader=candidate_loader, owner=owner)
    require(raw == canonical(expected), 'blueprint differs from reviewed policy or original candidate inputs')
    require(type(artifact_id) is int and artifact_id > 0 and name == artifact_name(env),
            'actual current-attempt blueprint upload identity is required')
    item = original.api('/repos/' + REPO + '/actions/artifacts/' + str(artifact_id))
    require(item.get('id') == artifact_id and item.get('name') == name and item.get('expired') is False
            and item.get('workflow_run', {}).get('id') == identity['run_id']
            and item['workflow_run'].get('head_sha') == identity['source_sha']
            and type(item.get('size_in_bytes')) is int and 0 < item['size_in_bytes'] <= entrypoints.MAX_ZIP
            and isinstance(item.get('digest'), str) and re.fullmatch('sha256:[a-f0-9]{64}', item['digest']),
            'original blueprint upload differs from the current platform job')
    reference = {'kind': 'github_artifact', 'repository': REPO, 'run_id': identity['run_id'],
        'attempt': identity['attempt'], 'artifact_id': artifact_id, 'name': name,
        'file': FILE, 'sha256': sha(raw), 'size': len(raw)}
    c.validate_ref(reference, max_bytes=MAX_META)
    require(original.read(reference) == raw, 'uploaded original blueprint bytes differ')
    return {'blueprint_ref': reference, 'producer': identity, 'job_id': job_id}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for action in ('prepare', 'bind'):
        command = commands.add_parser(action)
        for field in ('producer-ref-ap', 'policy-path', 'policy-sha256', 'work-dir'):
            command.add_argument('--' + field, required=True)
        if action == 'bind':
            command.add_argument('--artifact-id', type=int, required=True)
            command.add_argument('--artifact-name', required=True)
    args = parser.parse_args(argv)
    if args.command == 'prepare':
        prepare(args.producer_ref_ap, args.policy_path, args.policy_sha256, args.work_dir)
        path = Path(args.work_dir) / FILE
        print(json.dumps({'file': FILE, 'sha256': sha(path.read_bytes()), 'size': path.stat().st_size}, sort_keys=True))
    else:
        value = bind(args.producer_ref_ap, args.policy_path, args.policy_sha256, args.work_dir, args.artifact_id, args.artifact_name)
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write('bootstrap_blueprint_ref=' + wire.encode_ref(value['blueprint_ref']) + '\n')
                output.write('bootstrap_input_ap=' + wire.encode_bytes(canonical(value)) + '\n')
        print(json.dumps(value, sort_keys=True))


if __name__ == '__main__':
    try: main()
    except (ValueError, KeyError, OSError) as error:
        raise SystemExit('bootstrap blueprint producer rejected: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None
