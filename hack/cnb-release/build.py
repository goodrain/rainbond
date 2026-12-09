#!/usr/bin/env python3
"""Build the Rainbond Noble CNB builder from a resolved lock (see resolve.py).

Subcommands, in workflow order:
  sources     fetch the four goodrain forks at their locked commits and pin the
              pnpm distribution in pnpm-install's buildpack.toml
  buildpacks  package pnpm-install, pnpm-start and the nodejs composite
              (multi-arch; run the forks' scripts/build.sh first) and copy the
              pass-through images (Noble run, PHP builder/run, BuildKit)
  builder     write builder.toml for one architecture and `pack builder create`
  index       join the per-architecture builders into one image index
Requires git, pack and crane on PATH; registry login happens in the workflow.
"""
import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

import resolve

PNPM_FORKS = ('pnpm-install', 'pnpm-start')
# Pass-through images are copied with their upstream digest unchanged.
COPIES = {'run': 'ubuntu-noble-run', 'php_builder': 'builder-jammy-full',
          'php_run': 'run-jammy-full', 'buildkit': 'buildkit'}


def run(args, cwd=None):
    print('+ ' + ' '.join(str(x) for x in args), flush=True)
    subprocess.run([str(x) for x in args], cwd=cwd, check=True)


def read_toml(path):
    return tomllib.loads(Path(path).read_text())


def toml_text(data):
    """Minimal TOML writer for buildpack/package/builder documents."""
    lines = []

    def scalar(item):
        if isinstance(item, bool):
            return str(item).lower()
        if isinstance(item, (str, int, float)):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, list):
            return '[' + ', '.join(scalar(v) for v in item) + ']'
        raise ValueError('unsupported TOML value')

    def is_table_list(item):
        return isinstance(item, list) and item and isinstance(item[0], dict)

    def emit(table, path=()):
        for key, item in table.items():
            if not isinstance(item, dict) and not is_table_list(item):
                lines.append(f'{json.dumps(key)} = {scalar(item)}')
        for key, item in table.items():
            current = (*path, key)
            name = '.'.join(json.dumps(k) for k in current)
            if isinstance(item, dict):
                lines.extend(['', f'[{name}]'])
                emit(item, current)
            elif is_table_list(item):
                for row in item:
                    lines.extend(['', f'[[{name}]]'])
                    emit(row, current)
    emit(data)
    return '\n'.join(lines) + '\n'


def fork_version(source, snapshot):
    return read_toml(Path(source) / 'buildpack.toml')['buildpack']['version'].split('-')[0] + '-rainbond.' + snapshot


def fetch_source(source, destination):
    destination.mkdir(parents=True)
    run(['git', 'init', '-q', destination])
    run(['git', 'fetch', '-q', '--depth=1', 'https://github.com/' + source['repository'] + '.git', source['commit']], cwd=destination)
    run(['git', 'checkout', '-q', '--detach', 'FETCH_HEAD'], cwd=destination)
    if subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=destination, capture_output=True, text=True).stdout.strip() != source['commit']:
        raise ValueError(source['repository'] + ' checkout differs from the lock')


def pnpm_dependency(pnpm):
    expected = 'https://registry.npmjs.org/pnpm/-/pnpm-' + pnpm['version'] + '.tgz'
    if pnpm['uri'] != expected or not re.fullmatch(r'sha512:[0-9a-f]{128}', pnpm['checksum']):
        raise ValueError('pnpm lock must use the official npm tarball and its SHA512 integrity')
    return {'id': 'pnpm', 'version': pnpm['version'], 'uri': expected, 'checksum': pnpm['checksum'],
            'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]}


def configure_pnpm(source, pnpm):
    """Set pnpm-install's declared default/dependency; never touch Go source."""
    path = Path(source) / 'buildpack.toml'
    document = read_toml(path)
    metadata = document.get('metadata', {})
    dependencies = metadata.get('dependencies', [])
    matches = [index for index, item in enumerate(dependencies) if item.get('id') == 'pnpm']
    if 'pnpm' not in metadata.get('default-versions', {}) or len(matches) != 1:
        raise ValueError('pnpm-install must declare one pnpm dependency and a pnpm default version')
    metadata['default-versions']['pnpm'] = pnpm['version']
    dependencies[matches[0]] = pnpm_dependency(pnpm)
    path.write_text(toml_text(document))


def sources(args):
    lock = json.loads(args.lock.read_text())
    for name, source in sorted(lock['sources'].items()):
        fetch_source(source, args.work / name)
    configure_pnpm(args.work / 'pnpm-install', lock['pnpm'])


def stage_buildpack(source, staging, version):
    """Copy only the files the buildpack declares in include-files."""
    recipe = read_toml(source / 'buildpack.toml')
    recipe['buildpack']['version'] = version
    for pattern in recipe.get('metadata', {}).get('include-files', ['buildpack.toml']):
        if Path(pattern).is_absolute() or '..' in Path(pattern).parts:
            raise ValueError('unsafe include-files pattern: ' + pattern)
        for path in source.glob(pattern):
            target = staging / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                link = os.readlink(path)
                if os.path.isabs(link) or not (target.parent / link).resolve().is_relative_to(staging.resolve()):
                    raise ValueError('buildpack link escapes its package: ' + str(path))
                target.symlink_to(link)
            elif path.is_file():
                shutil.copy2(path, target)
    (staging / 'buildpack.toml').write_text(toml_text(recipe))


def package_buildpack(source, target, version, package=None):
    package = copy.deepcopy(package or read_toml(source / 'package.toml'))
    package['buildpack']['uri'] = '.'
    with tempfile.TemporaryDirectory() as directory:
        staging = Path(directory)
        stage_buildpack(source, staging, version)
        (staging / 'package.toml').write_text(toml_text(package))
        run(['pack', 'buildpack', 'package', target, '--config', staging / 'package.toml', '--publish'], cwd=staging)
    return resolve.pin_image(target)


def rewrite_node(recipe, package, pins, version):
    """Point the nodejs composite at the locked leaf buildpacks."""
    recipe, package = copy.deepcopy(recipe), copy.deepcopy(package)
    recipe['buildpack']['version'] = version
    for order in recipe.get('order', []):
        for entry in order['group']:
            name = entry['id'].split('/')[-1]
            if name not in pins:
                raise ValueError('nodejs order references an unlocked buildpack: ' + entry['id'])
            entry['version'] = pins[name]['version']
    for entry in package.get('dependencies', []):
        name = entry['uri'].split('/')[-1].split(':')[0]
        if name not in pins:
            raise ValueError('nodejs package references an unlocked buildpack: ' + name)
        entry['uri'] = 'docker://' + pins[name]['image']
    return recipe, package


def copy_image(source, target):
    """crane copy keeps manifests byte-for-byte, so the digest is unchanged."""
    digest = source.rsplit('@', 1)[1]
    run(['crane', 'copy', source, target])
    if resolve.run(['crane', 'digest', target]) != digest:
        raise ValueError('copied image digest differs from its source: ' + target)
    return target + '@' + digest


def buildpacks(args):
    lock = json.loads(args.lock.read_text())
    snapshot = resolve.snapshot_id(lock)
    pins = copy.deepcopy(lock['buildpacks'])
    for name in PNPM_FORKS:
        version = fork_version(args.work / name, snapshot)
        pins[name] = {'version': version,
                      'image': package_buildpack(args.work / name, f'{args.registry}/{name}:{args.tag}', version)}
    node = args.work / 'nodejs'
    version = fork_version(node, snapshot)
    recipe, package = rewrite_node(read_toml(node / 'buildpack.toml'), read_toml(node / 'package.toml'), pins, version)
    (node / 'buildpack.toml').write_text(toml_text(recipe))
    pins['nodejs'] = {'version': version,
                      'image': package_buildpack(node, f'{args.registry}/nodejs:{args.tag}', version, package)}
    upstream = {'run': lock['base']['run'], 'php_builder': lock['php']['builder'],
                'php_run': lock['php']['run'], 'buildkit': lock['buildkit']['image']}
    images = {role: copy_image(upstream[role], f'{args.registry}/{name}:{args.tag}') for role, name in COPIES.items()}
    args.output.write_text(json.dumps({'buildpacks': pins, 'images': images}, sort_keys=True, indent=2) + '\n')


def builder_config(template, lock, pins, run_image, lifecycle):
    config = copy.deepcopy(template)
    config['build']['image'] = lock['base']['build']
    config['run'] = {'images': [{'image': run_image}]}
    config['lifecycle'] = {'uri': 'docker://' + lifecycle}
    config.pop('stack', None)
    for entry in config['buildpacks']:
        pin = pins[entry['uri'].split('/')[-1].split(':')[0]]
        entry['uri'], entry['version'] = 'docker://' + pin['image'], pin['version']
    for order in config['order']:
        for entry in order['group']:
            entry['version'] = pins[entry['id'].split('/')[-1]]['version']
    return config


def builder(args):
    lock = json.loads(args.lock.read_text())
    built = json.loads(args.buildpacks.read_text())
    # pack resolves a lifecycle index by host architecture; give it the exact child.
    lifecycle = lock['lifecycle']['image'].split('@')[0] + '@' + resolve.run(
        ['crane', 'digest', '--platform', 'linux/' + args.arch, lock['lifecycle']['image']])
    template = read_toml(args.work / 'builder/builders/builder/builder.toml')
    config = builder_config(template, lock, built['buildpacks'], built['images']['run'], lifecycle)
    path = args.work / f'builder-{args.arch}.toml'
    path.write_text(toml_text(config))
    target = f'{args.registry}/ubuntu-noble-builder:{args.tag}-{args.arch}'
    run(['pack', 'builder', 'create', target, '--config', path, '--target', 'linux/' + args.arch, '--publish'])
    # Print the single-platform manifest, never a nested index, for `index`.
    args.output.write_text(target + '@' + resolve.run(['crane', 'digest', '--platform', 'linux/' + args.arch, target]) + '\n')


def index(args):
    children = [path.read_text().strip() for path in args.children]
    command = ['crane', 'index', 'append', '--tag', args.target]
    for child in children:
        command += ['--manifest', child]
    run(command)
    args.output.write_text(resolve.pin_image(args.target, required=resolve.ARCHES) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('sources', 'buildpacks', 'builder'):
        command = commands.add_parser(name)
        command.add_argument('--lock', type=Path, required=True)
        command.add_argument('--work', type=Path, required=True)
    commands.choices['buildpacks'].add_argument('--registry', required=True)
    commands.choices['buildpacks'].add_argument('--tag', required=True)
    commands.choices['buildpacks'].add_argument('--output', type=Path, required=True)
    commands.choices['builder'].add_argument('--buildpacks', type=Path, required=True)
    commands.choices['builder'].add_argument('--registry', required=True)
    commands.choices['builder'].add_argument('--tag', required=True)
    commands.choices['builder'].add_argument('--arch', choices=resolve.ARCHES, required=True)
    commands.choices['builder'].add_argument('--output', type=Path, required=True)
    command = commands.add_parser('index')
    command.add_argument('--target', required=True)
    command.add_argument('--output', type=Path, required=True)
    command.add_argument('children', nargs='+', type=Path, help='files written by `builder --output`')
    args = parser.parse_args(argv)
    {'sources': sources, 'buildpacks': buildpacks, 'builder': builder, 'index': index}[args.command](args)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
