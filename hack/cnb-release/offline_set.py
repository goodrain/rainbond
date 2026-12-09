#!/usr/bin/env python3
"""Build only a small native bootstrap for a complete, checksum-pinned offline set.

Existing CNB SDK/image packages are referenced unchanged. No fetch, upload, source
build, native-ARM claim, or runtime CNB manifest mutation is performed here.
"""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import tarfile
from urllib.parse import urlsplit

import platform_test_bundle as legacy

LEGACY_SHA = '487e2f3efd7de2d705e189b4c8bf52298a6a044bb61d0e7b1060a0372ea60d77'
MAX_LOCAL = 1024**3
MAX_METADATA = 8 * 1024**2
CNB_SNAPSHOT = '6d76cd1fd77dcac7'


def require(ok):
    if not ok: raise ValueError('fixed complete offline-set input rejected')


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
def checksum(raw): return hashlib.sha256(raw).hexdigest()


def regular(path):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    info = path.stat(); require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def sha(path):
    result = hashlib.sha256()
    with regular(path).open('rb') as stream:
        while data := stream.read(1024**2): result.update(data)
    return result.hexdigest()


# Validate the unchanged helper. Our local hashing loop supports server Python3.10
# without changing any legacy module globals or validator behavior.
require(sha(Path(legacy.__file__)) == LEGACY_SHA)


def read_fixed(item):
    require(isinstance(item, dict) and set(item) == {'path', 'sha256'})
    path = regular(item['path']); require(path.stat().st_size <= MAX_METADATA and sha(path) == item['sha256'])
    return path.read_bytes()


def name(value):
    require(isinstance(value, str) and value and '\\' not in value)
    result = PurePosixPath(value)
    require(not result.is_absolute() and '..' not in result.parts and str(result) == value
            and not any(ord(c) < 32 for c in value))
    return value


def https(value):
    require(isinstance(value, str) and not any(c.isspace() or ord(c) < 32 for c in value))
    parsed = urlsplit(value)
    require(parsed.scheme == 'https' and parsed.hostname and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment and parsed.port in (None, 443)
            and parsed.hostname not in ('localhost', 'metadata.google.internal')
            and not parsed.hostname.endswith(('.localhost', '.local', '.internal')))
    import ipaddress
    try: address = ipaddress.ip_address(parsed.hostname)
    except ValueError: address = None
    require(address is None or address.is_global)
    name((parsed.path[1:]if parsed.path.startswith('/')else parsed.path))
    return value


def remote_rows(item):
    value = json.loads(read_fixed(item))
    require(isinstance(value, dict) and set(value) == {'architecture', 'assets'}
            and value['architecture'] in legacy.ARCHES and isinstance(value['assets'], list))
    result = {}
    for row in value['assets']:
        require(isinstance(row, dict) and set(row) == {'name', 'url', 'sha256', 'bytes', 'source_proof_sha256'})
        target = name(row['name']); require(target.startswith('offline-packages/') and target not in result)
        https(row['url'])
        require(isinstance(row['sha256'], str) and re.fullmatch('[a-f0-9]{64}', row['sha256'])
                and isinstance(row['source_proof_sha256'], str) and re.fullmatch('[a-f0-9]{64}', row['source_proof_sha256'])
                and type(row['bytes']) is int and 0 < row['bytes'] <= 128 * 1024**3)
        result[target] = copy.deepcopy(row)
    return value['architecture'], result


def required_names(cnb, architecture):
    required = {'roi', 'verify-cnb', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt',
                'offline-packages/rainbond.tgz', 'offline-packages/install.sh',
                'offline-packages/rke2.linux-' + architecture + '.tar.gz',
                'offline-packages/rke2-images.linux-' + architecture + '.tar.zst',
                'offline-packages/rke2-images-calico.linux-' + architecture + '.tar.zst',
                'offline-packages/sha256sum-' + architecture + '.txt',
                'offline-packages/rainbond-images-' + architecture + '.tar.zst'}
    required.update('offline-packages/' + row['name'] for row in legacy.selected_cnb_packages(cnb, architecture))
    return required


def disk_plan(platform_missing_bytes, platform_archive_limit, bootstrap_limit, free_bytes, reserve_bytes=1024**3):
    values = (platform_missing_bytes, platform_archive_limit, bootstrap_limit, free_bytes, reserve_bytes)
    require(all(type(v) is int and v >= 0 for v in values) and platform_archive_limit > 0 and bootstrap_limit > 0)
    # No SDK copy and no giant outer archive. The existing CAS is already reflected
    # in actual free space. One platform artifact plus one authenticated readback
    # is budgeted; public readback is streamed by the reviewed publisher.
    required = platform_missing_bytes + 2 * platform_archive_limit + 2 * bootstrap_limit + reserve_bytes
    return {'required_free_bytes': required, 'actual_free_bytes': free_bytes, 'fits': free_bytes >= required,
            'sdk_staging_bytes': 0, 'outer_archive_bytes': 0, 'architectures_sequential': True}


def validate_source_proofs(remote, source_items, cnb, cnb_sha, published, published_sha, architecture, roi_sha, local, original_sdk_plan):
    require(isinstance(source_items, list))
    proofs = {}
    for item in source_items:
        require(item['sha256'] not in proofs)
        proofs[item['sha256']] = json.loads(read_fixed(item))
    sdk = [p for p in proofs.values() if p.get('kind') == 'native-roi-sdk-source']
    platform = [p for p in proofs.values() if p.get('kind') == 'platform-oci-source']
    require(len(proofs) == 2 and len(sdk) == 1 and len(platform) == 1)
    sdk, platform = sdk[0], platform[0]
    sdk_sha = next(key for key, value in proofs.items() if value is sdk)
    platform_sha = next(key for key, value in proofs.items() if value is platform)
    sdk_keys={'schema_version','kind','architecture','roi_source_commit','native_verifier_sha256','cnb_manifest_sha256','platform_provenance_sha256','sdk_plan','assets'}
    require(sdk.get('schema_version')in(1,2))
    repairs=sdk.get('repairs',{})
    require(isinstance(repairs,dict)and(bool(repairs)if sdk['schema_version']==2 else not repairs))
    require(set(sdk)==sdk_keys|({'repairs'}if sdk['schema_version']==2 else set())
            and sdk['architecture'] == architecture and sdk['roi_source_commit'] == roi_sha
            and sdk['native_verifier_sha256'] == local['verify-cnb']['input_sha256']
            and sdk['cnb_manifest_sha256'] == cnb_sha and sdk['platform_provenance_sha256'] == published_sha)
    require(isinstance(sdk['sdk_plan'], list) and sdk['sdk_plan'] and isinstance(sdk['assets'], list)
            and isinstance(original_sdk_plan, list) and original_sdk_plan)
    actual = {row['Name']: row for row in original_sdk_plan}
    declared = {row['Name']: row for row in sdk['sdk_plan']}
    require(len(actual) == len(original_sdk_plan) and len(declared) == len(sdk['sdk_plan'])
            and canonical(actual) == canonical(declared))
    original = {}
    for package in sdk['sdk_plan']:
        require(isinstance(package, dict) and isinstance(package.get('Name'), str)
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', package['Name'])
                and '..' not in package['Name'] and type(package.get('Required')) is bool
                and isinstance(package.get('URLs'), list) and package['URLs'])
        target = 'offline-packages/' + package['Name']; require(target not in original)
        for url in package['URLs']: https(url)
        original[target] = package
    verified = {}
    for row in sdk['assets']:
        require(set(row) == {'name', 'url', 'sha256', 'bytes', 'upstream_uri'} and row['name'] not in verified)
        target = row['name']; require(target in original)
        repair=repairs.get(target[len('offline-packages/'):])
        if repair is not None:
            import calico_repair
            check=next((r for r in sdk['assets']if r['name']=='offline-packages/sha256sum-'+architecture+'.txt'),None)
            require(check is not None);calico_repair.validate(repair,original[target],actual_checksum_asset=check)
            require(row['upstream_uri']==repair['source']['url']and row['url']==repair['mirror']['url']and row['sha256']==repair['source']['sha256']and row['bytes']==repair['source']['bytes'])
        else:require(row['upstream_uri']in original[target]['URLs'])
        expected = original[target].get('SHA256')
        require(not expected or expected == row['sha256'])
        https(row['url']); require(re.fullmatch('[a-f0-9]{64}', row['sha256']) and type(row['bytes']) is int and row['bytes'] > 0)
        verified[target] = {key: value for key, value in row.items() if key != 'upstream_uri'}
    require(set(verified) == set(original))
    require(set(repairs)<={name[len('offline-packages/'):]for name in verified})
    for target, row in verified.items():
        if target in local:
            require(local[target]['input_sha256'] == row['sha256'] and local[target]['path'].stat().st_size == row['bytes'])
        else: require(remote.get(target) == {**row, 'source_proof_sha256': sdk_sha})
    baseline = published.get('baseline_images')
    require(isinstance(baseline, dict) and len(baseline) == 11)
    require(set(platform) == {'schema_version', 'kind', 'architecture', 'cnb_manifest_sha256', 'platform_provenance_sha256',
                             'full_original_indexes', 'image_count', 'images', 'legacy_oci_verifier_sha256', 'artifact'}
            and platform['schema_version'] == 1 and platform['architecture'] == 'all'
            and platform['cnb_manifest_sha256'] == cnb_sha and platform['platform_provenance_sha256'] == published_sha
            and platform['full_original_indexes'] is True and platform['image_count'] == 19
            and platform['images'] == {**published['images'], **baseline}
            and platform['legacy_oci_verifier_sha256'] == LEGACY_SHA)
    artifact = platform['artifact']; require(set(artifact) == {'name', 'url', 'sha256', 'bytes'}
        and artifact['name'] == 'rainbond-platform-images-all.tar.zst')
    target = 'offline-packages/rainbond-images-' + architecture + '.tar.zst'
    require(remote.get(target) == {**artifact, 'name': target, 'source_proof_sha256': platform_sha})
    selected = legacy.selected_cnb_packages(cnb, architecture)
    cnb_names = {'offline-packages/' + row['name'] for row in selected}
    require(not set(original) & (cnb_names | {target}))
    for row in selected:
        require(remote.get('offline-packages/' + row['name']) == {'name': 'offline-packages/' + row['name'],
            'url': row['url'], 'sha256': row['sha256'], 'bytes': row['size'], 'source_proof_sha256': cnb_sha})
    fixed_local = {'roi', 'verify-cnb', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt', 'offline-packages/rainbond.tgz'}
    require(set(local) <= fixed_local | {'render-check'}
            and set(remote) == (set(original) - set(local)) | cnb_names | {target})
    return {'sdk_proof_sha256': sdk_sha, 'platform_proof_sha256': platform_sha,
            'original_native_sdk_names': sorted(original)}


def download_script(architecture, remote):
    require(architecture in legacy.ARCHES)
    lines = ['#!/bin/sh', 'set -eu', 'root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)', 'cd "$root"',
             'test "$(uname -s)" = Linux || { echo "A matching Linux download host is required" >&2; exit 2; }',
             'case "$(uname -m)" in ' + ('x86_64' if architecture == 'amd64' else 'aarch64|arm64') + ') ;; *) echo "Wrong native architecture" >&2; exit 2;; esac',
             'command -v curl >/dev/null', 'command -v sha256sum >/dev/null',
             'test ! -L offline-packages', 'mkdir -p offline-packages']
    for target, row in sorted(remote.items()):
        require(len(PurePosixPath(target).parts) == 2 and PurePosixPath(target).parts[0] == 'offline-packages')
        value = shlex.quote(target); part = shlex.quote(target + '.cnb-download.part')
        expected = row['sha256']; size = str(row['bytes']); url = shlex.quote(https(row['url']))
        lines += ['file=' + value, 'part=' + part, 'test ! -L "$file" && test ! -L "$part"',
                  'if [ -f "$file" ] && [ "$(wc -c < "$file")" -eq ' + size + ' ] && printf "' + expected + '  %s\\n" "$file" | sha256sum -c --status; then',
                  '  : # Already complete verified bytes are reused.', 'else',
                  '  if [ -f "$part" ] && [ "$(wc -c < "$part")" -eq ' + size + ' ] && printf "' + expected + '  %s\\n" "$part" | sha256sum -c --status; then',
                  '    mv -- "$part" "$file"', '  else',
                  '    if [ -f "$part" ] && [ "$(wc -c < "$part")" -ge ' + size + ' ]; then rm -f -- "$part"; fi',
                  '    curl --fail --location --proto "=https" --tlsv1.2 --connect-timeout 20 --max-time 14400 --max-filesize '+size+' --retry 3 --continue-at - --output "$part" ' + url,
                  '    if [ "$(wc -c < "$part")" -ne ' + size + ' ] || ! printf "' + expected + '  %s\\n" "$part" | sha256sum -c --status; then',
                  '      rm -f -- "$part"; echo "A fixed offline asset failed its complete checksum" >&2; exit 2', '    fi',
                  '    mv -- "$part" "$file"', '  fi', 'fi']
        lines.append('chmod ' + ('755' if target == 'offline-packages/install.sh' else '644') + ' \"$file\"')
    lines += ['sha256sum -c SHA256SUMS', './verify-cnb --bundle "$root"',
              'echo "Complete offline folder verified. Transfer this entire directory, then run ./test-install.sh verify."']
    return ('\n'.join(lines) + '\n').encode()


def prepare(published_item, cnb_item, remote_item, local_assets, roi_source_commit, work_dir, *, source_proofs, original_sdk_plan,max_bootstrap_bytes=256*1024**2):
    published_raw = read_fixed(published_item); cnb_raw = read_fixed(cnb_item)
    published = json.loads(published_raw); cnb = json.loads(cnb_raw)
    tag = legacy.verify_contract(published, cnb, cnb_item['sha256'])
    require(re.fullmatch('[a-f0-9]{16}',cnb['snapshot'])and re.fullmatch('[a-f0-9]{40}', roi_source_commit))
    architecture, remote = remote_rows(remote_item)
    require(isinstance(local_assets, list))
    local = {}; total = 0
    for row in local_assets:
        require(set(row) == {'name', 'path', 'sha256'}); target = name(row['name'])
        path = regular(row['path']); size = path.stat().st_size
        require(target not in local and target not in remote and size <= MAX_LOCAL and sha(path) == row['sha256'])
        local[target] = {'path': path, 'input_sha256': row['sha256']}; total += size
    require(total <= MAX_LOCAL and required_names(cnb, architecture) <= set(local) | set(remote))
    require({'roi', 'verify-cnb', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt', 'offline-packages/rainbond.tgz'} <= set(local))
    selected = legacy.selected_cnb_packages(cnb, architecture)
    for row in selected:
        stored = remote.get('offline-packages/' + row['name'])
        require(stored is not None and stored['sha256'] == row['sha256'] and stored['url'] == row['url']
                and stored['bytes'] == row['size'])
    opposite = {'offline-packages/' + row['name'] for row in cnb['packages'] if row not in selected}
    require(not opposite & (set(local) | set(remote)))
    for target in ('roi', 'verify-cnb', 'render-check'):
        if target in local: legacy.verify_elf(local[target]['path'], architecture)
    sources = validate_source_proofs(remote, source_proofs, cnb, cnb_item['sha256'], published, published_item['sha256'], architecture, roi_source_commit, local, original_sdk_plan)
    work = Path(work_dir).absolute()
    require(not work.exists() and not any(p.is_symlink() for p in (work, *work.parents)) and work.parent.is_dir())
    require(shutil.disk_usage(work.parent).free >= total + 64 * 1024**2)
    work.mkdir(mode=0o700); folder = work / (tag + '-' + architecture); folder.mkdir(mode=0o700)
    for target, item in local.items():
        destination = folder / target; destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item['path'], destination)
        destination.chmod(0o755 if target in ('roi', 'verify-cnb', 'test-install.sh', 'render-check', 'offline-packages/install.sh') else 0o644)
        if target == 'cluster.yaml.example':
            text = destination.read_text().replace('${BUNDLE_ARCHITECTURE}', architecture).replace('${CNB_DESCRIPTOR_RELEASE}', cnb['release'])
            destination.write_text(text)
    offline = folder / 'offline-packages'
    (offline / 'cnb-release.json').write_bytes(cnb_raw)
    (offline / 'cnb-release.json.sha256').write_text(cnb_item['sha256'] + '  cnb-release.json\n')
    (folder / 'platform-images.json').write_bytes(published_raw)
    (folder / 'download-assets.sh').write_bytes(download_script(architecture, remote)); (folder / 'download-assets.sh').chmod(0o755)
    assets = [{'name': target, 'sha256': sha(folder / target), 'input_sha256': item['input_sha256'], 'bytes': (folder / target).stat().st_size} for target, item in local.items()]
    assets.extend({'name': target, 'sha256': item['sha256'], 'input_sha256': item['sha256'], 'bytes': item['bytes']} for target, item in remote.items())
    record = {'schema_version': 1, 'kind': 'rainbond-platform-test-bundle', 'test_only': cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test', 'input_contract_mode':cnb.get('offline_continuation',{}).get('input_contract_mode','test'), 'architecture': architecture,
              'platform_tag': tag, 'roi_source_commit': roi_source_commit, 'platform_provenance_sha256': published_item['sha256'],
              'platform_images': published['images'], 'cnb_snapshot': cnb['snapshot'], 'cnb_descriptor_release': cnb['release'],
              'cnb_manifest_sha256': cnb_item['sha256'], 'formal_release': False, 'git_tag_created': False, 'assets': sorted(assets, key=lambda a:a['name']),
              'remote_assets':[remote[k]for k in sorted(remote)]}
    (folder / 'test-bundle.json').write_bytes(canonical(record) + b'\n')
    checks = {target: item['sha256'] for target, item in remote.items()}
    for path in sorted(folder.rglob('*')):
        if path.is_file(): checks[path.relative_to(folder).as_posix()] = sha(path)
    (folder / 'SHA256SUMS').write_text(''.join(value + '  ' + key + '\n' for key, value in sorted(checks.items())))
    output = work / (folder.name + '-bootstrap.tar.gz')
    require(type(max_bootstrap_bytes)is int and 0<max_bootstrap_bytes<=256*1024**2)
    class Bounded:
        def __init__(self,stream):self.stream=stream;self.count=0
        def write(self,body):
            require(self.count+len(body)<=max_bootstrap_bytes);self.count+=len(body);return self.stream.write(body)
        def flush(self):return self.stream.flush()
    with output.open('xb') as raw, gzip.GzipFile(fileobj=Bounded(raw), filename='', mode='wb', mtime=0) as zipped, tarfile.open(fileobj=zipped, mode='w|', format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(folder.rglob('*')):
            require(not path.is_symlink())
            if path.is_file():
                info = tarfile.TarInfo(folder.name + '/' + path.relative_to(folder).as_posix()); info.size = path.stat().st_size
                info.mode = path.stat().st_mode & 0o777
                with path.open('rb') as stream: archive.addfile(info, stream)
    output.chmod(0o400)
    proof = {'schema_version': 1, 'test_only': cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test', 'input_contract_mode':cnb.get('offline_continuation',{}).get('input_contract_mode','test'), 'state': 'bootstrap_prepared_native_acceptance_pending',
             'architecture': architecture, 'platform_tag': tag, 'cnb_snapshot': cnb['snapshot'],
             'published_sha256': published_item['sha256'], 'cnb_manifest_sha256': cnb_item['sha256'],
             'remote_assets_sha256': remote_item['sha256'], 'legacy_bundle_helper_sha256': LEGACY_SHA,
             'adapter_sha256': sha(Path(__file__)), 'bootstrap': {'name': output.name, 'sha256': sha(output), 'bytes': output.stat().st_size},
             'source_proofs': sources,
             'remote_assets': [remote[k] for k in sorted(remote)], 'original_roi_validator_unchanged': True,
             'sdk_packages_rebuilt': False, 'sdk_bytes_reuploaded': 0, 'requires_postupload_native_acceptance': True, 'ready': False}
    (work / 'bootstrap-proof.json').write_bytes(canonical(proof) + b'\n')
    return proof
