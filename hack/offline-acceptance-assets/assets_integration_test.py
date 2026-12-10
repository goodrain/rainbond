"""Local artifact-bound integration fixtures; no release or signatures are produced.

Signature decoding is substituted only for structural archive tests; these tests
never claim signature validity, public delivery, or real platform installation.
"""
import base64
import copy
import hashlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
import tarfile
import tempfile
import types
import unittest
from unittest import mock
import zipfile

import assets
import fixture_server


def raw(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def tar_bytes(files, prefix='', compressed=False):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz' if compressed else 'w') as bundle:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(prefix + name)
            info.size = len(data)
            info.mode = 0o644
            bundle.addfile(info, io.BytesIO(data))
    return output.getvalue()


class OriginalArtifacts:
    """Original API records and streamed transport bytes, with real byte hashes."""
    def __init__(self):
        self.groups = {}
        self.public = {}
        self.producer = {'repository': 'goodrain/rainbond', 'run_id': 100, 'attempt': 2,
                         'source_sha': 'a' * 40, 'workflow_path': '.github/workflows/release-acceptance-fixture.yml'}
        self.fail_zip = False

    def put(self, value, name, group):
        body = value if isinstance(value, bytes) else raw(value)
        self.groups.setdefault(group, {})[name] = body
        return {'kind': 'github_artifact', 'repository': 'goodrain/rainbond', 'run_id': 100,
                'attempt': 2, 'artifact_id': group, 'name': 'original-' + str(group), 'file': name,
                'sha256': sha(body), 'size': len(body)}

    def read(self, reference):
        if reference['kind'] == 'https':
            return self.public[reference['url']]
        return self.groups[reference['artifact_id']][reference['file']]

    def published(self, value, name):
        body = value if isinstance(value, bytes) else raw(value)
        url = 'https://buildpack.rainbond.com/' + name
        self.public[url] = body
        return {'kind': 'https', 'url': url, 'sha256': sha(body), 'size': len(body)}

    def zipped(self, group):
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            for name, body in self.groups[group].items():
                bundle.writestr(name, body)
        return output.getvalue()

    def records(self, producer):
        return {'run': {'id': 100, 'run_attempt': 2, 'head_sha': producer['source_sha'],
                        'path': producer['workflow_path'], 'head_branch': 'main', 'status': 'completed',
                        'conclusion': 'success', 'repository': {'full_name': producer['repository']}},
                'jobs': [{'id': 200, 'run_id': 100, 'run_attempt': 2, 'status': 'completed', 'conclusion': 'success'}]}

    def api(self, path):
        if '/actions/runs/' in path:
            return self.records(self.producer)['run']
        group = int(path.split('/actions/artifacts/')[1].split('/')[0])
        if path.endswith('/zip'):
            return {'redirect': 'https://unit.actions.githubusercontent.com/' + str(group) + '.zip'}
        body = self.zipped(group)
        return {'id': group, 'name': 'original-' + str(group), 'expired': False,
                'workflow_run': {'id': 100, 'head_sha': 'a' * 40}, 'size_in_bytes': len(body),
                'digest': 'sha256:' + sha(body)}

    def transport(self, request, **_kwargs):
        # Assert credential-free public transport; metadata API reads are separate.
        if request.get_header('Authorization') is not None:
            raise AssertionError('GitHub credentials leaked into binary download')
        url = request.full_url
        if url.startswith('https://unit.actions.githubusercontent.com/'):
            body = self.zipped(int(url.rsplit('/', 1)[1].split('.')[0]))
            return io.BytesIO(body + (b'tampered' if self.fail_zip else b''))
        return io.BytesIO(self.public[url])

    def refresh_receipt(self, row):
        """Retain identity and exact hashes after an intentionally changed source."""
        archive = self.read(row['archive_ref'])
        members = []
        try:
            with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
                members = bundle.getmembers()
                manifest_raw = bundle.extractfile('bundle.json').read()
                manifest = json.loads(manifest_raw)
        except (tarfile.ReadError, KeyError):
            manifest_raw, manifest = b'unit-no-manifest', {}
        source = json.loads(self.read(row['source_receipt_ref']))
        receipt = {
            'schema_version': 1, 'kind': 'rainbond-signed-offline-bundle-receipt',
            'bundle_kind': manifest.get('kind', 'platform'), 'version': manifest.get('version', 'v6.13.0-release'),
            'key_id': manifest.get('key_id', 'publisher'),
            'archive': {'file': row['archive_ref']['file'], 'sha256': row['archive_ref']['sha256'],
                        'size': row['archive_ref']['size'], 'files': len(members) or 1,
                        'bundle_manifest_sha256': sha(manifest_raw)},
            'source_receipt_sha256': row['source_receipt_ref']['sha256'],
            'source': {key: source.get(key) for key in ('release', 'online_manifest_sha256', 'lock_sha256',
                                                       'offline_cnb_sha256', 'continuation_result_sha256')},
            'producer': copy.deepcopy(row['producer']), 'job_id': row['job_id'],
            'publisher_workflow_path': '.github/workflows/cnb-offline-bundle.yml',
            'signed': True, 'signature_verified': True, 'public_downloads_verified': True, 'platform_deployed': False}
        row['archive_receipt_ref'] = self.put(receipt, 'archive.json', row['archive_ref']['artifact_id'])
        return receipt

    def row(self, archive, group):
        reference = self.put(archive, 'package.tar', group)
        row = {'producer': copy.deepcopy(self.producer), 'job_id': 200, 'archive_ref': reference,
               'source_receipt_ref': self.put({
                   'kind': 'rainbond-signed-offline-source', 'public_downloads_verified': True,
                   'release': 'v6.13.0-release', 'online_manifest_sha256': 'a' * 64,
                   'lock_sha256': 'b' * 64, 'offline_cnb_sha256': 'c' * 64,
                   'continuation_result_sha256': 'd' * 64}, 'source.json', group)}
        self.refresh_receipt(row)
        return row


# capability_id: rainbond.offline.acceptance-assets
class OriginalAssetIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.reader = OriginalArtifacts()
        storage = mock.patch('assets.artifact_metadata.storage_open',
                             side_effect=lambda *args, **kwargs: self.reader.transport(*args, **kwargs))
        storage.start()
        self.addCleanup(storage.stop)
        approval = mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': self.reader.producer['workflow_path']})
        approval.start()
        self.addCleanup(approval.stop)

    def test_streamed_original_zip_and_corruption_cleanup(self):
        row = self.reader.row(b'original-native-package', 20)
        output = self.root / 'package.tar'
        with mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport):
            assets.download_binary(row['archive_ref'], output, self.reader)
            self.assertEqual(output.read_bytes(), b'original-native-package')
            self.reader.fail_zip = True
            with self.assertRaises(ValueError):
                assets.download_binary(row['archive_ref'], self.root / 'corrupt.tar', self.reader)
        self.assertFalse((self.root / 'corrupt.tar').exists())
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['package.tar'])
        with self.assertRaises(ValueError):
            assets.stream_file(io.BytesIO(b'oversized'), self.root / 'short', 1, sha(b'x'))
        self.assertFalse((self.root / 'short').exists())
        with mock.patch('assets.shutil.disk_usage', return_value=types.SimpleNamespace(free=1)):
            with self.assertRaises(ValueError):
                assets.stream_file(io.BytesIO(b'x'), self.root / 'no-space', 1, sha(b'x'))
        self.assertFalse((self.root / 'no-space').exists())

    def test_blueprint_is_materialized_as_original_wrapper_bytes_not_legacy_values(self):
        raw_blueprint = b'{"schema_version":1,"unit_wrapper":true}\n'
        reference = self.reader.put(raw_blueprint, 'bootstrap-blueprint.json', 25)
        expected = {'unit_candidate': 'unchanged'}
        with mock.patch('bootstrap_blueprint.load', return_value={'unit_wrapper': True}) as origin:
            result = assets.materialize_bootstrap_blueprint(
                self.reader, reference, expected, {}, 'a' * 64, self.root)
        self.assertEqual(Path(result['bootstrap_blueprint']).read_bytes(), raw_blueprint)
        self.assertEqual(result['bootstrap_blueprint_sha256'], reference['sha256'])
        self.assertNotIn('candidate_values', result)
        self.assertEqual(origin.call_args.args[1], reference)
        self.assertEqual(origin.call_args.kwargs['public_trust_sha256'], 'a' * 64)

    def test_materials_accept_reviewed_blueprint_without_legacy_values(self):
        base = dict.fromkeys(('baseline_lock_ref', 'public_trust_ref', 'platform',
                             'environment_a', 'environment_b', 'fixtures'), {})
        with self.assertRaises(ValueError):
            assets.bootstrap_reference_keys(base)
        self.assertEqual(assets.bootstrap_reference_keys({**base, 'bootstrap_blueprint_ref': {}}),
                         {'bootstrap_blueprint_ref'})
        self.assertEqual(assets.bootstrap_reference_keys({**base, 'bootstrap_values_ref': {}}),
                         {'bootstrap_values_ref'})

    def test_original_signing_workflow_and_coartifact_receipts(self):
        row = self.reader.row(b'original', 20)
        assets.signed_job(row, self.reader)
        with mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': ''}):
            with self.assertRaisesRegex(ValueError, 'unapproved'):
                assets.signed_job(row, self.reader)
        original_receipt = json.loads(self.reader.read(row['archive_receipt_ref']))
        for flag in ('signed', 'signature_verified', 'public_downloads_verified'):
            changed = copy.deepcopy(row)
            altered = copy.deepcopy(original_receipt); altered[flag] = False
            changed['archive_receipt_ref'] = self.reader.put(altered, 'archive.json', 20)
            with self.assertRaisesRegex(ValueError, 'archive receipt differs'):
                assets.signed_job(changed, self.reader)
        self.reader.refresh_receipt(row)
        missing = copy.deepcopy(row)
        missing.pop('archive_receipt_ref')
        with self.assertRaises(ValueError):
            assets.signed_job(missing, self.reader)
        changed = copy.deepcopy(row)
        changed['archive_ref']['sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            assets.signed_job(changed, self.reader)
        changed = copy.deepcopy(row)
        changed['archive_receipt_ref']['artifact_id'] = 21
        with self.assertRaises(ValueError):
            assets.signed_job(changed, self.reader)
        changed = copy.deepcopy(row)
        changed['producer']['workflow_path'] = '.github/workflows/unrelated.yml'
        with self.assertRaises(ValueError):
            assets.signed_job(changed, self.reader)

    def test_complete_baseline_streams_all_locked_bytes_and_rejects_incomplete(self):
        lock = {'release': 'v6.12.0-release', 'complete': False,
                'core_commit': 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c', 'architectures': {'amd64': {'files': []}}}
        with self.assertRaises(ValueError):
            assets.materialize_baseline(lock, 'amd64', self.root)
        self.assertFalse((self.root / 'baseline').exists())
        lock['complete'] = True
        for name in assets.required_roi_names('amd64'):
            body = b'\x7fELF\x02\x01' + b'\0' * 12 + b'\x3e\0' if name == 'roi' else name.encode()
            url = 'https://buildpack.rainbond.com/historical/' + name
            self.reader.public[url] = body
            lock['architectures']['amd64']['files'].append({'name': name, 'url': url, 'size': len(body), 'sha256': sha(body)})
        with mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport):
            folder = assets.materialize_baseline(lock, 'amd64', self.root)
        self.assertTrue((folder / 'SHA256SUMS').is_file())
        self.assertEqual((folder / 'roi').stat().st_mode & 0o777, 0o500)
        broken = copy.deepcopy(lock)
        broken['architectures']['amd64']['files'][0]['sha256'] = '0' * 64
        other = self.root / 'broken'; other.mkdir()
        with mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport):
            with self.assertRaises(ValueError):
                assets.materialize_baseline(broken, 'amd64', other)

    def _environment(self, version, group):
        lock_ref = self.reader.put({'version': version}, 'lock.json', group)
        images = {role: 'registry.internal/' + role + '@sha256:' + sha((version + role).encode())
                  for role in ('builder', 'run', 'buildkit')}
        online = {'release': 'v6.13.0-release', 'lock_sha256': lock_ref['sha256'], 'images': images,
                  'languages': {'nodejs': [{'version': version, 'default': True}]}}
        online_ref = self.reader.put(online, 'online.json', group)
        cnb = {**online, 'image_architectures': {role: ['amd64'] for role in images},
               'packages': [{'name': 'unit-sdk.tar.gz', 'sha256': sha(b'sdk')}], 'schema_version': 1}
        continuation = self.reader.published({'cnb': cnb}, 'continuation-' + str(group) + '.json')
        manifest = {'schema_version': 1, 'protocol': 1, 'kind': 'build-environment', 'key_id': 'publisher', 'version': 'v6.13.0-release',
                    'architectures': ['amd64'], 'files': {'cnb-release.json': {'sha256': sha(raw(cnb)), 'size': len(raw(cnb))},
                                                         'sdk.tar.gz': {'sha256': sha(b'sdk'), 'size': 3}}}
        # This is deliberately not a signature. Structural parser tests substitute
        # only the length check; signature validity remains untested and required.
        archive = tar_bytes({'bundle.json': raw(manifest), 'bundle.sig': b'NOT-A-SIGNATURE',
                             'cnb-release.json': raw(cnb), 'sdk.tar.gz': b'sdk'})
        row = self.reader.row(archive, group)
        row.update({'online_manifest_ref': online_ref, 'lock_ref': lock_ref,
                    'continuation_result_ref': continuation,
                    'runtime_probe': {'language': 'nodejs', 'command': ['node', '--version'], 'expected': 'v' + version}})
        row['source_receipt_ref'] = self.reader.put({
            'kind': 'rainbond-signed-offline-source', 'public_downloads_verified': True,
            'online_manifest_sha256': online_ref['sha256'], 'lock_sha256': lock_ref['sha256'],
            'release': 'v6.13.0-release', 'images': images,
            'continuation_result_sha256': continuation['sha256'], 'offline_cnb_sha256': sha(raw(cnb))}, 'source.json', group)
        self.reader.refresh_receipt(row)
        return row, cnb

    def _services(self):
        def accepted(reference, release, online_sha, lock_sha, reader, validator):
            value = assets.read_json(reader, reference)['cnb']
            validator(value)
            return raw(value), value
        self.validated = []
        def validate(manifest, _inventory, _proof, lock, lock_sha):
            self.assertEqual(sha(raw(lock)), lock_sha)
            self.assertEqual(manifest['lock_sha256'], lock_sha)
            self.validated.append(lock_sha)
        return {'offline_bundle': types.SimpleNamespace(accepted=accepted),
                'online': types.SimpleNamespace(verify_candidate=validate), 'buildkit_proof': types.SimpleNamespace()}

    def test_signed_environment_binds_entire_original_inventory(self):
        row, cnb = self._environment('22.0.0', 20)
        expected = {'version': 'v6.13.0-release', 'source_commits': {'rainbond': 'a' * 40}, 'trusted_public_keys': {'publisher': 'public-key-reference'}}
        with mock.patch.dict('sys.modules', self._services()), \
                mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                mock.patch('assets.base64.b64decode', return_value=[None] * 64):
            result = assets.environment_input(row, 'a', 'amd64', self.root, self.reader, expected)
        self.assertEqual(result['images'], cnb['images'])
        self.assertTrue(result['signature_verification_required'])
        self.assertEqual(self.validated, [row['lock_ref']['sha256']])
        # The original completed continuation changes SDK inventory while keeping
        # image/language identity; the independently packaged bytes must be rejected.
        changed = copy.deepcopy(cnb)
        changed['packages'][0]['sha256'] = 'f' * 64
        row['continuation_result_ref'] = self.reader.published({'cnb': changed}, 'continuation-20.json')
        receipt = json.loads(self.reader.read(row['source_receipt_ref']))
        receipt['offline_cnb_sha256'] = sha(raw(changed))
        receipt['continuation_result_sha256'] = row['continuation_result_ref']['sha256']
        row['source_receipt_ref'] = self.reader.put(receipt, 'source.json', 20)
        self.reader.refresh_receipt(row)
        target = self.root / 'mismatch'; target.mkdir()
        with mock.patch.dict('sys.modules', self._services()), \
                mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                mock.patch('assets.base64.b64decode', return_value=[None] * 64):
            with self.assertRaisesRegex(ValueError, 'another runtime inventory'):
                assets.environment_input(row, 'b', 'amd64', target, self.reader, expected)

    def test_original_publisher_manifest_hash_is_enforced(self):
        row, _ = self._environment('22.0.0', 30)
        receipt = json.loads(self.reader.read(row['archive_receipt_ref']))
        receipt['archive']['bundle_manifest_sha256'] = 'f' * 64
        row['archive_receipt_ref'] = self.reader.put(receipt, 'archive.json', 30)
        expected = {'version': 'v6.13.0-release', 'source_commits': {'rainbond': 'a' * 40},
                    'trusted_public_keys': {'publisher': 'public-key-reference'}}
        with mock.patch.dict('sys.modules', self._services()), \
                mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport):
            with self.assertRaisesRegex(ValueError, 'manifest bytes differ'):
                assets.environment_input(row, 'mismatch', 'amd64', self.root, self.reader, expected)

    def _scenario(self):
        a, cnb = self._environment('22.0.0', 20)
        b, _ = self._environment('24.0.0', 21)
        expected = {'version': 'v6.13.0-release', 'source_commits': {'rainbond': 'a' * 40},
                    'cnb_manifest_sha256': a['online_manifest_ref']['sha256'], 'lock_sha256': a['lock_ref']['sha256']}
        elf = b'\x7fELF\x02\x01' + b'\0' * 12 + b'\x3e\0'
        cnb_raw = raw(cnb)
        folder = self.root / 'current-folder'; folder.mkdir()
        content = {name: name.encode() for name in assets.required_roi_names('amd64')}
        content.update({'roi': elf, 'verify-cnb': elf, 'test-install.sh': b'exit 1',
                        'cluster.yaml.example': b'unit-only', 'README-test.txt': b'unit-only',
                        'download-assets.sh': b'exit 1', 'SHA256SUMS': b'unit-original-checksum-list',
                        'platform-images.json': b'{"unit":true}', 'offline-packages/cnb-release.json': cnb_raw,
                        'offline-packages/cnb-release.json.sha256': sha(cnb_raw).encode()})
        record = {'kind': 'rainbond-platform-test-bundle', 'input_contract_mode': 'production', 'test_only': False,
                  'architecture': 'amd64', 'platform_tag': expected['version'], 'cnb_manifest_sha256': sha(cnb_raw),
                  'platform_provenance_sha256': 'd' * 64,
                  'assets': [{'name': name, 'sha256': sha(body), 'bytes': len(body)} for name, body in content.items()]}
        content['test-bundle.json'] = raw(record)
        for name, body in content.items():
            target = folder / name; target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(body)
        allowed = {'roi', 'verify-cnb', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt',
                   'platform-images.json', 'test-bundle.json', 'SHA256SUMS', 'download-assets.sh',
                   'offline-packages/rainbond.tgz', 'offline-packages/cnb-release.json',
                   'offline-packages/cnb-release.json.sha256'}
        bootstrap = tar_bytes({name: content[name] for name in allowed},
                              prefix=expected['version'] + '-amd64/', compressed=True)
        bootstrap_row = {'name': 'unit-bootstrap.tar.gz', 'sha256': sha(bootstrap), 'bytes': len(bootstrap), 'proof_sha256': 'e' * 64}
        import offline_delivery
        bootstrap_url = offline_delivery.asset_url(bootstrap_row, '1' * 16)
        self.reader.public[bootstrap_url] = bootstrap
        document = {'kind': 'rainbond-platform-offline-set', 'test_only': False, 'snapshot': '1' * 16,
                    'platform_tag': expected['version'], 'cnb_manifest_sha256': sha(cnb_raw),
                    'platform_provenance_sha256': 'd' * 64,
                    'artifacts': {'bootstraps': {'amd64': bootstrap_row}}}
        descriptor = {'offline_set': {key: value for key, value in self.reader.published(document, 'offline-set.json').items() if key != 'kind'},
                      'offline_cnb': {'sha256': sha(cnb_raw)}, 'platform_view': {'sha256': 'd' * 64},
                      'platform_tag': expected['version']}
        baseline = {'release': 'v6.12.0-release', 'complete': True,
                    'core_commit': 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c', 'architectures': {'amd64': {'files': []}}}
        for name in assets.required_roi_names('amd64'):
            body = elf if name == 'roi' else ('baseline-' + name).encode()
            url = 'https://buildpack.rainbond.com/baseline/' + name
            self.reader.public[url] = body
            baseline['architectures']['amd64']['files'].append({'name': name, 'url': url, 'size': len(body), 'sha256': sha(body)})
        reviewed = self.root / 'reviewed-source'; reviewed.mkdir()
        (reviewed / 'baseline-6.12.json').write_bytes(raw(baseline))
        # Preserve the exact checked-out canonical policy while ROOT is redirected
        # only for the local reviewed historical metadata fixture. Old five remains
        # a failure; real combined four-policy source is required for a passing run.
        policy_dir = reviewed.parent / 'release'; policy_dir.mkdir()
        (policy_dir / 'release.py').write_bytes((assets.ROOT.parent / 'release/release.py').read_bytes())
        baseline_ref = self.reader.put(baseline, 'baseline.json', 22)
        trust_ref = self.reader.put({'publisher': base64.b64encode(b'unit-public-reference'.ljust(32, b'.')).decode()}, 'trust.json', 22)
        mappings = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker', 'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond'}
        images = {role: {'image': 'registry.internal/' + role + '@sha256:' + sha(role.encode())} for role in ('rbd-api', 'rbd-worker', 'rbd-chaos', 'rbd-mq', 'rbd-init-probe', 'rainbond-operator', 'rainbond-ui', 'rainbond')}
        manifest = {'schema_version': 1, 'protocol': 1, 'kind': 'platform', 'key_id': 'publisher', 'version': 'v6.13.0-release',
                    'architectures': ['amd64'], 'files': {}, 'required_components': list(mappings),
                    'components': {component: {'reference': images[role]['image']} for component, role in mappings.items()}}
        platform = self.reader.row(tar_bytes({'bundle.json': raw(manifest), 'bundle.sig': b'NOT-A-SIGNATURE'}), 23)
        platform['source_receipt_ref'] = self.reader.put(self.reader.read(a['source_receipt_ref']), 'source.json', 23)
        self.reader.refresh_receipt(platform)
        source = self.root / 'fixture-source'; fixture_server.prepare(source)
        # Unit fixture metadata: production hydration is tested separately and is
        # required on a real producer. This is never a Maven acceptance receipt.
        fixture_server.write_lock(source, maven_ready=True)
        fixture_archive = self.root / 'fixture-source.tar.gz'
        assets.pack_fixtures(source, fixture_archive)
        second = self.root / 'second-fixtures.tar.gz'; assets.pack_fixtures(source, second)
        self.assertEqual(fixture_archive.read_bytes(), second.read_bytes())
        fixtures = self.reader.row(fixture_archive.read_bytes(), 24)
        fixtures['inventory_ref'] = self.reader.put((source / 'fixture-lock.json').read_bytes(), 'inventory.json', 24)
        bootstrap_values_ref = self.reader.put({'Cluster': {'installVersion': expected['version']},
            'offlineUpgrade': {'enabled': True, 'existingClaim': 'unit-offline-pvc', 'runnerImage': images['rbd-api']['image']}}, 'bootstrap-values.json', 22)
        materials = {'baseline_lock_ref': baseline_ref, 'public_trust_ref': trust_ref, 'bootstrap_values_ref': bootstrap_values_ref,
                     'environment_a': a, 'environment_b': b, 'platform': platform, 'fixtures': fixtures}
        candidate_ref = {'sha256': 'f' * 64}
        services = self._services()
        services.update({'acceptance_receipt': types.SimpleNamespace(load_candidate=lambda *_args: (candidate_ref, {'images': images}, expected)),
                         'release_acceptance': types.SimpleNamespace(resolve_descriptor=lambda *_args: (None, {}, descriptor, None))})
        return folder, materials, services, reviewed

    def _actual_descriptor_scenario(self, with_fallback):
        folder, materials, services, reviewed = self._scenario()
        candidate, proof, expected = services['acceptance_receipt'].load_candidate()
        expected.update(candidate_producer={**self.reader.producer, 'workflow_path': '.github/workflows/release.yml'},
                        producer_file_sha256='d' * 64)
        provenance = self.reader.put({'unit_producer_bytes': True}, 'platform-provenance.json', 25)
        candidate['offline_inputs'] = {'platform': {'provenance': provenance}}
        descriptor = {**services['release_acceptance'].resolve_descriptor()[2],
            'kind': 'rainbond-offline-continuation', 'mode': 'production', 'roi_assets_test_only': False,
            'release': expected['version'], 'original_online_manifest_sha256': expected['cnb_manifest_sha256'],
            'original_lock_sha256': expected['lock_sha256'], 'platform_provenance_sha256': 'd' * 64,
            'original_platform_provenance': provenance}
        descriptor_ref = self.reader.published(descriptor, 'original-descriptor.json')
        native = {'repository': 'goodrain/rainbond', 'run_id': 101, 'attempt': 3, 'source_sha': 'a' * 40,
                  'workflow_path': '.github/workflows/cnb-offline-continuation.yml'}
        jobs = []
        result = {'schema_version': 2, 'kind': 'rainbond-offline-continuation-result',
            'state': 'verified', 'ready': True, 'original_platform_provenance': provenance,
            'original_platform_producer': expected['candidate_producer'], 'offline_descriptor': descriptor_ref,
            'native_consumers': {}}
        for job_id, architecture in enumerate(('amd64', 'arm64'), 201):
            receipt = {'kind': 'rainbond-offline-native-consumer', 'architecture': architecture,
                'platform_deployed': False, 'execution_test_only': True, 'fixture_only': False,
                'offline_continuation_sha256': descriptor_ref['sha256'],
                'original_online_manifest_sha256': expected['cnb_manifest_sha256'],
                'original_lock_sha256': expected['lock_sha256'], 'platform_provenance_sha256': 'd' * 64}
            result['native_consumers'][architecture] = {'producer': native, 'job_id': job_id,
                'receipt': self.reader.published(receipt, 'native-' + architecture + '.json')}
            jobs.append({'id': job_id, 'run_id': 101, 'run_attempt': 3, 'status': 'completed',
                         'conclusion': 'success', 'name': 'offline-consume (' + architecture + ')'})
        original_records = self.reader.records
        def records(identity):
            if identity != native:
                return original_records(identity)
            return {'run': {'id': 101, 'run_attempt': 3, 'head_sha': native['source_sha'],
                'head_branch': 'main', 'event': 'workflow_dispatch', 'status': 'completed', 'conclusion': 'success',
                'path': native['workflow_path'], 'repository': {'full_name': native['repository']}}, 'jobs': jobs}
        self.reader.records = records
        fallback = None
        if with_fallback:
            fallback = self.reader.put({'schema_version': 1, **expected, **materials}, 'acceptance-inputs.json', 26)
            result['acceptance_inputs_ref'] = fallback
        origin = self.reader.published(result, 'original-continuation-result.json')
        # Load repository implementations. Only the existing candidate-loader seam
        # supplies unit proof; descriptor resolution and both native checks run.
        source = assets.ROOT.parent / 'upgrade-validation'
        def load(name, filename):
            spec = importlib.util.spec_from_file_location(name, source / filename)
            module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
            return module
        with mock.patch.object(sys, 'path', [str(source), str(assets.ROOT.parent / 'release'), *sys.path]):
            actual = load('_assets_actual_release_acceptance', 'release_acceptance.py')
            receipt_module = load('_assets_actual_acceptance_receipt', 'acceptance_receipt.py')
        receipt_module.load_candidate = services['acceptance_receipt'].load_candidate
        services.update(acceptance_receipt=receipt_module, release_acceptance=actual)
        import offline_wire
        return folder, materials, services, reviewed, offline_wire.encode_ref(origin), fallback

    def test_actual_descriptor_result_drives_auxiliary_closure_with_optional_fallback(self):
        # Structural fixture only: no signing, native execution or installation
        # is performed. Real descriptor/native-receipt functions retain 4 outputs.
        original_root = self.root
        self.addCleanup(setattr, self, 'root', original_root)
        with mock.patch.object(sys, 'path', list(sys.path)), \
                mock.patch.object(sys, 'dont_write_bytecode', sys.dont_write_bytecode), \
                mock.patch.dict(os.environ):
            for with_fallback in (False, True):
                with self.subTest(with_fallback=with_fallback), tempfile.TemporaryDirectory(dir=original_root) as directory:
                    self.root = Path(directory); self.reader = OriginalArtifacts()
                    folder, materials, services, reviewed, encoded, fallback = self._actual_descriptor_scenario(with_fallback)
                    candidate, _, expected = services['acceptance_receipt'].load_candidate()
                    inputs = self.root / 'inputs.json'
                    materials_path = self.root / 'materials.json'; materials_path.write_bytes(raw(materials))
                    with mock.patch.dict(sys.modules, services):
                        resolved = services['release_acceptance'].resolve_descriptor(encoded, self.reader, candidate, expected)
                        self.assertEqual(len(resolved), 4)
                        self.assertEqual(resolved[3], fallback)
                        assets.associate('producer', encoded, materials_path, inputs, self.reader)
                    args = types.SimpleNamespace(output=str(self.root / 'verified'), producer_ref_ap='producer',
                        offline_set_ref_ap=encoded, inputs=str(inputs), architecture='amd64', current_folder=str(folder))
                    real_decode = base64.b64decode
                    def structural_decode(value, **kwargs):
                        return [None] * 64 if value == b'NOT-A-SIGNATURE' else real_decode(value, **kwargs)
                    with mock.patch.dict(sys.modules, services), \
                            mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': materials['public_trust_ref']['sha256']}), \
                            mock.patch.object(assets, 'ROOT', reviewed), \
                            mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                            mock.patch('remote_storage_ranges.open_public', side_effect=self.reader.transport), \
                            mock.patch('assets.base64.b64decode', side_effect=structural_decode):
                        closure = assets.verify(args, reader=self.reader)
                    self.assertTrue(closure['complete'])
                    self.assertTrue(closure['closure_only'])
                    self.assertTrue(closure['signature_verification_required'])
                    self.assertFalse(closure['platform_deployed'])
                    self.assertFalse((Path(args.output) / 'failure.json').exists())

    def test_whole_association_and_verify_retain_auxiliary_evidence_flags(self):
        folder, materials, services, reviewed = self._scenario()
        materials_path = self.root / 'materials.json'; materials_path.write_bytes(raw(materials))
        inputs = self.root / 'inputs.json'
        with mock.patch.dict('sys.modules', services):
            associated = assets.associate('producer', 'offline', materials_path, inputs, self.reader)
        self.assertEqual(associated['environment_a'], materials['environment_a'])
        proof = services['acceptance_receipt'].load_candidate()[1]
        self.assertEqual(len(proof['images']), 8)
        self.assertIn('rbd-mq', proof['images'])
        args = types.SimpleNamespace(output=str(self.root / 'verified'), producer_ref_ap='producer',
                                     offline_set_ref_ap='offline', inputs=str(inputs), architecture='amd64', current_folder=str(folder))
        real_decode = base64.b64decode
        def structural_decode(value, **kwargs):
            return [None] * 64 if value == b'NOT-A-SIGNATURE' else real_decode(value, **kwargs)
        with mock.patch.dict('sys.modules', services), \
                mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': materials['public_trust_ref']['sha256']}), \
                mock.patch.object(assets, 'ROOT', reviewed), \
                mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                mock.patch('remote_storage_ranges.open_public', side_effect=self.reader.transport), \
                mock.patch('assets.base64.b64decode', side_effect=structural_decode):
            result = assets.verify(args, reader=self.reader)
        self.assertTrue(result['complete'])
        self.assertTrue(result['closure_only'])
        self.assertTrue(result['signature_verification_required'])
        self.assertFalse(result['platform_deployed'])
        self.assertFalse((Path(args.output) / 'failure.json').exists())
        self.assertEqual(json.loads((Path(args.output) / 'assets.json').read_bytes()), result)
        self.assertEqual(Path(result['materialized']['public_trust']).read_bytes(),
                         self.reader.read(materials['public_trust_ref']))
        # Same immutable inputs, wrong protected trust anchor: no success record.
        args.output = str(self.root / 'untrusted')
        with mock.patch.dict('sys.modules', services), \
                mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': 'f' * 64}), \
                mock.patch.object(assets, 'ROOT', reviewed), \
                mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                mock.patch('remote_storage_ranges.open_public', side_effect=self.reader.transport):
            with self.assertRaisesRegex(ValueError, 'protected runner'):
                assets.verify(args, reader=self.reader)
        failure = json.loads((Path(args.output) / 'failure.json').read_bytes())
        self.assertEqual(failure['stage'], 'pre-provisioned-public-trust')
        self.assertFalse((Path(args.output) / 'assets.json').exists())
        # The current folder cannot substitute a self-authored metadata inventory.
        (folder / 'test-bundle.json').write_text('{"forged":true}')
        work = self.root / 'folder-rejected'; work.mkdir()
        with mock.patch('remote_storage_ranges.open_public', side_effect=self.reader.transport):
            descriptor = services['release_acceptance'].resolve_descriptor()[2]
            with self.assertRaisesRegex(ValueError, 'original production bootstrap'):
                assets.bind_current_folder(folder, descriptor, 'amd64', work, self.reader)

    def test_normal_upgrade_rejects_mq_missing_required_components_and_foreign_images(self):
        cases = ('current-mq', 'old-mq', 'missing-api', 'foreign-api',
                 'missing-required-list', 'required-mq', 'duplicate-required')
        original_root = self.root
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=original_root) as directory:
                self.root = Path(directory); self.reader = OriginalArtifacts()
                folder, materials, services, reviewed = self._scenario()
                platform = materials['platform']
                with tarfile.open(fileobj=io.BytesIO(self.reader.read(platform['archive_ref']))) as bundle:
                    manifest = json.loads(bundle.extractfile('bundle.json').read())
                proof = services['acceptance_receipt'].load_candidate()[1]
                self.assertIn('rbd-mq', proof['images'])
                if case in ('current-mq', 'old-mq'):
                    reference = proof['images']['rbd-mq']['image'] if case == 'current-mq' else 'registry.internal/rbd-mq@sha256:' + '0' * 64
                    manifest['components']['rbd-mq'] = {'reference': reference, 'architectures': ['amd64']}
                elif case == 'missing-api':
                    manifest['components'].pop('rbd-api')
                elif case == 'foreign-api':
                    manifest['components']['rbd-api']['reference'] = 'registry.internal/rbd-api@sha256:' + '0' * 64
                elif case == 'missing-required-list':
                    manifest.pop('required_components')
                elif case == 'required-mq':
                    manifest['required_components'].append('rbd-mq')
                else:
                    manifest['required_components'].append('rbd-api')
                archive = tar_bytes({'bundle.json': raw(manifest), 'bundle.sig': b'NOT-A-SIGNATURE'})
                platform['archive_ref'] = self.reader.put(archive, 'package.tar', 23)
                self.reader.refresh_receipt(platform)
                assets.signed_job(platform, self.reader)
                inputs = self.root / 'inputs.json'
                materials_path = self.root / 'materials.json'; materials_path.write_bytes(raw(materials))
                with mock.patch.dict(sys.modules, services):
                    assets.associate('producer', 'offline', materials_path, inputs, self.reader)
                args = types.SimpleNamespace(output=str(self.root / 'rejected'), producer_ref_ap='producer',
                    offline_set_ref_ap='offline', inputs=str(inputs), architecture='amd64', current_folder=str(folder))
                real_decode = base64.b64decode
                def structural_decode(value, **kwargs):
                    return [None] * 64 if value == b'NOT-A-SIGNATURE' else real_decode(value, **kwargs)
                with mock.patch.dict(sys.modules, services), \
                        mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': materials['public_trust_ref']['sha256']}), \
                        mock.patch.object(assets, 'ROOT', reviewed), \
                        mock.patch('assets.inventory._safe_open', side_effect=self.reader.transport), \
                        mock.patch('remote_storage_ranges.open_public', side_effect=self.reader.transport), \
                        mock.patch('assets.base64.b64decode', side_effect=structural_decode):
                    with self.assertRaises(ValueError):
                        assets.verify(args, reader=self.reader)
                failure = json.loads((Path(args.output) / 'failure.json').read_bytes())
                self.assertEqual(failure['stage'], 'signed-platform')
                self.assertFalse((Path(args.output) / 'assets.json').exists())
        self.root = original_root

    def test_fixture_archive_hashes_and_failure_orchestration(self):
        source = self.root / 'source'
        fixture_server.prepare(source)
        lock = fixture_server.verify(source)
        content = {path.relative_to(source).as_posix(): path.read_bytes() for path in source.rglob('*') if path.is_file()}
        archive = self.root / 'fixtures.tar.gz'
        archive.write_bytes(tar_bytes(content, compressed=True))
        output = assets.unpack_fixture(archive, self.root / 'unpacked', lock)
        self.assertEqual(fixture_server.verify(output), lock)
        wrong = copy.deepcopy(lock)
        wrong['files'][next(iter(wrong['files']))]['sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            assets.unpack_fixture(archive, self.root / 'bad-fixtures', wrong)
        input_file = self.root / 'inputs.json'; input_file.write_text('{"schema_version":1}')
        args = types.SimpleNamespace(output=str(self.root / 'failed-run'), producer_ref_ap='original',
                                     inputs=str(input_file), offline_set_ref_ap='original', architecture='amd64')
        candidate = types.SimpleNamespace(load_candidate=lambda *_args: ({}, {}, {'version': 'v6.13.0-release'}))
        with mock.patch.dict('sys.modules', {'acceptance_receipt': candidate}):
            with self.assertRaises(ValueError):
                assets.verify(args, reader=self.reader)
        failure = json.loads((Path(args.output) / 'failure.json').read_bytes())
        self.assertEqual(failure['stage'], 'original-candidate')
        self.assertFalse(failure['complete'])
        self.assertFalse(failure['platform_deployed'])
        self.assertFalse((Path(args.output) / 'assets.json').exists())


if __name__ == '__main__':
    unittest.main()
