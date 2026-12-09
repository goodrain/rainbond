#!/usr/bin/env python3
"""Write the slim CNB catalog from finished builder images, and describe changes.

  inspect  read buildpack metadata from the builder images, write
           cnb-catalog.json and regenerate util/constants/cnb_release_generated.go
  report   Markdown PR body: language versions added/removed, images, Trivy
"""
import argparse
import json
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

import inventory
import platform_sync
import resolve

HERE = Path(__file__).resolve().parent
ROLES = tuple(platform_sync.IMAGE_CONSTANTS)


def metadata_member(member):
    """Map a rootfs tar member to the metadata path we keep, or None."""
    path = PurePosixPath(member.name.lstrip('/'))
    if '..' in path.parts or not member.isfile():
        return None
    name = str(path)
    if (name.startswith('cnb/buildpacks/') and path.name == 'buildpack.toml') or name == 'cnb/order.toml':
        return path
    return None


def export_metadata(image, architecture, destination):
    """Stream the image filesystem and keep only buildpack/order metadata."""
    process = subprocess.Popen(['crane', 'export', '--platform', 'linux/' + architecture, image, '-'],
                               stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=process.stdout, mode='r|*') as stream:
            for member in stream:
                path = metadata_member(member)
                if path is not None:
                    target = destination.joinpath(*path.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(stream.extractfile(member).read())
    finally:
        process.stdout.close()
        if process.wait():
            raise RuntimeError(f'crane export failed for {image} ({architecture})')
    return destination


def version_key(value):
    return tuple(int(part) for part in value.split('.'))


def select_versions(languages, defaults, minimums):
    """Drop versions below policy minimums and mark the policy default."""
    result = {}
    for language, entries in languages.items():
        minimum = minimums.get(language)
        versions = [entry['version'] for entry in entries
                    if not minimum or version_key(entry['version'])[:len(version_key(minimum))] >= version_key(minimum)]
        preferred = defaults[language]
        if language == 'nodejs':
            matches = [value for value in versions if value.split('.')[0] == preferred.split('.')[0]]
        else:
            matches = [value for value in versions if value == preferred]
        if not matches:
            raise ValueError(f'{language}: default {preferred} is not offered by the new builder '
                             f'(available: {", ".join(versions) or "none"}); update policy.json defaults')
        chosen = max(matches, key=version_key)
        result[language] = [{'version': value, 'default': value == chosen} for value in versions]
    return result


def check_pnpm(artifacts, pnpm):
    rows = [row for row in artifacts if row['id'] == 'pnpm']
    if len(rows) != 1 or rows[0]['version'] != pnpm['version'] or rows[0]['uri'] != pnpm['uri'] \
            or sorted(rows[0]['architectures']) != list(resolve.ARCHES):
        raise ValueError('builder must ship exactly the locked pnpm distribution on amd64 and arm64')


def build_catalog(lock, images, inspected, image_architectures, policy, release):
    snapshot = resolve.snapshot_id(lock)
    catalog = {
        'schema_version': 1,
        'release': release,
        'snapshot': snapshot,
        'lock_sha256': resolve.lock_sha256(lock),
        'inputs': lock,
        'images': {role: images[role] for role in ROLES},
        'image_architectures': image_architectures,
        'languages': select_versions(inspected['languages'], policy['defaults'], policy.get('minimum_versions', {})),
        'language_architectures': inspected['language_architectures'],
        'nginx_buildpack_version': inspected['nginx_buildpack_version'],
        'dependency_mirror': policy['public_base'].rstrip('/') + '/releases/' + snapshot + '/dependencies',
        'artifacts': sorted(inspected['artifacts'], key=lambda row: row['path']),
    }
    check_pnpm(catalog['artifacts'], lock['pnpm'])
    platform_sync.validate_manifest(catalog)
    return catalog


def inspect(args):
    lock = json.loads(args.lock.read_text())
    images = json.loads(args.images.read_text())
    policy = json.loads(args.policy.read_text())
    previous = json.loads(args.catalog.read_text())
    architectures = {role: resolve.image_architectures(images[role]) for role in ROLES}
    # The PHP builder is a byte-identical copy; read it from its upstream
    # registry, which is much closer to the runners than Aliyun.
    sources = {'builder': images['builder'], 'php_builder': images['php_builder']}
    if lock['php']['builder'].rsplit('@', 1)[1] == images['php_builder'].rsplit('@', 1)[1]:
        sources['php_builder'] = lock['php']['builder']
    roots = {}
    for role, suffix in (('builder', ''), ('php_builder', '-php')):
        for arch in architectures[role]:
            key = arch + suffix
            roots[key] = export_metadata(sources[role], arch, args.work / key)
    inspected = inventory.inspect_roots(roots)
    catalog = build_catalog(lock, images, inspected, architectures, policy, previous['release'])
    args.catalog.write_text(json.dumps(catalog, sort_keys=True, indent=2) + '\n')
    platform_sync.apply_manifest(catalog, args.repo)


def language_changes(old, new):
    lines = []
    for language in platform_sync.LANGUAGES:
        before = {row['version'] for row in old.get('languages', {}).get(language, [])}
        after = {row['version'] for row in new['languages'][language]}
        added = sorted(after - before, key=version_key)
        removed = sorted(before - after, key=version_key)
        old_default = next((row['version'] for row in old.get('languages', {}).get(language, []) if row['default']), None)
        new_default = next(row['version'] for row in new['languages'][language] if row['default'])
        parts = []
        if added:
            parts.append('added ' + ', '.join(added))
        if removed:
            parts.append('**REMOVED ' + ', '.join(removed) + '**')
        if old_default != new_default:
            parts.append(f'default {old_default} -> {new_default}')
        if parts:
            lines.append(f'| {language} | {"; ".join(parts)} | {", ".join(sorted(after, key=version_key))} |')
    return lines


def trivy_summary(directory):
    rows = []
    for path in sorted(Path(directory).glob('*.json')) if directory else []:
        report = json.loads(path.read_text())
        counts = {'CRITICAL': 0, 'HIGH': 0}
        fixable = 0
        for result in report.get('Results') or []:
            for finding in result.get('Vulnerabilities') or []:
                if finding.get('Severity') in counts:
                    counts[finding['Severity']] += 1
                    fixable += bool(finding.get('FixedVersion'))
        rows.append(f'| {path.stem} | {counts["CRITICAL"]} | {counts["HIGH"]} | {fixable} |')
    return rows


def report(args):
    old = json.loads(args.old.read_text())
    new = json.loads(args.new.read_text())
    body = ['Automated CNB catalog update from `.github/workflows/cnb-update.yml`. '
            'Review and merge by hand; nothing is released by this workflow.', '',
            f'Snapshot `{old.get("snapshot")}` -> `{new["snapshot"]}`; dependency mirror `{new["dependency_mirror"]}`.', '',
            '## Language versions', '']
    changes = language_changes(old, new)
    if changes:
        body += ['| Language | Change | Offered after merge |', '| --- | --- | --- |', *changes, '',
                 'Removed versions are retired in the UI by the db/mysql catalog sync after this merges.']
    else:
        body.append('No language version changes.')
    body += ['', '## Images', '', '| Role | Image |', '| --- | --- |']
    body += [f'| {role} | `{new["images"][role]}` |' for role in ROLES]
    inputs = resolve.changes(old.get('inputs', {}), new['inputs'])
    body += ['', '## Upstream inputs changed', '', *(f'- {line}' for line in inputs or ['none'])]
    scans = trivy_summary(args.trivy_dir)
    body += ['', '## Trivy HIGH/CRITICAL (report only, not blocking)', '']
    body += ['| Image | Critical | High | With fix |', '| --- | --- | --- | --- |', *scans] if scans else ['No scan results.']
    args.output.write_text('\n'.join(body) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('inspect')
    command.add_argument('--lock', type=Path, required=True)
    command.add_argument('--images', type=Path, required=True, help='JSON map of role -> pinned image')
    command.add_argument('--work', type=Path, required=True)
    command.add_argument('--policy', type=Path, default=HERE / 'policy.json')
    command.add_argument('--catalog', type=Path, default=HERE / 'cnb-catalog.json')
    command.add_argument('--repo', type=Path, default=HERE.parent.parent)
    command = commands.add_parser('report')
    command.add_argument('--old', type=Path, required=True)
    command.add_argument('--new', type=Path, required=True)
    command.add_argument('--trivy-dir', type=Path)
    command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    {'inspect': inspect, 'report': report}[args.command](args)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
