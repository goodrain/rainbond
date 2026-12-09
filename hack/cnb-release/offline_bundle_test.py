"""Current completed CNB artifacts become a signed-package source without relabeling."""
# capability_id: rainbond.cnb-release.signed-offline-source
import base64
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import offline_bundle as bundle
import offline_continuation as continuation
import oci_archive_test


class OfflineBundleTests(unittest.TestCase):
    def fixture(self, root, artifact=False):
        objects = {}
        def put(value):
            raw = value if isinstance(value, bytes) else continuation.canonical(value) + b'\n'
            digest = hashlib.sha256(raw).hexdigest(); objects[digest] = raw
            return {'kind': 'https', 'url': 'https://buildpack.rainbond.com/' + digest, 'sha256': digest, 'size': len(raw)}
        layout = root / 'oci'; online, _, _ = oci_archive_test.fixture(layout)
        online.pop('fixture_only')
        # Preserve realistic BuildKit attestations; optional OCI SBOM artifacts
        # exercise the same complete graph accepted by the existing publisher.
        blobs = layout / 'blobs/sha256'; artifact_descriptor = None
        if artifact:
            payload = b'public SBOM fixture'
            payload_sha = hashlib.sha256(payload).hexdigest(); (blobs / payload_sha).write_bytes(payload)
            payload_descriptor = {'mediaType': 'application/spdx+json', 'digest': 'sha256:' + payload_sha, 'size': len(payload)}
            artifact_type = oci_archive_test.archive.ARTIFACT_TYPE if artifact == 'legacy' else oci_archive_test.OCI_IMAGE
            document = {'schemaVersion': 2, 'mediaType': artifact_type, 'artifactType': 'application/spdx+json'}
            if artifact == 'legacy': document['blobs'] = [payload_descriptor]
            else:
                empty = b'{}'; checksum = hashlib.sha256(empty).hexdigest(); (blobs / checksum).write_bytes(empty)
                document['config'] = {'mediaType': 'application/vnd.oci.empty.v1+json', 'digest': 'sha256:' + checksum, 'size': 2}
                document['layers'] = [payload_descriptor]
            subject_digest = online['images']['php_builder'].split('@')[1]
            document['subject'] = next(row for row in json.loads((layout / 'index.json').read_bytes())['manifests']
                if row['digest'] == subject_digest)
            artifact_raw = continuation.canonical(document)
            digest = hashlib.sha256(artifact_raw).hexdigest(); (blobs / digest).write_bytes(artifact_raw)
            artifact_descriptor = {'mediaType': artifact_type, 'digest': 'sha256:' + digest, 'size': len(artifact_raw)}
        changed = {}
        for path in list(blobs.iterdir()):
            try: value = json.loads(path.read_bytes())
            except (ValueError, UnicodeError): continue
            if value.get('mediaType') not in oci_archive_test.archive.INDEX_TYPES: continue
            for row in value['manifests']:
                if row.get('platform', {}).get('architecture') == 'unknown':
                    row['annotations'] = {'vnd.docker.reference.type': 'attestation-manifest'}
            if artifact_descriptor: value['manifests'].append(artifact_descriptor)
            raw = continuation.canonical(value); digest = hashlib.sha256(raw).hexdigest()
            (blobs / digest).write_bytes(raw); changed['sha256:' + path.name] = ('sha256:' + digest, len(raw)); path.unlink()
        index = json.loads((layout / 'index.json').read_bytes())
        for row in index['manifests']:
            if row['digest'] in changed: row['digest'], row['size'] = changed[row['digest']]
        (layout / 'index.json').write_bytes(continuation.canonical(index))
        for role, image in online['images'].items():
            reference, digest = image.split('@')
            if digest in changed: online['images'][role] = reference + '@' + changed[digest][0]
        online['languages'] = {key: [{'version': version, 'default': True}] for key, version in
            [('java', '17'), ('nodejs', '24.0.0'), ('python', '3.14'), ('golang', '1.26'), ('dotnet', '10.0'), ('php', '8.3')]}
        online['language_architectures'] = {key: ['amd64'] if key == 'php' else ['amd64', 'arm64']
            for key in online['languages']}
        online['nginx_buildpack_version'] = '1.3.10'
        lock_ref = put({'schema_version': 1, 'release': 'v6.13.0-release'})
        online.update(release='v6.13.0-release', snapshot='1' * 16, lock_sha256=lock_ref['sha256'],
                      packages=[], dependency_mirror='https://buildpack.rainbond.com/dependencies')
        artifact = {'path': 'node/node.tgz', 'sha256': hashlib.sha256(b'SDK bytes').hexdigest(),
                    'architectures': ['amd64', 'arm64'], 'id': 'node', 'version': '24'}
        online['artifacts'] = [artifact]
        online_ref = put(online); online_raw = objects[online_ref['sha256']]
        projected = copy.deepcopy(online); packages = []
        for arch in ('amd64', 'arm64'):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w:gz') as archive:
                for name, raw in [('node/node.tgz', b'SDK bytes'), ('manifest.json', continuation.canonical({
                    **online, 'artifacts': [{**artifact, 'architectures': [arch]}]}))]:
                    info = tarfile.TarInfo(name); info.size = len(raw); info.mode = 0o644
                    archive.addfile(info, io.BytesIO(raw))
            reference = put(stream.getvalue())
            packages.append(dict(name='cnb-packages-' + arch + '.tar.gz', kind='dependencies', architecture=arch,
                                 url=reference['url'], sha256=reference['sha256'], size=reference['size']))
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w:gz') as archive:
            for path in sorted(layout.rglob('*')):
                if path.is_file(): archive.add(path, arcname=path.relative_to(layout).as_posix(), recursive=False)
        ref = put(stream.getvalue())
        packages.append(dict(name='cnb-images-all.tar.gz', kind='images', architecture='all',
                             url=ref['url'], sha256=ref['sha256'], size=ref['size']))
        projected['packages'] = packages
        projected['offline_continuation'] = {'schema_version': 1, 'kind': 'append-only-offline-cnb-projection',
            'original_online_manifest_payload': base64.b64encode(online_raw).decode(),
            'original_online_manifest_sha256': online_ref['sha256'], 'original_lock_sha256': online['lock_sha256'],
            'online_descriptor_unchanged': True, 'dependencies_reselected': False,
            'input_contract_mode': 'production', 'cnb_part_associations': [{}, {}, {}]}
        projected_ref = put(projected)
        producer = {'repository': 'goodrain/rainbond', 'run_id': 1, 'attempt': 1, 'source_sha': 'a' * 40,
                    'workflow_path': '.github/workflows/release.yml', 'jobs': {'images': 2}}
        descriptor = {'kind': 'rainbond-offline-continuation', 'online_mutated': False,
            'original_online_manifest_sha256': online_ref['sha256'], 'original_lock_sha256': online['lock_sha256'],
            'platform_provenance_sha256': '3' * 64, 'original_platform_producer': producer,
            'offline_cnb': {k: v for k, v in projected_ref.items() if k != 'kind'}}
        descriptor_ref = put(descriptor)
        consumers = {}
        for i, arch in enumerate(('amd64', 'arm64')):
            identity = {**producer, 'run_id': 10, 'workflow_path': '.github/workflows/cnb-offline-continuation.yml'}
            identity.pop('jobs')
            receipt = {'architecture': arch, 'offline_continuation_sha256': descriptor_ref['sha256'],
                'original_online_manifest_sha256': online_ref['sha256'], 'cnb_manifest_sha256': projected_ref['sha256'],
                'platform_provenance_sha256': '3' * 64, 'original_native_roi_verifier_executed': True,
                'all_assets_sha256_verified': True, 'original_cnb_selected_packages_verified': True,
                'actual_helm_render': True, 'original_roi_binary_help_executed': True,
                'platform19_graph_verified': True, 'platform_deployed': False}
            consumers[arch] = {'receipt': put(receipt), 'producer': identity, 'job_id': 20 + i}
        result = {'schema_version': 2, 'kind': 'rainbond-offline-continuation-result', 'state': 'verified', 'ready': True,
            'original_online_manifest': online_ref, 'original_lock': lock_ref,
            'offline_cnb': projected_ref, 'offline_descriptor': descriptor_ref, 'native_consumers': consumers,
            'customer_deployed': False}
        class Resolver:
            def read(self, ref): return objects[ref['sha256']]
            def records(self, identity):
                bundle.contract.validate_identity(identity)
                jobids = [2] if identity['run_id'] == 1 else [20, 21]
                return {'run': {'id': identity['run_id'], 'run_attempt': 1, 'head_sha': 'a' * 40,
                    'path': identity['workflow_path'], 'repository': {'full_name': identity['repository']},
                    'status': 'completed', 'conclusion': 'success'}, 'jobs': [dict(id=i, run_id=identity['run_id'],
                    run_attempt=1, status='completed', conclusion='success') for i in jobids]}
        def download(row, destination):
            destination.write_bytes(objects[row['sha256']])
        args = dict(result_ref=put(result), release=online['release'], online_sha256=online_ref['sha256'],
                    lock_sha256=online['lock_sha256'], key_id='release', platform_range='>=6.13.0 <6.14.0',
                    work=root / 'prepared', resolver=Resolver(), downloader=download, online_validator=lambda _: True)
        return args, objects, put, projected, result

    def test_preserves_both_sdk_archives_current_descriptor_and_full_original_indexes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve(); args, objects, _, projected, _ = self.fixture(root)
            result = bundle.prepare(**args)
            source = Path(result['source']); config = json.loads(Path(result['manifest']).read_bytes())
            self.assertEqual(config['architectures'], ['amd64', 'arm64'])
            self.assertEqual(config['kind'], 'build-environment')
            self.assertEqual(json.loads((source / 'cnb-release.json').read_bytes()), projected)
            for row in projected['packages']:
                if row['kind'] == 'dependencies':
                    self.assertEqual((source / 'packages' / row['name']).read_bytes(), objects[row['sha256']])
            self.assertTrue((source / 'images/index.json').is_file())
            self.assertTrue(result['public_downloads_verified']); self.assertFalse(result['signed'])
            self.assertFalse(result['platform_deployed'])
            self.assertEqual(result['images'], projected['images'])

    def test_empty_stale_test_unready_missing_buildkit_and_bad_native_receipts_are_blocked_before_download(self):
        for case in ('empty', 'stale', 'test', 'unready', 'buildkit', 'receipt', 'lock'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                args, _, put, projected, result = self.fixture(Path(d).resolve())
                if case in ('empty', 'test', 'buildkit'):
                    if case == 'empty': projected['packages'] = []
                    elif case == 'test': projected['offline_continuation']['input_contract_mode'] = 'test'
                    else: projected['images'].pop('buildkit')
                    result['offline_cnb'] = put(projected)
                elif case == 'stale': args['online_sha256'] = 'f' * 64
                elif case == 'lock': args['lock_sha256'] = 'f' * 64
                elif case == 'unready': result['ready'] = False
                else:
                    receipt = dict(architecture='amd64', fixture_only=True)
                    result['native_consumers']['amd64']['receipt'] = put(receipt)
                args['result_ref'] = put(result)
                with patch.object(bundle, 'download_package') as download:
                    args.pop('downloader')
                    with self.assertRaises(ValueError): bundle.prepare(**args)
                    download.assert_not_called()
                self.assertFalse(args['work'].exists())

    def test_native_acceptance_receives_unchanged_original_lock_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            args, objects, _, _, result = self.fixture(Path(d).resolve())
            raw_lock = objects[result['original_lock']['sha256']]
            with patch.object(continuation, 'finalize_acceptance', wraps=continuation.finalize_acceptance) as finalize:
                bundle.prepare(**args)
            self.assertEqual(finalize.call_args.kwargs['original_lock_bytes'], raw_lock)

    def test_original_lock_bytes_are_rechecked_before_package_download(self):
        with tempfile.TemporaryDirectory() as d:
            args, objects, _, _, result = self.fixture(Path(d).resolve())
            objects[result['original_lock']['sha256']] = b'corrupt original lock bytes'
            with self.assertRaises(ValueError): bundle.prepare(**args)
            self.assertFalse(args['work'].exists())

    def test_corrupt_sdk_wrong_architecture_and_unsafe_oci_remove_partial_preparation(self):
        for case in ('hash', 'sdk-arch', 'path', 'link'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                root = Path(d).resolve(); args, objects, _, projected, _ = self.fixture(root)
                original = args['downloader']
                def changed(row, destination):
                    original(row, destination)
                    if case == 'hash': destination.write_bytes(b'changed')
                    elif row['kind'] == 'images' and case in ('path', 'link'):
                        with tarfile.open(destination, 'w:gz') as archive:
                            member = tarfile.TarInfo('../escape' if case == 'path' else 'blobs/sha256/' + '0' * 64)
                            if case == 'link': member.type = tarfile.SYMTYPE; member.linkname = '/tmp/escape'
                            archive.addfile(member)
                    elif row['kind'] == 'dependencies' and case == 'sdk-arch':
                        with tarfile.open(destination, 'w:gz') as archive:
                            body = continuation.canonical({'artifacts': [{'path': 'node/node.tgz',
                                'architectures': ['wrong'], 'sha256': '0' * 64}]})
                            member = tarfile.TarInfo('manifest.json'); member.size = len(body)
                            archive.addfile(member, io.BytesIO(body))
                args['downloader'] = changed
                with self.assertRaises(ValueError): bundle.prepare(**args)
                self.assertFalse(args['work'].exists()); self.assertFalse((root / 'escape').exists())

    def test_signing_rejects_space_for_only_output_without_verification_copy(self):
        with tempfile.TemporaryDirectory() as d:
            args, *_ = self.fixture(Path(d).resolve())
            def available(path):
                if Path(path) == args['work']:
                    payload = sum(p.stat().st_size for p in (args['work'] / 'payload').rglob('*') if p.is_file())
                    # The old gate accepted this exact raw-output budget,
                    # omitting the publisher's second complete Inspect copy.
                    free = payload + bundle.RESERVE
                    return shutil._ntuple_diskusage(free * 2, free, free)
                return shutil._ntuple_diskusage(1 << 50, 0, 1 << 50)
            with patch.object(shutil, 'disk_usage', side_effect=available):
                with self.assertRaisesRegex(ValueError, 'insufficient signing'):
                    bundle.prepare(**args)
            self.assertFalse(args['work'].exists())

    def test_insufficient_disk_and_existing_destination_are_safe(self):
        with tempfile.TemporaryDirectory() as d:
            args, *_ = self.fixture(Path(d).resolve())
            with patch.object(shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(100, 99, 1)):
                with self.assertRaises(ValueError): bundle.prepare(**args)
            self.assertFalse(args['work'].exists())
            args['work'].mkdir(); (args['work'] / 'keep').write_text('owned')
            with self.assertRaises(ValueError): bundle.prepare(**args)
            self.assertEqual((args['work'] / 'keep').read_text(), 'owned')



class OfflineBundleSecurityTests(unittest.TestCase):
    def test_current_oci_artifact_and_subject_bytes_are_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve(); args, *_ = OfflineBundleTests().fixture(root, artifact='current')
            result = bundle.prepare(**args); layout = Path(result['source']) / 'images'
            artifacts = []
            for path in (layout / 'blobs/sha256').iterdir():
                try: value = json.loads(path.read_bytes())
                except (ValueError, UnicodeError): continue
                if value.get('artifactType'):
                    artifacts.append(value)
                    self.assertEqual(path.read_bytes(), (root / 'oci/blobs/sha256' / path.name).read_bytes())
                    self.assertTrue((layout / 'blobs/sha256' / value['subject']['digest'].split(':')[1]).is_file())
            self.assertEqual(len(artifacts), 1)

    def test_legacy_artifact_cannot_produce_a_signed_source_or_drop_graph_members(self):
        with tempfile.TemporaryDirectory() as d:
            args, *_ = OfflineBundleTests().fixture(Path(d).resolve(), artifact='legacy')
            with self.assertRaisesRegex(ValueError, 'legacy OCI artifact manifest transport is unsupported'):
                bundle.prepare(**args)
            self.assertFalse(args['work'].exists())

    def test_extractor_rejects_traversal_links_duplicate_and_extra_members(self):
        for case in ('path', 'link', 'duplicate', 'extra'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                root = Path(d).resolve(); archive_path = root / 'image.tar.gz'
                with tarfile.open(archive_path, 'w:gz') as archive:
                    member = tarfile.TarInfo('../escaped' if case == 'path' else 'extra' if case == 'extra' else 'index.json')
                    if case == 'link': member.type = tarfile.SYMTYPE; member.linkname = '/tmp/escaped'
                    archive.addfile(member)
                    if case == 'duplicate': archive.addfile(member)
                with self.assertRaises(ValueError): bundle.extract_images(archive_path, root / 'out')
                self.assertFalse((root / 'escaped').exists())

    def test_sdk_rejects_wrong_architecture_missing_raw_bytes_and_current_hash_drift(self):
        for case in ('architecture', 'missing', 'current'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                root = Path(d).resolve(); path = root / 'sdk.tar.gz'; digest = hashlib.sha256(b'SDK').hexdigest()
                item = {'path': 'node/sdk', 'sha256': digest, 'architectures': ['arm64' if case == 'architecture' else 'amd64']}
                with tarfile.open(path, 'w:gz') as archive:
                    for name, raw in [('manifest.json', continuation.canonical({'artifacts': [item]})), ('node/sdk', b'SDK')]:
                        if case == 'missing' and name == 'node/sdk': continue
                        member = tarfile.TarInfo(name); member.size = len(raw); archive.addfile(member, io.BytesIO(raw))
                current = {**item, 'architectures': ['amd64'], 'sha256': '0' * 64 if case == 'current' else digest}
                with self.assertRaises(ValueError): bundle.verify_sdk(path, {'artifacts': [current]}, 'amd64')

    def test_public_download_checks_whole_bytes_and_never_accepts_a_size_or_hash_probe(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve(); raw = b'real fixture bytes'; row = {'url': 'https://buildpack.rainbond.com/test',
                'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
            for mode in ('ok', 'hash', 'long', 'short'):
                body = raw if mode == 'ok' else b'wrong fixture byte' if mode == 'hash' else raw + b'x' if mode == 'long' else raw[:-1]
                with patch.object(bundle.remote_storage_ranges, 'open_public', return_value=io.BytesIO(body)):
                    if mode == 'ok': bundle.download_package(row, root / mode)
                    else:
                        with self.assertRaises(ValueError): bundle.download_package(row, root / mode)
            self.assertEqual((root / 'ok').read_bytes(), raw)

    def test_artifact_reference_uses_large_binary_bound_and_streaming_hash(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve(); path = root / 'bundle.tar'; path.write_bytes(b'x' * (9 * 1024 ** 2))
            env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '2'}
            reference = bundle.artifact_reference(path, '3', 'signed-offline', env)
            self.assertEqual(reference['size'], 9 * 1024 ** 2); self.assertEqual(reference['attempt'], 2)
            self.assertEqual(reference['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
            path.unlink(); path.symlink_to(root / 'other')
            with self.assertRaises(ValueError): bundle.artifact_reference(path, '3', 'signed-offline', env)

    def test_reusable_workflow_keeps_signing_material_outside_archives_and_release_mutations(self):
        import yaml
        path = Path(__file__).resolve().parents[2] / '.github/workflows/cnb-offline-bundle.yml'
        value = yaml.safe_load(path.read_bytes()); events = value.get('on', value.get(True))
        self.assertEqual(set(events), {'workflow_call'})
        self.assertEqual(value['permissions'], {'contents': 'read', 'actions': 'read'})
        self.assertTrue(events['workflow_call']['secrets']['offline_signing_key_base64']['required'])
        steps = value['jobs']['bundle']['steps']; sign = next(s for s in steps if s.get('shell') == 'python')
        self.assertIn('mkstemp', sign['run']); self.assertIn('finally:', sign['run']); self.assertIn('unlink', sign['run'])
        upload = next(s for s in steps if s.get('id') == 'stored')['with']['path']
        self.assertNotIn('offline-publisher', upload); self.assertNotIn('payload', upload)
        text = path.read_text(); self.assertNotIn('gh release', text); self.assertNotIn('git push', text)
        self.assertIn('cmd/offline-package', text)


class SignedReceiptWorkflowTests(unittest.TestCase):
    def test_reusable_signing_job_finalizes_actual_provenance_and_exports_three_refs(self):
        import yaml
        path = Path(__file__).resolve().parents[2] / '.github/workflows/cnb-offline-bundle.yml'
        value = yaml.safe_load(path.read_bytes()); events = value.get('on', value.get(True))
        self.assertTrue(events['workflow_call']['inputs']['job_name']['required'])
        self.assertTrue(events['workflow_call']['inputs']['producer_workflow_path']['required'])
        job = value['jobs']['bundle']; self.assertEqual(job['name'], 'signed-offline-bundle')
        expected = {'bundle_ref', 'source_receipt_ref', 'archive_receipt_ref'}
        self.assertTrue(expected <= set(events['workflow_call']['outputs']))
        self.assertTrue(expected <= set(job['outputs']))
        steps = job['steps']; sign = next(s for s in steps if s.get('shell') == 'python')
        finalize = next(s for s in steps if 'finalize-receipt' in s.get('run', ''))
        self.assertIn('publisher-result.json', sign['run'])
        self.assertIn("'--job-name', os.environ['JOB_NAME']", finalize['run'])
        self.assertIn('GH_TOKEN', finalize['env'])
        upload = next(s for s in steps if s.get('id') == 'stored')['with']['path']
        self.assertIn('${{ runner.temp }}/source-receipt.json', upload)
        self.assertIn('${{ runner.temp }}/archive-receipt.json', upload)
        reference = next(s for s in steps if s.get('id') == 'reference')['run']
        self.assertIn('--source-receipt', reference); self.assertIn('--archive-receipt', reference)


class SignedArchiveReceiptTests(unittest.TestCase):
    def fixture(self, root):
        manifest_raw = continuation.canonical({'schema_version': 1, 'protocol': 1,
            'kind': 'build-environment', 'version': 'v6.13.0-release', 'key_id': 'release',
            'platform_range': '>=6.13.0 <6.14.0', 'cnb_manifest': 'cnb-release.json',
            'files': {'cnb-release.json': {'sha256': 'a' * 64, 'size': 5}}})
        archive = root / 'cnb-environment.tar'
        with tarfile.open(archive, 'w') as stream:
            for name, raw in [('bundle.json', manifest_raw), ('bundle.sig', base64.b64encode(bytes(64)))]:
                item = tarfile.TarInfo(name); item.size = len(raw); stream.addfile(item, io.BytesIO(raw))
        result = {'sha256': hashlib.sha256(archive.read_bytes()).hexdigest(), 'size': archive.stat().st_size, 'files': 1}
        result_path = root / 'publisher-result.json'; result_path.write_bytes(continuation.canonical(result))
        source = {'schema_version': 1, 'kind': 'rainbond-signed-offline-source', 'release': 'v6.13.0-release',
            'key_id': 'release', 'platform_range': '>=6.13.0 <6.14.0', 'online_manifest_sha256': 'b' * 64,
            'lock_sha256': 'c' * 64, 'offline_cnb_sha256': 'a' * 64, 'continuation_result_sha256': 'd' * 64,
            'public_downloads_verified': True, 'signed': False, 'platform_deployed': False}
        source_path = root / 'source-receipt.json'; source_path.write_bytes(continuation.canonical(source) + b'\n')
        env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
            'GITHUB_SHA': 'e' * 40, 'RUNNER_NAME': 'runner-current',
            'EXPECTED_PRODUCER_WORKFLOW_PATH': '.github/workflows/release.yml'}
        run = {'id': 123, 'run_attempt': 2, 'head_sha': 'e' * 40,
            'repository': {'full_name': 'goodrain/rainbond'}, 'path': '.github/workflows/release.yml',
            'status': 'in_progress', 'conclusion': None}
        job = {'id': 456, 'run_id': 123, 'run_attempt': 2, 'name': 'offline / signed-offline-bundle',
            'status': 'in_progress', 'conclusion': None, 'runner_name': 'runner-current'}
        class Resolver:
            def api(self, path):
                if path != '/repos/goodrain/rainbond/actions/runs/123/attempts/2': raise AssertionError(path)
                return run
            def records(self, identity):
                bundle.contract.validate_identity(identity)
                return {'run': run, 'jobs': [job]}
        return dict(archive=archive, publisher_result=result_path, source_receipt=source_path,
            job_name=job['name'], environment=env, resolver=Resolver()), manifest_raw, source, run, job

    def test_receipt_binds_exact_archive_manifest_source_and_actual_live_job(self):
        with tempfile.TemporaryDirectory() as d:
            args, manifest_raw, _, _, _ = self.fixture(Path(d).resolve())
            receipt = bundle.finalize_receipt(**args)
            self.assertEqual(receipt['archive']['bundle_manifest_sha256'], hashlib.sha256(manifest_raw).hexdigest())
            self.assertEqual(receipt['source_receipt_sha256'], hashlib.sha256(args['source_receipt'].read_bytes()).hexdigest())
            self.assertEqual(receipt['producer']['workflow_path'], '.github/workflows/release.yml')
            self.assertEqual(receipt['publisher_workflow_path'], '.github/workflows/cnb-offline-bundle.yml')
            self.assertEqual(receipt['producer']['source_sha'], 'e' * 40); self.assertEqual(receipt['job_id'], 456)
            self.assertTrue(receipt['signed']); self.assertTrue(receipt['signature_verified'])
            self.assertTrue(receipt['public_downloads_verified']); self.assertFalse(receipt['platform_deployed'])
            self.assertFalse(receipt['producer_final_success_verified'])

    def test_artifact_command_exports_three_bound_refs_and_rejects_receipt_drift(self):
        import os
        import sys
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve(); args, *_ = self.fixture(root)
            receipt_path = root / 'archive-receipt.json'
            receipt = bundle.finalize_receipt(**args)
            receipt_path.write_bytes(continuation.canonical(receipt))
            output = root / 'github-output'
            argv = ['offline_bundle.py', 'artifact-ref', '--archive', str(args['archive']),
                '--source-receipt', str(args['source_receipt']), '--archive-receipt', str(receipt_path),
                '--artifact-id', '789', '--artifact-name', 'signed-current']
            environment = {**args['environment'], 'GITHUB_OUTPUT': str(output)}
            with patch.object(sys, 'argv', argv), patch.dict(os.environ, environment):
                self.assertEqual(bundle.main(), 0)
            emitted = dict(line.split('=', 1) for line in output.read_text().splitlines())
            for key, path in [('bundle_ref', args['archive']), ('source_receipt_ref', args['source_receipt']),
                    ('archive_receipt_ref', receipt_path)]:
                ref = bundle.offline_wire.decode_ref(emitted[key])
                self.assertEqual(ref['file'], path.name)
                self.assertEqual(ref['artifact_id'], 789)
                self.assertEqual(ref['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
            output.unlink(); receipt['source_receipt_sha256'] = 'f' * 64
            receipt_path.write_bytes(continuation.canonical(receipt))
            with patch.object(sys, 'argv', argv), patch.dict(os.environ, environment):
                self.assertEqual(bundle.main(), 2)
            self.assertFalse(output.exists())

    def test_receipt_metadata_bounds_and_duplicate_keys_are_rejected(self):
        for case in ('oversized', 'duplicate', 'signature', 'symlink'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                args, *_ = self.fixture(Path(d).resolve())
                if case == 'oversized': args['publisher_result'].write_bytes(b'x' * 65537)
                elif case == 'duplicate':
                    args['publisher_result'].write_bytes(b'{"sha256":"' + b'a' * 64 + b'","sha256":"' + b'b' * 64 + b'"}')
                elif case == 'signature':
                    args['archive'].write_bytes(b'not a completed publisher archive')
                else:
                    original = args['source_receipt']
                    link = original.with_name('linked.json'); link.symlink_to(original); args['source_receipt'] = link
                with self.assertRaises(ValueError): bundle.finalize_receipt(**args)

    def test_mutable_live_run_fields_do_not_change_exact_publisher_identity(self):
        with tempfile.TemporaryDirectory() as d:
            args, _, _, run, _ = self.fixture(Path(d).resolve())
            initial = {**run, 'updated_at': 'earlier'}
            args['resolver'].api = lambda _: initial
            run['updated_at'] = 'later'
            self.assertEqual(bundle.finalize_receipt(**args)['job_id'], 456)

    def test_mismatched_archive_result_and_signed_source_are_rejected(self):
        for case in ('hash', 'size', 'files', 'source-hash', 'source-trust', 'publisher', 'source-range'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                args, _, source, _, _ = self.fixture(Path(d).resolve())
                result = json.loads(args['publisher_result'].read_bytes())
                if case == 'hash': result['sha256'] = 'f' * 64
                elif case == 'size': result['size'] += 1
                elif case == 'files': result['files'] += 1
                elif case == 'source-hash': source['offline_cnb_sha256'] = 'f' * 64
                elif case == 'source-trust': source['public_downloads_verified'] = False
                elif case == 'publisher': source['key_id'] = 'other'
                else: source['platform_range'] = '*'
                args['publisher_result'].write_bytes(continuation.canonical(result))
                args['source_receipt'].write_bytes(continuation.canonical(source))
                with self.assertRaises(ValueError): bundle.finalize_receipt(**args)

    def test_current_producer_requires_exact_attempt_source_job_and_runner(self):
        for case in ('run', 'attempt', 'source', 'repository', 'workflow', 'name', 'runner', 'job-state', 'duplicate', 'missing'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                args, _, _, run, job = self.fixture(Path(d).resolve())
                if case == 'run': run['id'] += 1
                elif case == 'attempt': run['run_attempt'] += 1
                elif case == 'source': run['head_sha'] = 'f' * 40
                elif case == 'repository': run['repository']['full_name'] = 'other/repo'
                elif case == 'workflow': run['path'] = '.github/workflows/other.yml'
                elif case == 'name': job['name'] = 'other / signed-offline-bundle'
                elif case == 'runner': job['runner_name'] = 'other-runner'
                elif case == 'job-state': job.update(status='completed', conclusion='success')
                elif case == 'duplicate':
                    original = args['resolver'].records
                    args['resolver'].records = lambda identity: {**original(identity), 'jobs': [job, {**job, 'id': 789}]}
                else:
                    original = args['resolver'].records
                    args['resolver'].records = lambda identity: {**original(identity), 'jobs': []}
                with self.assertRaises(ValueError): bundle.finalize_receipt(**args)


if __name__ == '__main__':
    unittest.main()
