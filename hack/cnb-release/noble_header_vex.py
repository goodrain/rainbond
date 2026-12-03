#!/usr/bin/env python3
"""Classify only the independently audited Ubuntu 24.04 Noble header findings."""
import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ASSESSMENT_SHA256 = 'dc57f7bf5cef5afd22d3787513c3d5eb83d625162964ef0dc9be534bd5e740da'
PINNED = re.compile(r'[a-z0-9][a-z0-9./_:-]*@sha256:[0-9a-f]{64}')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
_SEAL = object()


def _hash(data):return hashlib.sha256(data).hexdigest()

def _canonical(value):return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def load_assessment():
    content = (HERE / 'noble-header-vex.json').read_bytes()
    if _hash(content) != ASSESSMENT_SHA256:
        raise ValueError('header applicability evidence manifest changed without review')
    return json.loads(content)


def canonical_reference(reference):
    if not isinstance(reference, str) or not PINNED.fullmatch(reference):
        raise ValueError('image reference must contain a repository and exact digest')
    repository, digest = reference.rsplit('@', 1)
    # A colon in the final path component is a tag; a registry port precedes a slash.
    if ':' in repository.rsplit('/', 1)[-1]:repository = repository.rsplit(':', 1)[0]
    first = repository.split('/', 1)[0]
    if '.' not in first and ':' not in first and first != 'localhost':
        # Trivy's RepoDigests omits Docker Hub's default registry. Preserve the
        # namespace/repository and exact content digest during normalization.
        repository = 'docker.io/' + ('library/' if '/' not in repository else '') + repository
    return repository + '@' + digest


def checked(command, *, env=None):
    process = subprocess.run([str(x) for x in command], env=env, capture_output=True, text=True, timeout=1800)
    if process.returncode:
        raise RuntimeError(Path(str(command[0])).name + ' failed: ' + process.stderr[-8000:])
    return process.stdout


def resolve_child(image, architecture, environment=None):
    if not isinstance(image, str) or not PINNED.fullmatch(image) or architecture not in ('amd64', 'arm64'):
        raise ValueError('header classification requires a digest-pinned image and explicit architecture')
    digest = checked(['crane', 'digest', '--platform', 'linux/' + architecture, image], env=environment).strip()
    if not DIGEST.fullmatch(digest):raise ValueError('selected image has no immutable child digest')
    child = canonical_reference(image).split('@', 1)[0] + '@' + digest
    config = json.loads(checked(['crane', 'config', child], env=environment))
    if config.get('architecture') != architecture or config.get('os') != 'linux':
        raise ValueError('resolved header image is not the selected Linux architecture')
    return digest, child


def _path(name):
    value = name.removeprefix('./').lstrip('/').rstrip('/')
    if '..' in PurePosixPath(value).parts:raise ValueError('unsafe rootfs inventory path')
    return value


def _paragraphs(text):
    result = []
    for paragraph in text.strip().split('\n\n'):
        row = {}; last = None
        for line in paragraph.splitlines():
            if line.startswith((' ', '\t')) and last:row[last] += '\n' + line
            elif ': ' in line:last, value = line.split(': ', 1);row[last] = value
        if row:result.append(row)
    return result


def collect_inventory(rootfs_archive, architecture):
    """Read the actual Noble package and every checksum file before inheritance."""
    if architecture not in ('amd64', 'arm64'):raise ValueError('unsupported header package architecture')
    with tarfile.open(rootfs_archive, 'r:*') as archive:
        members = {}
        for member in archive:
            name = _path(member.name)
            if not name:continue
            if name in members:raise ValueError('duplicate rootfs inventory path')
            members[name] = member
            if not member.isdir() and (name.startswith(('boot/', 'lib/modules/', 'usr/lib/modules/')) or name.startswith('vmlinuz')):
                raise ValueError('kernel implementation payload cannot inherit a userspace-header assessment')
        def read(name, limit=2 * 1024 * 1024):
            member = members.get(name)
            if not member or not member.isfile() or member.size > limit:raise ValueError('missing or invalid header package evidence: ' + name)
            return archive.extractfile(member).read()
        os_entry = members.get('etc/os-release')
        if os_entry is not None and os_entry.isfile():os_path = 'etc/os-release'
        elif os_entry is not None and os_entry.issym() and os_entry.linkname in ('../usr/lib/os-release', '/usr/lib/os-release'):
            os_path = 'usr/lib/os-release'
        else:raise ValueError('actual Noble OS identity is missing or linked outside the image')
        os_release = read(os_path).decode()
        if not re.search(r'^ID=ubuntu$', os_release, re.M) or not re.search(r'^VERSION_ID="24[.]04"$', os_release, re.M):
            raise ValueError('header inheritance requires actual Ubuntu 24.04 Noble bytes')
        packages = [p for p in _paragraphs(read('var/lib/dpkg/status', 16 * 1024 * 1024).decode())
                    if p.get('Package', '').startswith('linux-') and p.get('Status') == 'install ok installed']
        if len(packages) != 1 or packages[0].get('Package') != 'linux-libc-dev':
            raise ValueError('header inheritance requires the same sole Linux header package')
        section = {key: packages[0].get(key) for key in ('Package', 'Version', 'Architecture', 'Source', 'Status')}
        if section != {'Package': 'linux-libc-dev', 'Version': '6.8.0-151.151', 'Architecture': architecture, 'Source': 'linux', 'Status': 'install ok installed'}:
            raise ValueError('actual Noble header package identity differs from the audit')
        prefix = 'var/lib/dpkg/info/linux-libc-dev:' + architecture
        listing = read(prefix + '.list'); md5sums = read(prefix + '.md5sums')
        listed = [_path(line) for line in listing.decode().splitlines() if _path(line)]
        if len(listed) != len(set(listed)):raise ValueError('duplicate package inventory entry')
        checksums = {}
        for line in md5sums.decode().splitlines():
            match = re.fullmatch(r'([a-f0-9]{32})\s+(.+)', line)
            if match is None:raise ValueError('invalid installed package checksum evidence')
            name = _path(match[2])
            if name in checksums or name not in listed:raise ValueError('ambiguous or unlisted package checksum path')
            checksums[name] = match[1]
        if not checksums:raise ValueError('Noble package checksum inventory is empty')
        for name, checksum in checksums.items():
            content = read(name, 4 * 1024 * 1024)
            if hashlib.md5(content).hexdigest() != checksum:
                raise ValueError('actual Noble package bytes differ from their installed dpkg checksum')
        inventory = {}
        for name in listed:
            member = members.get(name)
            # Audited directory omissions remain bound to the exact .list and inventory hash.
            # All checksum-bearing payload files above must exist and match their bytes.
            if member is None:continue
            row = {'type': '0' if member.isfile() else member.type.decode(), 'mode': member.mode,
                   'size': member.size, 'link': member.linkname}
            if member.isfile():
                content = read(name, 4 * 1024 * 1024)
                if member.mode & 0o111 or content.startswith((b'\x7fELF', b'!<arch>')):
                    raise ValueError('header package contains executable/archive implementation code')
                row['sha256'] = _hash(content)
            inventory[name] = row
        return {'package_section': section, 'package_list_sha256': _hash(listing),
                'package_md5sums_sha256': _hash(md5sums), 'package_file_inventory_sha256': _hash(_canonical(inventory))}


class _Inheritance:
    def __init__(self, image, architecture, digest, inventory, subject, seal):
        self.image, self.architecture, self.digest = image, architecture, digest
        self.inventory, self.subject, self.seal = inventory, subject, seal


def attest_derived(image, architecture, work_dir, *, environment=None):
    """Export the actual new child ourselves and verify its audited header bytes."""
    digest, child = resolve_child(image, architecture, environment)
    work = Path(work_dir)
    if work.exists() and any(work.iterdir()):raise ValueError('header evidence work directory must be fresh')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive = work / 'rootfs.tar'
    try:
        checked(['crane', 'export', child, archive], env=environment)
        inventory = collect_inventory(archive, architecture)
    finally:archive.unlink(missing_ok=True)
    keys = ('package_section', 'package_list_sha256', 'package_md5sums_sha256', 'package_file_inventory_sha256')
    matches = [s for s in load_assessment()['subjects'] if s['architecture'] == architecture
               and all(inventory.get(key) == s[key] for key in keys)]
    if len(matches) != 1:raise ValueError('derived image header bytes/inventory differ from every audited subject')
    (work / 'header-inheritance.json').write_text(json.dumps({'image': image, 'child_digest': digest, 'architecture': architecture,
         'inventory': inventory, 'audited_subject': matches[0]['image'], 'assessment_sha256': ASSESSMENT_SHA256}, indent=2) + '\n')
    return _Inheritance(image, architecture, digest, inventory, matches[0], _SEAL)


def _subject(image, architecture, digest, inheritance, data):
    for subject in data['subjects']:
        if canonical_reference(subject['image']) == canonical_reference(image) and subject['architecture'] == architecture and subject['child_digest'] == digest:
            return subject
    if (isinstance(inheritance, _Inheritance) and inheritance.seal is _SEAL and canonical_reference(inheritance.image) == canonical_reference(image)
            and inheritance.architecture == architecture and inheritance.digest == digest):
        keys = ('package_section', 'package_list_sha256', 'package_md5sums_sha256', 'package_file_inventory_sha256')
        for subject in data['subjects']:
            if subject['architecture'] == architecture and all(inheritance.inventory.get(k) == subject[k] for k in keys):return subject
    return None


def _installed_version(package):
    version, release, epoch = package.get('Version'), package.get('Release'), package.get('Epoch')
    if (not isinstance(version, str) or not version
            or (release is not None and not isinstance(release, str))
            or (epoch is not None and (type(epoch) is not int or epoch < 0))):
        return None
    if release:
        version += '-' + release
    return (str(epoch) + ':' if epoch else '') + version


def classify(image, architecture, raw_report, *, resolved_child_digest, inheritance=None):
    data = load_assessment()
    if not isinstance(raw_report, dict):raise ValueError('raw Trivy report must be an object')
    if not isinstance(image, str) or not PINNED.fullmatch(image) or architecture not in ('amd64', 'arm64') or not isinstance(resolved_child_digest, str) or not DIGEST.fullmatch(resolved_child_digest):
        raise ValueError('classification requires a digest-pinned image/child and explicit architecture')
    canonical = canonical_reference(image)
    child = canonical.split('@', 1)[0] + '@' + resolved_child_digest
    report = copy.deepcopy(raw_report)
    metadata = report.get('Metadata', {}) if isinstance(report, dict) else {}
    artifact = canonical_reference(report.get('ArtifactName'))
    repo_digests = {canonical_reference(ref) for ref in metadata.get('RepoDigests', [])}
    if (report.get('SchemaVersion') != 2 or report.get('ArtifactType') != 'container_image'
            or artifact not in (canonical, child)
            or not repo_digests & {canonical, child}
            or metadata.get('ImageConfig', {}).get('architecture') != architecture
            or metadata.get('ImageConfig', {}).get('os') != 'linux'
            or metadata.get('OS', {}) != {'Family': 'ubuntu', 'Name': '24.04'}):
        observed = {'schema_version': report.get('SchemaVersion'), 'artifact_type': report.get('ArtifactType'),
                    'artifact_name': report.get('ArtifactName'), 'repo_digests': metadata.get('RepoDigests'),
                    'image_config': {key: metadata.get('ImageConfig', {}).get(key) for key in ('architecture', 'os')},
                    'os': {key: metadata.get('OS', {}).get(key) for key in ('Family', 'Name', 'EOSL', 'extended')},
                    'os_fields': sorted(metadata.get('OS', {}))}
        # The image is public release input. Never include image Env, labels,
        # credentials, the process environment or other arbitrary report fields.
        raise ValueError('raw Trivy report does not bind the selected Ubuntu image architecture/digest; '
                         + json.dumps({'expected_image': image, 'expected_child': child,
                                       'expected_architecture': architecture, 'observed': observed}, sort_keys=True))
    subject = _subject(image, architecture, resolved_child_digest, inheritance, data)
    results = report.get('Results', [])
    if not isinstance(results, list):raise ValueError('invalid raw Trivy result list')
    os_results = [r for r in results if isinstance(r, dict) and r.get('Class') == 'os-pkgs' and r.get('Type') == 'ubuntu']
    if len(os_results) != 1 or not isinstance(os_results[0].get('Packages'), list) or not os_results[0]['Packages']:
        raise ValueError('raw Noble scan must include a nonempty Ubuntu OS package inventory')
    packages = os_results[0]['Packages']
    if any(not isinstance(package, dict) for package in packages):raise ValueError('invalid Ubuntu package inventory')
    headers = [package for package in packages if package.get('Name') == 'linux-libc-dev']
    if len(headers) > 1 or (subject and not headers):
        raise ValueError('audited header package is missing or ambiguous in the raw scan inventory')
    if headers:
        expected = next(s for s in data['subjects'] if s['architecture'] == architecture)
        package = headers[0]
        if (_installed_version(package) != expected['version'] or package.get('Arch') != architecture
                or not isinstance(package.get('Identifier'), dict)
                or package['Identifier'].get('PURL') != expected['package_purl']):
            raise ValueError('raw installed header package identity differs from the audit')
    dispositions, blocking, statements = [], [], []
    timestamp = datetime.now(timezone.utc).isoformat()
    for ri, result in enumerate(results):
        if not isinstance(result, dict) or result.get('ExperimentalModifiedFindings'):
            raise ValueError('classification requires raw findings without prior ignored/VEX dispositions')
        findings = result.get('Vulnerabilities', [])
        if not isinstance(findings, list):raise ValueError('invalid raw vulnerability list')
        for fi, finding in enumerate(findings):
            if not isinstance(finding, dict) or finding.get('Severity') not in ('UNKNOWN', 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL') or not isinstance(finding.get('VulnerabilityID'), str):
                raise ValueError('raw finding is missing its original severity or vulnerability identity')
            classified = bool(subject and result.get('Class') == 'os-pkgs' and result.get('Type') == 'ubuntu'
                and finding.get('PkgName') == subject['package'] and finding.get('InstalledVersion') == subject['version']
                and isinstance(finding.get('PkgIdentifier'), dict) and finding['PkgIdentifier'].get('PURL') == subject['package_purl']
                and finding['VulnerabilityID'] in data['cves'])
            disposition = {'result_index': ri, 'finding_index': fi, 'vulnerability': finding['VulnerabilityID'],
                           'status': 'not_affected' if classified else 'unclassified', 'original_severity': finding['Severity']}
            if classified:
                disposition.update(justification='vulnerable_code_not_present', assessment_sha256=ASSESSMENT_SHA256,
                                   evidence_manifest_sha256=data['evidence_manifest_sha256'], package_purl=subject['package_purl'],
                                   audited_subject=subject['image'], child_digest=resolved_child_digest)
                repository = child.split('@', 1)[0]
                product = 'pkg:oci/' + repository.rsplit('/', 1)[-1] + '@' + resolved_child_digest + '?repository_url=' + quote(repository, safe='')
                statements.append({'vulnerability': {'name': finding['VulnerabilityID']}, 'products': [{'@id': product,
                    'subcomponents': [{'@id': subject['package_purl']}]}], 'status': 'not_affected',
                    'justification': 'vulnerable_code_not_present', 'timestamp': timestamp,
                    'impact_statement': 'The exact installed linux-libc-dev userspace header bytes match the reviewed inventory; the CVE concerns kernel implementation code absent from this package. Evidence manifest sha256:' + data['evidence_manifest_sha256']})
            elif finding['Severity'] in ('HIGH', 'CRITICAL'):blocking.append({'result_index': ri, 'finding_index': fi, 'finding': copy.deepcopy(finding)})
            dispositions.append(disposition)
    raw_hash = _hash(_canonical(report))
    vex = {'@context': 'https://openvex.dev/ns/v0.2.0', '@id': 'urn:sha256:' + _hash((child + architecture + raw_hash + ASSESSMENT_SHA256).encode()),
           'author': 'Rainbond CNB release automation', 'timestamp': timestamp, 'version': 1, 'statements': statements}
    return {'schema_version': 1, 'image': image, 'child_digest': resolved_child_digest, 'architecture': architecture,
            'assessment_sha256': ASSESSMENT_SHA256, 'raw_report': report, 'raw_report_sha256': raw_hash,
            'dispositions': dispositions, 'blocking': blocking, 'vex': vex}


def scan_image(scanner, image, architecture, output_dir, *, allow_derived=False):
    """Capture an unfiltered pinned Trivy scan; return explicit remaining blockers."""
    if not isinstance(scanner, str) or not PINNED.fullmatch(scanner):raise ValueError('scanner must be digest-pinned')
    work = Path(output_dir)
    if work.exists() and any(work.iterdir()):raise ValueError('scan evidence directory must be fresh')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    auth = work / 'auth';auth.mkdir(mode=0o700);(auth / 'config.json').write_text('{"auths":{}}\n')
    environment = dict(os.environ, DOCKER_CONFIG=str(auth))
    digest, child = resolve_child(image, architecture, environment)
    inheritance = attest_derived(image, architecture, work / 'derived', environment=environment) if allow_derived else None
    command = ['docker', 'run', '--rm', '--network', 'host', '-v', str(auth.resolve()) + ':/root/.docker:ro', scanner,
               'image', '--platform', 'linux/' + architecture, '--image-src', 'remote', '--scanners', 'vuln',
               '--format', 'json', '--list-all-pkgs', '--ignorefile', '/dev/null', '--exit-code', '0', child]
    raw = checked(command, env=environment)
    (work / 'trivy-raw.json').write_text(raw)
    result = classify(image, architecture, json.loads(raw), resolved_child_digest=digest, inheritance=inheritance)
    result['raw_file_sha256'] = _hash((work / 'trivy-raw.json').read_bytes())
    (work / 'classification.json').write_text(json.dumps(result, indent=2) + '\n')
    (work / 'openvex.json').write_text(json.dumps(result['vex'], indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('scanner', 'image', 'architecture', 'output-dir'):parser.add_argument('--' + name, required=True)
    parser.add_argument('--allow-derived', action='store_true')
    args = parser.parse_args()
    result = scan_image(args.scanner, args.image, args.architecture, args.output_dir, allow_derived=args.allow_derived)
    raise SystemExit(1 if result['blocking'] else 0)


if __name__ == '__main__':main()
