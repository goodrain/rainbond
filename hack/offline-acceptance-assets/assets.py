#!/usr/bin/env python3
"""Validate production offline input closure; never emit deployment success."""
import argparse
import base64
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from urllib.request import Request
import zipfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / 'cnb-release'))
import continuation_contract as c
import inventory
import offline_inputs
import offline_wire
import artifact_metadata

MAX_BINARY = 40 * 1024**3


def require(ok, message='acceptance input closure rejected'):
    if not ok:
        raise ValueError(message)


def file_sha(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as source:
        for body in iter(lambda: source.read(1024**2), b''):
            value.update(body)
    return value.hexdigest()


def regular(path):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)), 'linked asset path rejected')
    require(path.is_file() and path.stat().st_nlink == 1, 'regular unlinked asset required')
    return path


def platform_upgrade_components():
    """Read the release owner's policy without importing the CNB release module."""
    path = regular(ROOT.parent / 'release/release.py')
    spec = importlib.util.spec_from_file_location('_rainbond_offline_platform_upgrade_policy', path)
    require(spec is not None and spec.loader is not None, 'canonical upgrade policy unavailable')
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    mapping = getattr(module, 'UPGRADE_COMPONENTS', None)
    require(isinstance(mapping, dict)
            and set(mapping) == {'rbd-api', 'rbd-worker', 'rbd-chaos', 'rbd-app-ui'}
            and all(isinstance(role, str) and role for role in mapping.values()),
            'ordinary upgrade policy must explicitly contain four components and retain MQ')
    return dict(mapping)


def validate_platform_upgrade_scope(manifest):
    mapping = platform_upgrade_components()
    required = manifest.get('required_components')
    require(set(manifest.get('components', {})) == set(mapping)
            and isinstance(required, list) and len(required) == len(mapping) and set(required) == set(mapping),
            'ordinary signed upgrade must declare exactly four components and required components, retaining MQ')
    return mapping


def decode(raw):
    def unique(pairs):
        result = {}
        for key, item in pairs:
            require(key not in result, 'duplicate JSON field')
            result[key] = item
        return result
    require(isinstance(raw, bytes) and 0 < len(raw) <= c.MAX_META)
    value = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(value, dict))
    return value


def metadata_bytes(reader, reference):
    c.validate_ref(reference)
    raw = artifact_metadata.read(reader, reference)
    require(len(raw) == reference['size'] and hashlib.sha256(raw).hexdigest() == reference['sha256'],
            'original metadata hash differs')
    return raw


def read_json(reader, reference):
    return decode(metadata_bytes(reader, reference))


def bootstrap_reference_keys(value):
    keys = {'bootstrap_values_ref', 'bootstrap_blueprint_ref'} & set(value)
    require(keys, 'a reviewed bootstrap blueprint or legacy values reference is required')
    return keys


def materialize_bootstrap_blueprint(reader, reference, expected, proof, trust_sha256, work):
    import bootstrap_blueprint
    class BoundedReader:
        def read(self, ref):
            return metadata_bytes(reader, ref)
        def api(self, path):
            return reader.api(path)
    bootstrap_blueprint.load(BoundedReader(), reference, expected, proof,
                             public_trust_sha256=trust_sha256)
    raw = metadata_bytes(reader, reference)
    destination = Path(work) / 'bootstrap-blueprint.json'
    require(not destination.exists(), 'bootstrap blueprint destination already exists')
    destination.write_bytes(raw)
    return {'bootstrap_blueprint': str(destination),
            'bootstrap_blueprint_sha256': reference['sha256']}


def binary_ref(reference):
    c.validate_ref(reference, max_bytes=MAX_BINARY)
    require(reference['kind'] == 'github_artifact' and reference['repository'] == 'goodrain/rainbond',
            'official original binary artifact required')


def stream_file(source, destination, size, checksum):
    require(type(size) is int and 0 < size <= 80 * 1024**3 and c.digest(checksum))
    destination = Path(destination)
    require(not destination.exists() and not any(p.is_symlink() for p in (destination, *destination.parents)))
    require(shutil.disk_usage(destination.parent).free >= size + 1024**3, 'insufficient asset disk space')
    digest = hashlib.sha256(); count = 0
    try:
        with destination.open('xb') as target:
            for body in iter(lambda: source.read(1024**2), b''):
                count += len(body); require(count <= size, 'asset exceeds locked size')
                target.write(body); digest.update(body)
        require(count == size and digest.hexdigest() == checksum, 'whole download hash differs')
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return destination


def download_binary(reference, destination, reader):
    """Stream the original ZIP to disk, without the metadata reader's 8 MiB limit."""
    binary_ref(reference)
    base = '/repos/' + reference['repository'] + '/actions/artifacts/' + str(reference['artifact_id'])
    item = reader.api(base)
    run = reader.api('/repos/' + reference['repository'] + '/actions/runs/' + str(reference['run_id'])
                     + '/attempts/' + str(reference['attempt']))
    require(item.get('id') == reference['artifact_id'] and item.get('name') == reference['name']
            and item.get('expired') is False and item.get('workflow_run', {}).get('id') == reference['run_id']
            and run.get('id') == reference['run_id'] and run.get('run_attempt') == reference['attempt']
            and run.get('head_sha') == item['workflow_run'].get('head_sha')
            and run.get('head_branch') == 'main' and run.get('conclusion') == 'success',
            'original successful main binary producer differs')
    size = item.get('size_in_bytes'); checksum = item.get('digest', '')
    require(type(size) is int and 0 < size <= 80 * 1024**3 and checksum.startswith('sha256:'))
    url = offline_inputs.storage_redirect(reader.api(base + '/zip')['redirect'])
    destination = Path(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        archive = Path(temporary) / 'artifact.zip'
        # Storage requests never receive GitHub authorization headers.
        with artifact_metadata.storage_open(Request(url, headers={'Accept-Encoding': 'identity'}), timeout=120) as source:
            stream_file(source, archive, size, checksum[7:])
        with zipfile.ZipFile(archive) as bundle:
            rows = bundle.infolist(); names = set(); total = 0
            require(len(rows) <= 4096)
            for row in rows:
                c.relative(row.filename.rstrip('/'))
                require(row.filename not in names and not stat.S_ISLNK(row.external_attr >> 16))
                names.add(row.filename); total += row.file_size
            require(total <= 80 * 1024**3)
            selected = bundle.getinfo(reference['file'])
            require(not selected.is_dir() and selected.file_size == reference['size'])
            with bundle.open(selected) as source:
                stream_file(source, destination, reference['size'], reference['sha256'])
    return destination


def required_roi_names(architecture):
    require(architecture in c.ARCHES)
    return {'roi', 'offline-packages/install.sh', 'offline-packages/rainbond.tgz',
            'offline-packages/rke2.linux-' + architecture + '.tar.gz',
            'offline-packages/rke2-images.linux-' + architecture + '.tar.zst',
            'offline-packages/rke2-images-calico.linux-' + architecture + '.tar.zst',
            'offline-packages/sha256sum-' + architecture + '.txt',
            'offline-packages/rainbond-images-' + architecture + '.tar.zst'}


def verify_folder(folder, architecture, release, manifest_sha):
    folder = Path(folder).absolute()
    require(folder.is_dir() and not any(p.is_symlink() for p in (folder, *folder.parents)))
    record = decode(regular(folder / 'test-bundle.json').read_bytes())
    require(record.get('kind') == 'rainbond-platform-test-bundle'
            and record.get('input_contract_mode') == 'production' and record.get('test_only') is False
            and record.get('architecture') == architecture and record.get('platform_tag') == release
            and record.get('cnb_manifest_sha256') == manifest_sha, 'production complete folder binding differs')
    rows = record.get('assets'); require(isinstance(rows, list) and len(rows) <= 10000)
    names = set()
    for row in rows:
        name = row['name']; c.relative(name); require(name not in names); names.add(name)
        target = regular(folder / name)
        require(target.stat().st_size == row['bytes'] and file_sha(target) == row['sha256'], 'cold folder asset differs')
    require(required_roi_names(architecture) <= names, 'cold Kubernetes/operator/system input missing')
    return record


def inspect_package(archive, kind, architecture, *, manifest_sha256=None):
    """Check inventory; the existing Go receiver must still verify the signature."""
    files = {}; small = {}; expanded = 0
    with tarfile.open(regular(archive), 'r|*') as source:
        for member in source:
            c.relative(member.name)
            require(member.isreg() and member.sparse is None and member.name not in files
                    and len(files) < 50000 and member.size >= 0)
            expanded += member.size; require(expanded <= 80 * 1024**3)
            body = source.extractfile(member); require(body is not None)
            if member.name in ('bundle.json', 'bundle.sig', 'cnb-release.json'):
                require(member.size <= c.MAX_META); raw = body.read(c.MAX_META + 1)
                require(len(raw) == member.size); small[member.name] = raw
                digest = hashlib.sha256(raw).hexdigest()
            else:
                digest = hashlib.sha256(); count = 0
                for chunk in iter(lambda: body.read(1024**2), b''):
                    count += len(chunk); digest.update(chunk)
                require(count == member.size); digest = digest.hexdigest()
            files[member.name] = {'sha256': digest, 'size': member.size}
    require({'bundle.json', 'bundle.sig'} <= set(small), 'signed manifest/signature absent')
    manifest = decode(small['bundle.json'])
    if manifest_sha256 is not None:
        require(hashlib.sha256(small['bundle.json']).hexdigest() == manifest_sha256,
                'original canonical bundle manifest bytes differ')
    require(manifest.get('schema_version') == 1 and manifest.get('protocol') == 1
            and manifest.get('kind') == kind and architecture in manifest.get('architectures', []))
    require(len(base64.b64decode(small['bundle.sig'].strip(), validate=True)) == 64, 'publisher signature absent')
    require(manifest.get('files') == {k: v for k, v in files.items() if k not in ('bundle.json', 'bundle.sig')},
            'archive differs from signed inventory')
    return manifest, decode(small['cnb-release.json']) if 'cnb-release.json' in small else None


def verify_pair(a, b):
    probes = {'nodejs': ['node', '--version'], 'java': ['java', '-version'],
              'python': ['python', '--version'], 'golang': ['go', 'version'], 'dotnet': ['dotnet', '--version']}
    for value in (a, b):
        require(c.digest(value.get('lock_sha256')))
        probe = value.get('runtime_probe', {}); language = probe.get('language')
        require(language in probes and probe.get('command') == probes[language]
                and isinstance(probe.get('expected'), str) and 0 < len(probe['expected']) <= 200,
                'fixed actual runtime probe required')
        require(language in value.get('languages', {}))
        versions = [row['version'] for row in value['languages'][language]]
        require(any(re.search(r'(?<![0-9.])v?' + re.escape(version) + r'(?:\.[0-9]+)*(?![0-9.])',
                              probe['expected']) for version in versions), 'runtime probe is outside signed inventory')
        require(all(re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', value['images'].get(role, ''))
                    for role in ('builder', 'run', 'buildkit')), 'immutable runtime images required')
    require(a['runtime_probe']['language'] == b['runtime_probe']['language']
            and a['runtime_probe']['expected'] != b['runtime_probe']['expected']
            and a['languages'] != b['languages'] and a['lock_sha256'] != b['lock_sha256']
            and a['images']['builder'] != b['images']['builder'] and a['images']['run'] != b['images']['run'],
            'A/B must have distinct runtime inventories and immutable images')


def unpack_fixture(archive, output, expected_lock):
    output = Path(output); output.mkdir(mode=0o700)
    total = 0; names = set()
    inventory_files = expected_lock['files']
    with tarfile.open(regular(archive), 'r|gz') as source:
        for member in source:
            c.relative(member.name)
            require(member.isreg() and member.sparse is None and member.name not in names and len(names) < 20000)
            names.add(member.name); total += member.size
            require(0 <= member.size <= 256 * 1024**2 and total <= 1024**3)
            require(member.name in inventory_files or member.name == 'fixture-lock.json')
            target = output / member.name; target.parent.mkdir(parents=True, exist_ok=True)
            body = source.extractfile(member); require(body is not None)
            with target.open('xb') as stream:
                shutil.copyfileobj(body, stream, 1024**2)
            require(target.stat().st_size == member.size)
            if member.name in inventory_files:
                require(target.stat().st_size == inventory_files[member.name]['size']
                        and file_sha(target) == inventory_files[member.name]['sha256'])
    require(names == set(inventory_files) | {'fixture-lock.json'}
            and decode((output / 'fixture-lock.json').read_bytes()) == expected_lock)
    return output


def pack_fixtures(root, output):
    """Produce a deterministic normal artifact payload from the locked source."""
    import fixture_server
    root = Path(root); output = Path(output)
    lock = fixture_server.verify(root)
    require(lock.get('maven_plugins_ready') is True, 'Maven plugin closure must be captured first')
    require(not output.exists() and not any(p.is_symlink() for p in (output, *output.parents)))
    names = sorted(set(lock['files']) | {'fixture-lock.json'})
    with output.open('xb') as target, gzip.GzipFile(fileobj=target, filename='', mode='wb', mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode='w|', format=tarfile.PAX_FORMAT) as archive:
            for name in names:
                c.relative(name); source = regular(root / name)
                member = tarfile.TarInfo(name); member.size = source.stat().st_size; member.mode = 0o644
                with source.open('rb') as stream:
                    archive.addfile(member, stream)
    require(output.stat().st_size <= 1024**3, 'fixture artifact exceeds bounded input size')
    return {'sha256': file_sha(output), 'size': output.stat().st_size,
            'inventory_sha256': file_sha(root / 'fixture-lock.json')}


def associate(producer_ref_ap, offline_set_ref_ap, materials, output, reader):
    """Bind real producer references; absence is an error, never an empty descriptor."""
    sys.path.insert(0, str(ROOT.parent / 'upgrade-validation'))
    import acceptance_receipt, release_acceptance
    reference, _, expected = acceptance_receipt.load_candidate(producer_ref_ap, reader)
    release_acceptance.resolve_descriptor(offline_set_ref_ap, reader, reference, expected)
    materials = decode(regular(materials).read_bytes())
    bootstrap = bootstrap_reference_keys(materials)
    c.exact(materials, {'baseline_lock_ref', 'public_trust_ref', 'platform',
                       'environment_a', 'environment_b', 'fixtures', *bootstrap})
    for key in ('baseline_lock_ref', 'public_trust_ref', *bootstrap):
        read_json(reader, materials[key])
    for key in ('platform', 'environment_a', 'environment_b'):
        signed_job(materials[key], reader)
    original_job(materials['fixtures'], reader)
    result = {'schema_version': 1, **expected, **materials}
    output = Path(output); require(not output.exists())
    output.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    return result


def original_job(row, reader):
    """Never substitute this validation job for the original signing/fixture job."""
    producer = row['producer']; c.validate_identity(producer)
    require(producer['repository'] == 'goodrain/rainbond')
    reference = row['archive_ref']; binary_ref(reference)
    require(all(reference[k] == producer[k] for k in ('repository', 'run_id', 'attempt')))
    records = reader.records(producer)
    require(records['run'].get('head_branch') == 'main')
    c.validate_jobs(records, producer, {'original-assets': row['job_id']}, final_parent=True)
    for key in ('source_receipt_ref', 'archive_receipt_ref'):
        if key in row:
            require(all(row[key][k] == reference[k] for k in ('repository', 'run_id', 'attempt', 'artifact_id', 'name')),
                    'original source/archive receipts must accompany their exact binary')


def signed_job(row, reader):
    original_job(row, reader)
    require('source_receipt_ref' in row and 'archive_receipt_ref' in row,
            'original source and archive receipts are required')
    allowed = os.environ.get('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS', '').split(',')
    require(row['producer']['workflow_path'] in allowed, 'unapproved signing caller workflow')
    receipt = read_json(reader, row['archive_receipt_ref'])
    archive = receipt.get('archive', {})
    require(receipt.get('schema_version') == 1 and receipt.get('kind') == 'rainbond-signed-offline-bundle-receipt'
            and receipt.get('producer') == row['producer'] and receipt.get('job_id') == row['job_id']
            and receipt.get('source_receipt_sha256') == row['source_receipt_ref']['sha256']
            and all(receipt.get(k) is True for k in ('signed', 'signature_verified', 'public_downloads_verified'))
            and receipt.get('platform_deployed') is False
            and archive.get('file') == row['archive_ref']['file']
            and archive.get('sha256') == row['archive_ref']['sha256']
            and archive.get('size') == row['archive_ref']['size']
            and c.digest(archive.get('bundle_manifest_sha256'))
            and type(archive.get('files')) is int and archive['files'] > 0,
            'original signed archive receipt differs')
    return receipt


def environment_input(row, label, architecture, work, reader, expected):
    receipt = signed_job(row, reader)
    require(receipt.get('bundle_kind') == 'build-environment'
            and receipt.get('publisher_workflow_path') == '.github/workflows/cnb-offline-bundle.yml')
    require(row['producer']['source_sha'] == expected['source_commits']['rainbond'],
            'signing workflow source must match the reviewed candidate')
    online = read_json(reader, row['online_manifest_ref'])
    lock = read_json(reader, row['lock_ref'])
    require(online.get('release') == expected['version'] and online.get('lock_sha256') == row['lock_ref']['sha256']
            and online.get('test_only', False) is False, 'environment online/lock identity differs')
    source = read_json(reader, row['source_receipt_ref'])
    require(source.get('kind') == 'rainbond-signed-offline-source'
            and source.get('public_downloads_verified') is True
            and source.get('online_manifest_sha256') == row['online_manifest_ref']['sha256']
            and source.get('lock_sha256') == row['lock_ref']['sha256']
            and source.get('release') == expected['version'], 'original signed source identity differs')
    import offline_bundle, online as online_module, buildkit_proof
    validator = lambda value: online_module.verify_candidate(value, inventory, buildkit_proof,
                                                              lock, row['lock_ref']['sha256'])
    original_cnb_raw, original_cnb = offline_bundle.accepted(
        row['continuation_result_ref'], expected['version'], row['online_manifest_ref']['sha256'],
        row['lock_ref']['sha256'], reader, validator)
    require(source.get('continuation_result_sha256') == row['continuation_result_ref']['sha256']
            and source.get('offline_cnb_sha256') == hashlib.sha256(original_cnb_raw).hexdigest(),
            'signed source receipt uses another completed continuation')
    archive = download_binary(row['archive_ref'], work / ('environment-' + label + '.tar'), reader)
    require(receipt.get('source') == {key: source[key] for key in ('release', 'online_manifest_sha256',
            'lock_sha256', 'offline_cnb_sha256', 'continuation_result_sha256')})
    manifest, cnb = inspect_package(archive, 'build-environment', architecture,
                                    manifest_sha256=receipt['archive']['bundle_manifest_sha256'])
    require(manifest['version'] == receipt.get('version') and manifest['key_id'] == receipt.get('key_id'))
    require(cnb is not None and cnb == original_cnb and cnb.get('images') == online.get('images')
            and source.get('images') == cnb['images'], 'signed package uses another runtime inventory')
    require(manifest['key_id'] in expected['trusted_public_keys'], 'publisher is not pre-provisioned')
    return {'archive': str(archive), 'archive_ref': row['archive_ref'], 'manifest': manifest,
            'images': cnb['images'], 'languages': cnb['languages'], 'lock_sha256': row['lock_ref']['sha256'],
            'online_manifest_ref': row['online_manifest_ref'], 'lock_ref': row['lock_ref'],
            'runtime_probe': row['runtime_probe'], 'signature_verification_required': True}


def bind_current_folder(folder, descriptor, architecture, work, reader):
    """Bind supplied folder metadata to the original immutable bootstrap bytes."""
    import offline_delivery, remote_storage_ranges
    document = read_json(reader, {'kind': 'https', **descriptor['offline_set']})
    require(document.get('test_only') is False and document.get('kind') == 'rainbond-platform-offline-set')
    row = document['artifacts']['bootstraps'][architecture]
    archive = work / 'original-bootstrap.tar.gz'
    url = offline_delivery.asset_url(row, document['snapshot'])
    with remote_storage_ranges.open_public(Request(url), max_bytes=row['bytes'], expected_size=row['bytes']) as source:
        stream_file(source, archive, row['bytes'], row['sha256'])
    original = offline_delivery.extract_bootstrap(archive, document, architecture, work / 'original-bootstrap')
    for name in ('test-bundle.json', 'SHA256SUMS', 'platform-images.json', 'offline-packages/cnb-release.json'):
        require(regular(Path(folder) / name).read_bytes() == regular(original / name).read_bytes(),
                'supplied current folder differs from original production bootstrap')


def materialize_baseline(lock, architecture, work):
    require(lock.get('release') == 'v6.12.0-release' and lock.get('complete') is True,
            'official 6.12 cold baseline is not complete')
    require(lock.get('core_commit') == 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c')
    rows = lock['architectures'][architecture]['files']; names = set()
    folder = work / 'baseline'; folder.mkdir(mode=0o700)
    for row in rows:
        c.relative(row['name']); require(row['name'] not in names); names.add(row['name'])
        c.https(row['url']); target = folder / row['name']; target.parent.mkdir(parents=True, exist_ok=True)
        with inventory._safe_open(Request(row['url'], headers={'Accept-Encoding': 'identity'}), timeout=120) as source:
            stream_file(source, target, row['size'], row['sha256'])
        if row['name'] == 'roi':
            __import__('platform_test_bundle').verify_elf(target, architecture); target.chmod(0o500)
    require(required_roi_names(architecture) <= names, 'official cold install directory incomplete')
    (folder / 'SHA256SUMS').write_text(''.join(row['sha256'] + '  ' + row['name'] + '\n' for row in rows))
    return folder


def validate_bootstrap_values(value, version, runner_image, *, proof=None):
    """Keep the cold overlay compatible and delegate the canonical static format."""
    legacy = isinstance(value, dict) and set(value) == {'Cluster', 'offlineUpgrade'}
    if not legacy:
        from bootstrap_blueprint import validate_values
        return validate_values(value, version, runner_image, proof=proof)
    c.exact(value, ('Cluster', 'offlineUpgrade'))
    c.exact(value['Cluster'], ('installVersion',))
    c.exact(value['offlineUpgrade'], ('enabled', 'existingClaim', 'runnerImage'))
    offline = value['offlineUpgrade']
    require(value['Cluster']['installVersion'] == version and offline['enabled'] is True
            and isinstance(offline['existingClaim'], str)
            and re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', offline['existingClaim'])
            and offline['runnerImage'] == runner_image, 'reviewed explicit existing PVC and candidate runner required')


def verify(args, *, reader=None):
    """Materialize all inputs before the runtime disconnects its native hosts."""
    work = Path(args.output).absolute()
    require(not work.exists() and not any(p.is_symlink() for p in (work, *work.parents)))
    work.mkdir(mode=0o700, parents=True)
    stage = 'original-candidate'
    try:
        # Shared with the independent acceptance owner, required in the combined
        # candidate. No copy of its normal-release native16 verifier is maintained.
        sys.path.insert(0, str(ROOT.parent / 'upgrade-validation'))
        import acceptance_receipt
        reader = reader or offline_inputs.Resolver(work / 'metadata', os.environ)
        candidate_ref, proof, expected = acceptance_receipt.load_candidate(args.producer_ref_ap, reader)
        inputs = decode(regular(args.inputs).read_bytes())
        require(inputs.get('schema_version') == 1)
        bootstrap = bootstrap_reference_keys(inputs)
        c.exact(inputs, {'schema_version', *expected.keys(), 'baseline_lock_ref', 'public_trust_ref',
                         'environment_a', 'environment_b', 'platform', 'fixtures', *bootstrap})
        for key, value in expected.items():
            require(inputs.get(key) == value, 'acceptance input candidate differs: ' + key)
        stage = 'original-continuation'
        # Same completed continuation binding as the acceptance root, preserving
        # original metadata refs rather than fabricating a new offline descriptor.
        import release_acceptance
        _, descriptor_ref, descriptor, _ = release_acceptance.resolve_descriptor(
            args.offline_set_ref_ap, reader, candidate_ref, expected)
        stage = 'current-folder'
        folder = getattr(args, 'current_folder', None)
        if folder is None:
            import offline_consumer
            offline_consumer.consume(descriptor_ref, args.architecture, work / 'current', resolver=reader)
            folder = work / 'current/native/folder' / (descriptor['platform_tag'] + '-' + args.architecture)
        folder = Path(folder).absolute()
        bind_current_folder(folder, descriptor, args.architecture, work, reader)
        record = verify_folder(folder, args.architecture, expected['version'], descriptor['offline_cnb']['sha256'])
        require(record.get('platform_provenance_sha256') == descriptor['platform_view']['sha256'],
                'current folder platform view differs')
        stage = 'official-baseline'
        baseline = read_json(reader, inputs['baseline_lock_ref'])
        require(file_sha(ROOT / 'baseline-6.12.json') == inputs['baseline_lock_ref']['sha256'],
                'baseline must match reviewed historical lock in candidate source')
        baseline_folder = materialize_baseline(baseline, args.architecture, work)
        stage = 'pre-provisioned-public-trust'
        require(c.digest(os.environ.get('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'))
                and inputs['public_trust_ref']['sha256'] == os.environ['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'],
                'public trust must match protected runner configuration')
        trust_raw = metadata_bytes(reader, inputs['public_trust_ref'])
        trust = decode(trust_raw)
        require(trust and all(isinstance(k, str) and len(base64.b64decode(v, validate=True)) == 32
                              for k, v in trust.items()), 'pre-provisioned public verification keys required')
        trust_path = work / 'public-trust.json'; trust_path.write_bytes(trust_raw)
        bootstrap_materials = {}
        if 'bootstrap_blueprint_ref' in bootstrap:
            stage = 'reviewed-bootstrap-blueprint'
            bootstrap_materials = materialize_bootstrap_blueprint(
                reader, inputs['bootstrap_blueprint_ref'], expected, proof,
                inputs['public_trust_ref']['sha256'], work)
        if 'bootstrap_values_ref' in bootstrap:
            stage = 'reviewed-bootstrap-values'
            values_ref = inputs['bootstrap_values_ref']; c.validate_ref(values_ref)
            require(values_ref['kind'] == 'github_artifact' and values_ref['repository'] == 'goodrain/rainbond')
            values_run = reader.api('/repos/goodrain/rainbond/actions/runs/' + str(values_ref['run_id'])
                                    + '/attempts/' + str(values_ref['attempt']))
            require(values_run.get('head_sha') == expected['source_commits']['rainbond']
                    and values_run.get('id') == values_ref['run_id']
                    and values_run.get('run_attempt') == values_ref['attempt']
                    and values_run.get('head_branch') == 'main' and values_run.get('conclusion') == 'success',
                    'bootstrap values must come from the reviewed successful candidate source')
            values_raw = metadata_bytes(reader, values_ref)
            validate_bootstrap_values(decode(values_raw), expected['version'], proof['images']['rbd-api']['image'], proof=proof)
            values_path = work / 'bootstrap-values.json'; values_path.write_bytes(values_raw)
            bootstrap_materials.update(candidate_values=str(values_path), candidate_values_sha256=values_ref['sha256'])
        stage = 'signed-environments'
        env_expected = {**expected, 'trusted_public_keys': trust}
        a = environment_input(inputs['environment_a'], 'a', args.architecture, work, reader, env_expected)
        b = environment_input(inputs['environment_b'], 'b', args.architecture, work, reader, env_expected)
        verify_pair(a, b)
        require(a['online_manifest_ref']['sha256'] == expected['cnb_manifest_sha256']
                and a['lock_sha256'] == expected['lock_sha256'], 'environment A must be the actual release candidate')
        a['public_trust'] = b['public_trust'] = str(trust_path)
        stage = 'signed-platform'
        platform_row = inputs['platform']; platform_receipt = signed_job(platform_row, reader)
        require(platform_receipt.get('bundle_kind') == 'platform')
        require(platform_row['producer']['source_sha'] == expected['source_commits']['rainbond'])
        platform_source = read_json(reader, platform_row['source_receipt_ref'])
        require(platform_source.get('online_manifest_sha256') == expected['cnb_manifest_sha256']
                and platform_source.get('lock_sha256') == expected['lock_sha256']
                and platform_source.get('release') == expected['version'],
                'platform source receipt uses another candidate')
        platform_path = download_binary(platform_row['archive_ref'], work / 'platform.tar', reader)
        manifest, _ = inspect_package(platform_path, 'platform', args.architecture,
                                      manifest_sha256=platform_receipt['archive']['bundle_manifest_sha256'])
        require(manifest['version'] == platform_receipt.get('version')
                and manifest['key_id'] == platform_receipt.get('key_id'))
        mappings = validate_platform_upgrade_scope(manifest)
        require(all(manifest['components'][component]['reference'] == proof['images'][role]['image']
                        for component, role in mappings.items()) and manifest['key_id'] in trust,
                'signed upgrade must use the exact current candidate primary images')
        stage = 'internal-dependency-inventory'
        fixtures = inputs['fixtures']; original_job(fixtures, reader)
        require(fixtures['producer']['source_sha'] == expected['source_commits']['rainbond'])
        fixture_lock = read_json(reader, fixtures['inventory_ref'])
        require(fixture_lock.get('kind') == 'rainbond-internal-dependency-fixtures'
                and fixture_lock.get('maven_plugins_ready') is True, 'Maven plugin dependency closure missing')
        archive = download_binary(fixtures['archive_ref'], work / 'fixtures.tar.gz', reader)
        fixture_root = unpack_fixture(archive, work / 'fixtures', fixture_lock)
        import fixture_server
        fixture_server.verify(fixture_root)
        result = {'schema_version': 1, 'complete': True, 'closure_only': True, 'database_only': False,
                  'platform_deployed': False, 'signature_verification_required': True, **expected,
                  'original_inputs': inputs, 'offline_descriptor_ref': descriptor_ref,
                  'materialized': {'current_folder': str(folder), 'baseline_folder': str(baseline_folder),
                                   'current_sums_sha256': file_sha(folder / 'SHA256SUMS'),
                                   'baseline_sums_sha256': file_sha(baseline_folder / 'SHA256SUMS'),
                                   'platform': str(platform_path), 'public_trust': str(trust_path),
                                   **bootstrap_materials,
                                   'environment_a': a, 'environment_b': b, 'fixture_root': str(fixture_root),
                                   'mirror_sources': {name: name + '/' for name in fixture_server.LANGUAGES}}}
        (work / 'assets.json').write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
        return result
    except Exception:
        (work / 'failure.json').write_text(json.dumps({'complete': False, 'closure_only': True,
            'platform_deployed': False, 'stage': stage}) + '\n')
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    pack = commands.add_parser('pack-fixtures')
    pack.add_argument('--root', required=True); pack.add_argument('--output', required=True)
    bind = commands.add_parser('associate')
    for name in ('producer-ref-ap', 'offline-set-ref-ap', 'materials', 'output'):
        bind.add_argument('--' + name, required=True)
    check = commands.add_parser('verify')
    for name in ('producer-ref-ap', 'offline-set-ref-ap', 'inputs', 'output'):
        check.add_argument('--' + name, required=True)
    check.add_argument('--architecture', choices=c.ARCHES, required=True)
    check.add_argument('--current-folder')
    args = parser.parse_args()
    if args.command == 'pack-fixtures':
        pack_fixtures(args.root, args.output)
    elif args.command == 'associate':
        with tempfile.TemporaryDirectory() as temporary:
            associate(args.producer_ref_ap, args.offline_set_ref_ap, args.materials, args.output,
                      offline_inputs.Resolver(Path(temporary).resolve(), os.environ))
    else:
        verify(args)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Acceptance asset closure incomplete; see bounded failure.json.', file=sys.stderr)
        raise SystemExit(1) from None
