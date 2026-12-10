#!/usr/bin/env python3
"""Resolve exact dev sources and record actual checkout/build output identities."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse

REPOS = {'rainbond': 'goodrain/rainbond', 'console': 'goodrain/rainbond-console',
         'ui': 'goodrain/rainbond-ui', 'operator': 'goodrain/rainbond-operator'}
REGION = {'api', 'worker', 'chaos', 'mq', 'init-probe'}
LIMIT = 4 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value, width=64):
    require(isinstance(value, str) and re.fullmatch('[a-f0-9]{' + str(width) + '}', value), 'invalid source digest')
    return value


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def attempt_ap(value):
    require(isinstance(value, str) and re.fullmatch('[1-9][0-9]*', value), 'invalid build attempt')
    return value.encode().hex().translate(str.maketrans('0123456789abcdef', 'ABCDEFGHIJKLMNOP'))


def gh(path):
    require(path.startswith('repos/goodrain/') and '..' not in path and '\\' not in path, 'invalid source API path')
    result = subprocess.run(['gh', 'api', path], capture_output=True, timeout=60)
    require(result.returncode == 0 and len(result.stdout) <= 16 * LIMIT, 'source API request failed')
    return json.loads(result.stdout)


def read_source(repo, path, source):
    digest(source, 40)
    require(repo in REPOS.values() and re.fullmatch('[A-Za-z0-9_./-]+', path) and
            all(part not in ('', '.', '..') for part in path.split('/')), 'invalid generated source path')
    row = gh('repos/' + repo + '/contents/' + path + '?ref=' + source)
    require(row.get('type') == 'file' and row.get('encoding') == 'base64' and row.get('size', LIMIT + 1) <= LIMIT,
            'source must be a bounded ordinary file')
    return base64.b64decode(row['content'].replace('\n', ''), validate=True)


def resolve(env, github=None):
    github = github or gh
    who = env.get('INPUT_BUILD_WHO')
    require(who in ('region', 'console', 'operator', 'all'), 'invalid dev build selection')
    require(re.fullmatch('dev-[A-Za-z0-9_.-]{1,124}', env.get('INPUT_DEV_TAG', '')), 'dev tags must be isolated')
    fields = [env.get('INPUT_' + key, '') for key in ('REQUEST_ID', 'MANIFEST_SHA256', 'LOCK_SHA256')]
    core_ref = env.get('INPUT_RAINBOND_REF', '')
    strict = bool(core_ref) or any(fields)
    if strict:
        digest(core_ref, 40)
        for value in fields:
            digest(value)
        require(who in ('region', 'console') and env.get('INPUT_UNIT_TEST') == 'true', 'strict builds retain required tests')
        require(who != 'region' or env.get('INPUT_BRANCH') == core_ref, 'strict region source differs from its Core binding')
    refs = dict.fromkeys(REPOS, '')
    required = []
    if who in ('region', 'all'):
        required.append(('rainbond', env.get('INPUT_BRANCH', '')))
    if who in ('operator', 'all'):
        required.append(('operator', env.get('INPUT_BRANCH', '')))
    if who in ('console', 'all'):
        required.append(('console', env.get('INPUT_BRANCH', '')))
        if env.get('INPUT_UI_BRANCH'):
            required.append(('ui', env['INPUT_UI_BRANCH']))
        require(not strict or bool(env.get('INPUT_UI_BRANCH')), 'strict console must build its exact UI')
        if strict:
            required.append(('rainbond', env.get('INPUT_RAINBOND_REF', '')))
    for role, ref in required:
        require(isinstance(ref, str) and 0 < len(ref) <= 200 and not ref.startswith('-') and '@{' not in ref,
                'invalid source ref')
        valid_ref = subprocess.run(['git', 'check-ref-format', '--branch', ref], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(valid_ref.returncode == 0, 'invalid source ref')
        if strict:
            digest(ref, 40)
        commit = github('repos/' + REPOS[role] + '/commits/' + urllib.parse.quote(ref, safe=''))
        source = digest(commit.get('sha'), 40)
        require(not re.fullmatch('[a-f0-9]{40}', ref) or source == ref, 'requested commit changed')
        refs[role] = source
    return dict(refs, strict=strict, who=who)


def local_file(root, path):
    require(re.fullmatch('[A-Za-z0-9_./-]+', path) and all(p not in ('', '.', '..') for p in path.split('/')),
            'unsafe generated file path')
    root = Path(root).resolve()
    target = root / path
    require(target.is_file() and not any(p.is_symlink() for p in [target, *target.parents] if p != root and root in p.parents)
            and target.stat().st_size <= LIMIT, 'generated source missing or linked')
    return target.read_bytes()


def versions(env, refs, role, root, read=None):
    read = read or read_source
    if not refs['strict']:
        return {}
    def actual(which, path):
        return local_file(root, path) if which == role else read(REPOS[which], path, refs[which])
    manifest_bytes = actual('rainbond', 'hack/cnb-release/cnb-release.json')
    lock_bytes = actual('rainbond', 'hack/cnb-release/lock.json')
    require(sha(manifest_bytes) == env['INPUT_MANIFEST_SHA256'] and sha(lock_bytes) == env['INPUT_LOCK_SHA256'],
            'checked-out or fetched actual version bytes differ')
    manifest = json.loads(manifest_bytes)
    require(manifest.get('lock_sha256') == sha(lock_bytes), 'manifest lock binding differs')
    for key, which, allow_empty in [('generated_files', 'rainbond', False), ('console_generated_files', 'console', True)]:
        if not refs[which]:
            continue
        items = manifest.get(key)
        min_count = 0 if allow_empty else 1
        require(isinstance(items, dict) and min_count <= len(items) <= 64, 'missing finalized generated sources')
        for path, expected in items.items():
            digest(expected)
            require(sha(actual(which, path)) == expected, 'actual generated source mismatch')
    return {'manifest_sha256': sha(manifest_bytes), 'lock_sha256': sha(lock_bytes)}


def image_reference(component, tag):
    image = 'rainbond' if component == 'console' else 'rainbond-ui' if component == 'ui' else 'rainbond-operator' if component == 'operator' else 'rbd-' + component
    registry = 'docker.io/rainbond' if component == 'ui' else 'registry.cn-hangzhou.aliyuncs.com/goodrain'
    return registry + '/' + image + ':' + tag


def metadata(env, refs, component, root, ui=None, read=None):
    read = read or read_source
    role = 'rainbond' if component in REGION else component
    require(role in REPOS and refs[role], 'component source is unresolved')
    actual = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    require(actual == refs[role], 'actual checkout differs from resolved commit')
    ver = versions(env, refs, role, root, read)
    labels = {'org.opencontainers.image.revision': actual,
              'org.opencontainers.image.source': 'https://github.com/' + REPOS[role]}
    sources = {role: actual}
    extra = {}
    if refs['strict']:
        labels.update({'io.rainbond.cnb.request-id': env['INPUT_REQUEST_ID'],
                       'io.rainbond.cnb.manifest-sha256': ver['manifest_sha256'],
                       'io.rainbond.cnb.lock-sha256': ver['lock_sha256']})
    filename = 'hack/contrib/docker/' + component + '/Dockerfile' if role == 'rainbond' else 'Dockerfile'
    recipe = local_file(root, filename)
    recipe_sha = sha(recipe)
    if role == 'console' and refs['ui']:
        require(isinstance(ui, dict) and ui.get('component') == 'ui' and
                ui.get('request_id') == env.get('INPUT_REQUEST_ID', '') and
                ui.get('workflow_source') == (env.get('GITHUB_WORKFLOW_SHA') or env['GITHUB_SHA']) and
                ui.get('run_id') == env['GITHUB_RUN_ID'] and type(ui.get('run_attempt')) is int and
                0 < ui['run_attempt'] <= int(env['GITHUB_RUN_ATTEMPT']) and
                ui.get('sources') == {'ui': refs['ui']}, 'actual UI producer/source mismatch')
        ui_digest = 'sha256:' + digest(ui.get('digest', '').removeprefix('sha256:'))
        original = b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui'
        require(recipe.count(original) == 1, 'console UI stage changed; refusing an unverified recipe rewrite')
        recipe = recipe.replace(original, ('FROM docker.io/rainbond/rainbond-ui@' + ui_digest + ' AS ui').encode())
        filename = '.cnb-dev-Dockerfile'
        (Path(root) / filename).write_bytes(recipe)
        labels.update({'io.rainbond.ui.revision': refs['ui'], 'io.rainbond.ui.digest': ui_digest})
        sources['ui'] = refs['ui']
        if refs['strict']:
            extra['ui_image'] = 'docker.io/rainbond/rainbond-ui@' + ui_digest
    elif role == 'console':
        require(not refs['strict'], 'strict console cannot reuse an unproven UI')
    return {'schema_version': 1, 'component': component, 'request_id': env.get('INPUT_REQUEST_ID', ''),
            'run_id': env['GITHUB_RUN_ID'], 'run_attempt': int(env['GITHUB_RUN_ATTEMPT']),
            'workflow_source': digest(env.get('GITHUB_WORKFLOW_SHA') or env['GITHUB_SHA'], 40),
            'sources': sources, 'image': image_reference(component, env['INPUT_DEV_TAG']),
            'labels': labels, 'dockerfile': str(Path(root) / filename), 'original_dockerfile_sha256': recipe_sha,
            'actual_dockerfile_sha256': sha(recipe), **ver, **extra}


def strict_part(row, refs, env):
    component = row.get('component')
    require(isinstance(component, str), 'build component missing')
    role = 'rainbond' if component in REGION else component
    require(role in REPOS, 'unknown build component')
    sources = {role: digest(refs.get(role), 40)}
    if role == 'console':
        sources['ui'] = digest(refs.get('ui'), 40)
    require(row.get('sources') == sources, 'strict build part checkout differs')
    require(row.get('image') == image_reference(component, env['INPUT_DEV_TAG']), 'strict build image repository or tag differs')
    labels = row.get('labels')
    expected = {'org.opencontainers.image.revision': sources[role],
                'org.opencontainers.image.source': 'https://github.com/' + REPOS[role],
                'io.rainbond.cnb.request-id': env['INPUT_REQUEST_ID']}
    for key in ('manifest_sha256', 'lock_sha256'):
        value = env['INPUT_' + key.upper()]
        require(row.get(key) == value, 'strict build manifest or lock differs')
        expected['io.rainbond.cnb.' + key.replace('_', '-')] = value
    require(isinstance(labels, dict) and all(labels.get(key) == value for key, value in expected.items()),
            'strict build source or CNB labels differ')
    digest(row.get('original_dockerfile_sha256'))
    digest(row.get('actual_dockerfile_sha256'))


def strict_ui_links(records, refs):
    for row in records:
        if row['component'] != 'console':
            continue
        labels = row['labels']
        value = labels.get('io.rainbond.ui.digest')
        require(isinstance(value, str) and re.fullmatch('sha256:[a-f0-9]{64}', value)
                and labels.get('io.rainbond.ui.revision') == refs['ui']
                and row.get('ui_image') == 'docker.io/rainbond/rainbond-ui@' + value,
                'Console UI image and labels differ')
        # A partial rerun may leave Console consuming an earlier original UI.
        # Keep that proof and its attempt; never relabel it as the newest build.
        require(any(ui['component'] == 'ui' and ui['digest'] == value
                    and ui['run_attempt'] <= row['run_attempt'] for ui in records),
                'Console consumed UI has no original same-run producer')


def combine(records, refs, env):
    if refs['strict']:
        for key in ('REQUEST_ID', 'MANIFEST_SHA256', 'LOCK_SHA256'):
            digest(env.get('INPUT_' + key))
        require(re.fullmatch('dev-[A-Za-z0-9_.-]{1,124}', env.get('INPUT_DEV_TAG', '')), 'dev tags must be isolated')
    by_component = {}
    seen = set()
    for row in records:
        require(isinstance(row, dict) and row.get('schema_version') == 1 and row.get('run_id') == env['GITHUB_RUN_ID'] and
                type(row.get('run_attempt')) is int and 0 < row['run_attempt'] <= int(env['GITHUB_RUN_ATTEMPT']) and
                row.get('workflow_source') == (env.get('GITHUB_WORKFLOW_SHA') or env['GITHUB_SHA']) and
                row.get('request_id') == env.get('INPUT_REQUEST_ID', ''), 'mixed build producers')
        require(isinstance(row.get('digest'), str) and re.fullmatch('sha256:[a-f0-9]{64}', row['digest']), 'build output digest missing')
        if refs['strict']:
            strict_part(row, refs, env)
        component = row['component']
        key = (component, row['run_attempt'])
        require(key not in seen, 'duplicate producer for component attempt')
        seen.add(key)
        previous = by_component.get(component)
        require(previous is None or previous['run_attempt'] != row['run_attempt'], 'duplicate producer for component attempt')
        if previous is None or row['run_attempt'] > previous['run_attempt']:
            by_component[component] = row
    for component, row in by_component.items():
        role = 'rainbond' if component in REGION else component
        require(role in REPOS and row.get('sources', {}).get(role) == refs[role], 'build part checkout differs')
        if role == 'console' and refs['ui']:
            require(row['sources'].get('ui') == refs['ui'], 'Console part UI differs')
    required = set()
    if refs['who'] in ('region', 'all'):
        required |= REGION
    if refs['who'] in ('console', 'all'):
        required |= {'console'} | ({'ui'} if refs['ui'] else set())
    if refs['who'] in ('operator', 'all'):
        required.add('operator')
    require(set(by_component) == required, 'required dev build components did not all complete')
    if refs['strict']:
        strict_ui_links(records, refs)
    return {'schema_version': 1, 'request_id': env.get('INPUT_REQUEST_ID', ''),
            'run_id': env['GITHUB_RUN_ID'], 'run_attempt': int(env['GITHUB_RUN_ATTEMPT']),
            'workflow_source': env.get('GITHUB_WORKFLOW_SHA') or env['GITHUB_SHA'], 'components': by_component,
            'producer_history': records}


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical(value)
    require(len(data) <= LIMIT, 'build evidence exceeds size limit')
    path.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('resolve', 'metadata', 'record', 'combine'))
    parser.add_argument('--refs')
    parser.add_argument('--root', default='source')
    parser.add_argument('--component')
    parser.add_argument('--ui')
    parser.add_argument('--metadata')
    parser.add_argument('--parts')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    env = os.environ
    if args.command == 'resolve':
        value = resolve(env)
        write(args.output, value)
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            output.write('attempt=' + attempt_ap(env['GITHUB_RUN_ATTEMPT']) + '\n')
            for role in REPOS:
                output.write(role + '=' + value[role] + '\n')
    elif args.command == 'metadata':
        refs = json.loads(Path(args.refs).read_bytes())
        ui = json.loads(Path(args.ui).read_bytes()) if args.ui else None
        value = metadata(env, refs, args.component, args.root, ui)
        write(args.output, value)
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            output.write('dockerfile=' + value['dockerfile'] + '\nlabels<<CNB_LABELS\n')
            output.write('\n'.join(k + '=' + v for k, v in value['labels'].items()) + '\nCNB_LABELS\n')
    elif args.command == 'record':
        value = json.loads(Path(args.metadata).read_bytes())
        checksum = env['OUTPUT_IMAGE_DIGEST']
        require(re.fullmatch('sha256:[a-f0-9]{64}', checksum), 'actual Buildx digest is missing')
        value['digest'] = checksum
        write(args.output, value)
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            output.write('attempt=' + attempt_ap(env['GITHUB_RUN_ATTEMPT']) + '\n')
    else:
        records = []
        for path in sorted(Path(args.parts).glob('dev-build-*.json')):
            require(path.is_file() and not path.is_symlink() and path.stat().st_size <= LIMIT, 'invalid build part')
            records.append(json.loads(path.read_bytes()))
        write(args.output, combine(records, json.loads(Path(args.refs).read_bytes()), env))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        raise SystemExit('dev build rejected: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None
