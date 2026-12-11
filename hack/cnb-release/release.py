#!/usr/bin/env python3
"""Prepare an immutable CNB snapshot before prerelease E2E. Python >= 3.11."""
import argparse
import base64
import copy
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

import buildkit_proof
import capabilities
import buildkit_repair
import php_repair
import noble_repair
import noble_selection
import oci_archive
import runtime_vendor
import runtime_roles
import console_os_metadata

HERE = Path(__file__).resolve().parent
PREPARER_FILES = ('os-metadata-trust/debian-archive-keyring.gpg', 'os-metadata-trust/provenance.json', 'console_os_metadata.py', 'remote_storage_ranges.py', 'server_fixed_archive.py', 'server_staged.py', 'artifact_handoff.py', 'artifact_receive.py', 'artifact_upload.py', 'online.py', 'online_gate.py', 'candidate_receipt.py', 'release_entry.py', 'release_intent.py', 'continuation.py', 'release.py', 'inventory.py', 'capabilities.py', 'latest.py', 'platform_sync.py', 'smoke.py', 'selectable_smoke.py', 'hosted.py', 'policy.json',
                  'buildkit_proof.py', 'buildkit_smoke.py', 'buildkit_pod_smoke.py',
                  'buildkit_repair.py', 'buildkit-remediation.json', 'php_header_vex.py',
                  'php-header-vex.json', 'php_smoke_scan.py', 'php_repair.py', 'php-remediation.json', 'php_candidate.py', 'registry_auth.py',
                  'noble_repair.py', 'noble-remediation.json', 'noble_header_vex.py', 'noble-header-vex.json', 'oci_archive.py',
                  'cpython_runtime.py', 'cpython-runtime/cpython-1.19.1-hook.patch', 'cpython-runtime/cpython-1.19.2-hook.patch', 'cpython-runtime/runtime_cache_test.go.txt', 'cpython-runtime/runtime_pip.go.txt', 'cpython-runtime/runtime_pip_test.go.txt', 'cpython-runtime/runtime_sbom.go.txt', 'cpython-runtime/runtime_sbom_test.go.txt', 'python_smoke_scan.py', 'controlled_profile.py', 'controlled_applicability.py', 'setuptools_applicability.py', 'python_runtime_evidence.py', 'runtime_acceptance.py', 'check_python_runtime.py', 'python-runtime/acceptance-contract.json', 'python-runtime/assessment.json', 'python-runtime/controlled-profile-amd64.json.gz', 'python-runtime/controlled-profile-arm64.json.gz', 'python-runtime/normal-contract.json',
                  'ssh_auth.py', 'ssh_receiver.py', 'ssh_chunks.py', 'ssh_transfer.py', 'namespace.py',
                  'raw_plan.py', 'raw_fetch.py', 'server_resources.py', 'server_driver.py',
                  'remote_storage.py', 'server_archive.py', 'client_config.py', 'relay_server.py', 'relay_transport.py', 'relay.py', 'phase_log.py', 'previous_ready.py', 'server_oci.py', 'registry_metadata.py', 'server_images.py', 'server_metadata.py', 'workflow_timing.py', 'noble_selection.py', 'upstream_acceptance.py', 'check_upstream_python.py', 'upstream-runtime-policy.json', *runtime_vendor.SOURCE_FILES, 'runtime_generation.py', 'runtime_roles.py', 'runtime-vendor/source-templates.json.gz', 'runtime_matrix.py', 'runtime_matrix_check.js', 'offline_port.py', 'offline_pipeline.py', 'offline_asset_prepare.py', 'calico_repair.py', 'sdk_sources.py', 'offline_sdk.py', 'offline_set.py', 'server_offline_continuation.py', 'offline_transport.py', 'continuation_contract.py', 'offline_continuation.py', 'verify_offline_set.py', 'offline_storage.py', 'platform_oci_cache.py', 'platform_test_bundle.py', 'upstream_builder.py', 'sdk_binding.py', 'formal_publish.py')
RELEASE = re.compile(r'v\d+\.\d+\.\d+-release')
DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
SHA = re.compile(r'[a-f0-9]{40}')
IMAGE = re.compile(r'[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def sha256(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def preparer_hashes(directory=None):
    directory = Path(HERE if directory is None else directory)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError('preparation source directory must not be linked')
    root = directory.resolve()
    result = {}
    for name in PREPARER_FILES:
        path = root / name
        if (not path.is_file() or path.is_symlink()
                or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents)):
            raise ValueError('preparation source is missing or linked: ' + name)
        result[name] = sha256(path)
    return result


def verify_preparers(mapping, directory=None):
    if (not isinstance(mapping, dict) or set(mapping) != set(PREPARER_FILES)
            or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value) for value in mapping.values())):
        raise ValueError('preparation source hashes must cover the exact known preparer files')
    if mapping != preparer_hashes(directory):
        raise ValueError('preparation code changed; explicitly refresh the dependency lock')
    return True


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + '\n')


def snapshot_id(value):
    return hashlib.sha256(canonical(value)).hexdigest()[:16]


def run(args, cwd=None, env=None, *, raw=False):
    # No shell interpolation. Never log env or credential-bearing command lines.
    result = subprocess.run([str(x) for x in args], cwd=cwd, env=env, text=not raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, [str(x) for x in args], output=result.stdout, stderr=result.stderr)
    return result.stdout if raw else result.stdout.strip()


def request_json(url, *, github_auth=True):
    parsed = urllib.parse.urlsplit(url)
    headers = {'User-Agent': 'rainbond-cnb-release', 'Accept': 'application/json'}
    use_github_auth = (github_auth and parsed.scheme == 'https' and parsed.hostname == 'api.github.com'
                       and parsed.username is None and parsed.password is None and os.environ.get('GH_TOKEN'))
    if use_github_auth:
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']

    class GitHubAuthRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, message, response_headers, newurl):
            redirected = super().redirect_request(request, fp, code, message, response_headers, newurl)
            target = urllib.parse.urlsplit(newurl)
            if redirected is not None and (target.scheme != 'https' or target.hostname != 'api.github.com'
                                           or target.username is not None or target.password is not None):
                redirected.remove_header('Authorization')
            return redirected

    opening = urllib.request.build_opener(GitHubAuthRedirect()).open if use_github_auth else urllib.request.urlopen
    try:
        with opening(urllib.request.Request(url, headers=headers), timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Report only the fixed request's hostname/path and protocol status.
        # URL queries, userinfo, headers, response reasons and bodies may carry
        # credentials; never format the original exception or its redirect URL.
        endpoint = (parsed.hostname or '<unknown-host>') + urllib.parse.quote(parsed.path or '/', safe='/@:._-')
        status = error.code
        error.close()
        raise ValueError(f'upstream HTTP {status}: {endpoint}') from None


def numeric(value):
    return tuple(int(v) for v in value.removeprefix('v').split('.'))


def latest_stable(tags):
    candidates = [t for t in tags if re.fullmatch(r'v?\d+\.\d+\.\d+', t)]
    if not candidates:
        raise ValueError('no stable semantic version found')
    return max(candidates, key=numeric)


def stable_release(repository, *, github_auth=True):
    # GitHub /latest excludes drafts and prereleases; reject non-semver as well.
    item = request_json(f'https://api.github.com/repos/{repository}/releases/latest', github_auth=github_auth)
    if item.get('prerelease') or item.get('draft'):
        raise ValueError(f'{repository}: latest release is not stable')
    return latest_stable([item['tag_name']])


def public_scanner_release():
    """Resolve GitHub's official public latest link without API credentials."""
    endpoint = 'https://github.com/aquasecurity/trivy/releases/latest'

    def checked_tag(url):
        parsed = urllib.parse.urlsplit(url)
        match = re.fullmatch(r'/aquasecurity/trivy/releases/tag/(v\d+\.\d+\.\d+)', parsed.path)
        if (parsed.scheme != 'https' or parsed.netloc != 'github.com'
                or parsed.query or parsed.fragment or not match):
            raise ValueError('public scanner release must retain its official stable origin')
        return match[1]

    class StablePublicRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, message, headers, newurl):
            checked_tag(newurl)
            redirected = super().redirect_request(request, fp, code, message, headers, newurl)
            if redirected is not None:
                redirected.remove_header('Authorization')
                redirected.remove_header('Cookie')
            return redirected

    request = urllib.request.Request(endpoint, headers={'User-Agent': 'rainbond-cnb-release', 'Accept': 'text/html'})
    try:
        with urllib.request.build_opener(StablePublicRedirect()).open(request, timeout=120) as response:
            return latest_stable([checked_tag(response.geturl())])
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        raise ValueError(f'public scanner release HTTP {status}: github.com/aquasecurity/trivy/releases/latest') from None
    except urllib.error.URLError:
        raise ValueError('public scanner release transport failed') from None


def resolve_buildkit(policy):
    bounds = policy['buildkit']
    minimum, maximum = bounds['minimum_version'], bounds['maximum_version_exclusive']
    if (not isinstance(minimum, str) or not isinstance(maximum, str)
            or not re.fullmatch(r'\d+\.\d+\.\d+', minimum) or not re.fullmatch(r'\d+\.\d+\.\d+', maximum)
            or numeric(minimum) >= numeric(maximum)):
        raise ValueError('BuildKit compatibility bounds must be explicit stable versions')
    latest = stable_release('moby/buildkit')
    pinned = bounds.get('pinned_version')
    if pinned is not None:
        if not isinstance(pinned, str) or not re.fullmatch(r'\d+\.\d+\.\d+', pinned):
            raise ValueError('BuildKit pinned_version must be an explicit stable version')
        selected = 'v' + pinned
    else:
        selected = latest
    version = selected.removeprefix('v')
    if not numeric(minimum) <= numeric(version) < numeric(maximum):
        raise ValueError('BuildKit ' + selected + ' needs compatibility review; supported range is >= '
                         + minimum + ' and < ' + maximum)
    result = {'version': version, 'image': pin_image('docker.io/moby/buildkit:' + selected), 'latest_available': latest}
    if version == '0.35.1' and result['image'].rsplit('@', 1)[-1] == buildkit_repair.BASE_IMAGE.rsplit('@', 1)[-1]:
        # Only this exact independently audited image has an automatic repair.
        # Future official stable releases still pass the strict native gates;
        # they never inherit patches for an unrelated source/image digest.
        result['image'] = buildkit_repair.BASE_IMAGE
        result['repair'] = {'recipe_version': buildkit_repair.RECIPE_VERSION,
                            'recipe_sha256': sha256(HERE / 'buildkit-remediation.json'),
                            'go_image': pin_image('docker.io/library/golang:1.27.5-alpine3.24')}
    return result


def resolve_php_repair(builder):
    if builder.rsplit('@', 1)[-1] != php_repair.BASE_IMAGE.rsplit('@', 1)[-1]:
        return None
    return {'recipe_version': php_repair.RECIPE_VERSION,
            'recipe_sha256': sha256(HERE / 'php-remediation.json'),
            'go_image': pin_image('docker.io/library/golang:1.27.4')}


def resolve_noble_repair(buildpacks,runtime_inputs=None):
    return noble_selection.inputs(buildpacks,runtime_inputs)


def _php_repair_record(lock, record, target):
    expected = lock['php'].get('repair')
    if (not isinstance(expected, dict) or expected.get('recipe_version') != php_repair.RECIPE_VERSION
            or expected.get('recipe_sha256') != sha256(HERE / 'php-remediation.json')
            or not isinstance(expected.get('go_image'), str) or not php_repair.COMPILER.fullmatch(expected['go_image'])
            or lock['php']['builder'].rsplit('@', 1)[-1] != php_repair.BASE_IMAGE.rsplit('@', 1)[-1]):
        raise ValueError('the audited PHP Builder requires its exact locked source repair')
    targets = [item['image_path'] for item in php_repair.load_recipe()['targets']]
    selected = record.get('selected_targets') if isinstance(record, dict) else None
    image = record.get('image', '') if isinstance(record, dict) else ''
    if (not isinstance(record, dict) or type(record.get('schema_version')) is not int or record['schema_version'] != 1
            or record.get('repair_required') is not True or record.get('complete') is not True
            or record.get('snapshot') != lock['snapshot'] or record.get('upstream_builder') != lock['php']['builder']
            or record.get('repair') != expected or not isinstance(selected, list)
            or len(selected) != len(targets) or any(not isinstance(value, str) for value in selected) or set(selected) != set(targets)
            or not isinstance(image, str) or not IMAGE.fullmatch(image) or not image.startswith(target + '@')
            or image.rsplit('@', 1)[-1] == php_repair.BASE_IMAGE.rsplit('@', 1)[-1]
            or not isinstance(record.get('evidence_sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', record['evidence_sha256'])):
        raise ValueError('PHP Builder requires the complete native source repair for this lock and candidate')
    return image


def select_php_builder(lock, result_path, target):
    needed = lock['php'].get('repair') or lock['php']['builder'].rsplit('@', 1)[-1] == php_repair.BASE_IMAGE.rsplit('@', 1)[-1]
    if result_path is None:
        if needed:
            raise ValueError('the audited PHP Builder requires its complete native repair result')
        return None, None
    path = Path(result_path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('PHP native repair result must be a regular file')
    record = json.loads(path.read_text())
    if not needed:
        if record != {'schema_version': 1, 'snapshot': lock['snapshot'], 'upstream_builder': lock['php']['builder'], 'repair_required': False}:
            raise ValueError('unexpected PHP repair result for an unmodified upstream candidate')
        return None, None
    image = _php_repair_record(lock, record, target)
    child = platform_image(image, 'amd64')
    if child.rsplit('@', 1)[-1] != image.rsplit('@', 1)[-1]:
        raise ValueError('PHP repair must publish its verified single native image manifest')
    return image, record


def image_architectures(reference):
    """Read real Linux architectures from a pinned index or single image config."""
    if not isinstance(reference, str) or '@' not in reference or not DIGEST.fullmatch(reference.rsplit('@', 1)[1]):
        raise ValueError('image architecture discovery requires a pinned SHA256 digest')
    manifest = json.loads(run(['crane', 'manifest', reference]))
    if not isinstance(manifest, dict):
        raise ValueError('invalid image manifest')
    if 'manifests' in manifest:
        descriptors = manifest['manifests']
        if not isinstance(descriptors, list) or not descriptors:
            raise ValueError('image index must contain platform manifests')
        arches = {item.get('platform', {}).get('architecture') for item in descriptors
                  if isinstance(item, dict) and item.get('platform', {}).get('os') == 'linux'
                  and item.get('platform', {}).get('architecture') in ('amd64', 'arm64')}
    else:
        if manifest.get('schemaVersion') != 2 or not isinstance(manifest.get('config'), dict) or not isinstance(manifest.get('layers'), list):
            raise ValueError('single image must have a verifiable image config')
        config = json.loads(run(['crane', 'config', reference]))
        if not isinstance(config, dict) or config.get('os') != 'linux' or config.get('architecture') not in ('amd64', 'arm64'):
            raise ValueError('single image config does not declare a supported Linux architecture')
        arches = {config['architecture']}
    if not arches:
        raise ValueError('image has no verified supported Linux architecture')
    return sorted(arches)


def pin_image(reference, required_architectures=('amd64', 'arm64')):
    required = set(required_architectures)
    if not required or not required <= {'amd64', 'arm64'}:
        raise ValueError('required image architectures must be an explicit supported nonempty set')
    digest = run(['crane', 'digest', reference])
    if not DIGEST.fullmatch(digest):
        raise ValueError(f'invalid image digest: {reference}')
    if '@' in reference and reference.rsplit('@', 1)[1] != digest:
        raise ValueError('image digest differs from its fixed reference')
    pinned = reference.split('@')[0] + '@' + digest
    arches = set(image_architectures(pinned))
    if not required <= arches:
        platforms = ' and '.join('linux/' + arch for arch in sorted(required))
        raise ValueError(f'image must support {platforms}: {reference}')
    return pinned


def platform_image(reference, architecture):
    """Select a fixed child manifest and verify its config, not index labels."""
    if architecture not in ('amd64', 'arm64') or '@' not in reference or not DIGEST.fullmatch(reference.rsplit('@', 1)[1]):
        raise ValueError('platform image requires a supported architecture and pinned digest')
    digest = run(['crane', 'digest', '--platform', 'linux/' + architecture, reference])
    if not DIGEST.fullmatch(digest):
        raise ValueError('invalid platform image digest')
    child = reference.split('@')[0] + '@' + digest
    manifest = json.loads(run(['crane', 'manifest', child]))
    if (not isinstance(manifest, dict) or 'manifests' in manifest or manifest.get('schemaVersion') != 2
            or not isinstance(manifest.get('config'), dict) or not isinstance(manifest.get('layers'), list)):
        raise ValueError('platform image must resolve to a single image manifest')
    config = json.loads(run(['crane', 'config', child]))
    if not isinstance(config, dict) or config.get('os') != 'linux' or config.get('architecture') != architecture:
        raise ValueError('platform image config differs from linux/' + architecture)
    return child


def create_builder_images(config, builder, target, lifecycle):
    # Pack 0.40.11 resolves a lifecycle docker index using its host architecture,
    # independently of --target. Give each single-target build its fixed child.
    require_new_image(target)
    children = {}
    for architecture in ('amd64', 'arm64'):
        recipe = copy.deepcopy(config)
        recipe['lifecycle'] = {'uri': 'docker://' + platform_image(lifecycle, architecture)}
        path = builder.with_name('builder-' + architecture + '.toml')
        path.write_text(toml_text(recipe))
        child_target = target + '-' + architecture
        require_new_image(child_target)
        run(['pack', 'builder', 'create', child_target, '--config', path,
             '--target', 'linux/' + architecture, '--publish'])
        fixed = pin_image(child_target, required_architectures=(architecture,))
        children[architecture] = platform_image(fixed, architecture)
    return builder_index(children, target)


def builder_index(children, target):
    """Fix an index only after each actual child has its final config."""
    if not children or not set(children) <= {'amd64', 'arm64'}:
        raise ValueError('builder index requires actual supported child architectures')
    if len(children) == 1:
        image = next(iter(children.values()))
        return copy_image(image, target, required_architectures=tuple(children))
    command = ['crane', 'index', 'append']
    for arch in sorted(children):
        command += ['--manifest', children[arch]]
    run([*command, '--tag', target])
    fixed = pin_image(target, required_architectures=tuple(children))
    index = json.loads(run(['crane', 'manifest', fixed]))
    rows = index.get('manifests', []) if isinstance(index, dict) else []
    actual = {(row.get('platform', {}).get('os'), row.get('platform', {}).get('architecture'), row.get('digest'))
              for row in rows if isinstance(row, dict) and isinstance(row.get('platform'), dict)} if isinstance(rows, list) else set()
    expected = {('linux', arch, image.rsplit('@', 1)[1]) for arch, image in children.items()}
    if not isinstance(rows, list) or len(rows) != len(children) or actual != expected:
        raise ValueError('builder index differs from its verified platform images')
    return fixed


def write_builder_capabilities(source, target, value, layout):
    """Push only changed metadata to the same repository; never fetch layers.

    Existing layer blobs must already be present there. A missing registry blob
    makes crane push fail; this metadata-only layout cannot supply a substitute.
    """
    if (not isinstance(source, str) or not oci_archive.IMAGE.fullmatch(source)
            or not isinstance(target, str) or '@' in target
            or source.split('@')[0].rsplit(':', 1)[0] != target.rsplit(':', 1)[0]):
        raise ValueError('capability metadata publication requires the same fixed image repository')
    require_new_image(target)
    layout = Path(layout)
    if layout.exists() or any(parent.is_symlink() for parent in (layout, *layout.parents)):
        raise ValueError('capability metadata layout must be fresh and unlinked')
    blobs = layout / 'blobs/sha256'
    blobs.mkdir(parents=True)
    body = run(['crane', 'manifest', source], raw=True)
    if len(body) > 16 * 1024 * 1024 or 'sha256:' + hashlib.sha256(body).hexdigest() != source.rsplit('@', 1)[1]:
        raise ValueError('Builder manifest bytes differ from the fixed digest')
    manifest = json.loads(body)
    if (not isinstance(manifest, dict) or 'manifests' in manifest or manifest.get('schemaVersion') != 2
            or not isinstance(manifest.get('config'), dict)):
        raise ValueError('Builder capability mutation requires a single image manifest')
    descriptor = manifest['config']
    if (not isinstance(descriptor.get('digest'), str) or not DIGEST.fullmatch(descriptor['digest'])
            or type(descriptor.get('size')) is not int or not 0 < descriptor['size'] <= 16 * 1024 * 1024):
        raise ValueError('Builder config descriptor is invalid')
    config = run(['crane', 'blob', source.split('@')[0].rsplit(':', 1)[0] + '@' + descriptor['digest']], raw=True)
    if len(config) != descriptor['size'] or 'sha256:' + hashlib.sha256(config).hexdigest() != descriptor['digest']:
        raise ValueError('Builder config bytes differ from the fixed descriptor')
    (blobs / source.rsplit('@sha256:', 1)[1]).write_bytes(body)
    (blobs / descriptor['digest'][7:]).write_bytes(config)
    write_json(layout / 'oci-layout', {'imageLayoutVersion': '1.0.0'})
    write_json(layout / 'index.json', {'schemaVersion': 2, 'manifests': [
        {'mediaType': manifest.get('mediaType', 'application/vnd.docker.distribution.manifest.v2+json'),
         'digest': source.rsplit('@', 1)[1], 'size': len(body)}]})
    final_digest = capabilities.label_layout(layout, value)
    run(['crane', 'push', layout, target])
    fixed = pin_image(target, required_architectures=(value['architecture'],))
    if fixed.rsplit('@', 1)[1] != final_digest or platform_image(fixed, value['architecture']) != fixed:
        raise ValueError('published Builder differs from its final labeled config/manifest digest')
    return fixed


def label_builder_images(manifest, roots, work, *, lock):
    """Bind every subsequent candidate, scan and archive to the labeled images."""
    defaults = {name: next((row['version'] for row in entries if row['default']), '')
                for name, entries in manifest['languages'].items()}
    shared_php = shared_noble_php(lock)
    verify_shared_php_images(lock, manifest)
    for role in (('builder',) if shared_php else ('builder', 'php_builder')):
        if role not in manifest['images']:
            continue
        source = manifest['images'][role]
        target = source.split('@')[0].removesuffix('-unlabeled')
        repaired_php = role == 'php_builder' and manifest.get('php_repair') is not None
        if not repaired_php:
            if not source.split('@')[0].endswith('-unlabeled'):
                raise ValueError('unlabeled Builder must use its intermediate preparation tag')
            require_new_image(target)
        children = {}
        for arch in manifest['image_architectures'][role]:
            key = arch + '-php' if role == 'php_builder' else arch
            child = platform_image(source, arch)
            if role == 'php_builder' and manifest.get('php_repair') is not None:
                # The repaired PHP image was labeled before its strict scan.
                # Changing it here would invalidate that earlier native proof.
                actual = capabilities.read_config(json.loads(run(['crane', 'config', child])), identity=manifest, architecture=arch)
                if actual['schema_version'] == 2:
                    value = capabilities.generate(key, roots[key], manifest, defaults, schema_version=2,
                                                  provenance=capabilities.image_provenance(lock, role),
                                                  paired_run=manifest['images']['php_run'])
                else:
                    value = capabilities.generate(key, roots[key], manifest, defaults)
                if actual != value or manifest['php_repair'].get('image') != source:
                    raise ValueError('scanned PHP capability label differs from the completed inventory')
                children[arch] = child
            else:
                value = capabilities.generate(key, roots[key], manifest, defaults)
                child_target = target if len(manifest['image_architectures'][role]) == 1 else target + '-' + arch
                children[arch] = write_builder_capabilities(child, child_target, value, Path(work) / (role + '-' + arch))
        if role == 'php_builder' and manifest.get('php_repair') is not None:
            continue
        manifest['images'][role] = next(iter(children.values())) if len(children) == 1 else builder_index(children, target)
    if shared_php:
        manifest['images']['php_builder'] = manifest['images']['builder']


def create_buildkit_image(lock, results_dir, target, build_id):
    """Combine only the two native outputs for this exact repair/run/lock."""
    metadata = copy.deepcopy(lock['buildkit'])
    audited = metadata.get('image', '').rsplit('@', 1)[-1] == buildkit_proof.UNREPAIRED_IMAGE_DIGEST
    repair = metadata.get('repair')
    if audited or repair:
        if (not audited or metadata.get('version') != '0.35.1' or not isinstance(repair, dict)
                or repair.get('recipe_version') != buildkit_repair.RECIPE_VERSION
                or repair.get('recipe_sha256') != sha256(HERE / 'buildkit-remediation.json')
                or not isinstance(repair.get('go_image'), str) or not buildkit_repair.COMPILER.fullmatch(repair['go_image'])):
            raise ValueError('the audited vulnerable BuildKit image requires the exact locked native security repair')
    if results_dir is None:
        if metadata.get('repair'):
            raise ValueError('the audited BuildKit repair requires both native image results')
        return metadata['image'], metadata
    directory = Path(results_dir)
    if directory.is_symlink() or not directory.is_dir() or {path.name for path in directory.iterdir()} != {'amd64.json', 'arm64.json'}:
        raise ValueError('BuildKit image results must contain exactly both native architectures')
    records = {}
    # Finish every local identity check before touching a registry.
    for architecture in ('amd64', 'arm64'):
        path = directory / (architecture + '.json')
        if path.is_symlink() or not path.is_file():
            raise ValueError('BuildKit native result must be a regular file')
        record = json.loads(path.read_text())
        image = record.get('image', '')
        if (type(record.get('schema_version')) is not int or record['schema_version'] != 1
                or record.get('snapshot') != lock['snapshot'] or record.get('build_id') != build_id
                or record.get('architecture') != architecture or record.get('upstream_image') != metadata['image']
                or record.get('repair') != metadata.get('repair')
                or not isinstance(image, str) or not image.startswith(target + '-' + architecture + '@')
                or not IMAGE.fullmatch(image) or not re.fullmatch(r'[a-f0-9]{64}', record.get('evidence_sha256', ''))):
            raise ValueError('BuildKit native image result differs from the lock, architecture or candidate run')
        records[architecture] = record
    children = {architecture: platform_image(record['image'], architecture) for architecture, record in records.items()}
    require_new_image(target)
    run(['crane', 'index', 'append', '--manifest', children['amd64'], '--manifest', children['arm64'], '--tag', target])
    fixed = pin_image(target, required_architectures=('amd64', 'arm64'))
    index = json.loads(run(['crane', 'manifest', fixed]))
    rows = index.get('manifests', []) if isinstance(index, dict) else []
    expected = {('linux', arch, image.rsplit('@', 1)[1]) for arch, image in children.items()}
    actual = {(row.get('platform', {}).get('os'), row.get('platform', {}).get('architecture'), row.get('digest'))
              for row in rows if isinstance(row, dict) and isinstance(row.get('platform'), dict)} if isinstance(rows, list) else set()
    if not isinstance(rows, list) or len(rows) != 2 or actual != expected:
        raise ValueError('BuildKit index differs from its two verified native images')
    metadata.update(upstream_image=metadata['image'], image=fixed, children=children, native_images=records)
    return fixed, metadata


def verify_noble_index(image, raw, children):
    """Recheck the exact registry index bytes against its native child proofs."""
    if (not isinstance(raw, str) or len(raw) > 1024 * 1024
            or 'sha256:' + hashlib.sha256(raw.encode()).hexdigest() != image.rsplit('@', 1)[-1]):
        raise ValueError('Noble source repair index bytes differ from its immutable digest')
    index = json.loads(raw)
    rows = index.get('manifests') if isinstance(index, dict) else None
    actual = {(row.get('platform', {}).get('os'), row.get('platform', {}).get('architecture'), row.get('digest'))
              for row in rows if isinstance(row, dict) and isinstance(row.get('platform'), dict)} if isinstance(rows, list) else set()
    wanted = {('linux', arch, child.rsplit('@', 1)[-1]) for arch, child in children.items()}
    if not isinstance(index, dict) or index.get('schemaVersion') != 2 or not isinstance(rows, list) or len(rows) != 2 or actual != wanted:
        raise ValueError('Noble source repair index differs from its verified native images')


def create_noble_buildpacks(lock, results_dir, tag, build_id):
    """Replace only audited buildpack image bytes; retain component versions."""
    expected = resolve_noble_repair(lock['buildpacks'],lock.get('runtime_inputs'))
    if expected is None:
        if lock.get('noble_repair'):
            raise ValueError('unexpected Noble source repair for different upstream releases')
        if results_dir is not None:
            directory = Path(results_dir)
            if directory.is_symlink() or not directory.is_dir() or {path.name for path in directory.iterdir()} != {'amd64.json', 'arm64.json'}:
                raise ValueError('Noble upstream-only results must contain both native no-op records')
            for arch in ('amd64', 'arm64'):
                path = directory / (arch + '.json')
                if path.is_symlink() or not path.is_file():
                    raise ValueError('Noble upstream-only result must be a regular file')
                record = json.loads(path.read_text())
                if (record.get('snapshot') != lock['snapshot'] or record.get('build_id') != build_id
                        or record.get('architecture') != arch or record.get('complete') is not True
                        or record.get('repair') is not None or record.get('images') != {}):
                    raise ValueError('Noble upstream-only result differs from this lock and native run')
        return copy.deepcopy(lock['buildpacks']), None
    if lock.get('noble_repair') != expected or results_dir is None:
        raise ValueError('the audited Noble buildpacks require both exact native source repair results')
    directory = Path(results_dir)
    if directory.is_symlink() or not directory.is_dir() or {path.name for path in directory.iterdir()} != {'amd64.json', 'arm64.json'}:
        raise ValueError('Noble source repair results must contain exactly both native architectures')
    records = {}
    names = set(expected['upstream_images'])
    for architecture in ('amd64', 'arm64'):
        path = directory / (architecture + '.json')
        if path.is_symlink() or not path.is_file():
            raise ValueError('Noble native source result must be a regular file')
        record = json.loads(path.read_text())
        images = record.get('images') if isinstance(record, dict) else None
        if (not isinstance(record, dict) or type(record.get('schema_version')) is not int or record['schema_version'] != 1
                or record.get('snapshot') != lock['snapshot'] or record.get('build_id') != build_id
                or record.get('architecture') != architecture or record.get('complete') is not True
                or record.get('repair') != expected or not isinstance(images, dict) or set(images) != names
                or not isinstance(record.get('evidence_sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', record['evidence_sha256'])):
            raise ValueError('Noble native source result differs from its complete lock, architecture or candidate run')
        for name, image in images.items():
            target = lock['registry'] + '/' + name + ':' + tag + '-noble-' + architecture
            if not isinstance(image, str) or not IMAGE.fullmatch(image) or not image.startswith(target + '@'):
                raise ValueError('Noble native image differs from its locked candidate target')
        records[architecture] = record
    pins, selected, indexes = copy.deepcopy(lock['buildpacks']), {}, {}
    for name in sorted(names):
        children = {arch: platform_image(records[arch]['images'][name], arch) for arch in ('amd64', 'arm64')}
        if any(children[arch].rsplit('@', 1)[-1] != records[arch]['images'][name].rsplit('@', 1)[-1] for arch in children):
            raise ValueError('Noble native repair result must identify a single verified child manifest')
        target = lock['registry'] + '/' + name + ':' + tag + '-noble'
        require_new_image(target)
        run(['crane', 'index', 'append', '--manifest', children['amd64'], '--manifest', children['arm64'], '--tag', target])
        fixed = pin_image(target, required_architectures=('amd64', 'arm64'))
        indexes[name] = run(['crane', 'manifest', fixed])
        verify_noble_index(fixed, indexes[name], children)
        pins[name]['image'] = fixed
        selected[name] = fixed
    return pins, {**expected, 'native_images': records, 'images': selected, 'index_manifests': indexes}


def verify_noble_repair(lock, manifest):
    expected = resolve_noble_repair(lock.get('buildpacks', {}),lock.get('runtime_inputs'))
    record = manifest.get('noble_repair')
    if expected is None:
        if record is not None or lock.get('noble_repair'):
            raise ValueError('unexpected Noble repair proof for different upstream releases')
        return True
    if lock.get('noble_repair') != expected or not isinstance(record, dict):
        raise ValueError('Noble source repair proof is missing or differs from its immutable lock')
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError('Noble source repair inputs differ from the checked-in dependency lock')
    names = set(expected['upstream_images'])
    images, native, indexes = record.get('images'), record.get('native_images'), record.get('index_manifests')
    if (not isinstance(images, dict) or set(images) != names or not isinstance(native, dict) or set(native) != {'amd64', 'arm64'}
            or not isinstance(indexes, dict) or set(indexes) != names):
        raise ValueError('Noble source repair requires all role images and both native results')
    prefix = lock['release'].removeprefix('v').removesuffix('-release') + '-cnb.' + lock['snapshot'] + '.'
    for name, image in images.items():
        target = lock['registry'] + '/' + name + ':' + prefix
        if not isinstance(image, str) or not IMAGE.fullmatch(image) or not image.startswith(target):
            raise ValueError('Noble role image does not belong to the checked-in snapshot')
    run_ids = set()
    for arch, part in native.items():
        if (not isinstance(part, dict) or type(part.get('schema_version')) is not int or part['schema_version'] != 1
                or part.get('snapshot') != lock['snapshot'] or part.get('architecture') != arch
                or part.get('complete') is not True or part.get('repair') != expected
                or not isinstance(part.get('images'), dict) or set(part['images']) != names
                or not isinstance(part.get('evidence_sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', part['evidence_sha256'])
                or not isinstance(part.get('build_id'), str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', part['build_id'])):
            raise ValueError('Noble native repair proof differs from the locked source snapshot')
        run_ids.add(part['build_id'])
        for name, image in part['images'].items():
            target = lock['registry'] + '/' + name + ':' + prefix + part['build_id'] + '-noble-' + arch
            if not isinstance(image, str) or not IMAGE.fullmatch(image) or not image.startswith(target + '@'):
                raise ValueError('Noble native role image differs from its accepted candidate run')
    if len(run_ids) != 1:
        raise ValueError('Noble native source repair parts must come from the same candidate run')
    build_id = next(iter(run_ids))
    for name, image in images.items():
        if not image.startswith(lock['registry'] + '/' + name + ':' + prefix + build_id + '-noble@'):
            raise ValueError('Noble role index differs from its native candidate run')
        verify_noble_index(image, indexes[name], {arch: part['images'][name] for arch, part in native.items()})
    return True


def verify_lifecycle_architecture(archive, architecture):
    """Check real lifecycle/launcher ELF headers without extracting archive links."""
    machine = {'amd64': 62, 'arm64': 183}[architecture]
    required = {'cnb/lifecycle/lifecycle', 'cnb/lifecycle/launcher'}
    found = set()
    with tarfile.open(archive, mode='r|*') as stream:
        for member in stream:
            name = member.name.removeprefix('./').lstrip('/')
            if name not in required:
                continue
            if name in found or not member.isreg():
                raise ValueError('lifecycle binaries must be unique regular files')
            header = stream.extractfile(member).read(20)
            if (len(header) != 20 or header[:7] != b'\x7fELF\x02\x01\x01'
                    or int.from_bytes(header[18:20], 'little') != machine):
                raise ValueError('lifecycle ELF binary differs from linux/' + architecture + ': ' + name)
            found.add(name)
    if found != required:
        raise ValueError('lifecycle archive is missing its executable binaries')


def verify_lifecycle_api(image, architecture, required):
    # Pack records the lifecycle descriptor in this standard image label; it
    # does not embed lifecycle.toml in the finished Builder filesystem.
    if not isinstance(image, str) or '@' not in image or not DIGEST.fullmatch(image.rsplit('@', 1)[1]):
        raise ValueError('lifecycle API validation requires a pinned image digest')
    config = json.loads(run(['crane', 'config', '--platform', 'linux/' + architecture, image]))
    if not isinstance(config, dict) or config.get('os') != 'linux' or config.get('architecture') != architecture:
        raise ValueError('lifecycle Builder config differs from linux/' + architecture)
    metadata = config
    for field in ('config', 'Labels', 'io.buildpacks.builder.metadata'):
        if not isinstance(metadata, dict) or field not in metadata:
            raise ValueError('Builder lifecycle metadata label is missing or invalid')
        metadata = metadata[field]
    if not isinstance(metadata, str):
        raise ValueError('Builder lifecycle metadata label must contain JSON')
    supported = json.loads(metadata)
    for field in ('lifecycle', 'apis', 'platform', 'supported'):
        if not isinstance(supported, dict) or field not in supported:
            raise ValueError('Builder lifecycle platform API metadata is missing or invalid')
        supported = supported[field]
    if not isinstance(supported, list) or any(not isinstance(api, str) for api in supported) or required not in supported:
        raise ValueError('selected lifecycle does not support Rainbond platform API')


def latest_image(repository, required_architectures=('amd64', 'arm64')):
    version = latest_stable(run(['crane', 'ls', repository]).splitlines())
    image = pin_image(repository + ':' + version, required_architectures=required_architectures)
    return {'version': version.removeprefix('v'), 'image': image, 'architectures': image_architectures(image)}


def tool_module(tool):
    """Keep the Go module identity separate from its executable import path."""
    module, package = tool.get('module_root'), tool.get('package')
    if not isinstance(module, str) or not re.fullmatch(r'[a-z0-9][a-z0-9./_-]+', module) or any(part in ('', '.', '..') for part in module.split('/')):
        raise ValueError('tool must declare a valid module_root')
    if package == '.':
        expected = module
    elif isinstance(package, str) and package.startswith('./') and all(re.fullmatch(r'[A-Za-z0-9_-]+', part) for part in package[2:].split('/')):
        expected = module + '/' + package[2:]
    else:
        raise ValueError('tool must declare a main package inside its module root')
    if tool.get('module') != expected:
        raise ValueError('tool executable import path differs from module_root/package')
    if not isinstance(tool.get('install_from_source', False), bool):
        raise ValueError('tool install_from_source must be boolean')
    symbol = tool.get('version_symbol')
    if symbol is not None and (not isinstance(symbol, str) or not symbol.startswith(module + '/')
                               or not re.fullmatch(r'[A-Za-z0-9./_-]+\.[A-Za-z_][A-Za-z0-9_]*', symbol)):
        raise ValueError('tool version symbol must belong to its module')
    return module, package


def install_tools(args):
    """Install checksum-verified locked module sources, retaining upstream replaces."""
    tools = json.loads(Path(args.lock).read_text())['tools']
    names = args.tools or sorted(tools)
    environment = dict(os.environ, GOPROXY='https://proxy.golang.org', GOSUMDB='sum.golang.org',
                       GOPRIVATE='', GONOSUMDB='', GONOPROXY='', GOENV='off', GOWORK='off',
                       GO111MODULE='on', GOTOOLCHAIN='local', CGO_ENABLED='0')
    for name in names:
        tool = tools[name]
        module, package = tool_module(tool)
        version = tool['version']
        if not re.fullmatch(r'v\d+\.\d+\.\d+', version):
            raise ValueError('tool version must be a locked stable Go module version')
        if not tool.get('install_from_source', False):
            # Preserve the versioned Go build identity for ordinary CLI modules.
            run(['go', 'install', tool['module'] + '@' + version], env=environment)
            print('Installed ' + name + ' ' + version + ' as a versioned Go module')
            continue
        downloaded = json.loads(run(['go', 'mod', 'download', '-json', module + '@' + version], env=environment))
        directory = downloaded.get('Dir')
        if (downloaded.get('Error') or downloaded.get('Path') != module or downloaded.get('Version') != version
                or not isinstance(directory, str) or not directory or not Path(directory).is_absolute()
                or not Path(directory).is_dir() or not re.fullmatch(r'h1:[A-Za-z0-9+/]{43}=', downloaded.get('Sum', ''))):
            raise ValueError('Go did not provide the verified locked tool module')
        command = ['go', 'install', '-mod=readonly', '-trimpath']
        if tool.get('version_symbol'):
            command += ['-ldflags', '-X ' + tool['version_symbol'] + '=' + version.removeprefix('v')]
        run(command + [package], cwd=Path(directory), env=environment)
        print('Installed ' + name + ' ' + version + ' from verified module source')


def resolve(args):
    if not RELEASE.fullmatch(args.release):
        raise ValueError('release must have form vX.Y.Z-release')
    if not re.fullmatch(r'[a-z0-9][a-z0-9./_-]+', args.registry) or '/' not in args.registry:
        raise ValueError('--registry must name a registry namespace')
    public = urllib.parse.urlsplit(args.public_base)
    if public.scheme != 'https' or not public.netloc or public.query or public.fragment or public.username:
        raise ValueError('--public-base must be a public HTTPS prefix')
    policy = json.loads(Path(args.policy).read_text())
    lock = {'schema_version': 1, 'release': args.release, 'registry': args.registry,
            'public_base': args.public_base.rstrip('/'), 'policy': policy, 'sources': {}, 'buildpacks': {}, 'tools': {},
            'worker_sha256': buildkit_proof.source_hashes(HERE.parent.parent)}
    for name, repository in policy['sources'].items():
        commit = request_json(f'https://api.github.com/repos/{repository}/commits/main')['sha']
        if not SHA.fullmatch(commit):
            raise ValueError(f'invalid source commit for {repository}')
        lock['sources'][name] = {'repository': repository, 'commit': commit}
    pinned_buildpacks = policy.get('pinned_buildpacks', {})
    if not isinstance(pinned_buildpacks, dict):
        raise ValueError('policy pinned_buildpacks must be a mapping')
    for name in sorted(set(policy['builder_buildpacks'] + policy['node_buildpacks'])):
        if name in pinned_buildpacks:
            version = str(pinned_buildpacks[name]).removeprefix('v')
            if not re.fullmatch(r'\d+\.\d+\.\d+', version):
                raise ValueError(f'invalid pinned buildpack version for {name}')
        else:
            version = stable_release('paketo-buildpacks/' + name).removeprefix('v')
        lock['buildpacks'][name] = {'version': version, 'image': pin_image('docker.io/paketobuildpacks/' + name + ':' + version)}
    # Base build/run must be a matching pair. Do not independently choose two latest tags.
    build_tags = set(run(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-build']).splitlines())
    run_tags = set(run(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-run']).splitlines())
    base = latest_stable(build_tags & run_tags)
    lock['base'] = {kind: pin_image(f'docker.io/paketobuildpacks/ubuntu-noble-{kind}:{base}') for kind in ('build', 'run')}
    if policy.get('php_builder_mode') != 'shared-noble' or 'php' not in lock['buildpacks']:
        raise ValueError('new preparations require PHP in the shared Noble recipe')
    lock['php'] = {'mode': 'shared-noble'}
    upstream_builder_repo = policy.get('upstream_builder_repository', 'paketo-buildpacks/ubuntu-noble-builder')
    lock['upstream_builder'] = {
        'repository': upstream_builder_repo,
        'version': stable_release(upstream_builder_repo).removeprefix('v'),
    }
    lock['lifecycle'] = {'version': stable_release('buildpacks/lifecycle').removeprefix('v')}
    # Pin the lifecycle image digest too; builder create receives this fixed image through its cache.
    lock['lifecycle']['image'] = pin_image('docker.io/buildpacksio/lifecycle:' + lock['lifecycle']['version'])
    # The official latest stable candidate must satisfy the explicit compatibility
    # range, both native engine/Pod checks and the strict image vulnerability gate.
    lock['buildkit'] = resolve_buildkit(policy)
    lock['buildkit']['kind_image'] = pin_image(policy['buildkit']['kind_image'])
    lock['go_version'] = request_json('https://go.dev/dl/?mode=json')[0]['version'].removeprefix('go')
    if not re.fullmatch(r'\d+\.\d+\.\d+', lock['go_version']):
        raise ValueError('latest Go toolchain is not stable')
    lock['go_image'] = pin_image('docker.io/library/golang:' + lock['go_version'])
    pnpm = request_json('https://registry.npmjs.org/pnpm/latest-' + str(policy['pnpm_major']))
    integrity = pnpm['dist']['integrity']
    if not integrity.startswith('sha512-'):
        raise ValueError('pnpm distribution must have a verified SHA512 integrity')
    lock['pnpm'] = {'version': latest_stable([pnpm['version']]), 'uri': pnpm['dist']['tarball'],
                    'checksum': 'sha512:' + base64.b64decode(integrity.split('-', 1)[1], validate=True).hex(),
                    'latest_available': request_json('https://registry.npmjs.org/pnpm/latest')['version']}
    Path(args.output).parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='runtime-inputs-',dir=Path(args.output).parent) as runtime_work:
        lock['runtime_inputs']=runtime_roles.capture(lock['buildpacks'],Path(runtime_work),sources=lock['sources'])
    runtime_vendor.validate_selection(lock['buildpacks'],lock['pnpm'],lock['sources'],lock['runtime_inputs'])
    noble_repair_inputs=resolve_noble_repair(lock['buildpacks'],lock['runtime_inputs'])
    if noble_repair_inputs is not None:lock['noble_repair']=noble_repair_inputs
    for name, tool in policy['tools'].items():
        module, _ = tool_module(tool)
        version = request_json('https://proxy.golang.org/' + module + '/@latest')['Version']
        lock['tools'][name] = {**tool, 'version': latest_stable([version])}
    # Use the official public latest link directly. Other GitHub API requests
    # retain their existing authentication and fail without anonymous retries.
    scanner_version = public_scanner_release().removeprefix('v')
    lock['scanner'] = pin_image('docker.io/aquasec/trivy:' + scanner_version)
    lock['scanner_release_source'] = {'url': 'https://github.com/aquasecurity/trivy/releases/latest', 'version': scanner_version}
    lock['preparer_sha256'] = preparer_hashes()
    lock['snapshot'] = snapshot_id(lock)
    write_json(args.output, lock)


def with_noble_php(recipe, pins):
    """Integrate the locked PHP composite into older Goodrain Noble recipes.

    pack packages the composite's exact leaf closure. Keep each existing order
    group intact, so PHP detection cannot become a requirement of other stacks.
    """
    pin = pins.get('php')
    if not isinstance(pin, dict) or not pin.get('image') or not pin.get('version'):
        raise ValueError('Noble PHP requires its locked composite image and version')
    result = copy.deepcopy(recipe)
    identity = 'paketo-buildpacks/php'
    packs = [row for row in result['buildpacks'] if row.get('id') == identity or row.get('uri', '').split('/')[-1].split(':')[0] == 'php']
    groups = [group for group in result['order'] if any(row.get('id') == identity for row in group['group'])]
    if len(packs) > 1 or len(groups) > 1 or (groups and any(row.get('id') != identity and not row.get('optional') for row in groups[0]['group'])):
        raise ValueError('Noble PHP requires one independent primary order')
    if not packs:
        result['buildpacks'].append({'id': identity, 'version': pin['version'], 'uri': 'docker://' + pin['image']})
    fallback = next((index for index, group in enumerate(result['order'])
                     if any(row.get('id') == 'paketo-buildpacks/procfile' for row in group['group'])
                     and all(row.get('optional') or row.get('id') == 'paketo-buildpacks/procfile' for row in group['group'])), len(result['order']))
    if not groups:
        apt = next((copy.deepcopy(row) for group in result['order'] for row in group['group']
                    if row.get('id') == 'paketo-buildpacks/apt' and row.get('optional')), None)
        result['order'].insert(fallback, {'group': ([apt] if apt else []) + [{'id': identity, 'version': pin['version']}]})
    elif result['order'].index(groups[0]) > fallback:
        result['order'].remove(groups[0])
        result['order'].insert(fallback, groups[0])
    return result


def shared_noble_php(lock):
    return lock.get('php') == {'mode': 'shared-noble'}


def verify_shared_php_images(lock, manifest):
    if shared_noble_php(lock):
        for alias, role in (('php_builder', 'builder'), ('php_run', 'run')):
            if (manifest['images'].get(alias) != manifest['images'].get(role)
                    or manifest['image_architectures'].get(alias) != manifest['image_architectures'].get(role)):
                raise ValueError('shared Noble PHP roles must alias the exact Builder/Run pair')


def declared_builder_defaults(roots, manifest):
    """Read only defaults from runtime providers reachable in the actual Builder order."""
    import inventory
    composites = {'java': 'paketo-buildpacks/java', 'nodejs': 'paketo-buildpacks/nodejs',
                  'python': 'paketo-buildpacks/python', 'golang': 'paketo-buildpacks/go',
                  'dotnet': 'paketo-buildpacks/dotnet-core', 'php': 'paketo-buildpacks/php'}
    ids = {'java': {'jdk', 'jre'}, 'nodejs': {'node', 'nodejs'}, 'python': {'python', 'cpython'},
           'golang': {'go', 'golang'}, 'dotnet': {'dotnet-runtime', 'dotnet-core-runtime', 'aspnetcore', 'dotnet-aspnetcore-runtime', 'dotnet-core-aspnet-runtime'}, 'php': {'php', 'php-dist'}}
    result = {language: {} for language in manifest['languages']}
    for key, supplied in sorted(roots.items()):
        php = str(key).endswith('-php'); arch = str(key)[:-4] if php else str(key); root = Path(supplied)
        packs = {}
        for path in sorted(root.rglob('buildpack.toml')):
            document = inventory._load_toml(path, root); item = document['buildpack']; identity = (item['id'], item['version'])
            if identity in packs and packs[identity] != document: raise ValueError('conflicting declared default metadata')
            packs[identity] = document
        order = next((path for path in (root / 'cnb/order.toml', root / 'order.toml') if path.is_file()), None)
        reachable = inventory._descendants(inventory._groups(inventory._load_toml(order, root)), packs) if order else set(packs)
        for language in (['php'] if php else [name for name in result if name != 'php' or not any(str(key).endswith('-php') for key in roots)]):
            if arch not in manifest['language_architectures'].get(language, []): continue
            candidates = [identity for identity in reachable if identity[0] == composites[language]]
            if len(candidates) > 1: raise ValueError(language + ': ambiguous declared default provider')
            relevant = inventory._descendants(candidates, packs) if candidates else reachable
            values = set()
            for identity in relevant:
                metadata = packs[identity].get('metadata', {}); declarations = metadata.get('default-versions', {})
                artifacts = [row for row in manifest['artifacts'] if row['buildpack'] == '@'.join(identity)
                             and row['id'] in ids[language] and arch in row['architectures']]
                for artifact in artifacts:
                    declared = [str(declarations[artifact['id']])] if declarations.get(artifact['id']) else []
                    if language == 'java':
                        declared += [str(row['default']) for row in metadata.get('configurations', [])
                                     if row.get('name') == 'BP_JVM_VERSION' and row.get('default')]
                    if any(inventory._default_matches(artifact['version'], value) for value in declared):
                        value = inventory._version(artifact['version'], language)
                        if value in {entry['version'] for entry in manifest['languages'][language]}: values.add(value)
            result[language][arch] = sorted(values, key=numeric)
    return result


def apply_defaults(languages, defaults, *, declared=None, architectures=None, changes=None, eligible=None):
    result = copy.deepcopy(languages)
    for language, preferred in defaults.items():
        entries = result.get(language, [])
        matches = [e['version'] for e in entries if (e['version'].split('.')[0] == preferred.split('.')[0]
                   if language == 'nodejs' else e['version'] == preferred)]
        if matches:
            chosen = max(matches, key=numeric)
        else:
            scope = (architectures or {}).get(language, [])
            observed = (declared or {}).get(language, {})
            if not scope or set(observed) != set(scope) or any(len(observed[arch]) != 1 for arch in scope):
                raise ValueError(f'{language}: previous default {preferred} is unavailable; a unique actual Builder-declared default is required on every supported architecture')
            candidates = {observed[arch][0] for arch in scope}
            if len(candidates) != 1 or not candidates.issubset({entry['version'] for entry in entries}):
                raise ValueError(f'{language}: current declared default conflicts across supported architectures')
            chosen = candidates.pop()
            if changes is not None:
                changes.append({'language': language, 'previous': preferred, 'selected': chosen,
                                'reason': 'previous_default_missing_from_actual_builder', 'source': 'actual_builder_declared_default',
                                'supported_architectures': list(scope)})
        allowed_defaults = (eligible or {}).get(language)
        if allowed_defaults is not None and chosen not in allowed_defaults:
            raise ValueError(f'{language}: actual declared default {chosen} is not eligible under the reviewed lifecycle policy')
        for entry in entries:
            entry['default'] = entry['version'] == chosen
    return result


def toml_text(data):
    lines = []
    def value(item):
        if isinstance(item, bool):
            return str(item).lower()
        if isinstance(item, (str, int, float)):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, list):
            return '[' + ', '.join(value(v) for v in item) + ']'
        raise ValueError('unsupported TOML scalar')
    def emit(table, path=()):
        for key, item in table.items():
            if not isinstance(item, dict) and not (isinstance(item, list) and item and isinstance(item[0], dict)):
                lines.append(f'{json.dumps(key)} = {value(item)}')
        for key, item in table.items():
            current = (*path, key)
            name = '.'.join(json.dumps(k) for k in current)
            if isinstance(item, dict):
                lines.extend(['', f'[{name}]'])
                emit(item, current)
            elif isinstance(item, list) and item and isinstance(item[0], dict):
                for row in item:
                    lines.extend(['', f'[[{name}]]'])
                    emit(row, current)
    emit(data)
    return '\n'.join(lines) + '\n'


def rewrite_node(recipe, package, pins, version):
    recipe, package = copy.deepcopy(recipe), copy.deepcopy(package)
    recipe['buildpack']['version'] = version
    package['buildpack']['uri'] = '.'
    for order in recipe.get('order', []):
        for entry in order['group']:
            name = entry['id'].split('/')[-1]
            if name not in pins:
                raise ValueError(f'node order dependency is not locked: {entry["id"]}')
            entry['version'] = pins[name]['version']
    for entry in package['dependencies']:
        name = entry['uri'].split('/')[-1].split(':')[0]
        if name not in pins:
            raise ValueError(f'node package dependency is not locked: {name}')
        entry['uri'] = 'docker://' + pins[name]['image']
    return recipe, package


def metadata_member_path(member):
    # crane export preserves image-root /cnb/... paths from real Paketo layers.
    # Treat that root as a coordinate inside our private destination, never as
    # a host filesystem path. Validate traversal before removing the root.
    path = PurePosixPath(member.name)
    if '..' in path.parts:
        raise ValueError('unsafe path in image archive')
    path = PurePosixPath(str(path).lstrip('/'))
    if not (str(path).startswith('cnb/buildpacks/') and path.name == 'buildpack.toml'
            or str(path) in ('cnb/order.toml', 'cnb/lifecycle/lifecycle.toml')):
        return None
    # Backslashes are literal POSIX filename characters (for example systemd
    # unit names). Only selected metadata paths need our stricter path policy.
    if '\\' in member.name:
        raise ValueError('unsafe path in image archive')
    if member.issym() or member.islnk():
        raise ValueError('buildpack metadata must not be a link')
    if not member.isfile():
        return None
    if member.size > 16 * 1024 * 1024:
        raise ValueError('buildpack metadata is too large')
    return path


def extract_metadata(archive, destination):
    destination = Path(destination).resolve()
    with tarfile.open(archive, 'r:*') as stream:
        for member in stream:
            path = metadata_member_path(member)
            if path is None:
                continue
            target = destination / path
            for existing in (target, *target.parents):
                if existing == destination:
                    break
                if existing.is_symlink():
                    raise ValueError('unsafe metadata destination link')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(stream.extractfile(member).read())


def ensure_source(source, destination):
    if not destination.exists():
        run(['git', 'init', destination])
        run(['git', 'remote', 'add', 'origin', 'https://github.com/' + source['repository'] + '.git'], cwd=destination)
    run(['git', 'fetch', '--depth=1', 'origin', source['commit']], cwd=destination)
    run(['git', 'checkout', '--detach', source['commit']], cwd=destination)
    if run(['git', 'rev-parse', 'HEAD'], cwd=destination) != source['commit']:
        raise ValueError('source commit differs from lock')


def copy_image(source, target, required_architectures=('amd64', 'arm64')):
    if not isinstance(source, str) or '@' not in source or not DIGEST.fullmatch(source.rsplit('@', 1)[-1]):
        raise ValueError('image copy requires the immutable source digest')
    try:
        existing = run(['crane', 'digest', target])
    except subprocess.CalledProcessError as error:
        if not any(marker in error.stderr for marker in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN', '404')):
            raise
        run(['crane', 'copy', source, target])
    else:
        if existing != source.split('@')[-1]:
            raise ValueError(f'refusing to overwrite image {target}')
    copied = pin_image(target, required_architectures=required_architectures)
    if copied.rsplit('@', 1)[-1] != source.rsplit('@', 1)[-1]:
        raise ValueError('copied image digest differs from the verified source digest')
    return copied


def require_public_candidates(images):
    """Enforce the public transport used by isolated native acceptance jobs."""
    with tempfile.TemporaryDirectory(prefix='cnb-public-read-') as directory:
        auth = Path(directory) / 'config.json'
        auth.write_text('{"auths":{}}\n')
        environment = dict(os.environ, DOCKER_CONFIG=directory, REGISTRY_AUTH_FILE=str(auth))
        for role, image in images.items():
            if not isinstance(image, str) or '@' not in image or not DIGEST.fullmatch(image.rsplit('@', 1)[-1]):
                raise ValueError('public candidate inspection requires immutable image references')
            try:
                run(['crane', 'manifest', image], env=environment)
            except subprocess.CalledProcessError as error:
                raise ValueError(role + ' candidate must be anonymously readable; this preparation supports public candidate registries') from error


def _package_source_file(source, path):
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError('unsafe or missing buildpack package source') from None
    if not resolved.is_relative_to(source):
        raise ValueError('buildpack package source is outside its private root')
    for entry in (path, *path.parents):
        if entry == source:
            break
        if entry.is_symlink() and Path(os.readlink(entry)).is_absolute():
            raise ValueError('buildpack package links must be relative')
    return resolved


def package_buildpack(source, target, version, *, expected_id, allowed_dependencies=()):
    source = Path(source).resolve(strict=True)
    for name in ('buildpack.toml', 'package.toml'):
        path = source / name
        if path.is_symlink() or not _package_source_file(source, path).is_file():
            raise ValueError('buildpack package metadata must be regular files, not links')
    recipe = tomllib.loads((source / 'buildpack.toml').read_text())
    if not isinstance(recipe.get('buildpack'), dict) or recipe['buildpack'].get('id') != expected_id:
        raise ValueError('buildpack identity differs from its locked provider')
    recipe['buildpack']['version'] = version
    config = tomllib.loads((source / 'package.toml').read_text())
    dependencies = config.get('dependencies', [])
    if expected_id in ('goodrain/pnpm-install', 'goodrain/pnpm-start') and dependencies:
        raise ValueError('PNPM leaf packages must not declare dependencies')
    if (not isinstance(dependencies, list) or any(not isinstance(item, dict)
            or not isinstance(item.get('uri'), str) or not item['uri'].startswith('docker://')
            or not IMAGE.fullmatch(item['uri'].removeprefix('docker://')) for item in dependencies)):
        raise ValueError('buildpack dependencies must be pinned Docker image references')
    uris = [item['uri'] for item in dependencies]
    if len(uris) != len(set(allowed_dependencies)) or set(uris) != set(allowed_dependencies):
        raise ValueError('buildpack package differs from its locked dependencies')
    patterns = recipe.get('metadata', {}).get('include-files', ['buildpack.toml'])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) or not pattern
            or PurePosixPath(pattern).is_absolute() or '..' in PurePosixPath(pattern).parts
            or '\\' in pattern for pattern in patterns):
        raise ValueError('include-files patterns must be safe relative paths')
    # pack does not run the jam pre-package hook. Build leaf executables first,
    # then package only the fork's declared release files (never .git/fixtures).
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp).resolve()
        for pattern in patterns:
            for path in source.glob(pattern):
                resolved = _package_source_file(source, path)
                relative = path.relative_to(source)
                if resolved.is_dir():
                    raise ValueError('include-files directories require an explicit file glob')
                if not resolved.is_file():
                    raise ValueError('include-files must select regular files or relative file links')
                output = staging / relative
                if not output.resolve().is_relative_to(staging):
                    raise ValueError('unsafe buildpack package output outside its private root')
                output.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink():
                    link = os.readlink(path)
                    if not (output.parent / link).resolve().is_relative_to(staging):
                        raise ValueError('buildpack package link escapes its staging root')
                    output.symlink_to(link)
                else:
                    shutil.copy2(path, output)
        for path in staging.rglob('*'):
            if path.is_symlink():
                _package_source_file(staging, path)
        (staging / 'buildpack.toml').write_text(toml_text(recipe))
        config['buildpack']['uri'] = '.'
        (staging / 'package.toml').write_text(toml_text(config))
        require_new_image(target)
        run(['pack', 'buildpack', 'package', target, '--config', str(staging / 'package.toml'), '--publish'], cwd=staging)
    return pin_image(target)


def require_new_image(target):
    try:
        run(['crane', 'digest', target])
    except subprocess.CalledProcessError as error:
        if any(marker in error.stderr for marker in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN', '404')):
            return
        raise
    raise ValueError('candidate image tag already exists; use a new build-id: ' + target)


def archive_images(images, output):
    # Preserve Docker manifest lists as well as OCI indexes verbatim. Skopeo's
    # OCI destination converts Docker lists and conflicts with preserve-digests.
    if not isinstance(images, dict) or not images:
        raise ValueError('image archive requires nonempty digest-pinned inputs')
    for image in images.values():
        if not isinstance(image, str) or image.count('@') != 1 or not DIGEST.fullmatch(image.rsplit('@', 1)[1]):
            raise ValueError('image archive input must be pinned by SHA256 digest')
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise ValueError('image archive output must be fresh')
    # Normalize the host's standard temporary-directory alias, while refusing
    # an existing output or a link at the destination itself.
    destination = output.parent.resolve() / output.name
    architectures = {name: image_architectures(image) for name, image in images.items()}
    registry_environment = {'DOCKER_CONFIG': os.environ['DOCKER_CONFIG']} if os.environ.get('DOCKER_CONFIG') else None
    oci_archive.archive(images, architectures, destination, registry_environment=registry_environment)


def prepare_pnpm_source(source, locked_source, pnpm, runtime_inputs=None):
    if runtime_inputs is None:runtime_vendor.stage_pnpm(source, locked_source, pnpm)
    else:runtime_vendor.stage_pnpm_current(source,locked_source,pnpm,expected_source=runtime_inputs['pnpm_source'])
    configure_pnpm_metadata(source, pnpm)


def _locked_pnpm_dependency(pnpm):
    if not isinstance(pnpm, dict) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', str(pnpm.get('version', ''))):
        raise ValueError('PNPM lock requires an exact stable version')
    expected_uri = 'https://registry.npmjs.org/pnpm/-/pnpm-' + pnpm['version'] + '.tgz'
    if pnpm.get('uri') != expected_uri or not re.fullmatch(r'sha512:[0-9a-f]{128}', str(pnpm.get('checksum', ''))):
        raise ValueError('PNPM lock requires its official npm tarball and SHA512 integrity')
    return {'id': 'pnpm', 'version': pnpm['version'], 'uri': expected_uri, 'checksum': pnpm['checksum'],
            'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}]}


def configure_pnpm_metadata(source, pnpm):
    """Set the fork's declared dependency contract; never rewrite Go source."""
    dependency = _locked_pnpm_dependency(pnpm)
    path = Path(source) / 'buildpack.toml'
    document = tomllib.loads(path.read_text())
    metadata = document.get('metadata')
    defaults = metadata.get('default-versions') if isinstance(metadata, dict) else None
    dependencies = metadata.get('dependencies') if isinstance(metadata, dict) else None
    if (not isinstance(document.get('buildpack'), dict) or document['buildpack'].get('id') != 'goodrain/pnpm-install'
            or not isinstance(defaults, dict) or not isinstance(defaults.get('pnpm'), str) or not defaults['pnpm']
            or not isinstance(dependencies, list) or any(not isinstance(item, dict) for item in dependencies)):
        raise ValueError('PNPM fork must implement default-versions/dependencies metadata before release preparation')
    matches = [index for index, item in enumerate(dependencies) if item.get('id') == 'pnpm']
    if len(matches) != 1:
        raise ValueError('PNPM fork must declare exactly one PNPM metadata dependency')
    defaults['pnpm'] = dependency['version']
    dependencies[matches[0]] = dependency
    path.write_text(toml_text(document))


def validate_pnpm_inventory(manifest, pnpm):
    """Require finished Builder metadata to contain the locked real artifact."""
    import inventory
    expected = _locked_pnpm_dependency(pnpm)
    artifacts = [item for item in manifest.get('artifacts', []) if isinstance(item, dict) and item.get('id') == 'pnpm']
    if len(artifacts) != 1:
        raise ValueError('completed Builder inventory must contain exactly one PNPM dependency')
    actual = artifacts[0]
    if any(actual.get(key) != expected[key] for key in ('version', 'uri', 'checksum')):
        raise ValueError('completed PNPM dependency version, URI or checksum differs from the lock')
    if (not isinstance(actual.get('architectures'), list) or sorted(actual['architectures']) != ['amd64', 'arm64']
            or actual.get('path') != urllib.parse.urlsplit(expected['uri']).path.lstrip('/')):
        raise ValueError('completed PNPM dependency must cover both architectures at its declared URI path')
    provider, separator, version = str(actual.get('buildpack', '')).rpartition('@')
    if separator != '@' or provider != 'goodrain/pnpm-install' or not version:
        raise ValueError('completed PNPM dependency has an unexpected buildpack provider')
    architectures = {row.get('arch') for row in manifest.get('buildpacks', [])
                     if row.get('id') == provider and row.get('version') == version}
    if architectures != {'amd64', 'arm64'}:
        raise ValueError('completed PNPM provider metadata is absent on an expected architecture')
    if inventory._checksums(actual).get('sha512') != expected['checksum'].split(':', 1)[1]:
        raise ValueError('completed PNPM integrity differs from the lock')


def load_candidate_lock(path, release=None, repo=None):
    """Fail stale retries before starting any credential-bearing native jobs."""
    lock = json.loads(Path(path).read_text())
    expected = lock.pop('snapshot')
    if expected != snapshot_id(lock):
        raise ValueError('lock snapshot checksum does not match')
    lock['snapshot'] = expected
    if (lock.get('schema_version') != 1 or not RELEASE.fullmatch(lock.get('release', ''))
            or (release is not None and lock['release'] != release)):
        raise ValueError('dependency lock does not match the requested release')
    if not re.fullmatch(r'\d+\.\d+\.\d+', lock.get('go_version', '')):
        raise ValueError('dependency lock must select a stable Go toolchain')
    root = Path(repo) if repo is not None else HERE.parent.parent
    directory = root / 'hack/cnb-release'
    if lock.get('policy') != json.loads((directory / 'policy.json').read_text()):
        raise ValueError('preparation policy changed; explicitly refresh the dependency lock')
    verify_preparers(lock.get('preparer_sha256'), directory)
    buildkit_proof.verify_sources(lock.get('worker_sha256'), root)
    if lock.get('noble_repair') != resolve_noble_repair(lock['buildpacks'], lock.get('runtime_inputs')):
        raise ValueError('Noble repair recipe changed; explicitly refresh the dependency lock')
    if not shared_noble_php(lock) and lock.get('php', {}).get('repair') != resolve_php_repair(lock['php']['builder']):
        raise ValueError('PHP repair recipe changed; explicitly refresh the dependency lock')
    return lock


def build(args):
    import inventory
    lock = json.loads(Path(args.lock).read_text())
    expected = lock.pop('snapshot')
    if expected != snapshot_id(lock):
        raise ValueError('lock snapshot checksum does not match')
    lock['snapshot'] = expected
    verify_preparers(lock.get('preparer_sha256'))
    buildkit_proof.verify_sources(lock.get('worker_sha256'), HERE.parent.parent)
    runtime_vendor.validate_selection(lock['buildpacks'],lock['pnpm'],lock['sources'],lock.get('runtime_inputs'))
    work = Path(args.work_dir).resolve()
    if work.exists() and any(work.iterdir()):
        raise ValueError('work-dir must be empty; do not reuse rewritten source or exported metadata')
    work.mkdir(parents=True, exist_ok=True)
    build_id = args.build_id
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,40}', build_id):
        raise ValueError('build-id must be a unique safe identifier')
    registry, tag = lock['registry'], lock['release'].removeprefix('v').removesuffix('-release') + '-cnb.' + expected + '.' + build_id
    shared_php = shared_noble_php(lock)
    php_image, php_record = (None, None) if shared_php else select_php_builder(lock, getattr(args, 'php_builder_result', None), registry + '/builder-jammy-full:' + tag)
    buildkit_image, buildkit_metadata = create_buildkit_image(lock, getattr(args, 'buildkit_results_dir', None),
                                                           registry + '/buildkit:' + tag, build_id)
    pins, noble_record = create_noble_buildpacks(lock, getattr(args, 'noble_results_dir', None), tag, build_id)
    for name, source in lock['sources'].items():
        ensure_source(source, work / name)
    for name in ('pnpm-install', 'pnpm-start'):
        source = work / name
        version = tomllib.loads((source / 'buildpack.toml').read_text())['buildpack']['version'].split('-')[0] + '-rainbond.' + expected
        if name == 'pnpm-install':
            prepare_pnpm_source(source,lock['sources'][name],lock['pnpm'],lock.get('runtime_inputs'))
        # External fork tests/scripts run in a short-lived unprivileged container.
        # Do not expose the host process environment, Docker socket, GitHub write
        # token, registry auth or later TOS credentials to source code.
        cache = work / (name + '-go-cache')
        cache.mkdir()
        container = ['docker', 'run', '--rm', '--user', f'{os.getuid()}:{os.getgid()}',
                     '--cap-drop=ALL', '--security-opt=no-new-privileges',
                     '--read-only', '--tmpfs', '/tmp:rw,exec,nosuid', '-v', str(source) + ':/workspace',
                     '-v', str(cache) + ':/go', '-w', '/workspace', '-e', 'GOCACHE=/go/cache',
                     '-e', 'HOME=/tmp/cnb-home', '-e', 'GOFLAGS=-mod=readonly', '-e', 'GOTOOLCHAIN=local', lock['go_image']]
        # The fork's own unit.sh selects Unit; its integration suite otherwise
        # inspects an implicit default Builder and pulls unpinned test fixtures.
        run([*container, 'go', 'test', './...', '-run', 'Unit|Runtime'])
        run([*container, 'go', 'build', './...'])
        run([*container, 'go', 'vet', './...'])
        checker = lock['tools']['govulncheck']
        run([*container, 'go', 'run', checker['module'] + '@' + checker['version'], './...'])
        # Keep a report of newer Go modules; do not rewrite fork source/go.sum behind the pinned commit.
        (work / (name + '-modules.json')).write_text(run([*container, 'go', 'list', '-m', '-u', '-json', 'all']))
        run([*container, 'bash', 'scripts/build.sh', '--target', 'linux/amd64', '--target', 'linux/arm64'])
        target = registry + '/' + name + ':' + tag
        pins[name] = {'version': version, 'image': package_buildpack(source, target, version, expected_id='goodrain/' + name)}
    node = work / 'nodejs'
    version = tomllib.loads((node / 'buildpack.toml').read_text())['buildpack']['version'].split('-')[0] + '-rainbond.' + expected
    recipe, package = rewrite_node(tomllib.loads((node / 'buildpack.toml').read_text()), tomllib.loads((node / 'package.toml').read_text()), pins, version)
    (node / 'buildpack.toml').write_text(toml_text(recipe))
    (node / 'package.toml').write_text(toml_text(package))
    node_image = package_buildpack(node, registry + '/nodejs:' + tag, version, expected_id='paketo-buildpacks/nodejs',
                                   allowed_dependencies=[item['uri'] for item in package['dependencies']])
    images = {'run': copy_image(lock['base']['run'], registry + '/ubuntu-noble-run:' + tag)}
    if not shared_php:
        images.update({'php_run': copy_image(lock['php']['run'], registry + '/run-jammy-full:' + tag, required_architectures=lock['php']['architectures']),
                       'php_builder': php_image if php_image is not None else copy_image(lock['php']['builder'], registry + '/builder-jammy-full:' + tag + '-unlabeled', required_architectures=lock['php']['architectures'])})
    images['buildkit'] = buildkit_image
    builder = work / 'builder' / 'builders/builder/builder.toml'
    config = tomllib.loads(builder.read_text())
    if shared_php:
        config = with_noble_php(config, pins)
    config['build']['image'] = lock['base']['build']
    config['run']['images'] = [{'image': images['run']}]
    config.pop('stack', None)
    for entry in config['buildpacks']:
        name = entry['uri'].split('/')[-1].split(':')[0]
        pin = {'version': version, 'image': node_image} if name == 'nodejs' else pins[name]
        entry['uri'], entry['version'] = 'docker://' + pin['image'], pin['version']
    for order in config['order']:
        for entry in order['group']:
            name = entry['id'].split('/')[-1]
            entry['version'] = version if name == 'nodejs' else pins[name]['version']
    target = registry + '/ubuntu-noble-builder:' + tag + '-unlabeled'
    images['builder'] = create_builder_images(config, builder, target, lock['lifecycle']['image'])
    if shared_php:
        images.update({'php_builder': images['builder'], 'php_run': images['run']})
    actual_image_architectures = {name: image_architectures(image) for name, image in images.items()}
    roots = {}
    for arch in ('amd64', 'arm64'):
        for kind in (('builder',) if shared_php else ('builder', 'php_builder')):
            if arch not in actual_image_architectures[kind]:
                continue
            key = arch if kind == 'builder' else arch + '-php'
            root = work / 'metadata' / key
            archive = work / (key + '-rootfs.tar')
            run(['crane', 'export', '--platform', 'linux/' + arch, images[kind], archive])
            verify_lifecycle_architecture(archive, arch)
            verify_lifecycle_api(images[kind], arch, lock['policy']['platform_api'])
            extract_metadata(archive, root)
            archive.unlink()
            roots[key] = root
    manifest = inventory.inspect_roots(roots)
    # Composite upstream releases can lag a leaf release. Check every embedded
    # buildpack too and report drift; do not silently substitute a leaf that the
    # composite's exact order never references.
    manifest['buildpack_updates'] = []
    checked = {}
    for pack in manifest['buildpacks']:
        if not pack['id'].startswith('paketo-buildpacks/'):
            continue
        latest = checked.setdefault(pack['id'], None)
        if latest is None:
            latest = stable_release(pack['id']).removeprefix('v')
            checked[pack['id']] = latest
        if pack['version'] != latest:
            row = {'id': pack['id'], 'selected': pack['version'], 'latest': latest}
            if row not in manifest['buildpack_updates']:
                manifest['buildpack_updates'].append(row)
    pnpm = lock['pnpm']
    validate_pnpm_inventory(manifest, pnpm)
    manifest.update({'schema_version': 1, 'release': lock['release'], 'snapshot': expected, 'sources': lock['sources'],
                     'worker_sha256': copy.deepcopy(lock['worker_sha256']),
                     'images': images, 'image_architectures': actual_image_architectures, 'lock_sha256': sha256(args.lock), 'tools': lock['tools'],
                     'package_managers': {'pnpm': pnpm},
                     'buildkit': buildkit_metadata,
                     'offline_requirements': ['Private npm registry for application dependencies and requested pnpm overrides',
                                              'Private Maven/Gradle, pip, Go and NuGet sources for application dependencies'],
                     'dependency_mirror': lock['public_base'] + '/releases/' + expected + '/dependencies'})
    missing = any(not any((entry['version'].split('.')[0] == preferred.split('.')[0] if language == 'nodejs' else entry['version'] == preferred)
                          for entry in manifest['languages'].get(language, [])) for language, preferred in lock['policy']['defaults'].items())
    changes = []
    declared = declared_builder_defaults(roots, manifest) if missing else None
    manifest['languages'] = apply_defaults(manifest['languages'], lock['policy']['defaults'], declared=declared,
                                           architectures=manifest['language_architectures'], changes=changes, eligible=lock['policy'].get('default_eligibility'))
    if changes:
        manifest['default_updates'] = changes
    if php_record is not None:
        manifest['php_repair'] = php_record
    if noble_record is not None:
        manifest['noble_repair'] = noble_record
    label_builder_images(manifest, roots, work / 'capabilities', lock=lock)
    require_public_candidates(images)
    if getattr(args, 'images_only', False):
        write_json(args.output, manifest)
        return
    resources = work / 'resources'
    inventory.download_artifacts(manifest, resources)
    manifest['packages'] = []
    packages = work / 'packages'
    packages.mkdir(exist_ok=True)
    for arch, kind in [('amd64', 'dependencies'), ('arm64', 'dependencies'), ('all', 'images')]:
        name = f'cnb-{"packages" if kind == "dependencies" else "images"}-{arch}.tar.gz'
        path = packages / name
        if kind == 'dependencies':
            inventory.bundle_artifacts(manifest, resources, path, arch)
        else:
            archive_images(images, path)
        digest = sha256(path)
        manifest['packages'].append({'name': name, 'architecture': arch, 'kind': kind, 'sha256': digest,
                                     'size': path.stat().st_size,
                                     'url': lock['public_base'] + '/releases/' + expected + '/packages/' + digest + '/' + name})
    write_json(args.output, manifest)


def _legacy_console_files(manifest, root):
    """Historical Console constant check for pre-PR-#2262 manifests only."""
    path = Path(root) / 'console/utils/cnb_build.py'
    source = path.read_text()
    for constant, key in [('DEFAULT_CNB_BUILDER_IMAGE', 'builder'), ('DEFAULT_PHP_CNB_BUILDER_IMAGE', 'php_builder')]:
        source, count = re.subn(r'^' + constant + r' = [^\n]+$', constant + ' = ' + json.dumps(manifest['images'][key]), source, flags=re.MULTILINE)
        if count != 1:
            raise ValueError('console source layout changed: ' + constant)
    return {str(path.relative_to(root)): source}


def console_files(manifest, root):
    """Console PR #2262 removed DEFAULT_*CNB_BUILDER_IMAGE; never reintroduce them."""
    return {}


def _verify_catalog_files(root, hashes, label):
    root = Path(root)
    for relative, expected in hashes.items():
        path = root / relative
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents):
            raise ValueError(label + ' catalog contains a linked source: ' + relative)
        if not path.is_file() or sha256(path) != expected:
            raise ValueError(label + ' catalog changed after CNB preparation: ' + relative)


def verify_generated_catalogs(manifest, repo, console=None):
    """Require the complete generated-file contract and its candidate-derived bytes."""
    import platform_sync
    generated = {path: hashlib.sha256(content.encode()).hexdigest()
                 for path, content in platform_sync.generate_files(manifest).items()}
    if manifest.get('generated_files') != generated:
        raise ValueError('platform catalog receipt differs from the generated candidate contract')
    _verify_catalog_files(repo, generated, 'platform')
    if console is None:
        return
    recorded = manifest.get('console_generated_files')
    legacy_required = {'console/utils/cnb_build.py'}
    metadata_paths = set(console_os_metadata.FILES)
    allowed_sets = (set(), metadata_paths, legacy_required, legacy_required | metadata_paths)
    if (not isinstance(recorded, dict) or set(recorded) not in allowed_sets
            or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value) for value in recorded.values())):
        raise ValueError('console catalog receipt must bind optional Console OS metadata or historical defaults')
    _verify_catalog_files(console, recorded, 'console')
    if 'console/utils/cnb_build.py' in recorded:
        for relative, content in _legacy_console_files(manifest, Path(console)).items():
            if recorded[relative] != hashlib.sha256(content.encode()).hexdigest():
                raise ValueError('console image defaults differ from the generated candidate catalog')


def finalize(args):
    import platform_sync
    manifest = json.loads(Path(args.manifest).read_text())
    metadata_hashes = {}
    if getattr(args, 'console_os_metadata', None):
        if not args.console:
            raise ValueError('Console metadata receipt requires the Console source checkout')
        metadata_hashes = console_os_metadata.verified_hashes(
            args.console, json.loads(Path(args.console_os_metadata).read_text()))
    if args.console:
        files = console_files(manifest, Path(args.console))
        for path, content in files.items():
            (Path(args.console) / path).write_text(content)
        manifest['console_generated_files'] = {path: hashlib.sha256(content.encode()).hexdigest() for path, content in files.items()}
        manifest['console_generated_files'].update(metadata_hashes)
    platform_sync.apply_manifest(manifest, args.repo)
    generated = platform_sync.generate_files(manifest)
    manifest['generated_files'] = {path: sha256(Path(args.repo) / path) for path in generated}
    write_json(args.manifest, manifest)
    Path(str(args.manifest) + '.sha256').write_text(sha256(args.manifest) + '  cnb-release.json\n')


def summary(args):
    current = json.loads(Path(args.manifest).read_text())
    previous = json.loads(Path(args.previous).read_text()) if args.previous and Path(args.previous).exists() else {}
    lines = [f"CNB dependency preparation for {current['release']}", '', f"Snapshot: `{current['snapshot']}`", '',
             '| Language | Supported versions | Added | Removed | Default |', '|---|---|---|---|---|']
    for language, entries in current['languages'].items():
        before = {row['version'] for row in previous.get('languages', {}).get(language, [])}
        after = {row['version'] for row in entries}
        default = next(row['version'] for row in entries if row['default'])
        lines.append('| ' + ' | '.join([language, ', '.join(sorted(after, key=numeric)), ', '.join(sorted(after - before, key=numeric)) or '—',
                                      ', '.join(sorted(before - after, key=numeric)) or '—', default]) + ' |')
    lines += ['', f"Nginx buildpack: `{current['nginx_buildpack_version']}`", '',
              'Candidate smoke builds passed for each language only on its supported architectures; unsupported combinations are skipped and not counted as passed.', '',
              'Merge the matching Console source update, run full prerelease E2E on merged commits, then run release. The two publication approvals remain required.', '',
              'Updating the platform changes future builds. Existing application images require a rebuild and deployment to receive runtime security fixes.', '',
              'Offline packages include the CNB environment and declared runtime dependencies. Application npm/Maven/pip/Go/NuGet dependencies still require configured internal sources.']
    lines += ['', 'Language architecture scope from the actual Builder inventory:', '', '| Language | Supported architectures |', '|---|---|']
    for language in sorted(current['languages']):
        arches = current.get('language_architectures', {}).get(language, [])
        lines.append('| ' + language + ' | ' + (', '.join(arches) or 'unverified') + ' |')
    if current.get('buildpack_updates'):
        lines += ['', 'Embedded buildpacks with newer upstream releases (review composite compatibility before replacing):', '',
                  '| Buildpack | Selected | Latest stable |', '|---|---|---|']
        for row in current['buildpack_updates']:
            lines.append(f"| {row['id']} | {row['selected']} | {row['latest']} |")
    if current.get('buildkit'):
        lines += ['', 'BuildKit: `' + current['buildkit']['image'] + '`; selected official stable release: `'
                  + current['buildkit']['latest_available'] + '`. Both native engine/Pod checks and strict vulnerability scanning gate readiness.']
    for row in current.get('default_updates', []):
        lines.append(row['language'] + ': default ' + row['previous'] + ' -> ' + row['selected'] + ' (declared by the actual Builder on every supported architecture)')
    Path(args.output).write_text('\n'.join(lines) + '\n')


# tosutil's documented exit 6 means a command execution error, not absence.
# Its SDK prints StatusCode=404 / StatusCode:404, while CLI versions also print
# Http status [404]. Match labelled protocol fields, never a number in a URL.
def _tos_stat_is_missing(error):
    if error.returncode != 6:
        return False
    def text(value):
        if value is None:
            return ''
        return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else str(value)
    message = text(error.output) + '\n' + text(error.stderr)
    statuses = re.findall(
        r'(?i)(?:^|(?<=[\s{,]))(?:http(?:\s+(?:status(?:\s*code)?|code))?|status(?:\s*code)?)'
        r'\s*(?:[:=\[]\s*|\s+)([1-5][0-9]{2})(?![0-9])', message)
    statuses += re.findall(r'(?im)^\s*HTTP/[0-9](?:\.[0-9])?\s+([1-5][0-9]{2})(?![0-9])', message)
    if not statuses or set(statuses) != {'404'}:
        return False
    codes = re.findall(
        r'(?i)(?<![\w/])["\']?(?:error\s*code|code)["\']?\s*'
        r'(?:[:=]\s*|\[\s*)["\']?([a-z][a-z0-9]+)', message)
    # Both NoSuchBucket and NoSuchKey use HTTP 404. An explicit different
    # service error (including auth errors) must never permit an upload.
    return all(code.lower() in ('nosuchkey', 'notfound') for code in codes)


def upload_verified(source, destination, tosutil):
    options = ['-conf=' + os.environ['TOSUTIL_CONFIG']] if os.environ.get('TOSUTIL_CONFIG') else []
    with tempfile.TemporaryDirectory() as tmp:
        readback = Path(tmp) / 'readback'
        try:
            run([tosutil, 'stat', destination, *options])
        except subprocess.CalledProcessError as error:
            if not _tos_stat_is_missing(error):
                raise
            run([tosutil, 'cp', source, destination, '-vchecksum', *options])
        else:
            run([tosutil, 'cp', destination, readback, '-vchecksum', *options])
            if sha256(source) != sha256(readback):
                raise ValueError('refusing to overwrite immutable object: ' + destination)
            return
        run([tosutil, 'cp', destination, readback, '-vchecksum', *options])
        if sha256(source) != sha256(readback):
            raise ValueError('TOS readback checksum differs: ' + destination)


def publish(args):
    import inventory
    manifest = json.loads(Path(args.manifest).read_text())
    inventory.validate_manifest(manifest, require_complete=True)
    if not getattr(args, 'resources_only', False):
        buildkit_proof.verify_ready(manifest)
    prefix = args.prefix.rstrip('/') + '/releases/' + manifest['snapshot']
    if not re.fullmatch(r'tos://[a-z0-9-]+/[A-Za-z0-9/_-]+', prefix):
        raise ValueError('invalid immutable TOS prefix')
    uploads = []
    for artifact in manifest['artifacts']:
        source = Path(args.work_dir) / 'resources' / artifact['path']
        if sha256(source) != artifact['sha256']:
            raise ValueError('local resource checksum differs')
        uploads.append((source, prefix + '/dependencies/' + artifact['path']))
    for package in manifest['packages']:
        source = Path(args.work_dir) / 'packages' / package['name']
        if sha256(source) != package['sha256']:
            raise ValueError('local package checksum differs')
        uploads.append((source, prefix + '/packages/' + package['sha256'] + '/' + package['name']))
    # Finish all local validation before the first external write.
    if not getattr(args, 'manifest_only', False):
        for source, destination in uploads:
            upload_verified(source, destination, args.tosutil)
    for package in manifest['packages']:
        inventory._uri(package['url'])
        with inventory._safe_open(urllib.request.Request(package['url']), timeout=120) as response:
            if hashlib.file_digest(response, 'sha256').hexdigest() != package['sha256']:
                raise ValueError('public package URL does not match TOS upload')
    # Content-address the readiness record too. Retrying a build keeps the same
    # dependency lock but can produce a different image digest; never replace an
    # already reviewed candidate's record.
    if not getattr(args, 'resources_only', False):
        upload_verified(Path(args.manifest), prefix + '/manifests/' + sha256(args.manifest) + '/cnb-release.json', args.tosutil)


def verify_prepared(manifest, repo, release, console=None, delivery="offline"):
    import inventory
    import platform_sync
    if manifest.get('schema_version') != 1 or manifest.get('release') != release or not re.fullmatch(r'[a-f0-9]{16}', manifest.get('snapshot', '')):
        raise ValueError('prepare this exact release before running prerelease E2E')
    if delivery not in ('online', 'offline'): raise ValueError('unknown delivery contract')
    if delivery == 'online':
        import online
        candidate_lock = Path(repo) / 'hack/cnb-release/lock.json'
        online.verify_candidate(manifest, inventory, buildkit_proof,
                                json.loads(candidate_lock.read_text()), sha256(candidate_lock))
    packages = manifest.get('packages', [])
    pairs = {(p.get('architecture'), p.get('kind')) for p in packages}
    if delivery == 'offline' and (pairs != {('amd64', 'dependencies'), ('arm64', 'dependencies'), ('all', 'images')} or len(packages) != 3):
        raise ValueError('three verified CNB packages are required (dependencies x2, multi-arch images)')
    for package in packages:
        if not re.fullmatch(r'[a-f0-9]{64}', package.get('sha256', '')) or not package.get('url', '').startswith('https://'):
            raise ValueError('invalid package checksum or URL')
        inventory._uri(package['url'])
    inventory.validate_manifest(manifest, require_complete=True)
    if manifest.get('smoke_architectures') != ['amd64', 'arm64']:
        raise ValueError('both candidate architectures must pass language and package-manager smoke builds')
    buildkit_proof.verify_ready(manifest)
    lock_path = Path(repo) / 'hack/cnb-release/lock.json'
    lock = json.loads(lock_path.read_text())
    expected_snapshot = lock.pop('snapshot')
    if (sha256(lock_path) != manifest.get('lock_sha256') or snapshot_id(lock) != expected_snapshot
            or expected_snapshot != manifest['snapshot'] or lock['release'] != release
            or lock['sources'] != manifest.get('sources')):
        raise ValueError('manifest does not match the checked-in dependency lock')
    lock['snapshot'] = expected_snapshot
    mirror = manifest.get('dependency_mirror', '')
    expected_suffix = '/releases/' + expected_snapshot + '/dependencies'
    if not isinstance(mirror, str) or not mirror.rstrip('/').endswith(expected_suffix):
        raise ValueError('dependency_mirror does not match the locked snapshot')
    if 'public_base' in lock:
        expected_mirror = str(lock['public_base']).rstrip('/') + expected_suffix
        if mirror != expected_mirror:
            raise ValueError('dependency_mirror differs from the locked public_base and snapshot')
    locked_buildkit = lock.get('buildkit')
    if lock.get('worker_sha256') != manifest.get('worker_sha256'):
        raise ValueError('BuildKit image, Kind node or worker source differs from the checked-in dependency lock')
    buildkit_proof.verify_lock(locked_buildkit, manifest)
    verify_noble_repair(lock, manifest)
    verify_shared_php_images(lock, manifest)
    php = lock.get('php', {})
    if php.get('repair') or php.get('builder', '').rsplit('@', 1)[-1] == php_repair.BASE_IMAGE.rsplit('@', 1)[-1]:
        image = manifest.get('images', {}).get('php_builder', '')
        prefix = lock['registry'] + '/builder-jammy-full:' + lock['release'].removeprefix('v').removesuffix('-release') + '-cnb.' + lock['snapshot'] + '.'
        if (not image.startswith(prefix) or not IMAGE.fullmatch(image)
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', image.split('@', 1)[0].removeprefix(prefix))):
            raise ValueError('PHP repair image does not belong to the locked candidate snapshot')
        if _php_repair_record(lock, manifest.get('php_repair'), image.split('@', 1)[0]) != image:
            raise ValueError('PHP Builder image differs from its complete native repair proof')
    buildkit_proof.verify_sources(lock.get('worker_sha256'), repo)
    verify_preparers(lock.get('preparer_sha256'), Path(repo) / 'hack/cnb-release')
    for key in ('builder', 'run', 'php_builder', 'php_run'):
        if not IMAGE.fullmatch(manifest.get('images', {}).get(key, '')):
            raise ValueError('all runtime images must be pinned by digest')
    verify_generated_catalogs(manifest, repo, console)
    for package in packages:
        # Preparation already read back every byte and verified SHA256. The
        # release gate checks availability; installers recheck the full digest.
        request = urllib.request.Request(package['url'], method='HEAD')
        with inventory._safe_open(request, timeout=120) as response:
            if int(response.headers.get('Content-Length', '-1')) != package.get('size'):
                raise ValueError('published offline package size differs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('resolve')
    for name in ('release', 'registry', 'public-base', 'output'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--policy', default=str(HERE / 'policy.json'))
    p.set_defaults(func=resolve)
    p = sub.add_parser('check-lock')
    p.add_argument('--lock', required=True)
    p.add_argument('--release', required=True)
    p.set_defaults(func=lambda args: load_candidate_lock(args.lock, args.release))
    p = sub.add_parser('install-tools')
    p.add_argument('--lock', required=True)
    p.add_argument('--tools', nargs='+')
    p.set_defaults(func=install_tools)
    p = sub.add_parser('build')
    for name in ('lock', 'work-dir', 'output'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--build-id', required=True, help='unique candidate identifier; Actions run_id.run_attempt')
    p.add_argument('--images-only', action='store_true', help='emit metadata without downloading or bundling runtime dependencies')
    p.add_argument('--buildkit-results-dir', help='both native locked BuildKit candidate image results')
    p.add_argument('--php-builder-result', help='the complete native PHP source repair result')
    p.add_argument('--noble-results-dir', help='both exact native Noble source repair results')
    p.set_defaults(func=build)
    p = sub.add_parser('publish')
    for name in ('manifest', 'work-dir', 'prefix', 'tosutil'):
        p.add_argument('--' + name, required=True)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--resources-only', action='store_true')
    modes.add_argument('--manifest-only', action='store_true')
    p.set_defaults(func=publish)
    p = sub.add_parser('finalize')
    p.add_argument('--manifest', required=True)
    p.add_argument('--repo', default=str(HERE.parent.parent))
    p.add_argument('--console')
    p.add_argument('--console-os-metadata', help='verified normal-prepare Console metadata receipt')
    p.set_defaults(func=finalize)
    p = sub.add_parser('summary')
    p.add_argument('--manifest', required=True)
    p.add_argument('--previous')
    p.add_argument('--output', required=True)
    p.set_defaults(func=summary)
    p = sub.add_parser('verify')
    p.add_argument('--manifest', default=str(HERE / 'cnb-release.json'))
    p.add_argument('--repo', default=str(HERE.parent.parent))
    p.add_argument('--release', required=True)
    p.add_argument('--console')
    p.add_argument('--delivery', choices=('online', 'offline'), default='offline')
    p.set_defaults(func=lambda args: verify_prepared(json.loads(Path(args.manifest).read_text()), Path(args.repo), args.release, args.console, args.delivery))
    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as error:
        # Child output can contain registry credentials. Only report executable and status.
        parser.exit(1, f'{Path(error.cmd[0]).name} failed (exit {error.returncode}); no release state advanced\n')
    except (ValueError, OSError, KeyError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
