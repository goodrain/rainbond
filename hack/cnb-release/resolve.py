#!/usr/bin/env python3
"""Resolve the newest upstream CNB inputs and compare them with the catalog.

The result ("lock") pins every input of a builder update: fork commits, Paketo
buildpack images, the Noble build/run pair, the PHP Jammy builder and its run
image, lifecycle, BuildKit and the pnpm distribution. Requires crane on PATH;
GH_TOKEN is used for GitHub API calls when present.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
COMMIT = re.compile(r'[a-f0-9]{40}')
ARCHES = ('amd64', 'arm64')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def lock_sha256(lock):
    return hashlib.sha256(canonical(lock)).hexdigest()


def snapshot_id(lock):
    return lock_sha256(lock)[:16]


def run(args):
    result = subprocess.run([str(x) for x in args], text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]} failed: {result.stderr.strip()[-2000:]}')
    return result.stdout.strip()


def request_json(url):
    headers = {'User-Agent': 'rainbond-cnb-update', 'Accept': 'application/json'}
    if urllib.parse.urlsplit(url).hostname == 'api.github.com' and os.environ.get('GH_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        raise RuntimeError(f'HTTP {status}: {url.split("?")[0]}') from None


def numeric(value):
    return tuple(int(part) for part in value.removeprefix('v').split('.'))


def latest_stable(tags):
    candidates = [tag for tag in tags if re.fullmatch(r'v?\d+\.\d+\.\d+', tag)]
    if not candidates:
        raise ValueError('no stable semantic version found')
    return max(candidates, key=numeric)


def stable_release(repository):
    item = request_json(f'https://api.github.com/repos/{repository}/releases/latest')
    if item.get('prerelease') or item.get('draft'):
        raise ValueError(f'{repository}: latest release is not stable')
    return latest_stable([item['tag_name']]).removeprefix('v')


def image_architectures(reference):
    manifest = json.loads(run(['crane', 'manifest', reference]))
    if 'manifests' in manifest:
        return sorted({row['platform']['architecture'] for row in manifest['manifests']
                       if row.get('platform', {}).get('os') == 'linux'
                       and row['platform'].get('architecture') in ARCHES})
    config = json.loads(run(['crane', 'config', reference]))
    return [config['architecture']] if config.get('architecture') in ARCHES else []


def pin_image(reference, required=ARCHES):
    """Return reference@digest after checking it serves the required platforms."""
    digest = run(['crane', 'digest', reference])
    if not DIGEST.fullmatch(digest):
        raise ValueError(f'invalid digest for {reference}')
    pinned = reference.split('@')[0] + '@' + digest
    missing = set(required) - set(image_architectures(pinned))
    if missing:
        raise ValueError(f'{reference} lacks linux/{", linux/".join(sorted(missing))}')
    return pinned


def builder_run_image(builder, architecture):
    labels = json.loads(run(['crane', 'config', '--platform', 'linux/' + architecture, builder]))['config']['Labels']
    metadata = json.loads(labels['io.buildpacks.builder.metadata'])
    return metadata['stack']['runImage']['image'] if 'stack' in metadata else metadata['runImages'][0]['image']


def resolve_sources(policy, refs):
    sources = {}
    for name, source in sorted(policy['sources'].items()):
        ref = refs.get(name) or source['ref']
        commit = request_json(f'https://api.github.com/repos/{source["repository"]}/commits/{urllib.parse.quote(ref, safe="")}')['sha']
        if not COMMIT.fullmatch(commit):
            raise ValueError(f'invalid commit for {source["repository"]}@{ref}')
        sources[name] = {'repository': source['repository'], 'commit': commit}
    return sources


def resolve_buildkit(bounds):
    version = stable_release('moby/buildkit')
    if not numeric(bounds['minimum_version']) <= numeric(version) < numeric(bounds['maximum_version_exclusive']):
        raise ValueError(f'BuildKit {version} is outside the reviewed range in policy.json')
    return {'version': version, 'image': pin_image('docker.io/moby/buildkit:v' + version)}


def resolve_pnpm(major):
    item = request_json(f'https://registry.npmjs.org/pnpm/latest-{major}')
    integrity = item['dist']['integrity']
    if not integrity.startswith('sha512-'):
        raise ValueError('pnpm distribution must carry a SHA512 integrity')
    return {'version': latest_stable([item['version']]), 'uri': item['dist']['tarball'],
            'checksum': 'sha512:' + base64.b64decode(integrity.split('-', 1)[1], validate=True).hex()}


def resolve(policy, refs=None):
    lock = {'sources': resolve_sources(policy, refs or {}), 'buildpacks': {}}
    for name in sorted(set(policy['builder_buildpacks'] + policy['node_buildpacks'])):
        version = stable_release('paketo-buildpacks/' + name)
        lock['buildpacks'][name] = {'version': version, 'image': pin_image(f'docker.io/paketobuildpacks/{name}:{version}')}
    # Build and run must be a matching pair: pick the newest tag both publish.
    build_tags = set(run(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-build']).splitlines())
    run_tags = set(run(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-run']).splitlines())
    base = latest_stable(build_tags & run_tags)
    lock['base'] = {kind: pin_image(f'docker.io/paketobuildpacks/ubuntu-noble-{kind}:{base}') for kind in ('build', 'run')}
    php_tag = latest_stable(run(['crane', 'ls', 'docker.io/paketobuildpacks/builder-jammy-full']).splitlines())
    php_builder = pin_image('docker.io/paketobuildpacks/builder-jammy-full:' + php_tag, required=('amd64',))
    architectures = image_architectures(php_builder)
    php_runs = {pin_image(builder_run_image(php_builder, arch), required=architectures) for arch in architectures}
    if len(php_runs) != 1:
        raise ValueError('PHP builder architectures reference different run images')
    lock['php'] = {'builder': php_builder, 'run': php_runs.pop(), 'architectures': architectures}
    lifecycle = stable_release('buildpacks/lifecycle')
    lock['lifecycle'] = {'version': lifecycle, 'image': pin_image('docker.io/buildpacksio/lifecycle:' + lifecycle)}
    lock['buildkit'] = resolve_buildkit(policy['buildkit'])
    lock['pnpm'] = resolve_pnpm(policy['pnpm_major'])
    return lock


def changes(old, new):
    """Human-readable input differences, one line per changed record."""
    lines = []
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        if isinstance(before, dict) and isinstance(after, dict) and not (_record(before) or _record(after)):
            lines += [key + '.' + line for line in changes(before, after)]
        elif _short(before) == _short(after):
            lines.append(f'{key}: {_short(after)} (image digest changed)')
        else:
            lines.append(f'{key}: {_short(before)} -> {_short(after)}')
    return lines


def _record(value):
    return bool({'version', 'commit'} & set(value))


def _short(value):
    if isinstance(value, dict):
        return value.get('version') or value.get('commit') or json.dumps(value, sort_keys=True)
    if isinstance(value, str) and '@sha256:' in value:
        name, digest = value.rsplit('@', 1)
        return name.rsplit('/', 1)[-1] + '@' + digest[7:19]
    return 'none' if value is None else str(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=HERE / 'policy.json')
    parser.add_argument('--catalog', type=Path, default=HERE / 'cnb-catalog.json')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--ref', action='append', default=[], metavar='NAME=REF',
                        help='override a fork ref from policy.json, e.g. pnpm-install=my-branch')
    args = parser.parse_args(argv)
    refs = dict(item.split('=', 1) for item in args.ref if item.split('=', 1)[-1])
    policy = json.loads(args.policy.read_text())
    unknown = set(refs) - set(policy['sources'])
    if unknown:
        parser.error('unknown fork: ' + ', '.join(sorted(unknown)))
    lock = resolve(policy, refs)
    args.output.write_text(json.dumps(lock, sort_keys=True, indent=2) + '\n')
    previous = json.loads(args.catalog.read_text()).get('inputs', {})
    diff = changes(previous, lock)
    print('\n'.join(diff) if diff else 'No upstream input changed.')
    outputs = {'changed': str(bool(diff)).lower(), 'snapshot': snapshot_id(lock), 'lock_sha256': lock_sha256(lock)}
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
            stream.writelines(f'{key}={value}\n' for key, value in outputs.items())
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
            stream.write('### Upstream input changes\n\n' + ''.join(f'- {line}\n' for line in diff or ['none']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
